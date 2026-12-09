"""Render decoded protobuf values as XSD simple-type lexical values.

XML is text, so every leaf value must become a string that the XSD type
accepts. The rules depend on the *built-in* base type at the bottom of the
restriction chain (``xs:double``, ``xs:dateTime``, ``xs:hexBinary``...), plus
enumerations for enum-like types.

Best practice: each conversion is a small pure function chosen through a
dispatch table, instead of one long ``if``/``elif`` chain. Adding support for a
new built-in type means adding one function and one table entry.
"""

from __future__ import annotations

import base64
import math
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any

from .decoder import EnumValue
from .naming import match_enum_value, match_name

__all__ = [
    "SimpleTypeInfo",
    "ValueConversionError",
    "apply_numeric_transform",
    "format_datetime",
    "format_duration",
    "format_value",
    "wrap_value",
]

#: Multipliers that turn an epoch number into seconds.
EPOCH_UNITS: dict[str, float] = {"s": 1.0, "ms": 1e-3, "us": 1e-6, "ns": 1e-9}

_INTEGER_TYPES = frozenset(
    {
        "byte",
        "short",
        "int",
        "long",
        "integer",
        "unsignedByte",
        "unsignedShort",
        "unsignedInt",
        "unsignedLong",
        "positiveInteger",
        "nonNegativeInteger",
        "negativeInteger",
        "nonPositiveInteger",
    }
)
_FLOAT_TYPES = frozenset({"float", "double", "decimal"})
_STRING_TYPES = frozenset(
    {"string", "normalizedString", "token", "anyURI", "NMTOKEN", "Name", "NCName", "ID", "IDREF", "language"}
)


class ValueConversionError(ValueError):
    """Raised when a value cannot be represented in the target XSD type."""


@dataclass(frozen=True, slots=True)
class SimpleTypeInfo:
    """What :func:`format_value` needs to know about the target type.

    Attributes:
        builtin: The built-in base type without prefix (``"double"``).
        enumerations: Allowed values, if the type is an enumeration.
        type_name: The schema type name, for error messages.
    """

    builtin: str
    enumerations: tuple[str, ...] = ()
    type_name: str = ""


@dataclass(frozen=True, slots=True)
class FormatOptions:
    """Knobs that change how values are rendered.

    Attributes:
        epoch_unit: Unit for numeric timestamps (``s``, ``ms``, ``us``, ``ns``).
        scale: Multiply numeric values by this factor (e.g. degrees->radians).
        offset: Then add this offset.
        wrap: Then fold the result into ``[low, high)`` (e.g. angles into
            [-pi, pi)). Applied last so it sees the final unit.
        enum_aliases: Explicit protobuf-enum-name -> XSD-value overrides.
    """

    epoch_unit: str = "s"
    scale: float | None = None
    offset: float | None = None
    wrap: tuple[float, float] | None = None
    enum_aliases: Mapping[str, str] | None = None


def format_value(value: Any, target: SimpleTypeInfo, options: FormatOptions | None = None) -> str:
    """Convert ``value`` to the lexical form required by ``target``.

    Args:
        value: A decoded value: Python scalar, :class:`EnumValue`,
            ``datetime``, ``timedelta`` or ``bytes``.
        target: The XSD type description.
        options: Rendering options; defaults are used when omitted.

    Returns:
        The text to place in the XML element.

    Raises:
        ValueConversionError: If the value does not fit the type.
    """
    opts = options or FormatOptions()
    value = apply_numeric_transform(value, opts)
    if target.enumerations:
        return _format_enumeration(value, target, opts)
    formatter = _FORMATTERS.get(target.builtin)
    if formatter is None:
        if target.builtin in _INTEGER_TYPES:
            formatter = _format_integer
        elif target.builtin in _FLOAT_TYPES:
            formatter = _format_float
        elif target.builtin in _STRING_TYPES:
            formatter = _format_string
        else:
            msg = f"unsupported XSD built-in type xs:{target.builtin} ({target.type_name})"
            raise ValueConversionError(msg)
    return formatter(value, target, opts)


# ---------------------------------------------------------------- helpers


def apply_numeric_transform(value: Any, opts: FormatOptions) -> Any:
    """Apply ``scale``/``offset``/``wrap`` to plain numbers (never to bools or enums)."""
    if (opts.scale is None and opts.offset is None and opts.wrap is None) or isinstance(value, bool):
        return value
    if not isinstance(value, int | float):
        return value
    result = float(value)
    if opts.scale is not None:
        result *= opts.scale
    if opts.offset is not None:
        result += opts.offset
    if opts.wrap is not None:
        result = wrap_value(result, *opts.wrap)
    return result


