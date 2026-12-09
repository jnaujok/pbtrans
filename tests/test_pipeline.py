"""Tests for pbtrans.pipeline."""

from __future__ import annotations

from pathlib import Path

import pytest
from protobuf import Registry
from protobuf.txtpb import message_from_text

from pbtrans.converter import ConversionError
from pbtrans.decoder import DecodeError, PayloadFormat, ProtoField, ProtoNode
from pbtrans.pipeline import ExtractedPayload, Pipeline, extract_payloads
from pbtrans.proto_loader import SchemaLoadError, find_message
from pbtrans.xsd_index import SchemaIndex

from .conftest import make_config

LINK_TEXT = """
message_header { system_id { uuid: "00112233445566778899aabbccddeeff" } timestamp { seconds: 1 } }
link_measurements {
  subsystem_id { uuid: "00112233445566778899aabbccddeeff" }
  activity_id: "ffeeddccbbaa99887766554433221100"
  link_statistics { snr_db: 11.5 }
}
"""


def payload(type_name: str) -> ProtoNode:
    return ProtoNode(type_name, [ProtoField("x", "x", "scalar", [1], True)])


class TestExtractPayloads:
    def test_top_level_message_is_payload(self) -> None:
        node = payload("t.PositionReport")
        [found] = extract_payloads(node, make_config())
        assert found.node is node and found.envelope is None

    def test_oneof_payload(self) -> None:
        inner = payload("t.LinkMeasurements")
        header = payload("t.Header")
        env = ProtoNode(
            "t.Envelope",
            [
                ProtoField("message_header", "messageHeader", "message", [header], True),
                ProtoField("link_measurements", "linkMeasurements", "message", [inner], True),
                ProtoField("position_report", "positionReport", "message", [], False),
            ],
        )
        [found] = extract_payloads(env, make_config())
        assert found == ExtractedPayload(inner, make_config().mapping_for("LinkMeasurements"), env, "link_measurements")

    def test_repeated_payloads(self) -> None:
        items = [payload("t.PositionReport"), payload("t.PositionReport")]
        env = ProtoNode("t.Envelope", [ProtoField("reports", "reports", "message", items, True, repeated=True)])
        assert [p.node for p in extract_payloads(env, make_config())] == items

    def test_mapping_by_field_name(self) -> None:
        env = ProtoNode("t.Envelope", [ProtoField("position_report", "p", "message", [payload("t.Generic")], True)])
        [found] = extract_payloads(env, make_config())
        assert found.mapping.uci == "PositionReport"

    def test_payload_field_restricts(self) -> None:
        config = make_config(envelope={"message": "Envelope", "payload_field": "second"})
        first, second = payload("t.PositionReport"), payload("t.LinkMeasurements")
        env = ProtoNode(
            "t.Envelope",
            [
                ProtoField("first", "first", "message", [first], True),
                ProtoField("second", "second", "message", [second], True),
            ],
        )
        assert [p.node for p in extract_payloads(env, config)] == [second]

    def test_no_payload(self) -> None:
        env = ProtoNode(
            "t.Envelope",
            [
                ProtoField("header", "header", "message", [payload("t.Header")], True),
                ProtoField("n", "n", "scalar", [1], True),
            ],
        )
        with pytest.raises(ConversionError, match="no mapped payload found") as info:
            extract_payloads(env, make_config())
        assert info.value.warnings == ["unmapped envelope field header (t.Header)"]

    def test_scalar_values_in_message_field_ignored(self) -> None:
        env = ProtoNode("t.Envelope", [ProtoField("ts", "ts", "message", ["2026-01-01"], True)])
        with pytest.raises(ConversionError):
            extract_payloads(env, make_config())


class TestPipeline:
    @pytest.fixture
    def pipeline(self, registry: Registry, mini_index: SchemaIndex) -> Pipeline:
        return Pipeline(registry, mini_index, make_config())

    def test_envelope_resolved(self, pipeline: Pipeline) -> None:
        assert pipeline.envelope.type_name == "test.v1.Envelope"

    def test_envelope_argument_overrides_config(self, registry: Registry, mini_index: SchemaIndex) -> None:
        assert Pipeline(registry, mini_index, make_config(), envelope="Header").envelope.name == "Header"

    def test_missing_envelope_name(self, registry: Registry, mini_index: SchemaIndex) -> None:
        with pytest.raises(ValueError, match="top-level message is unknown"):
            Pipeline(registry, mini_index, make_config(envelope={}))

    def test_unknown_envelope(self, registry: Registry, mini_index: SchemaIndex) -> None:
        with pytest.raises(SchemaLoadError):
            Pipeline(registry, mini_index, make_config(), envelope="Nope")

    def test_convert_text_file(self, pipeline: Pipeline, data_dir: Path) -> None:
        [result] = pipeline.convert_file(data_dir / "position.txtpb")
        assert result.uci_name == "PositionReport"
        assert result.warnings == []
        assert result.unmapped == []
        assert "<UUID>0F8FAD5BD9CB469FA16570867728950E</UUID>" in result.to_xml()

    def test_convert_binary_file(self, pipeline: Pipeline, registry: Registry, tmp_path: Path) -> None:
        envelope = find_message(registry, "Envelope")
        path = tmp_path / "link.bin"
        path.write_bytes(message_from_text(envelope.type, LINK_TEXT).to_binary())
        [result] = pipeline.convert_file(path, PayloadFormat.BINARY)
        assert result.uci_name == "LinkActivity"
        assert "<SignalToNoiseRatio>11.5</SignalToNoiseRatio>" in result.to_xml()
        assert result.warnings == []

    def test_salvage_truncated_binary(self, pipeline: Pipeline, registry: Registry, tmp_path: Path) -> None:
        envelope = find_message(registry, "Envelope")
        full = message_from_text(envelope.type, LINK_TEXT).to_binary()
        path = tmp_path / "link.bin"
        path.write_bytes(full[:-3])  # cut inside snr_db (a double)
        with pytest.raises(DecodeError):
            pipeline.convert_file(path, PayloadFormat.BINARY)
        [result] = pipeline.convert_file(path, PayloadFormat.BINARY, salvage=True)
        assert result.uci_name == "LinkActivity"
        assert result.warnings[0] == (
            f"input was truncated at {len(full) - 3} bytes; "
            "dropped incomplete Envelope.link_measurements.link_statistics"
        )

    def test_salvage_leaves_complete_binary_alone(self, pipeline: Pipeline, registry: Registry, tmp_path: Path) -> None:
        envelope = find_message(registry, "Envelope")
        path = tmp_path / "link.bin"
        path.write_bytes(message_from_text(envelope.type, LINK_TEXT).to_binary())
        [result] = pipeline.convert_file(path, salvage=True)  # AUTO detects binary
        assert result.warnings == []

    def test_salvage_ignored_for_text(self, pipeline: Pipeline, data_dir: Path) -> None:
        [result] = pipeline.convert_file(data_dir / "position.txtpb", salvage=True)
        assert result.warnings == []

    def test_convert_nodes(self, pipeline: Pipeline) -> None:
        results = pipeline.convert_nodes([payload("t.PositionReport")])
        assert results[0].uci_name == "PositionReport"
