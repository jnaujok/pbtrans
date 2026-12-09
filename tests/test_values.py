"""Tests for pbtrans.values."""

from __future__ import annotations

import math
from datetime import UTC, date, datetime, timedelta, timezone

import pytest

from pbtrans.decoder import EnumValue
from pbtrans.values import (
    FormatOptions,
    SimpleTypeInfo,
    ValueConversionError,
    format_datetime,
    format_duration,
    format_value,
    wrap_value,
)


def fmt(value: object, builtin: str, enumerations: tuple[str, ...] = (), **options: object) -> str:
    return format_value(value, SimpleTypeInfo(builtin, enumerations, "T"), FormatOptions(**options))  # type: ignore[arg-type]


class TestBoolean:
    @pytest.mark.parametrize(
        ("value", "expected"),
        [
            (True, "true"),
            (False, "false"),
            (1, "true"),
            (0, "false"),
            ("TRUE", "true"),
            ("0", "false"),
            (EnumValue("X", 1, "E"), "true"),
            (EnumValue("X", 0, "E"), "false"),
        ],
    )
    def test_values(self, value: object, expected: str) -> None:
        assert fmt(value, "boolean") == expected

    @pytest.mark.parametrize("value", [2, "yes", 1.5])
    def test_invalid(self, value: object) -> None:
        with pytest.raises(ValueConversionError, match="xs:boolean"):
            fmt(value, "boolean")


class TestIntegers:
    @pytest.mark.parametrize(
        ("value", "expected"),
        [(5, "5"), (-3, "-3"), (2.0, "2"), ("7", "7"), (True, "1"), (False, "0"), (EnumValue("X", 4, "E"), "4")],
    )
    def test_values(self, value: object, expected: str) -> None:
        assert fmt(value, "unsignedInt") == expected

    def test_fraction_rejected(self) -> None:
        with pytest.raises(ValueConversionError, match="not an integer"):
            fmt(2.5, "int")

    def test_garbage_rejected(self) -> None:
        with pytest.raises(ValueConversionError, match="xs:long"):
            fmt("abc", "long")


class TestFloats:
    @pytest.mark.parametrize(
        ("value", "expected"),
        [
            (0.1, "0.1"),
            (3, "3"),
            (1e300, "1e+300"),
            ("2.5", "2.5"),
            (math.inf, "INF"),
            (-math.inf, "-INF"),
            (math.nan, "NaN"),
        ],
    )
    def test_double(self, value: object, expected: str) -> None:
        assert fmt(value, "double") == expected

    def test_decimal_has_no_exponent(self) -> None:
        assert fmt(1e-7, "decimal") == "0.000000"

    @pytest.mark.parametrize("value", [math.nan, math.inf])
    def test_decimal_rejects_specials(self, value: float) -> None:
        with pytest.raises(ValueConversionError, match="xs:decimal"):
            fmt(value, "decimal")

    @pytest.mark.parametrize("value", [True, b"1", "abc"])
    def test_invalid(self, value: object) -> None:
        with pytest.raises(ValueConversionError, match="xs:float"):
            fmt(value, "float")


class TestStrings:
    @pytest.mark.parametrize(
        ("value", "expected"),
        [
            ("x", "x"),
            (5, "5"),
            (b"caf\xc3\xa9", "café"),
            (True, "true"),
            (EnumValue("NAME", 1, "E"), "NAME"),
            (datetime(2026, 1, 1, tzinfo=UTC), "2026-01-01T00:00:00Z"),
        ],
    )
    def test_values(self, value: object, expected: str) -> None:
        assert fmt(value, "string") == expected

    def test_token_family(self) -> None:
        assert fmt("x", "token") == "x"


