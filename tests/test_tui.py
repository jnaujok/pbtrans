"""Tests for pbtrans.tui, using Textual's headless test pilot."""

from __future__ import annotations

import asyncio
import logging
import os
import time
from collections.abc import Callable
from pathlib import Path

import pytest
from protobuf import Registry

pytest.importorskip("textual")

from textual.widgets import DataTable, RichLog, Static

from pbtrans import tui
from pbtrans.converter import ConversionResult
from pbtrans.pipeline import Pipeline
from pbtrans.server import FolderServer, ServerEvent
from pbtrans.tui import ServerApp, Totals
from pbtrans.xsd_index import SchemaIndex

from .conftest import make_config

NAME = "m-PROTOBUF-1.txtpb"


@pytest.fixture
def server(registry: Registry, mini_index: SchemaIndex, tmp_path: Path) -> FolderServer:
    return FolderServer(Pipeline(registry, mini_index, make_config()), tmp_path, settle=0.0)


def result(name: str = "PositionReport", warnings: int = 0) -> ConversionResult:
    import xml.etree.ElementTree as ET

    return ConversionResult(
        uci_name=name, proto_name=name, element=ET.Element(name), namespace="", warnings=["w"] * warnings
    )


def run(app: ServerApp, scenario: Callable[..., object]) -> None:
    """Run an async scenario against the app in a headless terminal."""

    async def main() -> None:
        async with app.run_test(size=(120, 40)) as pilot:
            await scenario(pilot)

    asyncio.run(main())


