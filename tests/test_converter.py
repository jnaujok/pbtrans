"""Tests for pbtrans.converter.

Most tests build :class:`ProtoNode` trees by hand. That is the point of the
neutral tree: the converter can be exercised without any ``.proto`` file.
"""

from __future__ import annotations

import xml.etree.ElementTree as ET
from datetime import UTC, datetime, timedelta

import pytest

from pbtrans.config import MessageMapping, Transform
from pbtrans.converter import ConversionError, ConversionResult, Converter, _particle_label, _resolve_dotted
from pbtrans.decoder import EnumValue, ProtoField, ProtoNode
from pbtrans.xsd_index import Choice, ElementDecl, SchemaIndex, Sequence

from .conftest import FIXED_NOW, make_config

NS = "urn:test:uci"
UUID = "00112233445566778899aabbccddeeff"


def f(name: str, *values: object, kind: str | None = None, present: bool = True, repeated: bool = False) -> ProtoField:
    """Shorthand for a ProtoField; kind is inferred from the first value."""
    if kind is None:
        first = values[0] if values else None
        kind = "message" if isinstance(first, ProtoNode) else "enum" if isinstance(first, EnumValue) else "scalar"
    return ProtoField(name, name, kind, list(values), present, repeated=repeated)


def node(type_name: str, *fields: ProtoField) -> ProtoNode:
    return ProtoNode(type_name, list(fields))


def find(element: ET.Element, path: str) -> ET.Element | None:
    """Find a descendant by slash path of local names."""
    return element.find("/".join(f"{{{NS}}}{part}" for part in path.split("/")))


def text(element: ET.Element, path: str) -> str | None:
    found = find(element, path)
    return None if found is None else found.text


def position(**extra: ProtoField) -> ProtoNode:
    """A complete position payload with its data fields at the top (flatter than UCI)."""
    point = node("t.Point", f("latitude", 0.5), f("longitude", -1.25))
    data = node(
        "t.PositionData",
        f("system_id", UUID),
        f("state", EnumValue("NAVIGATION_STATE_GPS", 1, "NavigationState")),
        f("absolute_point", point),
        *extra.values(),
    )
    return node("t.PositionReport", f("position_report_data", data, repeated=True))


def header() -> ProtoNode:
    sid = node("t.Id", f("uuid", UUID), f("descriptive_label", "Demo"))
    hdr = node("t.Header", f("system_id", sid), f("timestamp", datetime(2026, 5, 6, tzinfo=UTC)))
    return node("t.Envelope", f("message_header", hdr))


class TestConvert:
    def test_full_message(self, converter: Converter) -> None:
        result = converter.convert(position(), context=[header()])
        root = result.element
        assert result.uci_name == "PositionReport"
        assert result.proto_name == "t.PositionReport"
        assert root.tag == f"{{{NS}}}PositionReport"
        assert text(root, "SecurityInformation/Classification") == "U"
        assert text(root, "SecurityInformation/OwnerProducer/GovernmentIdentifier") == "USA"
        assert text(root, "MessageHeader/SystemID/UUID") == UUID.upper()
        assert text(root, "MessageHeader/SystemID/DescriptiveLabel") == "Demo"
        assert text(root, "MessageHeader/Timestamp") == "2026-05-06T00:00:00Z"
        assert result.timestamp == "2026-05-06T00:00:00Z"
        assert text(root, "MessageHeader/SchemaVersion") == "001.0.TEST"
        assert text(root, "MessageData/PositionReportData/SystemID/UUID") == UUID.upper()
        assert text(root, "MessageData/PositionReportData/State") == "GPS"
        assert text(root, "MessageData/PositionReportData/Position/AbsolutePoint/Latitude") == "0.5"
        assert result.warnings == []
        assert result.unmapped == []

    def test_schema_order_is_followed(self, converter: Converter) -> None:
        root = converter.convert(position(), context=[header()]).element
        assert [child.tag.split("}")[1] for child in root] == ["SecurityInformation", "MessageHeader", "MessageData"]

    def test_missing_header_warns(self, converter: Converter) -> None:
        result = converter.convert(position())
        assert "MessageHeader/SystemID: required element missing" in result.warnings
        assert "MessageHeader/Timestamp: required value missing" in result.warnings
        assert result.timestamp is None

    def test_strict_mode_raises(self, mini_index: SchemaIndex) -> None:
        config = make_config(conversion={"strict": True})
        with pytest.raises(ConversionError, match="strict mode") as info:
            Converter(mini_index, config).convert(position())
        assert any("MessageHeader/SystemID" in w for w in info.value.warnings)

    def test_no_mapping(self, converter: Converter) -> None:
        with pytest.raises(ConversionError, match="no UCI mapping"):
            converter.convert(node("t.Unknown"))

    def test_explicit_mapping(self, converter: Converter) -> None:
        mapping = MessageMapping(proto="x", uci="position_report")
        assert converter.convert(position(), mapping, [header()]).uci_name == "PositionReport"

    def test_unmapped_fields_reported(self, converter: Converter) -> None:
        result = converter.convert(position(extra=f("mystery", 1)), context=[header()])
        assert result.unmapped == ["PositionReport.position_report_data.mystery"]


