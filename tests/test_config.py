"""Tests for pbtrans.config."""

from __future__ import annotations

import math
from pathlib import Path

import pytest

from pbtrans.config import (
    ConfigError,
    KafkaSettings,
    LinkColumn,
    LinkSource,
    Transform,
    config_from_dict,
    load_config,
    merge_dicts,
)


class TestMergeDicts:
    def test_recursive_override(self) -> None:
        base = {"a": 1, "t": {"x": 1, "y": 2}}
        override = {"t": {"y": 3, "z": 4}, "b": 2}
        assert merge_dicts(base, override) == {"a": 1, "b": 2, "t": {"x": 1, "y": 3, "z": 4}}

    def test_inputs_not_mutated(self) -> None:
        base = {"t": {"x": 1}}
        merge_dicts(base, {"t": {"x": 2}})
        assert base == {"t": {"x": 1}}

    def test_non_dict_replaces_dict(self) -> None:
        assert merge_dicts({"t": {"x": 1}}, {"t": 5}) == {"t": 5}


class TestLoadConfig:
    def test_builtin_defaults(self) -> None:
        config = load_config()
        assert config.mapping_for("PositionReportDetailed").uci == "PositionReportDetailed"
        assert config.mapping_for("LinkMeasurements").uci == "CommTerminalActivity"
        assert config.defaults["MessageHeader/Mode"] == "LIVE"
        assert config.conversion.passthrough is True

    def test_user_file_merged(self, tmp_path: Path) -> None:
        path = tmp_path / "c.toml"
        path.write_text(
            '[envelope]\nmessage = "pkg.Envelope"\npayload_field = "payload"\n'
            '[messages.LinkMeasurements]\nuci = "GatewayActivity"\n'
            '[defaults]\n"MessageHeader/Mode" = "SIMULATION"\n'
            "[conversion]\nstrict = true\n"
        )
        config = load_config(path)
        assert config.envelope_message == "pkg.Envelope"
        assert config.payload_field == "payload"
        assert config.mapping_for("LinkMeasurements").uci == "GatewayActivity"
        assert config.mapping_for("PositionReportDetailed") is not None  # default kept
        assert config.defaults["MessageHeader/Mode"] == "SIMULATION"
        assert config.defaults["SecurityInformation/Classification"] == "U"
        assert config.conversion.strict is True

    def test_without_defaults(self, tmp_path: Path) -> None:
        path = tmp_path / "c.toml"
        path.write_text("")
        config = load_config(path, use_defaults=False)
        assert config.messages == {}

    def test_invalid_toml(self, tmp_path: Path) -> None:
        path = tmp_path / "c.toml"
        path.write_text("[[[")
        with pytest.raises(ConfigError, match="invalid TOML"):
            load_config(path)

    def test_missing_file(self, tmp_path: Path) -> None:
        with pytest.raises(FileNotFoundError):
            load_config(tmp_path / "missing.toml")