def wrap_value(value: float, low: float, high: float) -> float:
    """Fold ``value`` into the half-open range ``[low, high)``.

    Python's ``%`` already returns a result with the sign of the divisor, so
    ``(value - low) % span`` is always in ``[0, span)`` even for negative
    input; no extra branch is needed. NaN and infinities are returned
    unchanged, because there is no meaningful place to fold them to.

    Example: ``wrap_value(-7.0, -math.pi, math.pi)`` is about -0.7168
    (-7 rad is a little over one full turn clockwise).
    """
    if not math.isfinite(value):
        return value
    span = high - low
    result = low + (value - low) % span
    # Floating-point rounding can land exactly on `high` for values just
    # below `low`; keep the half-open contract.
    return low if result >= high else result


def _format_enumeration(value: Any, target: SimpleTypeInfo, opts: FormatOptions) -> str:
    """Map a protobuf enum (or string) onto one of the allowed XSD values."""
    if isinstance(value, EnumValue):
        found = match_enum_value(value.name, value.enum_name, target.enumerations, opts.enum_aliases)
        if found is None:
            msg = f"enum value {value.name} has no counterpart in {target.type_name} {list(target.enumerations)[:8]}..."
            raise ValueConversionError(msg)
        return found
    if isinstance(value, str):
        if opts.enum_aliases and value in opts.enum_aliases:
            value = opts.enum_aliases[value]
        found = match_name(value, target.enumerations)
        if found is None:
            msg = f"{value!r} is not an allowed value of {target.type_name}"
            raise ValueConversionError(msg)
        return found
    if isinstance(value, bool):
        found = match_name("true" if value else "false", target.enumerations)
        if found is not None:
            return found
    msg = f"cannot map {value!r} onto enumeration {target.type_name}"
    raise ValueConversionError(msg)


def _format_boolean(value: Any, target: SimpleTypeInfo, _opts: FormatOptions) -> str:
    """xs:boolean accepts ``true``/``false`` (and ``1``/``0``; we emit words)."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int) and value in (0, 1):
        return "true" if value else "false"
    if isinstance(value, str) and value.lower() in {"true", "false", "1", "0"}:
        return "true" if value.lower() in {"true", "1"} else "false"
    if isinstance(value, EnumValue):
        return "true" if value.number else "false"
    msg = f"cannot convert {value!r} to xs:boolean ({target.type_name})"
    raise ValueConversionError(msg)


def _format_integer(value: Any, target: SimpleTypeInfo, _opts: FormatOptions) -> str:
    """Integers must not lose precision: 2.0 is fine, 2.5 is an error."""
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, EnumValue):
        return str(value.number)
    if isinstance(value, float):
        if not value.is_integer():
            msg = f"{value!r} is not an integer ({target.type_name})"
            raise ValueConversionError(msg)
        return str(int(value))
    try:
        return str(int(value))
    except (TypeError, ValueError) as exc:
        msg = f"cannot convert {value!r} to xs:{target.builtin} ({target.type_name})"
        raise ValueConversionError(msg) from exc


def _format_float(value: Any, target: SimpleTypeInfo, _opts: FormatOptions) -> str:
    """Use Python's shortest round-trip ``repr`` and XSD spellings of specials."""
    if isinstance(value, bool) or not isinstance(value, int | float | str):
        msg = f"cannot convert {value!r} to xs:{target.builtin} ({target.type_name})"
        raise ValueConversionError(msg)
    try:
        number = float(value)
    except ValueError as exc:
        msg = f"cannot convert {value!r} to xs:{target.builtin} ({target.type_name})"
        raise ValueConversionError(msg) from exc
    if math.isnan(number):
        if target.builtin == "decimal":
            msg = "NaN is not allowed in xs:decimal"
            raise ValueConversionError(msg)
        return "NaN"
    if math.isinf(number):
        if target.builtin == "decimal":
            msg = "infinity is not allowed in xs:decimal"
            raise ValueConversionError(msg)
        return "INF" if number > 0 else "-INF"
    if isinstance(value, int) and not isinstance(value, bool):
        return str(value)
    text = repr(number)
    if target.builtin == "decimal" and ("e" in text or "E" in text):
        text = f"{number:f}"  # xs:decimal has no exponent notation.
    return text


def _format_string(value: Any, _target: SimpleTypeInfo, _opts: FormatOptions) -> str:
    """Strings: enums use their name, bytes are decoded as UTF-8."""
    if isinstance(value, EnumValue):
        return value.name
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, datetime):
        return format_datetime(value)
    return str(value)


