"""Tests for pbtrans.cli (run in-process via main())."""

from __future__ import annotations

import io
import os
import threading
from pathlib import Path

import pytest
from protobuf import Registry
from protobuf.txtpb import message_from_text

from pbtrans import __version__
from pbtrans.cli import (
    EXIT_ERROR,
    EXIT_OK,
    EXIT_WARNINGS,
    _default_to_convert,
    build_parser,
    main,
    output_path_for,
    render_uci_tree,
)
from pbtrans.proto_loader import find_message
from pbtrans.xsd_index import SchemaIndex

CONFIG = """
[envelope]
message = "Envelope"
[messages.PositionReport]
uci = "PositionReport"
[messages.LinkMeasurements]
uci = "LinkActivity"
"""


def run(*argv: str) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    code = main(list(argv), stdout=out, stderr=err)
    return code, out.getvalue(), err.getvalue()


@pytest.fixture
def config_file(tmp_path: Path) -> Path:
    path = tmp_path / "pbtrans.toml"
    path.write_text(CONFIG)
    return path


@pytest.fixture
def base_args(data_dir: Path, config_file: Path) -> list[str]:
    return [
        "convert",
        "-p",
        str(data_dir / "envelope.proto"),
        "-I",
        str(data_dir),
        "--xsd",
        str(data_dir / "mini_uci.xsd"),
        "-c",
        str(config_file),
    ]


