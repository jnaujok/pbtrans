"""Tests for pbtrans.server (folder watching, with a fake clock)."""

from __future__ import annotations

import logging
import os
import threading
from collections.abc import Sequence
from pathlib import Path

import pytest
from protobuf import Registry

from pbtrans.converter import ConversionResult
from pbtrans.pipeline import Pipeline
from pbtrans.server import FAILED_DIR, PROCESSED_DIR, FolderServer, ServerEvent
from pbtrans.xsd_index import SchemaIndex

from .conftest import make_config

NAME = "message-PROTOBUF_ENVELOPE-1.txtpb"


class Clock:
    """A settable clock; files are given mtimes relative to it."""

    def __init__(self) -> None:
        self.now = 1_000_000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def pipeline(registry: Registry, mini_index: SchemaIndex) -> Pipeline:
    return Pipeline(registry, mini_index, make_config())


class Recorder:
    def __init__(self, fail: int = 0) -> None:
        self.calls: list[tuple[str, list[str]]] = []
        self.fail = fail  # raise on the first `fail` calls

    def __call__(self, path: Path, results: Sequence[ConversionResult]) -> None:
        if self.fail:
            self.fail -= 1
            msg = "destination down"
            raise ConnectionError(msg)
        self.calls.append((path.name, [r.uci_name for r in results]))


def drop(folder: Path, clock: Clock, data: str, name: str = NAME, age: float = 10.0) -> Path:
    """Create a file whose mtime is `age` seconds before the clock."""
    path = folder / name
    path.write_text(data)
    stamp = clock.now - age
    os.utime(path, (stamp, stamp))
    return path


def make_server(pipeline: Pipeline, folder: Path, clock: Clock, **kwargs: object) -> FolderServer:
    return FolderServer(pipeline, folder, clock=clock, **kwargs)  # type: ignore[arg-type]