async def wait_for(pilot: object, condition: Callable[[], bool], timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while not condition():
        if time.monotonic() > deadline:
            raise AssertionError("condition not met")
        await pilot.pause(0.05)  # type: ignore[attr-defined]


def log_text(app: ServerApp) -> str:
    """The log panel's text, with wrapped lines joined back up (long paths wrap)."""
    return " ".join(" ".join(line.text for line in app.query_one("#log", RichLog).lines).split())


class TestTotals:
    def test_counts(self, tmp_path: Path) -> None:
        totals = Totals()
        totals.add(ServerEvent("converted", tmp_path, [result(warnings=2), result("Other")]))
        totals.add(ServerEvent("converted", tmp_path, [result()]))
        totals.add(ServerEvent("failed", tmp_path, error="bad"))
        totals.add(ServerEvent("retry", tmp_path, [result()], "down"))
        assert totals.per_message == {"PositionReport": 2, "Other": 1}
        assert totals.summary() == "2 converted · 1 failed · 1 retries · 2 warnings"


class TestServerApp:
    def test_converts_dropped_file(self, server: FolderServer, tmp_path: Path, data_dir: Path) -> None:
        app = ServerApp(server, poll_interval=0.01, destination=lambda r: f"topic:{r.uci_name}", output="→ Kafka")

        async def scenario(pilot: object) -> None:
            path = tmp_path / NAME
            path.write_text((data_dir / "position.txtpb").read_text())
            os.utime(path, (1, 1))
            table = app.query_one("#recent", DataTable)
            await wait_for(pilot, lambda: table.row_count == 1)
            row = table.get_row_at(0)
            assert row[1] == "2025-12-09 00:00:00"  # the message's own header time
            assert row[2] == NAME
            assert str(row[3]) == "converted"
            assert row[4] == "PositionReport"
            assert row[5] == "topic:PositionReport"
            assert app.query_one("#totals", DataTable).get_row_at(0) == ["PositionReport", 1]
            status = str(app.query_one("#status", Static).render())
            assert "→ Kafka" in status
            assert "1 converted" in status

        run(app, scenario)
        assert app.stop_event.is_set()

    def test_failures_and_retries_are_logged(self, server: FolderServer, tmp_path: Path) -> None:
        app = ServerApp(server, poll_interval=60)

        async def scenario(pilot: object) -> None:
            app.record_event(ServerEvent("failed", tmp_path / "a", error="cannot decode"))
            app.record_event(ServerEvent("retry", tmp_path / "b", [result()], "broker down"))
            await pilot.pause()  # type: ignore[attr-defined]
            rows = [app.query_one("#recent", DataTable).get_row_at(i) for i in range(2)]
            assert [r[5] for r in rows] == ["cannot decode", "broker down"]
            assert [r[1] for r in rows] == ["-", "-"]  # no header times in these results
            text = log_text(app)
            assert "a: failed: cannot decode" in text
            assert "b: retry: broker down" in text

        run(app, scenario)

    def test_pause_and_clear(self, server: FolderServer) -> None:
        app = ServerApp(server, poll_interval=0.01)

        async def scenario(pilot: object) -> None:
            await pilot.press("p")  # type: ignore[attr-defined]
            assert app.paused
            assert str(app.query_one("#status", Static).render()).startswith("PAUSED")
            logging.getLogger("pbtrans.test").warning("something odd")
            await wait_for(pilot, lambda: "something odd" in log_text(app))
            await pilot.press("c")  # type: ignore[attr-defined]
            await pilot.pause()  # type: ignore[attr-defined]
            assert log_text(app) == ""
            await pilot.press("p")  # type: ignore[attr-defined]
            assert not app.paused

        run(app, scenario)

    def test_paused_server_does_not_scan(self, server: FolderServer, tmp_path: Path, data_dir: Path) -> None:
        app = ServerApp(server, poll_interval=0.01)
        app.paused = True

        async def scenario(pilot: object) -> None:
            path = tmp_path / NAME
            path.write_text((data_dir / "position.txtpb").read_text())
            os.utime(path, (1, 1))
            await pilot.pause(0.3)  # type: ignore[attr-defined]
            assert app.query_one("#recent", DataTable).row_count == 0

        run(app, scenario)

    def test_table_is_bounded(self, server: FolderServer, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(tui, "MAX_ROWS", 3)
        app = ServerApp(server, poll_interval=60)

        async def scenario(pilot: object) -> None:
            for index in range(5):
                app.record_event(ServerEvent("converted", tmp_path / f"f{index}", [result()]))
            await pilot.pause()  # type: ignore[attr-defined]
            table = app.query_one("#recent", DataTable)
            assert [table.get_row_at(i)[2] for i in range(table.row_count)] == ["f2", "f3", "f4"]

        run(app, scenario)

    def test_log_handler_survives_errors(self, server: FolderServer, monkeypatch: pytest.MonkeyPatch) -> None:
        app = ServerApp(server, poll_interval=60)
        handled: list[logging.LogRecord] = []
        monkeypatch.setattr(app._log_handler, "handleError", handled.append)

        def boom(*args: object) -> None:
            raise RuntimeError

        monkeypatch.setattr(app, "call_on_ui", boom)
        app._log_handler.emit(logging.LogRecord("pbtrans", logging.ERROR, "", 0, "x", None, None))
        assert len(handled) == 1


class TestLinksTab:
    def make_app(self, server: FolderServer, clock: list[float]) -> ServerApp:
        from pbtrans.config import LinkColumn, LinkSource
        from pbtrans.links import LinkTracker

        source = LinkSource("RadioStatus", "entries", "peer", {"Quality": LinkColumn("quality", format=".1f")})
        return ServerApp(server, poll_interval=60, links=LinkTracker([source]), clock=lambda: clock[0])

    @staticmethod
    def radio(*entries: tuple[str, float], stamp: str | None = None) -> ConversionResult:
        import xml.etree.ElementTree as ET

        from pbtrans.decoder import ProtoField, ProtoNode

        items = [
            ProtoNode(
                "t.Entry",
                [
                    ProtoField("peer", "peer", "scalar", [p], True),
                    ProtoField("quality", "quality", "scalar", [q], True),
                ],
            )
            for p, q in entries
        ]
        node = ProtoNode("pkg.RadioStatus", [ProtoField("entries", "entries", "message", items, True, repeated=True)])
        root = ET.Element("x")
        if stamp is not None:
            ET.SubElement(ET.SubElement(root, "MessageHeader"), "Timestamp").text = stamp
        return ConversionResult("RadioStatus", node.type_name, root, "", source=node)

    def test_rows_update_in_place_and_age(self, server: FolderServer, tmp_path: Path) -> None:
        clock = [100.0]
        app = self.make_app(server, clock)

        async def scenario(pilot: object) -> None:
            table = app.query_one("#links", DataTable)
            app.record_event(ServerEvent("converted", tmp_path / "1", [self.radio(("b", 1.0), ("a", 2.0))]))
            await pilot.pause()  # type: ignore[attr-defined]
            assert [table.get_row_at(i)[:2] for i in range(table.row_count)] == [["a", "2.0"], ["b", "1.0"]]
            clock[0] = 115.0
            app.record_event(ServerEvent("converted", tmp_path / "2", [self.radio(("a", 3.5))]))
            await pilot.pause()  # type: ignore[attr-defined]
            a, b = table.get_row_at(0), table.get_row_at(1)
            assert a[1] == "3.5"
            assert a[3] == "2"  # reports
            assert str(a[4]) == "0 s"
            clock[0] = 200.0
            app._refresh_link_ages()
            assert str(table.get_row_at(1)[4]) == "100 s"
            assert table.get_row_at(1)[4].style == "red"
            clock[0] = 100.0 + 600
            app._refresh_link_ages()
            assert str(table.get_row_at(1)[4]) == "10 min"
            assert b[0] == "b"

        run(app, scenario)

    def test_ages_follow_message_time_then_wall_clock(self, server: FolderServer, tmp_path: Path) -> None:
        clock = [1000.0]  # wall clock: barely moves while a backlog replays
        app = self.make_app(server, clock)

        async def scenario(pilot: object) -> None:
            table = app.query_one("#links", DataTable)
            app.record_event(
                ServerEvent("converted", tmp_path / "1", [self.radio(("a", 1.0), stamp="2030-01-01T00:00:00Z")])
            )
            app.record_event(
                ServerEvent("converted", tmp_path / "2", [self.radio(("b", 1.0), stamp="2030-01-01T00:01:30Z")])
            )
            await pilot.pause()  # type: ignore[attr-defined]
            # 90 s of feed time went by between the reports, though no wall time did.
            assert str(table.get_row_at(0)[4]) == "90 s"
            assert str(table.get_row_at(1)[4]) == "0 s"
            clock[0] += 20  # the feed goes quiet: the wall clock carries the ages on
            app._refresh_link_ages()
            assert str(table.get_row_at(0)[4]) == "110 s"
            assert str(table.get_row_at(1)[4]) == "20 s"

        run(app, scenario)

    def test_no_links_tab_without_config(self, server: FolderServer) -> None:
        app = ServerApp(server, poll_interval=60)

        async def scenario(pilot: object) -> None:
            assert not app.query("#links")

        run(app, scenario)


class TestQuit:
    def test_quit_stops_server_thread_and_calls_on_stop(self, server: FolderServer, tmp_path: Path) -> None:
        stopped: list[bool] = []
        app = ServerApp(server, poll_interval=0.01, on_stop=lambda: stopped.append(True))

        async def scenario(pilot: object) -> None:
            await wait_for(pilot, lambda: not app.finished.is_set() and app.workers)
            await pilot.press("q")  # type: ignore[attr-defined]

        run(app, scenario)
        assert app.finished.wait(5)
        assert app.stop_event.is_set()
        assert stopped == [True]
        app.stop()  # a second stop is a no-op
        assert stopped == [True]

    def test_quit_while_busy_scanning(self, server: FolderServer, tmp_path: Path) -> None:
        # A scan that keeps reporting until told to stop: quit must still end it,
        # and late reports must not block on a UI that has gone away.
        import threading

        def busy_scan(stop: threading.Event | None = None) -> int:
            while stop is not None and not stop.is_set():
                for listener in server.listeners:
                    listener(ServerEvent("failed", tmp_path / "x", error="boom"))
                time.sleep(0.01)
            for listener in server.listeners:  # after the quit: must be dropped
                listener(ServerEvent("failed", tmp_path / "late", error="boom"))
            return 0

        server.scan_once = busy_scan  # type: ignore[method-assign]
        app = ServerApp(server, poll_interval=0.01)

        async def scenario(pilot: object) -> None:
            await wait_for(pilot, lambda: "boom" in log_text(app))
            await pilot.press("q")  # type: ignore[attr-defined]

        run(app, scenario)
        assert app.finished.wait(5)

    def test_finished_is_set_when_never_started(self, server: FolderServer) -> None:
        assert ServerApp(server).finished.is_set()


class TestBacklogStatus:
    def test_status_shows_first_look_then_queue(self, server: FolderServer) -> None:
        app = ServerApp(server, poll_interval=60)
        assert app._backlog_text() == "looking at the folder…"
        server.pending = 57000
        assert app._backlog_text() == "looking at the folder… 57,000 matching"
        server.scans = 1
        assert app._backlog_text() == "57,000 queued"


class TestLogPanel:
    def test_shows_startup_and_scan_progress_at_once(self, server: FolderServer) -> None:
        logger = logging.getLogger("pbtrans")
        before = (logger.level, logger.propagate)
        app = ServerApp(server, poll_interval=60, output="→ files in out")

        async def scenario(pilot: object) -> None:
            await wait_for(pilot, lambda: "is empty; waiting for files" in log_text(app))
            assert "starting server mode → files in out" in log_text(app)
            assert "reading " in log_text(app)
            assert logger.propagate is False  # the console handler would draw over the screen

        run(app, scenario)
        assert (logger.level, logger.propagate) == before


class TestWarningTotals:
    def test_totals_tab_lists_warning_kinds(self, server: FolderServer, tmp_path: Path) -> None:
        server.warning_counts.update({"PositionReport: Kinematics: required element missing": 57000})
        app = ServerApp(server, poll_interval=60)

        async def scenario(pilot: object) -> None:
            app.record_event(ServerEvent("converted", tmp_path / "x", [result()]))
            await pilot.pause()  # type: ignore[attr-defined]
            table = app.query_one("#totals", DataTable)
            rows = [table.get_row_at(i) for i in range(table.row_count)]
            assert rows[0] == ["PositionReport", 1]
            assert str(rows[1][0]) == "⚠ PositionReport: Kinematics: required element missing"
            assert rows[1][1] == 57000

        run(app, scenario)


class TestShortTimestamp:
    @pytest.mark.parametrize(
        ("stamp", "shown"),
        [
            ("2030-01-02T03:04:05.123456789Z", "2030-01-02 03:04:05.123"),
            ("2030-01-02T03:04:05Z", "2030-01-02 03:04:05"),
            ("2030-01-02T03:04:05.1Z", "2030-01-02 03:04:05.1"),
            ("not a time", "not a time"),
            (None, "-"),
            ("", "-"),
        ],
    )
    def test_formats(self, stamp: str | None, shown: str) -> None:
        assert tui._short_timestamp(stamp) == shown

    def test_one_file_with_two_times(self, server: FolderServer, tmp_path: Path) -> None:
        import xml.etree.ElementTree as ET

        def stamped(when: str) -> ConversionResult:
            root = ET.Element("PositionReport")
            ET.SubElement(ET.SubElement(root, "MessageHeader"), "Timestamp").text = when
            return ConversionResult("PositionReport", "P", root, "")

        app = ServerApp(server, poll_interval=60)

        async def scenario(pilot: object) -> None:
            first, second = stamped("2030-01-01T00:00:00Z"), stamped("2030-01-01T00:00:01Z")
            app.record_event(ServerEvent("converted", tmp_path / "x", [first, second, first]))
            await pilot.pause()  # type: ignore[attr-defined]
            row = app.query_one("#recent", DataTable).get_row_at(0)
            assert row[1] == "2030-01-01 00:00:00, 2030-01-01 00:00:01"

        run(app, scenario)


class TestMessageClock:
    def test_wall_time_until_a_message(self) -> None:
        wall = [500.0]
        clock = tui.MessageClock(lambda: wall[0])
        assert clock.now() == 500.0
        assert clock.observe(None) == 500.0  # no timestamp: files under "now"
        assert clock.now() == 500.0

    def test_follows_messages_and_runs_on_when_idle(self) -> None:
        wall = [500.0]
        clock = tui.MessageClock(lambda: wall[0])
        t0 = tui._parse_timestamp("2030-01-01T00:00:00Z")
        assert t0 is not None
        assert clock.observe("2030-01-01T00:00:00Z") == t0
        assert clock.now() == t0
        wall[0] += 5
        assert clock.now() == t0 + 5
        assert clock.observe("2030-01-01T00:01:00Z") == t0 + 60  # the feed's time wins over the wall
        assert clock.now() == t0 + 60

    def test_older_message_does_not_wind_back(self) -> None:
        wall = [500.0]
        clock = tui.MessageClock(lambda: wall[0])
        t0 = clock.observe("2030-01-01T00:01:00Z")
        wall[0] += 5
        assert clock.observe("2030-01-01T00:00:00Z") == t0 - 60  # filed under its own time
        assert clock.now() == t0  # but "now" stays at the newest message
        assert clock.observe("garbage") == t0


class TestParseTimestamp:
    @pytest.mark.parametrize(
        ("stamp", "expected"),
        [
            ("2030-01-02T03:04:05Z", "2030-01-02T03:04:05+00:00"),
            ("2030-01-02T03:04:05.123456789Z", "2030-01-02T03:04:05.123456+00:00"),
            ("2030-01-02T03:04:05.5", "2030-01-02T03:04:05.5+00:00"),
            ("2030-01-02T05:04:05+02:00", "2030-01-02T03:04:05+00:00"),
        ],
    )
    def test_parses(self, stamp: str, expected: str) -> None:
        from datetime import datetime

        assert tui._parse_timestamp(stamp) == datetime.fromisoformat(expected).timestamp()

    @pytest.mark.parametrize("stamp", [None, "", "yesterday", "2030-13-01T00:00:00Z"])
    def test_rejects(self, stamp: str | None) -> None:
        assert tui._parse_timestamp(stamp) is None
