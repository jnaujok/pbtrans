"""Tests for pbtrans.decoder."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from protobuf import Registry
from protobuf.txtpb import message_from_text

from pbtrans.decoder import (
    DecodeError,
    EnumValue,
    PayloadFormat,
    ProtoField,
    ProtoNode,
    decode,
    decode_file,
    detect_format,
    iter_delimited,
    message_to_node,
)
from pbtrans.proto_loader import find_message


def varint(value: int) -> bytes:
    """Encode an unsigned varint (test helper)."""
    out = bytearray()
    while True:
        byte = value & 0x7F
        value >>= 7
        if value:
            out.append(byte | 0x80)
        else:
            out.append(byte)
            return bytes(out)


@pytest.fixture
def envelope_desc(registry: Registry):  # type: ignore[no-untyped-def]
    return find_message(registry, "Envelope")


@pytest.fixture
def position_text(data_dir: Path) -> bytes:
    return (data_dir / "position.txtpb").read_bytes()


class TestDetectFormat:
    @pytest.mark.parametrize("suffix", [".txtpb", ".textproto", ".pbtxt", ".prototxt", ".txt"])
    def test_text_suffixes(self, suffix: str) -> None:
        assert detect_format(b"\x00\x01", f"x{suffix}") is PayloadFormat.TEXT

    @pytest.mark.parametrize("suffix", [".bin", ".binpb", ".pb", ".dat"])
    def test_binary_suffixes(self, suffix: str) -> None:
        assert detect_format(b"a: 1", f"x{suffix}") is PayloadFormat.BINARY

    def test_sniff_text(self) -> None:
        assert detect_format(b"a: 1\n\tb: 'x'\r\n") is PayloadFormat.TEXT

    def test_sniff_binary_control_bytes(self) -> None:
        assert detect_format(b"\x0a\x03abc") is PayloadFormat.BINARY

    def test_sniff_binary_invalid_utf8(self) -> None:
        assert detect_format(b"\xff\xfe") is PayloadFormat.BINARY

    def test_unknown_suffix_falls_back_to_sniffing(self) -> None:
        assert detect_format(b"a: 1", "x.unknown") is PayloadFormat.TEXT


class TestIterDelimited:
    def test_splits_records(self) -> None:
        data = varint(3) + b"abc" + varint(0) + varint(200) + b"x" * 200
        assert list(iter_delimited(data)) == [b"abc", b"", b"x" * 200]

    def test_empty_stream(self) -> None:
        assert list(iter_delimited(b"")) == []

    def test_truncated_prefix(self) -> None:
        with pytest.raises(DecodeError, match="truncated"):
            list(iter_delimited(b"\x80"))

    def test_overrun(self) -> None:
        with pytest.raises(DecodeError, match="overruns"):
            list(iter_delimited(varint(5) + b"ab"))

    def test_varint_too_long(self) -> None:
        with pytest.raises(DecodeError, match="too long"):
            list(iter_delimited(b"\xff" * 11))


class TestDecode:
    def test_text(self, envelope_desc, position_text: bytes) -> None:  # type: ignore[no-untyped-def]
        [message] = decode(position_text, envelope_desc, PayloadFormat.TEXT)
        assert message.payload.field == "position_report"

    def test_binary_auto(self, envelope_desc, position_text: bytes) -> None:  # type: ignore[no-untyped-def]
        binary = message_from_text(envelope_desc.type, position_text.decode()).to_binary()
        [message] = decode(binary, envelope_desc)
        assert message.payload.field == "position_report"

    def test_delimited(self, envelope_desc, position_text: bytes) -> None:  # type: ignore[no-untyped-def]
        binary = message_from_text(envelope_desc.type, position_text.decode()).to_binary()
        stream = (varint(len(binary)) + binary) * 3
        assert len(decode(stream, envelope_desc, PayloadFormat.DELIMITED)) == 3

    def test_bad_text(self, envelope_desc) -> None:  # type: ignore[no-untyped-def]
        with pytest.raises(DecodeError, match=r"cannot decode as text test\.v1\.Envelope"):
            decode(b"no_such_field: 1", envelope_desc, PayloadFormat.TEXT, "in.txtpb")

    def test_bad_binary_mentions_file(self, envelope_desc) -> None:  # type: ignore[no-untyped-def]
        with pytest.raises(DecodeError, match=r"^in\.bin: cannot decode as binary"):
            decode(b"\x0a\xff", envelope_desc, PayloadFormat.BINARY, "in.bin")

    def test_bad_delimited_propagates(self, envelope_desc) -> None:  # type: ignore[no-untyped-def]
        with pytest.raises(DecodeError, match="overruns"):
            decode(varint(9), envelope_desc, PayloadFormat.DELIMITED)


class TestDecodeFile:
    def test_returns_nodes(self, envelope_desc, data_dir: Path) -> None:  # type: ignore[no-untyped-def]
        [node] = decode_file(data_dir / "position.txtpb", envelope_desc)
        assert isinstance(node, ProtoNode)
        assert node.type_name == "test.v1.Envelope"


class TestMessageToNode:
    @pytest.fixture
    def node(self, envelope_desc, position_text: bytes) -> ProtoNode:  # type: ignore[no-untyped-def]
        return message_to_node(message_from_text(envelope_desc.type, position_text.decode()))

    def test_oneof_presence(self, node: ProtoNode) -> None:
        assert node.get("position_report").present is True
        assert node.get("link_measurements").present is False
        assert node.get("link_measurements").values == []

    def test_nested_values(self, node: ProtoNode) -> None:
        data = node.get("position_report").values[0].get("position_report_data")
        assert data.repeated is True
        item = data.values[0]
        assert item.get("system_id").values == ["00112233445566778899aabbccddeeff"]
        assert item.get("system_id").scalar_type == "string"
        assert item.get("tag").values == ["a", "b"]

    def test_enum_keeps_proto_spelling(self, node: ProtoNode) -> None:
        item = node.get("position_report").values[0].get("position_report_data").values[0]
        assert item.get("state").values == [EnumValue("NAVIGATION_STATE_GPS", 1, "NavigationState")]
        assert item.get("state").kind == "enum"

    def test_well_known_types_unwrapped(self, node: ProtoNode) -> None:
        item = node.get("position_report").values[0].get("position_report_data").values[0]
        point = item.get("absolute_point").values[0]
        assert point.get("timestamp").values == [datetime(2025, 12, 9, 0, 0, 0, 500000, tzinfo=UTC)]
        assert point.get("timestamp").kind == "scalar"
        assert item.get("speed").values == [101.5]
        assert item.get("speed").kind == "scalar"

    def test_proto3_optional_presence(self, node: ProtoNode) -> None:
        item = node.get("position_report").values[0].get("position_report_data").values[0]
        assert item.get("valid").present is True
        assert item.get("valid").values == [True]

    def test_unset_implicit_scalar_not_present(self, envelope_desc) -> None:  # type: ignore[no-untyped-def]
        msg = message_from_text(envelope_desc.type, "link_measurements { activity_id: '' }")
        lm = message_to_node(msg).get("link_measurements").values[0]
        assert lm.get("activity_id").present is False
        assert lm.get("activity_id").values == [""]

    def test_duration_and_map(self, envelope_desc) -> None:  # type: ignore[no-untyped-def]
        msg = message_from_text(
            envelope_desc.type,
            'labels { key: "k" value: "v" } link_measurements { link_statistics { tx_latency { seconds: 1 nanos: 500000000 } } }',
        )
        node = message_to_node(msg)
        labels = node.get("labels")
        assert labels.repeated and labels.present and labels.kind == "message"
        entry = labels.values[0]
        assert entry.get("key").values == ["k"] and entry.get("value").values == ["v"]
        stats = node.get("link_measurements").values[0].get("link_statistics").values[0]
        assert stats.get("tx_latency").values == [timedelta(seconds=1.5)]

    def test_repeated_enum_and_message_map(self, tmp_path: Path) -> None:
        from pbtrans.proto_loader import load_registry

        (tmp_path / "x.proto").write_text(
            'syntax = "proto3"; import "google/protobuf/wrappers.proto"; '
            "enum E { E_ZERO = 0; E_ONE = 1; } message V { int32 n = 1; } "
            "message M { repeated E es = 1; map<string, V> mv = 2; map<string, E> me = 3; "
            "repeated google.protobuf.Int32Value wrapped = 4; E open = 5; }"
        )
        desc = find_message(load_registry([tmp_path / "x.proto"]), "M")
        msg = message_from_text(
            desc.type,
            'es: [E_ONE, E_ZERO] mv { key: "a" value { n: 2 } } me { key: "b" value: E_ONE } wrapped { value: 7 } open: 9',
        )
        node = message_to_node(msg)
        assert [v.name for v in node.get("es").values] == ["E_ONE", "E_ZERO"]
        assert node.get("mv").values[0].get("value").values[0].get("n").values == [2]
        assert node.get("me").values[0].get("value").values[0].name == "E_ONE"
        assert node.get("wrapped").values == [7]
        assert node.get("wrapped").kind == "scalar"
        # Unknown values of open enums keep their number.
        assert node.get("open").values == [EnumValue("9", 9, "E")]


class TestProtoNode:
    def test_short_name_and_get(self) -> None:
        f = ProtoField("a", "a", "scalar", [1], True)
        node = ProtoNode("pkg.Msg", [f, ProtoField("b", "b", "scalar", [], False)])
        assert node.short_name == "Msg"
        assert node.get("a") is f
        assert node.get("zzz") is None
        assert node.present_fields() == [f]

    def test_short_name_without_package(self) -> None:
        assert ProtoNode("Msg").short_name == "Msg"