class TestSimpleValues:
    def test_optional_simple_and_repeated(self, converter: Converter) -> None:
        result = converter.convert(
            position(speed=f("speed", 3.5), valid=f("valid", True), tag=f("tag", "a", "b", repeated=True)),
            context=[header()],
        )
        data = find(result.element, "MessageData/PositionReportData")
        assert text(data, "Speed") == "3.5"
        assert text(data, "Valid") == "true"
        assert [e.text for e in data.findall(f"{{{NS}}}Tag")] == ["a", "b"]

    def test_unset_optional_is_omitted(self, converter: Converter) -> None:
        result = converter.convert(position(speed=f("speed", 0.0, present=False)), context=[header()])
        assert find(result.element, "MessageData/PositionReportData/Speed") is None

    def test_required_implicit_zero_used(self, converter: Converter) -> None:
        point = node("t.Point", f("latitude", 0.0, present=False), f("longitude", 1.0))
        payload = position()
        payload.fields[0].values[0].get("absolute_point").values = [point]
        result = converter.convert(payload, context=[header()])
        assert text(result.element, "MessageData/PositionReportData/Position/AbsolutePoint/Latitude") == "0.0"

    def test_default_beats_implicit_zero(self, converter: Converter) -> None:
        env = header()
        env.get("message_header").values[0].fields.append(f("schema_version", "", present=False))
        result = converter.convert(position(), context=[env])
        assert text(result.element, "MessageHeader/SchemaVersion") == "001.0.TEST"

    def test_bad_value_warns_and_is_skipped(self, converter: Converter) -> None:
        result = converter.convert(position(speed=f("speed", "fast")), context=[header()])
        assert any(w.startswith("MessageData/PositionReportData/Speed: cannot convert") for w in result.warnings)
        assert find(result.element, "MessageData/PositionReportData/Speed") is None

    def test_wrapper_message_unwrapped(self, converter: Converter) -> None:
        wrapper = node("t.Speed", f("value", 7.25))
        result = converter.convert(position(speed=f("speed", wrapper)), context=[header()])
        assert text(result.element, "MessageData/PositionReportData/Speed") == "7.25"

    def test_complex_message_into_simple_is_dropped(self, converter: Converter) -> None:
        wrapper = node("t.Speed", f("a", 1.0), f("b", 2.0))
        result = converter.convert(position(speed=f("speed", wrapper)), context=[header()])
        assert find(result.element, "MessageData/PositionReportData/Speed") is None

    def test_too_many_values_truncated(self, converter: Converter) -> None:
        payload = position()
        data = payload.fields[0].values[0]
        payload.fields[0].values = [data, data, data]
        result = converter.convert(payload, context=[header()])
        assert len(find(result.element, "MessageData").findall(f"{{{NS}}}PositionReportData")) == 2
        assert "MessageData/PositionReportData: 3 values but the XSD allows 2; extra values dropped" in result.warnings

    def test_transform_and_enum_alias(self, mini_index: SchemaIndex) -> None:
        config = make_config(
            messages={
                "PositionReport": {
                    "uci": "PositionReport",
                    "transforms": {"MessageData/PositionReportData/Speed": {"scale": 2}},
                    "enums": {"NAVIGATION_STATE_GPS": "FREE_INERTIAL"},
                }
            }
        )
        result = Converter(mini_index, config).convert(position(speed=f("speed", 3.0)), context=[header()])
        data = find(result.element, "MessageData/PositionReportData")
        assert text(data, "Speed") == "6.0"
        assert text(data, "State") == "FREE_INERTIAL"

    def test_wrap_transform(self, mini_index: SchemaIndex) -> None:
        config = make_config(
            messages={
                "PositionReport": {
                    "uci": "PositionReport",
                    "transforms": {"MessageData/PositionReportData/Speed": {"wrap": [0, 5]}},
                }
            }
        )
        result = Converter(mini_index, config).convert(position(speed=f("speed", 7.0)), context=[header()])
        assert text(find(result.element, "MessageData/PositionReportData"), "Speed") == "2.0"

    def test_now_default(self, mini_index: SchemaIndex) -> None:
        config = make_config()
        config.defaults["MessageHeader/Timestamp"] = "@now"
        env = header()
        env.get("message_header").values[0].fields.pop()  # drop timestamp
        result = Converter(mini_index, config, now=FIXED_NOW).convert(position(), context=[env])
        assert text(result.element, "MessageHeader/Timestamp") == "2026-01-02T03:04:05Z"

    def test_now_default_uses_clock(self, mini_index: SchemaIndex) -> None:
        config = make_config()
        config.defaults["MessageHeader/Timestamp"] = "@now"
        env = header()
        env.get("message_header").values[0].fields.pop()
        result = Converter(mini_index, config).convert(position(), context=[env])
        assert text(result.element, "MessageHeader/Timestamp").endswith("Z")

    def test_list_default(self, mini_index: SchemaIndex) -> None:
        config = make_config()
        config.defaults["MessageData/PositionReportData/Tag"] = ["x", "y"]
        result = Converter(mini_index, config).convert(position(), context=[header()])
        assert len(find(result.element, "MessageData/PositionReportData").findall(f"{{{NS}}}Tag")) == 2

    def test_schema_version_without_version(self, config, mini_index: SchemaIndex) -> None:  # type: ignore[no-untyped-def]
        index = SchemaIndex(**{**mini_index.__dict__, "version": ""})
        result = Converter(index, config).convert(position(), context=[header()])
        assert "MessageHeader/SchemaVersion: required value missing" in result.warnings


