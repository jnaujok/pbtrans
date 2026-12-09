"""Decode protobuf payloads (binary or text format) into a neutral tree.

The converter never touches ``protobuf-py-pure`` objects directly. Instead,
decoded messages are turned into :class:`ProtoNode` trees: plain dataclasses
holding field names, values and just enough type information (scalar type,
enum names, presence) to render XML correctly.

Why the extra layer? It is the classic *anti-corruption layer* pattern: the
third-party library is pre-1.0 and its API may change, and the converter
becomes testable with hand-built trees and no ``.proto`` files at all.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from pathlib import Path
from typing import Any

from protobuf import (
    DescEnum,
    DescField,
    DescFieldValueEnum,
    DescFieldValueList,
    DescFieldValueMap,
    DescFieldValueMessage,
    DescFieldValueScalar,
    DescMessage,
    Message,
    Oneof,
)
from protobuf.txtpb import message_from_text

__all__ = [
    "DecodeError",
    "EnumValue",
    "PayloadFormat",
    "ProtoField",
    "ProtoNode",
    "decode",
    "decode_file",
    "detect_format",
    "iter_delimited",
    "message_to_node",
]

#: Well-known wrapper types that are unwrapped to their inner scalar.
_WRAPPER_TYPES = frozenset(
    f"google.protobuf.{name}Value"
    for name in ("Double", "Float", "Int64", "UInt64", "Int32", "UInt32", "Bool", "String", "Bytes")
)
_TEXT_SUFFIXES = frozenset({".txtpb", ".textproto", ".pbtxt", ".prototxt", ".txt"})
_BINARY_SUFFIXES = frozenset({".bin", ".binpb", ".pb", ".dat"})


class DecodeError(ValueError):
    """Raised when a payload cannot be decoded with the given message type."""


class PayloadFormat(StrEnum):
    """How a payload is encoded on disk."""

    AUTO = "auto"
    BINARY = "binary"
    TEXT = "text"
    #: A stream of binary messages, each prefixed with its varint length
    #: (``writeDelimitedTo`` in Java, ``SerializeDelimitedToOstream`` in C++).
    DELIMITED = "delimited"


@dataclass(frozen=True, slots=True)
class EnumValue:
    """An enum value, keeping the original ``.proto`` spelling.

    ``protobuf-py-pure`` strips the enum-name prefix from Python member names,
    so we record the name from the descriptor instead.
    """

    name: str  # As written in the .proto file, e.g. "SYSTEM_SOURCE_ACTUAL".
    number: int
    enum_name: str  # Short enum type name, e.g. "SystemSource".


@dataclass(slots=True)
class ProtoField:
    """One field of a decoded message.

    Attributes:
        name: The field name from the ``.proto`` file.
        json_name: The lowerCamelCase JSON name (an extra matching hint).
        kind: ``"scalar"``, ``"enum"`` or ``"message"``.
        values: Decoded values; one element for singular fields, any number for
            repeated ones. Messages appear as :class:`ProtoNode`, enums as
            :class:`EnumValue`, timestamps as aware :class:`datetime`, durations
            as :class:`timedelta`, everything else as Python scalars.
        present: ``True`` when the sender set the field. Proto3 scalars without
            ``optional`` cannot record presence; we report them present when
            they differ from the default, so a real ``0`` is "absent". The
            converter can still use the value if the XSD demands the element.
        scalar_type: The protobuf scalar type name (``"double"``, ``"bytes"``...) for scalars.
        repeated: Whether the field is declared ``repeated``.
    """

    name: str
    json_name: str
    kind: str
    values: list[Any]
    present: bool
    scalar_type: str | None = None
    repeated: bool = False


@dataclass(slots=True)
class ProtoNode:
    """A decoded message: its full type name and fields in declaration order."""

    type_name: str
    fields: list[ProtoField] = field(default_factory=list)

    @property
    def short_name(self) -> str:
        """The message name without its package (``PositionReportDetailed``)."""
        return self.type_name.rsplit(".", 1)[-1]

    def get(self, name: str) -> ProtoField | None:
        """Return the field called ``name`` (exact match), or ``None``."""
        for item in self.fields:
            if item.name == name:
                return item
        return None

    def present_fields(self) -> list[ProtoField]:
        """Return only the fields the sender set."""
        return [item for item in self.fields if item.present]


# ------------------------------------------------------------- decoding


def detect_format(data: bytes, filename: str | Path | None = None) -> PayloadFormat:
    """Guess whether ``data`` is text or binary protobuf.

    The file suffix wins when it is unambiguous; otherwise we sniff the bytes:
    text format is valid UTF-8 with no control characters other than
    whitespace. Binary protobuf almost always contains small control bytes
    (field tags and lengths), so this heuristic is reliable in practice.

    Args:
        data: The raw payload.
        filename: Optional file name used for its suffix.

    Returns:
        :attr:`PayloadFormat.TEXT` or :attr:`PayloadFormat.BINARY`.
    """
    if filename is not None:
        suffix = Path(filename).suffix.lower()
        if suffix in _TEXT_SUFFIXES:
            return PayloadFormat.TEXT
        if suffix in _BINARY_SUFFIXES:
            return PayloadFormat.BINARY
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return PayloadFormat.BINARY
    if any(ord(char) < 32 and char not in "\t\n\r" for char in text):
        return PayloadFormat.BINARY
    return PayloadFormat.TEXT


def iter_delimited(data: bytes) -> Iterator[bytes]:
    """Split a varint-length-delimited stream into message payloads.

    Args:
        data: Concatenated ``<varint length><message bytes>`` records.

    Yields:
        Each record's message bytes.

    Raises:
        DecodeError: If a length varint is malformed or overruns the data.
    """
    offset = 0
    while offset < len(data):
        length = 0
        shift = 0
        while True:
            if offset >= len(data):
                msg = "truncated length prefix in delimited stream"
                raise DecodeError(msg)
            byte = data[offset]
            offset += 1
            length |= (byte & 0x7F) << shift
            if not byte & 0x80:
                break
            shift += 7
            if shift > 63:
                msg = "length prefix varint is too long"
                raise DecodeError(msg)
        end = offset + length
        if end > len(data):
            msg = f"record of {length} bytes overruns the stream ({len(data) - offset} left)"
            raise DecodeError(msg)
        yield data[offset:end]
        offset = end


def decode(
    data: bytes,
    message: DescMessage,
    fmt: PayloadFormat = PayloadFormat.AUTO,
    filename: str | Path | None = None,
) -> list[Message]:
    """Decode a payload into one or more messages.

    Args:
        data: The raw payload.
        message: Descriptor of the top-level (envelope) message.
        fmt: The encoding, or ``AUTO`` to detect it.
        filename: Optional name used for format detection and error messages.

    Returns:
        The decoded messages (several only for ``DELIMITED`` streams).

    Raises:
        DecodeError: If the payload does not parse as ``message``.
    """
    if fmt is PayloadFormat.AUTO:
        fmt = detect_format(data, filename)
    where = f"{filename}: " if filename else ""
    message_type = message.type
    try:
        match fmt:
            case PayloadFormat.TEXT:
                return [message_from_text(message_type, data.decode("utf-8"))]
            case PayloadFormat.BINARY:
                return [message_type.from_binary(data)]
            case PayloadFormat.DELIMITED:
                return [message_type.from_binary(chunk) for chunk in iter_delimited(data)]
            case _:  # pragma: no cover - AUTO was replaced above.
                msg = f"unsupported format {fmt}"
                raise DecodeError(msg)
    except DecodeError:
        raise
    except Exception as exc:  # The library raises ValueError and friends.
        msg = f"{where}cannot decode as {fmt.value} {message.type_name}: {exc}"
        raise DecodeError(msg) from exc


def decode_file(path: str | Path, message: DescMessage, fmt: PayloadFormat = PayloadFormat.AUTO) -> list[ProtoNode]:
    """Read a file and decode it into neutral trees.

    Args:
        path: The payload file.
        message: Descriptor of the top-level (envelope) message.
        fmt: The encoding, or ``AUTO``.

    Returns:
        One :class:`ProtoNode` per decoded message.
    """
    file_path = Path(path)
    return [message_to_node(m) for m in decode(file_path.read_bytes(), message, fmt, file_path)]


# ------------------------------------------------------ message -> node


def message_to_node(message: Message) -> ProtoNode:
    """Convert a decoded message into a :class:`ProtoNode` tree.

    Args:
        message: Any ``protobuf-py-pure`` message instance.

    Returns:
        The equivalent neutral tree.
    """
    desc = type(message).desc()
    node = ProtoNode(type_name=desc.type_name)
    for desc_field in desc.fields:
        node.fields.append(_field_to_proto_field(message, desc_field))
    return node


def _field_value(message: Message, desc_field: DescField) -> tuple[Any, bool]:
    """Fetch a field's raw value and whether it is set, handling oneofs."""
    value = desc_field.value
    oneof = getattr(value, "oneof", None)
    if oneof is not None:
        current = getattr(message, oneof.local_name)
        if isinstance(current, Oneof) and current.field == desc_field.local_name:
            return current.value, True
        return None, False
    raw = getattr(message, desc_field.local_name)
    try:
        present = message.has_field(desc_field.name)
    except KeyError:  # pragma: no cover - defensive; names come from the descriptor.
        present = False
    return raw, present