class TestEnumerations:
    VALUES = ("LIVE", "SIMULATION", "true")

    def test_enum_value(self) -> None:
        assert fmt(EnumValue("MODE_SIMULATION", 2, "Mode"), "string", self.VALUES) == "SIMULATION"

    def test_enum_alias(self) -> None:
        assert fmt(EnumValue("MODE_X", 3, "Mode"), "string", self.VALUES, enum_aliases={"MODE_X": "LIVE"}) == "LIVE"

    def test_enum_no_match(self) -> None:
        with pytest.raises(ValueConversionError, match="no counterpart"):
            fmt(EnumValue("MODE_X", 3, "Mode"), "string", self.VALUES)

    def test_string_tolerant(self) -> None:
        assert fmt("simulation", "string", self.VALUES) == "SIMULATION"

    def test_string_alias(self) -> None:
        assert fmt("sim", "string", self.VALUES, enum_aliases={"sim": "SIMULATION"}) == "SIMULATION"

    def test_string_invalid(self) -> None:
        with pytest.raises(ValueConversionError, match="not an allowed value"):
            fmt("nope", "string", self.VALUES)

    def test_bool_against_enumeration(self) -> None:
        assert fmt(True, "string", self.VALUES) == "true"

    def test_other_types_rejected(self) -> None:
        with pytest.raises(ValueConversionError, match="cannot map"):
            fmt(3, "string", self.VALUES)


class TestBinary:
    def test_hex_from_bytes(self) -> None:
        assert fmt(b"\x01\xab", "hexBinary") == "01AB"

    def test_hex_from_uuid_string(self) -> None:
        assert fmt("{0f8fad5b-d9cb-469f-a165-70867728950e}", "hexBinary") == "0F8FAD5BD9CB469FA16570867728950E"

    def test_hex_invalid(self) -> None:
        with pytest.raises(ValueConversionError, match="not hexadecimal"):
            fmt("xyz", "hexBinary")

    def test_hex_wrong_type(self) -> None:
        with pytest.raises(ValueConversionError, match="xs:hexBinary"):
            fmt(5, "hexBinary")

    def test_base64(self) -> None:
        assert fmt(b"hi", "base64Binary") == "aGk="
        assert fmt("aGk=", "base64Binary") == "aGk="

    def test_base64_wrong_type(self) -> None:
        with pytest.raises(ValueConversionError, match="base64Binary"):
            fmt(5, "base64Binary")


class TestDates:
    def test_format_datetime_utc(self) -> None:
        assert format_datetime(datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)) == "2026-01-02T03:04:05Z"

    def test_format_datetime_converts_offset(self) -> None:
        value = datetime(2026, 1, 2, 5, 4, 5, 120000, tzinfo=timezone(timedelta(hours=2)))
        assert format_datetime(value) == "2026-01-02T03:04:05.12Z"

    def test_format_datetime_naive_is_utc(self) -> None:
        assert format_datetime(datetime(2026, 1, 2)) == "2026-01-02T00:00:00Z"

    @pytest.mark.parametrize(
        ("value", "unit", "expected"),
        [
            (0, "s", "1970-01-01T00:00:00Z"),
            (1500, "ms", "1970-01-01T00:00:01.5Z"),
            (2_000_000, "us", "1970-01-01T00:00:02Z"),
            (3_000_000_000, "ns", "1970-01-01T00:00:03Z"),
        ],
    )
    def test_epoch_numbers(self, value: int, unit: str, expected: str) -> None:
        assert fmt(value, "dateTime", epoch_unit=unit) == expected

    def test_epoch_unknown_unit(self) -> None:
        with pytest.raises(ValueConversionError, match="unknown epoch unit"):
            fmt(1, "dateTime", epoch_unit="days")

    def test_datetime_string_passthrough(self) -> None:
        assert fmt("2026-01-01T00:00:00Z", "dateTime") == "2026-01-01T00:00:00Z"

    def test_datetime_wrong_type(self) -> None:
        with pytest.raises(ValueConversionError, match="xs:dateTime"):
            fmt(True, "dateTime")

    @pytest.mark.parametrize(
        ("value", "expected"),
        [
            (date(2026, 3, 4), "2026-03-04"),
            (datetime(2026, 3, 4, 23, tzinfo=timezone(timedelta(hours=-2))), "2026-03-05"),
            (datetime(2026, 3, 4, 23), "2026-03-04"),
            ("2026-03-04", "2026-03-04"),
        ],
    )
    def test_date(self, value: object, expected: str) -> None:
        assert fmt(value, "date") == expected

    def test_date_wrong_type(self) -> None:
        with pytest.raises(ValueConversionError, match="xs:date"):
            fmt(5, "date")