class TestScanOnce:
    def test_file_needs_two_scans(self, pipeline: Pipeline, tmp_path: Path, clock: Clock, data_dir: Path) -> None:
        sink = Recorder()
        server = make_server(pipeline, tmp_path, clock, sinks=[sink])
        drop(tmp_path, clock, (data_dir / "position.txtpb").read_text())
        assert server.scan_once() == 0  # first sighting: not yet known to be stable
        assert server.scan_once() == 1
        assert sink.calls == [(NAME, ["PositionReport"])]
        assert (tmp_path / PROCESSED_DIR / NAME).exists()
        assert not (tmp_path / NAME).exists()
        assert server.converted == 1

    def test_ignored_paths_are_skipped(
        self, pipeline: Pipeline, tmp_path: Path, clock: Clock, data_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sink = Recorder()
        server = make_server(pipeline, tmp_path, clock, sinks=[sink])
        path = drop(tmp_path, clock, (data_dir / "position.txtpb").read_text())
        monkeypatch.chdir(tmp_path)
        server.ignore(Path(NAME))  # relative spelling of the same file
        server.scan_once()
        assert server.scan_once() == 0
        assert sink.calls == []
        assert path.exists()

    def test_stop_ends_scan_before_next_file(
        self, pipeline: Pipeline, tmp_path: Path, clock: Clock, data_dir: Path
    ) -> None:
        import threading

        stop = threading.Event()
        sink = Recorder()
        server = make_server(pipeline, tmp_path, clock, sinks=[sink])
        text = (data_dir / "position.txtpb").read_text()
        for n in range(3):
            drop(tmp_path, clock, text, name=f"m-PROTOBUF-{n}.txtpb")
        server.scan_once(stop)

        def stop_after_first(path: Path, results: Sequence[ConversionResult]) -> None:
            sink(path, results)
            stop.set()

        server.sinks = [stop_after_first]
        assert server.scan_once(stop) == 1
        assert [name for name, _ in sink.calls] == ["m-PROTOBUF-0.txtpb"]
        assert server.scan_once(stop) == 0  # already stopped: not even the look at the folder runs

    def test_backlog_and_case_insensitive_pattern(
        self, pipeline: Pipeline, tmp_path: Path, clock: Clock, data_dir: Path
    ) -> None:
        sink = Recorder()
        server = make_server(pipeline, tmp_path, clock, sinks=[sink], archive=False)
        text = (data_dir / "position.txtpb").read_text()
        for name in ("a-PROTOBUF-1.txtpb", "b-protobuf-2.txtpb", "other.txt"):
            drop(tmp_path, clock, text, name=name)
        (tmp_path / "dir-PROTOBUF").mkdir()  # matching folders are not files
        assert server.scan_once() == 0
        assert (server.scans, server.pending) == (1, 2)  # first look: both still waiting
        assert server.scan_once() == 2
        assert server.pending == 0
        assert [name for name, _ in sink.calls] == ["a-PROTOBUF-1.txtpb", "b-protobuf-2.txtpb"]

    def test_vanished_file_leaves_backlog(
        self, pipeline: Pipeline, tmp_path: Path, clock: Clock, data_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        server = make_server(pipeline, tmp_path, clock)
        path = drop(tmp_path, clock, (data_dir / "position.txtpb").read_text())
        real_list = server._list_candidates

        def list_then_delete() -> list[Path]:
            found = real_list()
            path.unlink()  # gone between listing and stat
            return found

        monkeypatch.setattr(server, "_list_candidates", list_then_delete)
        assert server.scan_once() == 0
        assert server.pending == 0

    def test_entry_errors_are_skipped(self, pipeline: Pipeline, tmp_path: Path, clock: Clock) -> None:
        import os

        server = make_server(pipeline, tmp_path, clock)
        (tmp_path / "m-PROTOBUF-1.txtpb").symlink_to(tmp_path / "missing")  # dangling: not a file
        assert server._list_candidates() == []
        assert os.path.lexists(tmp_path / "m-PROTOBUF-1.txtpb")

    def test_first_scan_explains_empty_match(
        self, pipeline: Pipeline, tmp_path: Path, clock: Clock, caplog: pytest.LogCaptureFixture
    ) -> None:
        (tmp_path / "feed-0001.bin").write_text("x")
        server = make_server(pipeline, tmp_path, clock)
        with caplog.at_level(logging.INFO, logger="pbtrans.server"):
            server.scan_once()
            server.scan_once()  # said once, not every scan
        warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
        assert len(warnings) == 1
        assert "match '*PROTOBUF*'" in warnings[0]
        assert "1 other file(s), e.g. feed-0001.bin" in warnings[0]

    def test_first_scan_reports_count(
        self, pipeline: Pipeline, tmp_path: Path, clock: Clock, data_dir: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        drop(tmp_path, clock, (data_dir / "position.txtpb").read_text())
        server = make_server(pipeline, tmp_path, clock)
        with caplog.at_level(logging.INFO, logger="pbtrans.server"):
            server.scan_once()
        assert "found 1 matching file(s)" in caplog.text

    def test_empty_folder_says_waiting(
        self, pipeline: Pipeline, tmp_path: Path, clock: Clock, caplog: pytest.LogCaptureFixture
    ) -> None:
        server = make_server(pipeline, tmp_path, clock)
        with caplog.at_level(logging.INFO, logger="pbtrans.server"):
            server.scan_once()
            server.scan_once()  # later scans are quiet
        assert [r.getMessage() for r in caplog.records] == [
            f"reading {tmp_path} for *PROTOBUF* ...",
            f"{tmp_path} is empty; waiting for files",
        ]
        assert all(r.levelno == logging.INFO for r in caplog.records)

    @pytest.fixture
    def report_every_file(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from pbtrans import server as server_module

        monkeypatch.setattr(server_module, "PROGRESS_EVERY", 0.0)

    @pytest.mark.usefixtures("report_every_file")
    def test_first_scan_logs_progress(
        self, pipeline: Pipeline, tmp_path: Path, clock: Clock, data_dir: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        text = (data_dir / "position.txtpb").read_text()
        for n in range(3):
            drop(tmp_path, clock, text, name=f"m-PROTOBUF-{n}.txtpb")
        with caplog.at_level(logging.INFO, logger="pbtrans.server"):
            make_server(pipeline, tmp_path, clock).scan_once()
        messages = [r.getMessage() for r in caplog.records]
        assert messages[1] == "checking 3 matching file(s) ..."
        assert "checked 2 of 3 file(s)" in messages
        assert messages[-1].startswith(f"found 3 matching file(s) in {tmp_path}; converting them")

    def test_oldest_file_first_not_name_order(
        self, pipeline: Pipeline, tmp_path: Path, clock: Clock, data_dir: Path
    ) -> None:
        sink = Recorder()
        server = make_server(pipeline, tmp_path, clock, sinks=[sink])
        text = (data_dir / "position.txtpb").read_text()
        # Names sort the opposite way to the times the files arrived.
        for name, age in (("c-PROTOBUF.txtpb", 30), ("b-PROTOBUF.txtpb", 20), ("a-PROTOBUF.txtpb", 10)):
            drop(tmp_path, clock, text, name=name, age=age)
        server.scan_once()
        assert server.scan_once() == 3
        assert [name for name, _ in sink.calls] == ["c-PROTOBUF.txtpb", "b-PROTOBUF.txtpb", "a-PROTOBUF.txtpb"]

    def test_name_stamp_beats_modified_time(
        self, pipeline: Pipeline, tmp_path: Path, clock: Clock, data_dir: Path
    ) -> None:
        # Copied in the wrong order (so modification times disagree); the stamps in
        # the names say when the files were really made, and they win.
        sink = Recorder()
        server = make_server(pipeline, tmp_path, clock, sinks=[sink])
        text = (data_dir / "position.txtpb").read_text()
        older, newer = "a-PROTOBUF-20300101-000001.txtpb", "b-PROTOBUF-20300101-000002.txtpb"
        drop(tmp_path, clock, text, name=newer, age=20)  # copied first
        drop(tmp_path, clock, text, name=older, age=10)
        server.scan_once()
        server.scan_once()
        assert [name for name, _ in sink.calls] == [older, newer]

    def test_unstamped_names_use_modified_time(
        self, pipeline: Pipeline, tmp_path: Path, clock: Clock, data_dir: Path
    ) -> None:
        sink = Recorder()
        server = make_server(pipeline, tmp_path, clock, sinks=[sink])
        text = (data_dir / "position.txtpb").read_text()
        drop(tmp_path, clock, text, name="z-PROTOBUF.txtpb", age=20)
        drop(tmp_path, clock, text, name="a-PROTOBUF.txtpb", age=10)
        server.scan_once()
        server.scan_once()
        assert [name for name, _ in sink.calls] == ["z-PROTOBUF.txtpb", "a-PROTOBUF.txtpb"]

    def test_same_time_falls_back_to_name(
        self, pipeline: Pipeline, tmp_path: Path, clock: Clock, data_dir: Path
    ) -> None:
        sink = Recorder()
        server = make_server(pipeline, tmp_path, clock, sinks=[sink])
        for name in ("b-PROTOBUF.txtpb", "a-PROTOBUF.txtpb"):
            drop(tmp_path, clock, (data_dir / "position.txtpb").read_text(), name=name)
        server.scan_once()
        server.scan_once()
        assert [name for name, _ in sink.calls] == ["a-PROTOBUF.txtpb", "b-PROTOBUF.txtpb"]

    def test_newer_file_waits_for_older_one_still_being_written(
        self, pipeline: Pipeline, tmp_path: Path, clock: Clock, data_dir: Path
    ) -> None:
        sink = Recorder()
        server = make_server(pipeline, tmp_path, clock, sinks=[sink])
        text = (data_dir / "position.txtpb").read_text()
        drop(tmp_path, clock, text[:20], name="old-PROTOBUF.txtpb", age=20)
        drop(tmp_path, clock, text, name="new-PROTOBUF.txtpb", age=10)
        server.scan_once()
        drop(tmp_path, clock, text, name="old-PROTOBUF.txtpb", age=20)  # the sender finishes writing it
        assert server.scan_once() == 0  # the older file changed, so nothing newer goes first
        assert server.scan_once() == 2
        assert [name for name, _ in sink.calls] == ["old-PROTOBUF.txtpb", "new-PROTOBUF.txtpb"]

    def test_failed_output_holds_back_newer_files(
        self, pipeline: Pipeline, tmp_path: Path, clock: Clock, data_dir: Path
    ) -> None:
        sink = Recorder(fail=1)
        server = make_server(pipeline, tmp_path, clock, sinks=[sink])
        text = (data_dir / "position.txtpb").read_text()
        drop(tmp_path, clock, text, name="old-PROTOBUF.txtpb", age=20)
        drop(tmp_path, clock, text, name="new-PROTOBUF.txtpb", age=10)
        server.scan_once()
        assert server.scan_once() == 0  # first file's output failed: stop, don't jump ahead
        assert server.scan_once() == 2
        assert [name for name, _ in sink.calls] == ["old-PROTOBUF.txtpb", "new-PROTOBUF.txtpb"]

    def test_growing_file_waits(self, pipeline: Pipeline, tmp_path: Path, clock: Clock, data_dir: Path) -> None:
        sink = Recorder()
        server = make_server(pipeline, tmp_path, clock, sinks=[sink])
        text = (data_dir / "position.txtpb").read_text()
        drop(tmp_path, clock, text[:20])
        server.scan_once()
        drop(tmp_path, clock, text)  # sender is still writing
        assert server.scan_once() == 0
        assert server.scan_once() == 1
        assert sink.calls[0][1] == ["PositionReport"]

    def test_fresh_file_waits_for_settle(
        self, pipeline: Pipeline, tmp_path: Path, clock: Clock, data_dir: Path
    ) -> None:
        server = make_server(pipeline, tmp_path, clock, settle=5.0)
        drop(tmp_path, clock, (data_dir / "position.txtpb").read_text(), age=1.0)
        server.scan_once()
        assert server.scan_once() == 0
        clock.now += 5.0
        assert server.scan_once() == 1

    def test_pattern_and_directories_ignored(self, pipeline: Pipeline, tmp_path: Path, clock: Clock) -> None:
        server = make_server(pipeline, tmp_path, clock)
        drop(tmp_path, clock, "junk", name="other.txt")
        (tmp_path / "dir-PROTOBUF").mkdir()
        server.scan_once()
        assert server.scan_once() == 0

    def test_bad_file_goes_to_failed(self, pipeline: Pipeline, tmp_path: Path, clock: Clock) -> None:
        events: list[ServerEvent] = []
        server = make_server(pipeline, tmp_path, clock, listeners=[events.append])
        drop(tmp_path, clock, "nonsense_field: 1")
        server.scan_once()
        assert server.scan_once() == 1
        assert (tmp_path / FAILED_DIR / NAME).exists()
        assert server.failed == 1
        assert [e.kind for e in events] == ["failed"]
        assert events[0].error

    def test_sink_failure_retries(self, pipeline: Pipeline, tmp_path: Path, clock: Clock, data_dir: Path) -> None:
        sink = Recorder(fail=1)
        events: list[ServerEvent] = []
        server = make_server(pipeline, tmp_path, clock, sinks=[sink], listeners=[events.append])
        drop(tmp_path, clock, (data_dir / "position.txtpb").read_text())
        server.scan_once()
        assert server.scan_once() == 0  # sink failed: file stays
        assert (tmp_path / NAME).exists()
        assert server.scan_once() == 1
        assert [e.kind for e in events] == ["retry", "converted"]
        assert events[0].error == "destination down"
        assert events[1].results[0].uci_name == "PositionReport"

    def test_keep_mode_remembers(self, pipeline: Pipeline, tmp_path: Path, clock: Clock, data_dir: Path) -> None:
        sink = Recorder()
        server = make_server(pipeline, tmp_path, clock, sinks=[sink], archive=False)
        drop(tmp_path, clock, (data_dir / "position.txtpb").read_text())
        drop(tmp_path, clock, "nonsense_field: 1", name="b-PROTOBUF.txtpb")
        server.scan_once()
        assert server.scan_once() == 2
        assert server.scan_once() == 0  # not converted again
        assert (tmp_path / NAME).exists()
        assert not (tmp_path / PROCESSED_DIR).exists()
        assert len(sink.calls) == 1

    def test_unmovable_file_is_remembered(
        self, pipeline: Pipeline, tmp_path: Path, clock: Clock, data_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sink = Recorder()
        server = make_server(pipeline, tmp_path, clock, sinks=[sink])
        drop(tmp_path, clock, (data_dir / "position.txtpb").read_text())

        def refuse(self: Path, target: Path) -> Path:
            msg = "read-only"
            raise OSError(msg)

        monkeypatch.setattr(Path, "replace", refuse)
        server.scan_once()
        assert server.scan_once() == 1
        assert server.scan_once() == 0
        assert len(sink.calls) == 1

    def test_vanished_file_forgotten(self, pipeline: Pipeline, tmp_path: Path, clock: Clock) -> None:
        server = make_server(pipeline, tmp_path, clock)
        path = drop(tmp_path, clock, "x")
        server.scan_once()
        path.unlink()
        server.scan_once()
        assert server._seen == {}

    def test_file_removed_during_scan(
        self, pipeline: Pipeline, tmp_path: Path, clock: Clock, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        server = make_server(pipeline, tmp_path, clock)
        drop(tmp_path, clock, "x")
        # Listed and is_file() true, then gone before stat(): a race with the sender.
        monkeypatch.setattr(Path, "is_file", lambda self: True)

        real_stat = Path.stat

        def gone(self: Path, *args: object, **kwargs: object) -> os.stat_result:
            if self.name == NAME:
                raise FileNotFoundError(self)
            return real_stat(self, *args, **kwargs)  # type: ignore[arg-type]

        monkeypatch.setattr(Path, "stat", gone)
        assert server.scan_once() == 0

    def test_broken_listener_is_logged(
        self,
        pipeline: Pipeline,
        tmp_path: Path,
        clock: Clock,
        data_dir: Path,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        def broken(event: ServerEvent) -> None:
            raise RuntimeError

        server = make_server(pipeline, tmp_path, clock, listeners=[broken])
        drop(tmp_path, clock, (data_dir / "position.txtpb").read_text())
        server.scan_once()
        with caplog.at_level(logging.ERROR):
            assert server.scan_once() == 1
        assert "listener failed on converted event" in caplog.text

    def test_warnings_logged(
        self, pipeline: Pipeline, tmp_path: Path, clock: Clock, caplog: pytest.LogCaptureFixture
    ) -> None:
        server = make_server(pipeline, tmp_path, clock)
        drop(tmp_path, clock, "position_report { position_report_data { } }")
        server.scan_once()
        with caplog.at_level(logging.WARNING):
            server.scan_once()
        assert "PositionReport:" in caplog.text

    def test_each_warning_kind_logged_once_and_counted(
        self, pipeline: Pipeline, tmp_path: Path, clock: Clock, caplog: pytest.LogCaptureFixture
    ) -> None:
        server = make_server(pipeline, tmp_path, clock)
        for n in range(3):  # three files with the same gap
            drop(tmp_path, clock, "position_report { position_report_data { } }", name=f"m-PROTOBUF-{n}.txtpb")
        server.scan_once()
        with caplog.at_level(logging.WARNING, logger="pbtrans.server"):
            assert server.scan_once() == 3
        warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
        kinds = len(server.warning_counts)
        assert kinds >= 1
        assert len(warnings) == kinds  # once per kind, not once per file
        assert all(w.endswith("(shown once; repeats are counted)") for w in warnings)
        assert set(server.warning_counts.values()) == {3}

    def test_numbers_do_not_split_warning_kinds(self, pipeline: Pipeline, tmp_path: Path, clock: Clock) -> None:
        server = make_server(pipeline, tmp_path, clock)
        server._count_warning(tmp_path / "a", "M", "input was truncated at 1472 bytes")
        server._count_warning(tmp_path / "b", "M", "input was truncated at 1460 bytes")
        assert server.warning_counts == {"M: input was truncated at N bytes": 2}

    def test_warning_summary(self, pipeline: Pipeline, tmp_path: Path, clock: Clock) -> None:
        server = make_server(pipeline, tmp_path, clock)
        for n in range(3):
            for _ in range(n + 1):
                server._count_warning(tmp_path, "M", f"gap {chr(97 + n)}")
        assert server.warning_summary(limit=2) == ["3 x M: gap c", "2 x M: gap b", "... and 1 more kind(s)"]
        assert server.warning_summary() == ["3 x M: gap c", "2 x M: gap b", "1 x M: gap a"]


class TestRun:
    def test_stops_when_event_set(self, pipeline: Pipeline, tmp_path: Path, data_dir: Path) -> None:
        sink = Recorder()
        stop = threading.Event()
        path = tmp_path / NAME
        path.write_text((data_dir / "position.txtpb").read_text())
        os.utime(path, (1, 1))

        def stop_after_conversion(file: Path, results: Sequence[ConversionResult]) -> None:
            sink(file, results)
            stop.set()

        server = FolderServer(pipeline, tmp_path, sinks=[stop_after_conversion], settle=0.0)
        thread = threading.Thread(target=server.run, args=(stop, 0.01))
        thread.start()
        thread.join(timeout=10)
        assert not thread.is_alive()
        assert sink.calls == [(NAME, ["PositionReport"])]


class TestCreationTime:
    def test_birthtime_when_the_platform_has_it(self) -> None:
        from types import SimpleNamespace

        from pbtrans.server import creation_time

        stat = SimpleNamespace(st_birthtime=100, st_mtime=200.0)
        assert creation_time(stat) == 100.0  # type: ignore[arg-type]

    def test_name_stamp_without_birthtime(self) -> None:
        from datetime import UTC, datetime
        from types import SimpleNamespace

        from pbtrans.server import creation_time

        stat = SimpleNamespace(st_mtime=200.0)
        expected = datetime(2030, 1, 2, 3, 4, 5, tzinfo=UTC).timestamp()
        assert creation_time(stat, "m-20300102-030405.bin") == expected  # type: ignore[arg-type]

    def test_birthtime_beats_name_stamp(self) -> None:
        from types import SimpleNamespace

        from pbtrans.server import creation_time

        stat = SimpleNamespace(st_birthtime=100, st_mtime=200.0)
        assert creation_time(stat, "m-20300102-030405.bin") == 100.0  # type: ignore[arg-type]

    def test_modified_time_otherwise(self) -> None:
        from types import SimpleNamespace

        from pbtrans.server import creation_time

        assert creation_time(SimpleNamespace(st_mtime=200.0)) == 200.0  # type: ignore[arg-type]
        assert creation_time(SimpleNamespace(st_mtime=200.0), "plain.bin") == 200.0  # type: ignore[arg-type]


class TestNameTimestamp:
    @pytest.mark.parametrize(
        ("name", "expected"),
        [
            ("message-PROTOBUF_ENVELOPE-20300102-030405-123-000001.xml", "2030-01-02T03:04:05+00:00"),
            ("20300102-030405.bin", "2030-01-02T03:04:05+00:00"),
            ("x-99999999-000000-20300102-030405.bin", "2030-01-02T03:04:05+00:00"),  # skips a non-date
        ],
    )
    def test_parses(self, name: str, expected: str) -> None:
        from datetime import datetime

        from pbtrans.server import name_timestamp

        assert name_timestamp(name) == datetime.fromisoformat(expected).timestamp()

    @pytest.mark.parametrize(
        "name", ["plain.bin", "120300102-030405.bin", "20300102-0304051.bin", "20300102_030405.bin"]
    )
    def test_no_stamp_sorts_last(self, name: str) -> None:
        import math

        from pbtrans.server import name_timestamp

        assert name_timestamp(name) == math.inf