class TestConfigFromDict:
    def test_full_message_mapping(self) -> None:
        config = config_from_dict(
            {
                "messages": {
                    "pkg.Pos": {
                        "uci": "PositionReport",
                        "fields": {"A/B": "b"},
                        "defaults": {"A/C": 1},
                        "transforms": {"A/D": {"scale": 2, "offset": "1.5"}, "A/E": {"offset": 3}},
                        "enums": {"X": "Y"},
                    }
                },
                "aliases": {"Speed": "spd"},
                "enums": {"G": "H"},
                "conversion": {"epoch_unit": "ms", "passthrough": False, "pretty": False, "salvage": True},
            }
        )
        mapping = config.mapping_for("pkg.Pos")
        assert mapping.fields == {"A/B": "b"}
        assert mapping.defaults == {"A/C": 1}
        assert mapping.transforms == {"A/D": Transform(2.0, 1.5), "A/E": Transform(None, 3.0)}
        assert mapping.enums == {"X": "Y"}
        assert config.aliases == {"Speed": "spd"}
        assert config.enums == {"G": "H"}
        assert config.conversion.epoch_unit == "ms"
        assert config.conversion.passthrough is False
        assert config.conversion.pretty is False
        assert config.conversion.salvage is True

    @pytest.mark.parametrize(
        ("wrap", "expected"),
        [
            ("pi", (-math.pi, math.pi)),
            ("2pi", (0.0, 2 * math.pi)),
            ("180", (-180.0, 180.0)),
            ("360", (0.0, 360.0)),
            ([-1, 1.5], (-1.0, 1.5)),
        ],
    )
    def test_wrap_option(self, wrap: object, expected: tuple[float, float]) -> None:
        config = config_from_dict({"messages": {"M": {"uci": "U", "transforms": {"p": {"wrap": wrap}}}}})
        assert config.mapping_for("M").transforms["p"] == Transform(None, None, expected)

    @pytest.mark.parametrize(
        ("data", "message"),
        [
            ({"bogus": {}}, "unknown configuration section"),
            ({"conversion": {"colour": 1}}, "unknown conversion option"),
            ({"messages": {"M": {}}}, "must be a table with a 'uci' key"),
            ({"messages": {"M": "x"}}, "must be a table with a 'uci' key"),
            ({"aliases": {"a": 1}}, "aliases must be a table of strings"),
            ({"aliases": []}, "aliases must be a table of strings"),
            ({"defaults": []}, "defaults must be a table"),
            ({"messages": {"M": {"uci": "U", "transforms": []}}}, "transforms must be a table"),
            ({"messages": {"M": {"uci": "U", "transforms": {"p": {"factor": 2}}}}}, "'scale', 'offset' and/or 'wrap'"),
            ({"messages": {"M": {"uci": "U", "transforms": {"p": {}}}}}, "'scale', 'offset' and/or 'wrap'"),
            ({"messages": {"M": {"uci": "U", "transforms": {"p": {"wrap": "tau"}}}}}, "unknown range 'tau'"),
            ({"messages": {"M": {"uci": "U", "transforms": {"p": {"wrap": [1]}}}}}, r"\[low, high\] pair"),
            ({"messages": {"M": {"uci": "U", "transforms": {"p": {"wrap": [True, 2]}}}}}, r"\[low, high\] pair"),
            ({"messages": {"M": {"uci": "U", "transforms": {"p": {"wrap": 3}}}}}, r"\[low, high\] pair"),
            ({"messages": {"M": {"uci": "U", "transforms": {"p": {"wrap": [2, 1]}}}}}, "must be less than"),
            ({"messages": {"M": {"uci": "U", "transforms": {"p": {"scale": "big"}}}}}, "must be numbers"),
        ],
    )
    def test_validation(self, data: dict[str, object], message: str) -> None:
        with pytest.raises(ConfigError, match=message):
            config_from_dict(data)


class TestMappingFor:
    def test_lookup_variants(self) -> None:
        config = config_from_dict({"messages": {"LinkMeasurements": {"uci": "X"}}})
        assert config.mapping_for("LinkMeasurements") is not None
        assert config.mapping_for("pkg.v1.LinkMeasurements") is not None
        assert config.mapping_for("link_measurements") is not None
        assert config.mapping_for("Other") is None

    def test_full_name_key(self) -> None:
        config = config_from_dict({"messages": {"pkg.LinkMeasurements": {"uci": "X"}}})
        assert config.mapping_for("pkg.LinkMeasurements") is not None