class TestDurations:
    @pytest.mark.parametrize(
        ("value", "expected"),
        [
            (timedelta(0), "PT0S"),
            (timedelta(seconds=1.5), "PT1.5S"),
            (timedelta(days=1, hours=2), "P1DT2H"),
            (timedelta(minutes=3, seconds=4), "PT3M4S"),
            (timedelta(seconds=-90), "-PT1M30S"),
            (timedelta(days=2), "P2D"),
        ],
    )
    def test_format_duration(self, value: timedelta, expected: str) -> None:
        assert format_duration(value) == expected

    def test_from_number_and_string(self) -> None:
        assert fmt(0.12, "duration") == "PT0.12S"
        assert fmt("PT1S", "duration") == "PT1S"
        assert fmt(timedelta(seconds=2), "duration") == "PT2S"

    def test_wrong_type(self) -> None:
        with pytest.raises(ValueConversionError, match="xs:duration"):
            fmt(True, "duration")


class TestTransformsAndDispatch:
    def test_scale_and_offset(self) -> None:
        assert fmt(180, "double", scale=math.pi / 180) == repr(math.pi)
        assert fmt(10, "double", offset=-273.15) == repr(10 - 273.15)

    def test_wrap_runs_after_scale(self) -> None:
        # -370 degrees -> radians -> folded into [-pi, pi) is -10 degrees.
        value = float(fmt(-370, "double", scale=math.pi / 180, wrap=(-math.pi, math.pi)))
        assert value == pytest.approx(math.radians(-10))

    def test_wrap_alone_is_a_transform(self) -> None:
        assert fmt(370, "double", wrap=(0.0, 360.0)) == "10.0"

    def test_transform_skips_bools_and_strings(self) -> None:
        assert fmt(True, "boolean", scale=2.0) == "true"
        assert fmt("5", "string", scale=2.0) == "5"

    def test_unsupported_builtin(self) -> None:
        with pytest.raises(ValueConversionError, match="unsupported XSD built-in type xs:QName"):
            fmt("x", "QName")

    def test_default_options(self) -> None:
        assert format_value(1, SimpleTypeInfo("int")) == "1"


class TestWrapValue:
    @pytest.mark.parametrize(
        ("value", "low", "high", "expected"),
        [
            (-7.0, -math.pi, math.pi, -7.0 + 2 * math.pi),
            (0.5, -math.pi, math.pi, 0.5),
            (math.pi, -math.pi, math.pi, -math.pi),  # half-open: high folds to low
            (-math.pi, -math.pi, math.pi, -math.pi),
            (725.0, 0.0, 360.0, 5.0),
            (-10.0, 0.0, 360.0, 350.0),
            (-190.0, -180.0, 180.0, 170.0),
        ],
    )
    def test_folds_into_range(self, value: float, low: float, high: float, expected: float) -> None:
        assert wrap_value(value, low, high) == pytest.approx(expected)

    @pytest.mark.parametrize("value", [math.inf, -math.inf])
    def test_infinities_pass_through(self, value: float) -> None:
        assert wrap_value(value, 0.0, 1.0) == value

    def test_nan_passes_through(self) -> None:
        assert math.isnan(wrap_value(math.nan, 0.0, 1.0))

    def test_rounding_never_returns_high(self) -> None:
        # A value a hair below `low` can round to exactly `high`.
        assert wrap_value(-1e-17, 0.0, 1.0) == 0.0