class TestParser:
    def test_command_required(self) -> None:
        with pytest.raises(SystemExit):
            build_parser().parse_args([])

    @pytest.mark.parametrize(
        ("argv", "expected"),
        [
            (["--server", "/mnt/c/Long Dir"], ["convert", "--server", "/mnt/c/Long Dir"]),
            (["-o", "out", "a.txtpb"], ["convert", "-o", "out", "a.txtpb"]),
            (["-v", "-p", "x.proto"], ["-v", "convert", "-p", "x.proto"]),
            (["convert", "-p", "x"], ["convert", "-p", "x"]),
            (["-v", "show-uci", "X"], ["-v", "show-uci", "X"]),
            (["--version"], ["--version"]),
            ([], []),
        ],
    )
    def test_convert_is_the_default_command(self, argv: list[str], expected: list[str]) -> None:
        assert _default_to_convert(argv) == expected

    def test_runs_without_subcommand(self, base_args: list[str], data_dir: Path) -> None:
        code, out, _ = run(*base_args[1:], str(data_dir / "position.txtpb"))
        assert code == EXIT_OK
        assert "<PositionReport" in out

    def test_version(self, capsys: pytest.CaptureFixture[str]) -> None:
        with pytest.raises(SystemExit):
            build_parser().parse_args(["--version"])
        assert __version__ in capsys.readouterr().out

    def test_xsd_from_environment(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("PBTRANS_XSD", "/x.xsd")
        args = build_parser().parse_args(["show-uci", "A"])
        assert args.xsd == "/x.xsd"


class TestConvert:
    def test_stdout(self, base_args: list[str], data_dir: Path) -> None:
        code, out, err = run(*base_args, str(data_dir / "position.txtpb"))
        assert code == EXIT_OK, err
        assert out.startswith('<?xml version="1.0" encoding="UTF-8"?>\n<PositionReport')

    def test_output_file(self, base_args: list[str], data_dir: Path, tmp_path: Path) -> None:
        target = tmp_path / "out.xml"
        code, out, err = run(*base_args, "-o", str(target), str(data_dir / "position.txtpb"))
        assert code == EXIT_OK
        assert out == ""
        assert f"wrote {target}" in err
        assert "<PositionReport" in target.read_text()

    def test_output_directory_for_many(self, base_args: list[str], data_dir: Path, tmp_path: Path) -> None:
        out_dir = tmp_path / "out"
        code, _, _ = run(
            *base_args, "-o", str(out_dir), str(data_dir / "position.txtpb"), str(data_dir / "position.txtpb")
        )
        assert code == EXIT_OK
        assert sorted(p.name for p in out_dir.iterdir()) == ["position_1_PositionReport.xml"]

    def test_existing_output_directory(self, base_args: list[str], data_dir: Path, tmp_path: Path) -> None:
        out_dir = tmp_path / "already here"
        out_dir.mkdir()
        (out_dir / "unrelated.txt").write_text("keep me")
        for _ in range(2):  # a second run overwrites its own output
            code, _, err = run(*base_args, "-o", str(out_dir), str(data_dir / "position.txtpb"))
            assert code == EXIT_OK, err
        assert sorted(p.name for p in out_dir.iterdir()) == ["position_1_PositionReport.xml", "unrelated.txt"]

    def test_warnings_exit_code_and_notes(self, base_args: list[str], tmp_path: Path) -> None:
        payload = tmp_path / "p.txtpb"
        payload.write_text('position_report { position_report_data { system_id: "00" } }')
        code, _, err = run(*base_args, str(payload))
        assert code == EXIT_WARNINGS
        assert "warning: " in err and "MessageHeader/SystemID: required element missing" in err

    def test_unmapped_note(self, base_args: list[str], tmp_path: Path) -> None:
        payload = tmp_path / "p.txtpb"
        payload.write_text('link_measurements { activity_id: "00" link_statistics { snr_db: 1 } }')
        _, _, err = run(*base_args, str(payload))
        assert "unmapped protobuf field LinkMeasurements.link_statistics.snr_db" in err

    def test_strict_fails(self, base_args: list[str], tmp_path: Path) -> None:
        payload = tmp_path / "p.txtpb"
        payload.write_text('position_report { position_report_data { system_id: "00" } }')
        code, out, err = run(*base_args, "--strict", str(payload))
        assert code == EXIT_ERROR
        assert out == ""
        assert "strict mode" in err

    def test_salvage_flag(self, base_args: list[str], registry: Registry, data_dir: Path, tmp_path: Path) -> None:
        envelope = find_message(registry, "Envelope")
        text = (data_dir / "position.txtpb").read_text()
        path = tmp_path / "cut.bin"
        path.write_bytes(message_from_text(envelope.type, text).to_binary()[:-2])
        code, _, err = run(*base_args, "-f", "binary", str(path))
        assert code == EXIT_ERROR
        code, out, err = run(*base_args, "-f", "binary", "--salvage", str(path))
        assert code == EXIT_WARNINGS
        assert "input was truncated at" in err
        assert "<PositionReport" in out

    def test_salvage_from_config(
        self, base_args: list[str], registry: Registry, data_dir: Path, tmp_path: Path, config_file: Path
    ) -> None:
        config_file.write_text(config_file.read_text() + "\n[conversion]\nsalvage = true\n")
        envelope = find_message(registry, "Envelope")
        text = (data_dir / "position.txtpb").read_text()
        path = tmp_path / "cut.bin"
        path.write_bytes(message_from_text(envelope.type, text).to_binary()[:-2])
        code, out, err = run(*base_args, "-f", "binary", str(path))
        assert code == EXIT_WARNINGS, err
        assert "<PositionReport" in out

    def test_decode_error(self, base_args: list[str], tmp_path: Path) -> None:
        payload = tmp_path / "p.txtpb"
        payload.write_text("nonsense_field: 1")
        code, _, err = run(*base_args, str(payload))
        assert code == EXIT_ERROR
        assert err.startswith("error: ")

    def test_missing_xsd(self, data_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("PBTRANS_XSD", raising=False)
        code, _, err = run("convert", "-p", str(data_dir / "envelope.proto"), str(data_dir / "position.txtpb"))
        assert code == EXIT_ERROR
        assert "no UCI schema given" in err

    def test_validate_flag(self, base_args: list[str], data_dir: Path) -> None:
        pytest.importorskip("xmlschema")
        code, _, err = run(*base_args, "--validate", str(data_dir / "position.txtpb"))
        assert code == EXIT_OK, err

    def test_validate_reports_problems(self, base_args: list[str], tmp_path: Path) -> None:
        pytest.importorskip("xmlschema")
        payload = tmp_path / "p.txtpb"
        payload.write_text('position_report { position_report_data { system_id: "00" } }')
        code, _, err = run(*base_args, "--validate", str(payload))
        assert code == EXIT_WARNINGS
        assert "invalid: " in err

    def test_verbose(self, base_args: list[str], data_dir: Path) -> None:
        code, _, _ = run("-v", *base_args, str(data_dir / "position.txtpb"))
        assert code == EXIT_OK


class TestOtherCommands:
    def test_list_messages(self, data_dir: Path) -> None:
        code, out, _ = run("list-messages", "-p", str(data_dir / "envelope.proto"))
        assert code == EXIT_OK
        lines = out.splitlines()
        assert "test.v1.Envelope" in lines
        assert not any(line.startswith("google.protobuf.") for line in lines)

    def test_show_uci(self, data_dir: Path) -> None:
        code, out, _ = run("show-uci", "--xsd", str(data_dir / "mini_uci.xsd"), "link_activity")
        assert code == EXIT_OK
        assert out.splitlines()[0] == "LinkActivity  LinkActivityMT"

    def test_show_uci_unknown(self, data_dir: Path) -> None:
        code, _, err = run("show-uci", "--xsd", str(data_dir / "mini_uci.xsd"), "Nope")
        assert code == EXIT_ERROR
        assert "no global element" in err


class TestHelpers:
    def test_output_path_for(self, tmp_path: Path) -> None:
        src = Path("in/data.bin")
        assert output_path_for(None, src, 1, "A", 1) is None
        assert output_path_for(tmp_path / "x.xml", src, 1, "A", 1) == tmp_path / "x.xml"
        assert output_path_for(tmp_path / "x.xml", src, 2, "A", 2) == tmp_path / "x" / "data_2_A.xml"
        assert output_path_for(tmp_path / "dir", src, 1, "A", 1) == tmp_path / "dir" / "data_1_A.xml"

    def test_render_uci_tree(self, mini_index: SchemaIndex) -> None:
        tree = render_uci_tree(mini_index, "PositionReport", max_depth=4)
        assert "      Tag [0..*] xs:string" in tree
        assert "        (choice)" in tree
        assert "OwnerProducer [1..3] OwnerProducerChoiceType" in tree

    def test_render_uci_tree_depth_limit(self, mini_index: SchemaIndex) -> None:
        tree = render_uci_tree(mini_index, "PositionReport", max_depth=1)
        assert "Classification" not in tree
        assert "  MessageData [1..1] PositionReportMDT" in tree


class TestServerMode:
    def test_files_and_server_are_exclusive(self, base_args: list[str], data_dir: Path, tmp_path: Path) -> None:
        code, _, err = run(*base_args, "--server", str(tmp_path), str(data_dir / "position.txtpb"))
        assert code == EXIT_ERROR
        assert "either payload files or --server" in err
        code, _, err = run(*base_args)
        assert code == EXIT_ERROR

    def test_server_needs_directory(self, base_args: list[str], tmp_path: Path) -> None:
        code, _, err = run(*base_args, "--server", str(tmp_path / "missing"))
        assert code == EXIT_ERROR
        assert "is not a directory" in err

    def test_server_output_must_be_directory(self, base_args: list[str], tmp_path: Path) -> None:
        code, _, err = run(*base_args, "--server", str(tmp_path), "-o", str(tmp_path / "x.xml"))
        assert code == EXIT_ERROR
        assert "-o must be a directory" in err

    @pytest.fixture
    def stop_after_first_scan(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Run real server mode, but stop it after two scans."""
        from pbtrans.server import FolderServer

        real_scan = FolderServer.scan_once
        scans = {"n": 0}

        def scan(self: FolderServer, stop: threading.Event | None = None) -> int:
            handled = real_scan(self, stop)
            scans["n"] += 1
            if scans["n"] >= 2:
                raise KeyboardInterrupt
            return handled

        monkeypatch.setattr(FolderServer, "scan_once", scan)

    @pytest.mark.usefixtures("stop_after_first_scan")
    def test_server_writes_stdout(self, base_args: list[str], data_dir: Path, tmp_path: Path) -> None:
        inbox = tmp_path / "in"
        inbox.mkdir()
        (inbox / "m-PROTOBUF-1.txtpb").write_text((data_dir / "position.txtpb").read_text())
        os.utime(inbox / "m-PROTOBUF-1.txtpb", (1, 1))
        code, out, err = run(*base_args, "--server", str(inbox), "--poll-interval", "0", "--settle", "0")
        assert code == EXIT_OK, err
        assert "<PositionReport" in out
        assert "stopped: 1 converted, 0 failed" in err
        assert (inbox / "processed" / "m-PROTOBUF-1.txtpb").exists()

    @pytest.mark.usefixtures("stop_after_first_scan")
    def test_server_writes_directory_and_keeps(self, base_args: list[str], data_dir: Path, tmp_path: Path) -> None:
        inbox, outbox = tmp_path / "in", tmp_path / "out"
        inbox.mkdir()
        (inbox / "m-PROTOBUF-1.txtpb").write_text((data_dir / "position.txtpb").read_text())
        os.utime(inbox / "m-PROTOBUF-1.txtpb", (1, 1))
        code, out, err = run(
            *base_args, "--server", str(inbox), "-o", str(outbox), "--keep", "--poll-interval", "0", "--settle", "0"
        )
        assert code == EXIT_OK, err
        assert out == ""
        assert (outbox / "m-PROTOBUF-1_1_PositionReport.xml").exists()
        assert (inbox / "m-PROTOBUF-1.txtpb").exists()

    def test_output_into_existing_watched_folder(
        self, base_args: list[str], data_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Output names keep the input stem, so they match *PROTOBUF*; the
        # server must not pick its own XML back up.
        from pbtrans.server import FolderServer

        inbox = tmp_path / "Long Folder Name With Spaces"
        inbox.mkdir()
        (inbox / "m-PROTOBUF-1.txtpb").write_text((data_dir / "position.txtpb").read_text())
        os.utime(inbox / "m-PROTOBUF-1.txtpb", (1, 1))
        output = inbox / "m-PROTOBUF-1_1_PositionReport.xml"
        real_scan, scans = FolderServer.scan_once, {"n": 0}

        def scan(self: FolderServer, stop: threading.Event | None = None) -> int:
            if output.exists():
                os.utime(output, (1, 1))  # old enough to be picked up, were it not ignored
            handled = real_scan(self, stop)
            scans["n"] += 1
            if scans["n"] >= 5:
                raise KeyboardInterrupt
            return handled

        monkeypatch.setattr(FolderServer, "scan_once", scan)
        code, _, err = run(
            *base_args[1:], "--server", str(inbox), "-o", str(inbox), "--poll-interval", "0", "--settle", "0"
        )
        assert code == EXIT_OK, err
        assert output.exists()
        assert not (inbox / "failed").exists()
        assert (inbox / "processed" / "m-PROTOBUF-1.txtpb").exists()

    @pytest.mark.usefixtures("stop_after_first_scan")
    def test_stop_summary_totals_warnings(self, base_args: list[str], tmp_path: Path) -> None:
        inbox = tmp_path / "in"
        inbox.mkdir()
        (inbox / "m-PROTOBUF-1.txtpb").write_text("position_report { position_report_data { } }")
        os.utime(inbox / "m-PROTOBUF-1.txtpb", (1, 1))
        code, _, err = run(*base_args, "--server", str(inbox), "-o", str(tmp_path / "out"), "--settle", "0")
        assert code == EXIT_OK, err
        assert "stopped: 1 converted, 0 failed" in err
        assert "  warning: 1 x PositionReport: " in err

    def test_sigterm_sets_stop(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import signal
        import threading

        from pbtrans.cli import _stop_on_sigterm

        handlers: dict[int, object] = {}
        monkeypatch.setattr(signal, "signal", handlers.__setitem__)
        stop = threading.Event()
        _stop_on_sigterm(stop)
        handlers[signal.SIGTERM](signal.SIGTERM, None)  # type: ignore[operator]
        assert stop.is_set()

    def test_sigterm_skipped_off_main_thread(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import signal
        import threading

        from pbtrans.cli import _stop_on_sigterm

        calls: list[object] = []
        monkeypatch.setattr(signal, "signal", lambda *a: calls.append(a))
        thread = threading.Thread(target=_stop_on_sigterm, args=(threading.Event(),))
        thread.start()
        thread.join()
        assert calls == []


class FakeKafka:
    """Stands in for confluent_kafka.Producer; records what was sent."""

    def __init__(self) -> None:
        self.records: list[tuple[str, bytes | None, bytes | None]] = []
        self.servers: str | None = None
        self.stuck = 0  # records flush() reports as undelivered

    def produce(self, topic: str, *, value: bytes, key: bytes | None, on_delivery: object) -> None:
        self.records.append((topic, key, value))

    def poll(self, timeout: float = 0) -> int:
        return 0

    def flush(self, timeout: float = 0) -> int:
        return self.stuck


@pytest.fixture
def kafka(monkeypatch: pytest.MonkeyPatch) -> FakeKafka:
    from pbtrans import publish

    fake = FakeKafka()

    def make(settings: object, servers: str | None = None) -> FakeKafka:
        fake.servers = servers
        return fake

    monkeypatch.setattr(publish, "make_producer", make)
    return fake


class TestKafka:
    def test_publishes_and_keeps_stdout_quiet(self, base_args: list[str], data_dir: Path, kafka: FakeKafka) -> None:
        code, out, err = run(*base_args, "--kafka", "--bootstrap-servers", "b:1", str(data_dir / "position.txtpb"))
        assert code == EXIT_OK, err
        assert out == ""
        assert kafka.servers == "b:1"
        [(topic, key, value)] = kafka.records
        assert topic == "PositionReport"
        assert key == b"0F8FAD5BD9CB469FA16570867728950E"
        assert value is not None and b"<PositionReport" in value
        assert "to PositionReport" in err
        assert "delivered 1 message(s) to Kafka" in err

    def test_publish_and_write(
        self,
        base_args: list[str],
        data_dir: Path,
        tmp_path: Path,
        kafka: FakeKafka,
    ) -> None:
        target = tmp_path / "out.xml"
        code, _, err = run(*base_args, "--kafka", "-o", str(target), str(data_dir / "position.txtpb"))
        assert code == EXIT_OK, err
        assert target.exists()
        assert len(kafka.records) == 1

    def test_skipped_message(
        self,
        base_args: list[str],
        data_dir: Path,
        config_file: Path,
        kafka: FakeKafka,
    ) -> None:
        config_file.write_text(config_file.read_text() + '\n[kafka]\nskip = ["PositionReport"]\n')
        code, _, err = run(*base_args, "--kafka", str(data_dir / "position.txtpb"))
        assert code == EXIT_OK, err
        assert kafka.records == []
        assert "skipped" in err
        assert "delivered 0 message(s)" in err


class TestServerWithKafka:
    """Server mode publishing, with the fake producer."""

    @pytest.fixture
    def two_scans(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from pbtrans.server import FolderServer

        real_scan = FolderServer.scan_once
        scans = {"n": 0}

        def scan(self: FolderServer, stop: threading.Event | None = None) -> int:
            handled = real_scan(self, stop)
            scans["n"] += 1
            if scans["n"] >= 2:
                raise KeyboardInterrupt
            return handled

        monkeypatch.setattr(FolderServer, "scan_once", scan)

    def inbox(self, tmp_path: Path, data_dir: Path) -> Path:
        folder = tmp_path / "in"
        folder.mkdir()
        (folder / "m-PROTOBUF-1.txtpb").write_text((data_dir / "position.txtpb").read_text())
        os.utime(folder / "m-PROTOBUF-1.txtpb", (1, 1))
        return folder

    @pytest.mark.usefixtures("two_scans")
    def test_server_publishes_quietly(
        self,
        base_args: list[str],
        data_dir: Path,
        tmp_path: Path,
        kafka: FakeKafka,
    ) -> None:
        inbox = self.inbox(tmp_path, data_dir)
        code, out, err = run(*base_args, "--kafka", "--server", str(inbox), "--poll-interval", "0", "--settle", "0")
        assert code == EXIT_OK, err
        assert out == ""
        assert [r[0] for r in kafka.records] == ["PositionReport"]
        assert "published m-PROTOBUF-1.txtpb (PositionReport) to PositionReport" in err
        assert (inbox / "processed" / "m-PROTOBUF-1.txtpb").exists()

    @pytest.mark.usefixtures("two_scans")
    def test_server_publishes_and_writes(
        self,
        base_args: list[str],
        data_dir: Path,
        tmp_path: Path,
        kafka: FakeKafka,
    ) -> None:
        inbox, outbox = self.inbox(tmp_path, data_dir), tmp_path / "out"
        code, _, err = run(
            *base_args, "--kafka", "--server", str(inbox), "-o", str(outbox), "--poll-interval", "0", "--settle", "0"
        )
        assert code == EXIT_OK, err
        assert len(kafka.records) == 1
        assert (outbox / "m-PROTOBUF-1_1_PositionReport.xml").exists()

    @pytest.mark.usefixtures("two_scans")
    def test_undelivered_file_stays_for_retry(
        self,
        base_args: list[str],
        data_dir: Path,
        tmp_path: Path,
        kafka: FakeKafka,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from pbtrans import publish

        monkeypatch.setattr(publish, "FLUSH_TIMEOUT_SECONDS", 0.2)
        kafka.stuck = 1  # the broker never confirms
        inbox = self.inbox(tmp_path, data_dir)
        code, _, err = run(*base_args, "--kafka", "--server", str(inbox), "--poll-interval", "0", "--settle", "0")
        assert code == EXIT_OK, err
        assert "stopped: 0 converted, 0 failed" in err
        assert (inbox / "m-PROTOBUF-1.txtpb").exists()


class TestTui:
    def test_needs_an_output(self, base_args: list[str], tmp_path: Path) -> None:
        code, _, err = run(*base_args, "--server", str(tmp_path), "--tui")
        assert code == EXIT_ERROR
        assert "--tui needs somewhere to send output" in err

    def test_missing_textual(self, base_args: list[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        import sys

        monkeypatch.setitem(sys.modules, "pbtrans.tui", None)  # makes the import fail
        code, _, err = run(*base_args, "--server", str(tmp_path), "--tui", "-o", str(tmp_path / "out"))
        assert code == EXIT_ERROR
        assert "Textual, which is not installed" in err

    def test_runs_app_with_destinations(
        self, base_args: list[str], tmp_path: Path, kafka: FakeKafka, monkeypatch: pytest.MonkeyPatch, config_file: Path
    ) -> None:
        pytest.importorskip("textual")
        from pbtrans.converter import ConversionResult
        from pbtrans.tui import ServerApp

        config_file.write_text(
            config_file.read_text() + '\n[kafka]\nskip = ["Skipped"]\n\n[[links]]\nmessage = "M"\nkey = "k"\n'
        )
        seen: dict[str, object] = {}

        def fake_run(self: ServerApp) -> None:
            import xml.etree.ElementTree as ET

            seen["output"] = self.output
            seen["links"] = self.links is not None
            seen["on_stop"] = self.on_stop
            assert self.destination is not None
            make = lambda name: ConversionResult(name, name, ET.Element(name), "")  # noqa: E731
            seen["dest"] = [self.destination(make("PositionReport")), self.destination(make("Skipped"))]

        monkeypatch.setattr(ServerApp, "run", fake_run)
        outbox = tmp_path / "out"
        code, _, err = run(*base_args, "--server", str(tmp_path), "--tui", "--kafka", "-o", str(outbox))
        assert code == EXIT_OK, err
        assert seen["output"] == f"→ Kafka and files in {outbox}"
        assert seen["dest"] == ["PositionReport", "not published"]
        assert seen["links"] is True
        assert seen["on_stop"] is not None  # aborts the Kafka flush on quit
        assert "stopped: 0 converted, 0 failed" in err

    def test_warns_if_server_thread_hangs(
        self, base_args: list[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        pytest.importorskip("textual")
        from pbtrans import cli
        from pbtrans.tui import ServerApp

        def fake_run(self: ServerApp) -> None:
            self.finished.clear()  # as if the server thread never returned

        monkeypatch.setattr(ServerApp, "run", fake_run)
        monkeypatch.setattr(cli, "SHUTDOWN_WAIT_SECONDS", 0.01)
        code, _, err = run(*base_args, "--server", str(tmp_path), "--tui", "-o", str(tmp_path / "out"))
        assert code == EXIT_OK
        assert "did not stop in time" in err

    def test_files_only_destination(
        self, base_args: list[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        pytest.importorskip("textual")
        import xml.etree.ElementTree as ET

        from pbtrans.converter import ConversionResult
        from pbtrans.tui import ServerApp

        seen: list[str] = []

        def fake_run(self: ServerApp) -> None:
            assert self.destination is not None
            seen.append(self.destination(ConversionResult("M", "M", ET.Element("M"), "")))

        monkeypatch.setattr(ServerApp, "run", fake_run)
        outbox = tmp_path / "out"
        code, _, err = run(*base_args, "--server", str(tmp_path), "--tui", "-o", str(outbox))
        assert code == EXIT_OK, err
        assert seen == [str(outbox)]

    def test_log_stream(self, caplog: pytest.LogCaptureFixture) -> None:
        import logging

        from pbtrans.cli import _LogStream

        stream = _LogStream(logging.getLogger("pbtrans.test"))
        with caplog.at_level(logging.INFO, logger="pbtrans.test"):
            print("first line", file=stream)  # type: ignore[call-overload]
            stream.write("partial ")
            stream.write("line\n\n")
            stream.flush()
        assert [r.message for r in caplog.records] == ["first line", "partial line"]