def _field_to_proto_field(message: Message, desc_field: DescField) -> ProtoField:
    """Build the :class:`ProtoField` for one descriptor field."""
    raw, present = _field_value(message, desc_field)
    value_desc = desc_field.value
    result = ProtoField(
        name=desc_field.name,
        json_name=desc_field.json_name,
        kind="scalar",
        values=[],
        present=present,
    )
    match value_desc:
        case DescFieldValueScalar():
            result.scalar_type = value_desc.scalar.name.lower()
            if raw is not None:
                result.values = [raw]
        case DescFieldValueEnum():
            result.kind = "enum"
            if raw is not None:
                result.values = [_enum_value(value_desc.enum, int(raw))]
        case DescFieldValueMessage():
            result.kind = "message"
            if present and raw is not None:
                converted = _message_value(raw)
                result.values = [converted]
                if not isinstance(converted, ProtoNode):
                    result.kind = "scalar"
        case DescFieldValueList():
            result.repeated = True
            result.present = bool(raw)
            element = value_desc.element
            if isinstance(element, DescMessage):
                result.kind = "message"
                result.values = [_message_value(item) for item in raw]
                if result.values and not isinstance(result.values[0], ProtoNode):
                    result.kind = "scalar"
            elif isinstance(element, DescEnum):
                result.kind = "enum"
                result.values = [_enum_value(element, int(item)) for item in raw]
            else:
                result.scalar_type = element.name.lower()
                result.values = list(raw)
        case DescFieldValueMap():
            # Maps have no natural XSD equivalent; expose them as repeated
            # key/value nodes so a mapping can still pick them up.
            result.repeated = True
            result.kind = "message"
            result.present = bool(raw)
            result.values = [
                ProtoNode(
                    type_name=f"{desc_field.parent.type_name}.{desc_field.name}.Entry",
                    fields=[
                        ProtoField("key", "key", "scalar", [key], True, value_desc.key.name.lower()),
                        _map_value_field(value_desc.value, val),
                    ],
                )
                for key, val in raw.items()
            ]
    return result