class TestComplexShapes:
    def test_scalar_wrapped_into_id(self, converter: Converter) -> None:
        root = converter.convert(position(), context=[header()]).element
        system_id = find(root, "MessageData/PositionReportData/SystemID")
        assert [c.tag.split("}")[1] for c in system_id] == ["UUID"]

    def test_scalar_into_non_id_complex_warns(self, converter: Converter) -> None:
        payload = position()
        payload.fields[0].values[0].get("absolute_point").values = [5.0]
        payload.fields[0].values[0].get("absolute_point").kind = "scalar"
        result = converter.convert(payload, context=[header()])
        assert any("is a scalar but the XSD element is complex" in w for w in result.warnings)

    def test_choice_takes_branch_with_data(self, converter: Converter) -> None:
        payload = position()
        data = payload.fields[0].values[0]
        data.fields = [x for x in data.fields if x.name != "absolute_point"]
        data.fields.append(f("relative_point", node("t.Rel", f("offset", 2.0))))
        result = converter.convert(payload, context=[header()])
        position_el = find(result.element, "MessageData/PositionReportData/Position")
        assert [c.tag.split("}")[1] for c in position_el] == ["RelativePoint"]

    def test_required_choice_without_data_warns(self, converter: Converter) -> None:
        payload = position()
        data = payload.fields[0].values[0]
        data.fields = [x for x in data.fields if x.name != "absolute_point"]
        result = converter.convert(payload, context=[header()])
        assert any("no data for required choice (AbsolutePoint, RelativePoint)" in w for w in result.warnings)

    def test_choice_falls_back_to_default_branch(self, mini_index: SchemaIndex) -> None:
        config = make_config()
        config.defaults.pop("SecurityInformation/OwnerProducer/GovernmentIdentifier")
        config.defaults["SecurityInformation/OwnerProducer/NATO_SpecialWord"] = "COSMIC"
        result = Converter(mini_index, config).convert(position(), context=[header()])
        assert text(result.element, "SecurityInformation/OwnerProducer/NATO_SpecialWord") == "COSMIC"

    def test_passthrough_fills_wrappers(self, mini_index: SchemaIndex) -> None:
        stats = node("t.LinkStats", f("snr_db", 12.5), f("tx_latency", timedelta(seconds=0.25)))
        payload = node(
            "t.LinkMeasurements", f("subsystem_id", UUID), f("activity_id", UUID), f("link_statistics", stats)
        )
        result = Converter(mini_index, make_config()).convert(payload, context=[header()])
        root = result.element
        assert text(root, "MessageData/SubsystemID/UUID") == UUID.upper()
        assert text(root, "MessageData/Activity/ActivityID/UUID") == UUID.upper()
        assert text(root, "MessageData/Activity/LinkStatistics/SignalToNoiseRatio") == "12.5"
        assert text(root, "MessageData/Activity/LinkStatistics/TxLatency") == "PT0.25S"
        assert result.warnings == []
        assert result.unmapped == []

    def test_passthrough_disabled(self, mini_index: SchemaIndex) -> None:
        config = make_config(conversion={"passthrough": False})
        result = Converter(mini_index, config).convert(position(), context=[header()])
        assert "MessageData: required element missing" in result.warnings

    def test_dotted_override(self, mini_index: SchemaIndex) -> None:
        config = make_config(
            messages={
                "LinkMeasurements": {
                    "uci": "LinkActivity",
                    "fields": {
                        "MessageData/Activity/LinkStatistics": "metrics.link",
                        "MessageData/Activity/LinkStatistics/SignalToNoiseRatio": "snr_db",
                    },
                }
            }
        )
        stats = node("t.LinkStats", f("snr_db", 9.0))
        metrics = node("t.Metrics", f("link", stats))
        payload = node("t.LinkMeasurements", f("subsystem_id", UUID), f("activity_id", UUID), f("metrics", metrics))
        result = Converter(mini_index, config).convert(payload, context=[header()])
        assert text(result.element, "MessageData/Activity/LinkStatistics/SignalToNoiseRatio") == "9.0"
        assert result.unmapped == []

    def test_override_to_missing_field_does_not_fuzzy_match(self, mini_index: SchemaIndex) -> None:
        config = make_config(
            messages={
                "PositionReport": {"uci": "PositionReport", "fields": {"MessageData/PositionReportData/Speed": "spd"}}
            }
        )
        result = Converter(mini_index, config).convert(position(speed=f("speed", 1.0)), context=[header()])
        assert find(result.element, "MessageData/PositionReportData/Speed") is None
        assert result.unmapped == ["PositionReport.position_report_data.speed"]

    def test_global_alias(self, mini_index: SchemaIndex) -> None:
        config = make_config(aliases={"Speed": "spd"})
        result = Converter(mini_index, config).convert(position(spd=f("spd", 4.0)), context=[header()])
        assert text(result.element, "MessageData/PositionReportData/Speed") == "4.0"

    def test_json_name_match(self, converter: Converter) -> None:
        payload = position()
        speed = ProtoField("velocity_magnitude", "speed", "scalar", [2.0], True)
        payload.fields[0].values[0].fields.append(speed)
        result = converter.convert(payload, context=[header()])
        assert text(result.element, "MessageData/PositionReportData/Speed") == "2.0"


