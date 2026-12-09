"""Recover what can be read from a truncated binary protobuf message.

Why this exists: some feeds send one message per UDP datagram. A message
larger than the datagram limit arrives cut off, and the protobuf parser
rejects the whole thing, even though everything before the cut is intact.

The protobuf wire format makes a salvage possible. A message is a flat run of
``(tag, value)`` records, and a nested message is just a length-prefixed run
of records. When the data stops early, exactly one record per nesting level
is incomplete: the last one. So we can:

1. copy every complete record unchanged,
2. for the incomplete last record, recurse into it *if the schema says it is
   a message* and keep whatever complete records it holds, rewriting its
   length prefix to match, and
3. drop any other incomplete record (a cut-off string, number or packed list
   cannot be trusted).

The schema check in step 2 matters: without it, a cut-off string could be
misread as nested records and "repaired" into garbage.

This module works on bytes only and never builds message objects, so it has
no dependency on the protobuf runtime beyond reading descriptors.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from protobuf import DescFieldValueList, DescFieldValueMessage, DescMessage

from .decoder import DecodeError

__all__ = ["SalvageResult", "salvage_truncated"]

# Wire types from the protobuf encoding spec.
_VARINT, _I64, _LEN, _SGROUP, _EGROUP, _I32 = 0, 1, 2, 3, 4, 5
_FIXED_SIZES = {_I64: 8, _I32: 4}
#: A varint never needs more than 10 bytes (64 bits / 7 bits per byte).
_MAX_VARINT_BYTES = 10


@dataclass(frozen=True, slots=True)
class SalvageResult:
    """The outcome of :func:`salvage_truncated`.

    Attributes:
        data: Bytes that parse as the message. Identical to the input when
            nothing was truncated.
        truncated: Whether the input ended inside a record.
        dropped: Dotted paths of the incomplete fields that were removed, for
            example ``Envelope.status.links``. A nested message that was
            partly kept is not listed; only the cut-off field inside it is.
            A nested message with nothing complete inside is dropped whole.
    """

    data: bytes
    truncated: bool
    dropped: list[str] = field(default_factory=list)


def salvage_truncated(data: bytes, message: DescMessage) -> SalvageResult:
    """Trim a possibly truncated binary message to its complete records.

    Args:
        data: Binary protobuf bytes, possibly cut off at the end.
        message: Descriptor of the top-level message ``data`` encodes.

    Returns:
        A :class:`SalvageResult`. When the input is complete, ``data`` is
        returned unchanged and ``truncated`` is ``False``.

    Raises:
        DecodeError: If the bytes are malformed in a way truncation cannot
            explain (an invalid wire type, field number 0, an overlong varint
            or a group, which pbtrans does not support).

    Example:
        >>> result = salvage_truncated(packet, envelope_desc)
        >>> message = envelope_desc.type.from_binary(result.data)
    """
    dropped: list[str] = []
    salvaged, truncated = _salvage(data, message, message.name, dropped)
    return SalvageResult(salvaged if truncated else data, truncated, dropped)


def _salvage(data: bytes, message: DescMessage | None, path: str, dropped: list[str]) -> tuple[bytes, bool]:
    """Salvage one message level; return ``(bytes, was_truncated)``."""
    out = bytearray()
    offset = 0
    size = len(data)
    while offset < size:
        start = offset
        tag, offset = _read_varint(data, offset)
        if tag is None:  # cut off inside the tag itself
            dropped.append(f"{path}.<tag>")
            return bytes(out), True
        number, wire_type = tag >> 3, tag & 7
        if number == 0:
            msg = f"{path}: invalid field number 0 at byte {start}"
            raise DecodeError(msg)
        name = _field_name(message, number)
        if wire_type == _VARINT:
            value, offset = _read_varint(data, offset)
            if value is None:
                dropped.append(f"{path}.{name}")
                return bytes(out), True
        elif wire_type in _FIXED_SIZES:
            offset += _FIXED_SIZES[wire_type]
            if offset > size:
                dropped.append(f"{path}.{name}")
                return bytes(out), True
        elif wire_type == _LEN:
            length, value_start = _read_varint(data, offset)
            if length is None:
                dropped.append(f"{path}.{name}")
                return bytes(out), True
            offset = value_start + length
            if offset > size:
                # The record runs past the end: this is the cut-off point.
                child = _child_message(message, number)
                if child is None:
                    dropped.append(f"{path}.{name}")
                    return bytes(out), True
                mark = len(dropped)
                inner, inner_cut = _salvage(data[value_start:], child, f"{path}.{name}", dropped)
                if not inner_cut:
                    # The data ended exactly between two of its fields, so
                    # we cannot name what was lost, only where.
                    dropped.append(f"{path}.{name} (partial)")
                if not inner:
                    # Nothing complete inside: an empty message would only
                    # add a blank entry (e.g. an extra, empty list item).
                    del dropped[mark:]
                    dropped.append(f"{path}.{name}")
                    return bytes(out), True
                out += _encode_varint(tag) + _encode_varint(len(inner)) + inner
                return bytes(out), True
        elif wire_type in (_SGROUP, _EGROUP):
            msg = f"{path}: groups are not supported (field {number})"
            raise DecodeError(msg)
        else:
            msg = f"{path}: invalid wire type {wire_type} for field {number} at byte {start}"
            raise DecodeError(msg)
        out += data[start:offset]
    return bytes(out), False


def _field_name(message: DescMessage | None, number: int) -> str:
    """Name of field ``number`` in ``message``, or ``#number`` if unknown."""
    if message is not None:
        for desc_field in message.fields:
            if desc_field.number == number:
                return desc_field.name
    return f"#{number}"


def _child_message(message: DescMessage | None, number: int) -> DescMessage | None:
    """Message type of field ``number``, singular or repeated; else ``None``."""
    if message is None:
        return None
    for desc_field in message.fields:
        if desc_field.number != number:
            continue
        value = desc_field.value
        if isinstance(value, DescFieldValueMessage):
            return value.message
        if isinstance(value, DescFieldValueList) and isinstance(value.element, DescMessage):
            return value.element
        return None  # scalars, enums, strings, bytes, maps: not salvageable
    return None  # unknown field: we cannot tell what it holds


def _read_varint(data: bytes, offset: int) -> tuple[int | None, int]:
    """Read a varint at ``offset``.

    Returns:
        ``(value, next_offset)``, or ``(None, len(data))`` when the data ends
        before the varint does.

    Raises:
        DecodeError: If the varint is longer than 10 bytes.
    """
    value = 0
    for index in range(_MAX_VARINT_BYTES):
        if offset + index >= len(data):
            return None, len(data)
        byte = data[offset + index]
        value |= (byte & 0x7F) << (7 * index)
        if not byte & 0x80:
            return value, offset + index + 1
    msg = f"varint longer than {_MAX_VARINT_BYTES} bytes at byte {offset}"
    raise DecodeError(msg)


def _encode_varint(value: int) -> bytes:
    """Encode a non-negative int as a protobuf varint."""
    out = bytearray()
    while True:
        low = value & 0x7F
        value >>= 7
        if value:
            out.append(low | 0x80)
        else:
            out.append(low)
            return bytes(out)