class TestKafkaSettings:
    def test_defaults(self) -> None:
        assert config_from_dict({}).kafka == KafkaSettings()
        assert KafkaSettings().topic == "{message}"

    def test_full(self) -> None:
        config = config_from_dict(
            {
                "kafka": {
                    "bootstrap_servers": "a:1,b:2",
                    "topic": "feed.{proto}.{message}",
                    "topics": {"PositionReport": "positions"},
                    "skip": ["LinkMeasurements"],
                    "key": "none",
                    "client": {"security.protocol": "SSL", "linger.ms": 5, "enable.idempotence": True},
                }
            }
        )
        assert config.kafka == KafkaSettings(
            bootstrap_servers="a:1,b:2",
            topic="feed.{proto}.{message}",
            topics={"PositionReport": "positions"},
            skip=frozenset({"LinkMeasurements"}),
            key="none",
            client={"security.protocol": "SSL", "linger.ms": "5", "enable.idempotence": "true"},
        )

    @pytest.mark.parametrize(
        ("kafka", "message"),
        [
            ([], "kafka must be a table"),
            ({"brokers": "x"}, "unknown kafka option"),
            ({"topic": "uci.{mesage}"}, "unknown placeholder"),
            ({"topic": "uci.{message"}, "kafka.topic"),
            ({"key": "uuid"}, "kafka.key must be one of"),
            ({"client": {"a": [1]}}, "kafka.client must be a table"),
            ({"client": "x"}, "kafka.client must be a table"),
            ({"topics": {"A": 1}}, "kafka.topics"),
            ({"skip": "LinkMeasurements"}, "kafka.skip must be a list"),
        ],
    )
    def test_validation(self, kafka: object, message: str) -> None:
        with pytest.raises(ConfigError, match=message):
            config_from_dict({"kafka": kafka})


class TestLinkSources:
    def test_parse(self) -> None:
        config = config_from_dict(
            {
                "links": [
                    {
                        "message": "Status",
                        "items": "body.entries",
                        "key": "peer.label",
                        "columns": {
                            "Quality": "quality",
                            "Bearing": {"path": "bearing", "scale": 2, "wrap": "180", "format": ".1f"},
                            "Plain": {"path": "p"},
                        },
                    },
                    {"message": "Other", "key": "id"},
                ]
            }
        )
        status, other = config.links
        assert status == LinkSource(
            "Status",
            "body.entries",
            "peer.label",
            {
                "Quality": LinkColumn("quality"),
                "Bearing": LinkColumn("bearing", Transform(2.0, None, (-180.0, 180.0)), ".1f"),
                "Plain": LinkColumn("p"),
            },
        )
        assert other == LinkSource("Other", "", "id", {})

    @pytest.mark.parametrize(
        ("links", "message"),
        [
            ({}, "links must be an array"),
            ([{"key": "k"}], "must be a table with 'message' and 'key'"),
            (["x"], "must be a table with 'message' and 'key'"),
            ([{"message": "M", "key": "k", "colour": 1}], "unknown option"),
            ([{"message": "M", "key": "k", "columns": []}], "columns must be a table"),
            ([{"message": "M", "key": "k", "columns": {"A": 1}}], "must be a field path or a table"),
            ([{"message": "M", "key": "k", "columns": {"A": {"path": "a", "unit": "deg"}}}], "unknown option"),
            ([{"message": "M", "key": "k", "columns": {"A": {"path": "a", "format": "zz"}}}], "format 'zz'"),
            ([{"message": "M", "key": "k", "columns": {"A": {"path": "a", "wrap": "tau"}}}], "unknown range"),
        ],
    )
    def test_validation(self, links: object, message: str) -> None:
        with pytest.raises(ConfigError, match=message):
            config_from_dict({"links": links})


def test_feed_example_config_loads() -> None:
    """examples/feed.toml stays valid and zero-fills every required KinematicsError term."""
    from pathlib import Path

    from pbtrans.config import load_config

    config = load_config(Path(__file__).parent.parent / "examples" / "feed.toml")
    prd = config.mapping_for("PositionReportDetailed")
    assert prd is not None
    zeros = {path: value for path, value in prd.defaults.items() if "/KinematicsError/" in path}
    assert len(zeros) == 10
    assert set(zeros.values()) == {0.0}
    assert config.conversion.salvage is True
    assert "LinkMeasurements" in config.kafka.skip
    assert [source.message for source in config.links] == ["SubsystemStatus", "LinkMeasurements"]
