"""Tests for pbtrans.cli (run in-process via main())."""

from __future__ import annotations

import io
import os
from pathlib import Path

import pytest
from protobuf import Registry
from protobuf.txtpb import message_from_text

from pbtrans import __version__
from pbtrans.cli import EXIT_ERROR, EXIT_OK, EXIT_WARNINGS, build_parser, main, output_path_for, render_uci_tree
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

        def scan(self: FolderServer) -> int:
            handled = real_scan(self)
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
