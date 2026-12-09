"""Tests for pbtrans.salvage."""

from __future__ import annotations

import pytest
from protobuf import DescMessage, Registry
from protobuf.txtpb import message_from_text

from pbtrans.decoder import DecodeError
from pbtrans.proto_loader import find_message
from pbtrans.salvage import SalvageResult, _encode_varint, _read_varint, salvage_truncated

TEXT = """
message_header { system_id { uuid: "00112233445566778899aabbccddeeff" } timestamp { seconds: 1 } }
position_report {
  position_report_data { system_id: "first" speed { value: 1.5 } tag: "a" }
  position_report_data { system_id: "second" speed { value: 2.5 } tag: "b" tag: "c" }
}
"""


@pytest.fixture(scope="module")
def envelope(registry: Registry) -> DescMessage:
    return find_message(registry, "Envelope")


@pytest.fixture(scope="module")
def full(envelope: DescMessage) -> bytes:
    return message_from_text(envelope.type, TEXT).to_binary()


def decode(envelope: DescMessage, data: bytes) -> object:
    return envelope.type.from_binary(data)


class TestSalvageTruncated:
    def test_complete_message_is_unchanged(self, envelope: DescMessage, full: bytes) -> None:
        result = salvage_truncated(full, envelope)
        assert result == SalvageResult(full, False, [])
        assert result.data is full

    def test_empty_input(self, envelope: DescMessage) -> None:
        assert salvage_truncated(b"", envelope) == SalvageResult(b"", False, [])

    def test_every_cut_point_decodes(self, envelope: DescMessage, full: bytes) -> None:
        # The core promise: whatever the cut, the result parses.
        for cut in range(len(full)):
            result = salvage_truncated(full[:cut], envelope)
            decode(envelope, result.data)
            # A cut exactly between records cannot be detected (and loses
            # nothing at that level), so only check consistency.
            assert result.truncated == bool(result.dropped)

    def test_keeps_complete_repeated_entries(self, envelope: DescMessage, full: bytes) -> None:
        # Cut inside the second position_report_data entry (inside "second").
        cut = full.index(b"second") + 3
        result = salvage_truncated(full[:cut], envelope)
        message = decode(envelope, result.data)
        entries = message.payload.value.position_report_data  # type: ignore[attr-defined]
        assert [e.system_id for e in entries] == ["first"]
        # The second entry had nothing complete, so it is dropped whole.
        assert result.dropped == ["Envelope.position_report.position_report_data"]

    def test_partial_nested_message_kept(self, envelope: DescMessage, full: bytes) -> None:
        # Cut after "second" and its speed, inside the "b" tag string.
        cut = full.index(b"b", full.index(b"second"))
        result = salvage_truncated(full[:cut], envelope)
        message = decode(envelope, result.data)
        second = message.payload.value.position_report_data[1]  # type: ignore[attr-defined]
        assert second.system_id == "second"
        assert second.speed.value == 2.5
        assert list(second.tag) == []
        assert result.dropped == ["Envelope.position_report.position_report_data.tag"]

    def test_cut_between_nested_fields_is_reported(self, envelope: DescMessage, full: bytes) -> None:
        # Cut right after message_header.system_id: header is incomplete but
        # no field inside it is half-written.
        cut = full.index(b"eeff") + 4
        result = salvage_truncated(full[:cut], envelope)
        assert result.truncated
        assert result.dropped == ["Envelope.message_header (partial)"]

    def test_cut_inside_tag_varint(self, envelope: DescMessage) -> None:
        # Field 20 (labels) needs a two-byte tag; keep only its first byte.
        result = salvage_truncated(_encode_varint(20 << 3 | 2)[:1], envelope)
        assert result == SalvageResult(b"", True, ["Envelope.<tag>"])

    def test_cut_inside_length(self, envelope: DescMessage) -> None:
        data = _encode_varint(1 << 3 | 2) + b"\x80"  # length varint never ends
        assert salvage_truncated(data, envelope).dropped == ["Envelope.message_header"]

    def test_cut_inside_varint_value(self, envelope: DescMessage, registry: Registry) -> None:
        data = _encode_varint(2 << 3 | 0) + b"\xff"
        point = find_message(registry, "PositionData")
        assert salvage_truncated(data, point) == SalvageResult(b"", True, ["PositionData.state"])

    def test_cut_inside_fixed64(self, registry: Registry) -> None:
        data = _encode_varint(1 << 3 | 1) + b"\x00" * 3
        point = find_message(registry, "Point")
        assert salvage_truncated(data, point) == SalvageResult(b"", True, ["Point.latitude"])

    def test_unknown_field_cut_off_is_dropped(self, envelope: DescMessage) -> None:
        data = _encode_varint(99 << 3 | 2) + b"\x05ab"
        assert salvage_truncated(data, envelope).dropped == ["Envelope.#99"]

    def test_complete_unknown_and_fixed32_fields_are_kept(self, envelope: DescMessage) -> None:
        data = _encode_varint(98 << 3 | 5) + b"\x00" * 4 + _encode_varint(99 << 3 | 2) + b"\x05ab"
        result = salvage_truncated(data, envelope)
        assert result.data == data[:6]
        assert result.dropped == ["Envelope.#99"]

    def test_map_field_cut_off_is_dropped(self, envelope: DescMessage) -> None:
        data = _encode_varint(20 << 3 | 2) + b"\x08\x0a\x01k"
        assert salvage_truncated(data, envelope).dropped == ["Envelope.labels"]

    @pytest.mark.parametrize(
        ("data", "message"),
        [
            (b"\x00", "invalid field number 0"),
            (_encode_varint(1 << 3 | 3), "groups are not supported"),
            (_encode_varint(1 << 3 | 4), "groups are not supported"),
            (_encode_varint(1 << 3 | 6), "invalid wire type 6"),
            (_encode_varint(1 << 3 | 0) + b"\xff" * 11, "varint longer than 10 bytes"),
        ],
    )
    def test_malformed_input(self, envelope: DescMessage, data: bytes, message: str) -> None:
        with pytest.raises(DecodeError, match=message):
            salvage_truncated(data, envelope)


class TestVarints:
    @pytest.mark.parametrize("value", [0, 1, 127, 128, 300, 2**32, 2**63])
    def test_round_trip(self, value: int) -> None:
        encoded = _encode_varint(value)
        assert _read_varint(encoded, 0) == (value, len(encoded))

    def test_incomplete(self) -> None:
        assert _read_varint(b"\x80\x80", 0) == (None, 2)