def _map_value_field(value_type: Any, value: Any) -> ProtoField:
    """Build the ``value`` field of a synthetic map-entry node."""
    if isinstance(value_type, DescMessage):
        return ProtoField("value", "value", "message", [_message_value(value)], True)
    if isinstance(value_type, DescEnum):
        return ProtoField("value", "value", "enum", [_enum_value(value_type, int(value))], True)
    return ProtoField("value", "value", "scalar", [value], True, value_type.name.lower())


def _enum_value(enum: DescEnum, number: int) -> EnumValue:
    """Resolve an enum number to its ``.proto`` spelling (open enums may be unknown)."""
    for value in enum.values:
        if value.number == number:
            return EnumValue(name=value.name, number=number, enum_name=enum.name)
    return EnumValue(name=str(number), number=number, enum_name=enum.name)


def _message_value(message: Message) -> ProtoNode | datetime | timedelta | Any:
    """Convert a nested message, unwrapping well-known types to Python values.

    * ``google.protobuf.Timestamp`` becomes a timezone-aware UTC ``datetime``
      (rendered as ``xs:dateTime``).
    * ``google.protobuf.Duration`` becomes a ``timedelta`` (``xs:duration``).
    * Wrapper types (``DoubleValue``...) become their inner scalar.
    """
    type_name = type(message).desc().type_name
    if type_name == "google.protobuf.Timestamp":
        seconds = int(getattr(message, "seconds", 0))
        nanos = int(getattr(message, "nanos", 0))
        return datetime.fromtimestamp(seconds, tz=UTC) + timedelta(microseconds=nanos // 1000)
    if type_name == "google.protobuf.Duration":
        seconds = int(getattr(message, "seconds", 0))
        nanos = int(getattr(message, "nanos", 0))
        return timedelta(seconds=seconds, microseconds=nanos // 1000)
    if type_name in _WRAPPER_TYPES:
        # Dynamic message classes have no static attributes, hence getattr.
        return getattr(message, "value")  # noqa: B009
    return message_to_node(message)