class TestConversionResult:
    def test_to_xml_pretty(self, converter: Converter) -> None:
        result = converter.convert(position(), context=[header()])
        xml = result.to_xml()
        assert xml.startswith('<?xml version="1.0" encoding="UTF-8"?>\n<PositionReport xmlns="urn:test:uci">\n  <')
        # Pretty-printing must not mutate the stored element.
        assert result.element.text is None

    def test_to_xml_compact(self, converter: Converter) -> None:
        xml = converter.convert(position(), context=[header()]).to_xml(pretty=False)
        assert "\n  <" not in xml
        ET.fromstring(xml.split("\n", 1)[1])  # well-formed

    def test_no_namespace(self) -> None:
        result = ConversionResult("A", "p.A", ET.Element("A"), "")
        assert "<A />" in result.to_xml(pretty=False)


class TestHelpers:
    def test_particle_label(self) -> None:
        tree = Sequence((ElementDecl("a", "x"), Choice((ElementDecl("b", "x"),))))
        assert _particle_label(tree) == "(a (b))"

    def test_resolve_dotted(self) -> None:
        inner = node("t.I", f("x", 1))
        outer = node("t.O", f("inner", inner), f("empty", kind="message", present=False))
        assert _resolve_dotted(outer, "inner.x").values == [1]
        assert _resolve_dotted(outer, "Inner.X").values == [1]  # tolerant per segment
        assert _resolve_dotted(outer, "inner.nope") is None
        assert _resolve_dotted(outer, "empty.x") is None
        assert _resolve_dotted(outer, "nope") is None

    def test_conversion_error_lists_warnings(self) -> None:
        error = ConversionError("bad", ["w1", "w2"])
        assert str(error) == "bad:\n  w1\n  w2"
        assert str(ConversionError("plain")) == "plain"

    def test_transform_dataclass_defaults(self) -> None:
        assert Transform() == Transform(None, None)