def _format_hex_binary(value: Any, target: SimpleTypeInfo, _opts: FormatOptions) -> str:
    """xs:hexBinary. UCI UUIDs are 16-byte hexBinary, so accept UUID strings too."""
    if isinstance(value, bytes):
        return value.hex().upper()
    if isinstance(value, str):
        cleaned = value.replace("-", "").replace("{", "").replace("}", "").strip()
        try:
            bytes.fromhex(cleaned)
        except ValueError as exc:
            msg = f"{value!r} is not hexadecimal ({target.type_name})"
            raise ValueConversionError(msg) from exc
        return cleaned.upper()
    msg = f"cannot convert {value!r} to xs:hexBinary ({target.type_name})"
    raise ValueConversionError(msg)


def _format_base64_binary(value: Any, target: SimpleTypeInfo, _opts: FormatOptions) -> str:
    """xs:base64Binary from bytes (strings are assumed to be base64 already)."""
    if isinstance(value, bytes):
        return base64.b64encode(value).decode("ascii")
    if isinstance(value, str):
        return value
    msg = f"cannot convert {value!r} to xs:base64Binary ({target.type_name})"
    raise ValueConversionError(msg)


def format_datetime(value: datetime) -> str:
    """Render an ``xs:dateTime`` in UTC with a ``Z`` suffix (UCI requires ``.+Z``).

    Naive datetimes are assumed to already be UTC. Microseconds are kept only
    when non-zero, trailing zeros removed.
    """
    utc = value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)
    text = utc.strftime("%Y-%m-%dT%H:%M:%S")
    if utc.microsecond:
        text += f".{utc.microsecond:06d}".rstrip("0")
    return text + "Z"


def _format_datetime(value: Any, target: SimpleTypeInfo, opts: FormatOptions) -> str:
    """xs:dateTime from datetime, epoch numbers (see ``epoch_unit``) or strings."""
    if isinstance(value, datetime):
        return format_datetime(value)
    if isinstance(value, int | float) and not isinstance(value, bool):
        unit = EPOCH_UNITS.get(opts.epoch_unit)
        if unit is None:
            msg = f"unknown epoch unit {opts.epoch_unit!r}; use one of {sorted(EPOCH_UNITS)}"
            raise ValueConversionError(msg)
        return format_datetime(datetime.fromtimestamp(value * unit, tz=UTC))
    if isinstance(value, str):
        return value
    msg = f"cannot convert {value!r} to xs:dateTime ({target.type_name})"
    raise ValueConversionError(msg)


def _format_date(value: Any, target: SimpleTypeInfo, _opts: FormatOptions) -> str:
    """xs:date from date/datetime or strings."""
    if isinstance(value, datetime):
        return value.astimezone(UTC).date().isoformat() if value.tzinfo else value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, str):
        return value
    msg = f"cannot convert {value!r} to xs:date ({target.type_name})"
    raise ValueConversionError(msg)


def format_duration(value: timedelta) -> str:
    """Render a ``timedelta`` as an ``xs:duration`` such as ``PT1.5S`` or ``-P1DT2H``."""
    total_us = (value.days * 86_400 + value.seconds) * 1_000_000 + value.microseconds
    sign = "-" if total_us < 0 else ""
    total_us = abs(total_us)
    days, rem = divmod(total_us, 86_400 * 1_000_000)
    hours, rem = divmod(rem, 3_600 * 1_000_000)
    minutes, rem = divmod(rem, 60 * 1_000_000)
    seconds, micros = divmod(rem, 1_000_000)
    parts = [f"{sign}P"]
    if days:
        parts.append(f"{days}D")
    time_parts = ""
    if hours:
        time_parts += f"{hours}H"
    if minutes:
        time_parts += f"{minutes}M"
    if seconds or micros or not (days or hours or minutes):
        sec_text = f"{seconds}.{micros:06d}".rstrip("0") if micros else str(seconds)
        time_parts += f"{sec_text}S"
    if time_parts:
        parts.append("T" + time_parts)
    return "".join(parts)


def _format_duration(value: Any, target: SimpleTypeInfo, _opts: FormatOptions) -> str:
    """xs:duration from timedelta, a number of seconds, or a string."""
    if isinstance(value, timedelta):
        return format_duration(value)
    if isinstance(value, int | float) and not isinstance(value, bool):
        return format_duration(timedelta(seconds=value))
    if isinstance(value, str):
        return value
    msg = f"cannot convert {value!r} to xs:duration ({target.type_name})"
    raise ValueConversionError(msg)


#: Dispatch table: built-in type -> formatter. Integer/float/string families
#: are handled by set membership in :func:`format_value`.
_FORMATTERS: dict[str, Callable[[Any, SimpleTypeInfo, FormatOptions], str]] = {
    "boolean": _format_boolean,
    "hexBinary": _format_hex_binary,
    "base64Binary": _format_base64_binary,
    "dateTime": _format_datetime,
    "date": _format_date,
    "duration": _format_duration,
}
