"""Tests for pbtrans.naming."""

from __future__ import annotations

import pytest

from pbtrans.naming import (
    canonical_key,
    enum_value_candidates,
    match_enum_value,
    match_name,
    split_words,
)


class TestCanonicalKey:
    @pytest.mark.parametrize("name", ["system_id", "SystemID", "systemId", "SYSTEM-ID", "System ID", "system__id"])
    def test_styles_collapse_to_same_key(self, name: str) -> None:
        assert canonical_key(name) == "systemid"

    def test_empty(self) -> None:
        assert canonical_key("") == ""

    def test_digits_kept(self) -> None:
        assert canonical_key("Point4D_Type") == "point4dtype"


class TestSplitWords:
    @pytest.mark.parametrize(
        ("name", "words"),
        [
            ("MA_PositionReportDetailed", ["ma", "position", "report", "detailed"]),
            ("SystemIDType", ["system", "id", "type"]),
            ("position_report_data", ["position", "report", "data"]),
            ("camelCase", ["camel", "case"]),
            ("NAVIGATION_STATE_GPS", ["navigation", "state", "gps"]),
            ("", []),
            ("__", []),
        ],
    )
    def test_split(self, name: str, words: list[str]) -> None:
        assert split_words(name) == words


class TestMatchName:
    def test_exact_wins_over_canonical(self) -> None:
        assert match_name("Speed", ["speed", "Speed"]) == "Speed"

    def test_canonical_match(self) -> None:
        assert match_name("SignalToNoiseRatio", ["snr", "signal_to_noise_ratio"]) == "signal_to_noise_ratio"

    def test_alias_wins(self) -> None:
        assert (
            match_name("SignalToNoiseRatio", ["snr", "signal_to_noise_ratio"], {"SignalToNoiseRatio": "snr"}) == "snr"
        )

    def test_alias_to_missing_candidate_falls_back(self) -> None:
        assert match_name("Speed", ["speed"], {"Speed": "nope"}) == "speed"

    def test_no_match(self) -> None:
        assert match_name("Altitude", ["latitude"]) is None

    def test_accepts_generator(self) -> None:
        assert match_name("UUID", (n for n in ["uuid"])) == "uuid"


class TestEnumValueCandidates:
    def test_strips_type_prefix(self) -> None:
        assert enum_value_candidates("NAVIGATION_STATE_GPS", "NavigationState") == ["NAVIGATION_STATE_GPS", "GPS"]

    def test_strips_prefix_without_enum_suffix(self) -> None:
        assert enum_value_candidates("SYSTEM_SOURCE_ACTUAL", "SystemSourceEnum") == [
            "SYSTEM_SOURCE_ACTUAL",
            "ACTUAL",
        ]

    def test_no_prefix(self) -> None:
        assert enum_value_candidates("LIVE", "Mode") == ["LIVE"]

    def test_value_equal_to_prefix_not_emptied(self) -> None:
        assert enum_value_candidates("MODE", "Mode") == ["MODE"]


class TestMatchEnumValue:
    def test_prefixed_value(self) -> None:
        assert (
            match_enum_value("NAVIGATION_STATE_FREE_INERTIAL", "NavigationState", ["GPS", "FREE_INERTIAL"])
            == "FREE_INERTIAL"
        )

    def test_alias(self) -> None:
        assert match_enum_value("X", "E", ["GPS"], {"X": "GPS"}) == "GPS"

    def test_alias_to_invalid_value(self) -> None:
        assert match_enum_value("X", "E", ["GPS"], {"X": "NOPE"}) is None

    def test_no_match(self) -> None:
        assert match_enum_value("NAVIGATION_STATE_UNSPECIFIED", "NavigationState", ["GPS"]) is None
