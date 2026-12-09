"""Tests for pbtrans.links (made-up link data; no real feed field names)."""

from __future__ import annotations

import math
import xml.etree.ElementTree as ET
from datetime import UTC, datetime, timedelta

from pbtrans.config import LinkColumn, LinkSource, Transform
from pbtrans.converter import ConversionResult
from pbtrans.decoder import EnumValue, ProtoField, ProtoNode
from pbtrans.links import LinkTracker, format_cell, node_values


def f(name: str, *values: object, repeated: bool = False) -> ProtoField:
    kind = "message" if values and isinstance(values[0], ProtoNode) else "scalar"
    return ProtoField(name, name, kind, list(values), bool(values), repeated=repeated)


def peer(name: str, quality: float, bearing: float | None = None) -> ProtoNode:
    fields = [f("peer", ProtoNode("t.Peer", [f("label", name)])), f("quality", quality)]
    if bearing is not None:
        fields.append(f("pointing", ProtoNode("t.Pointing", [f("bearing", bearing)])))
    return ProtoNode("t.Entry", fields)


def status(*entries: ProtoNode) -> ConversionResult:
    node = ProtoNode("pkg.v1.RadioStatus", [f("body", ProtoNode("t.Body", [f("entries", *entries, repeated=True)]))])
    return ConversionResult("RadioStatusUci", node.type_name, ET.Element("x"), "", source=node)


STATUS = LinkSource(
    message="RadioStatus",
    items="body.entries",
    key="peer.label",
    columns={"Quality": LinkColumn("quality", format=".1f")},
)
POINTING = LinkSource(
    message="pkg.v1.Pointing",
    items="",
    key="peer",
    columns={
        "Bearing": LinkColumn("bearing", Transform(scale=180 / math.pi, wrap=(-180.0, 180.0)), ".1f"),
        "Quality": LinkColumn("q"),
    },
)


class TestNodeValues:
    def test_dotted_path_flattens_repeated(self) -> None:
        node = status(peer("a", 1.0), peer("b", 2.0)).source
        assert node is not None
        assert node_values(node, "body.entries.peer.label") == ["a", "b"]

    def test_canonical_names(self) -> None:
        node = status(peer("a", 1.0)).source
        assert node is not None
        assert node_values(node, "Body.Entries.Quality") == [1.0]

    def test_missing_or_unset(self) -> None:
        node = ProtoNode("t.M", [ProtoField("x", "x", "scalar", [], False)])
        assert node_values(node, "x") == []
        assert node_values(node, "nope.deeper") == []
        assert node_values(ProtoNode("t.M", [f("x", 3)]), "x.y") == []


class TestFormatCell:
    def test_values(self) -> None:
        assert format_cell(True) == "yes"
        assert format_cell(False) == "no"
        assert format_cell(7) == "7"
        assert format_cell(1 / 3) == "0.3333"
        assert format_cell(EnumValue("STATE_UP", 1, "t.State")) == "STATE_UP"
        assert format_cell(datetime(2026, 1, 1, 3, 4, 5, 678000, tzinfo=UTC)) == "03:04:05.678"
        assert format_cell(timedelta(milliseconds=25)) == "0.025 s"
        assert format_cell("text") == "text"
        assert format_cell(ProtoNode("t.M", [f("a", 1), f("b", "x")])) == "a=1 b=x"

    def test_column_transform_and_format(self) -> None:
        column = LinkColumn("x", Transform(scale=180 / math.pi, wrap=(-180.0, 180.0)), ".2f")
        assert format_cell(-7.0, column) == f"{math.degrees(-7.0) + 360:.2f}"
        assert format_cell(5, LinkColumn("x")) == "5"


class TestLinkTracker:
    def test_merges_sources_by_key(self) -> None:
        tracker = LinkTracker([STATUS, POINTING])
        assert tracker.columns == ["Quality", "Bearing"]
        assert tracker.update(status(peer("b", 2.25), peer("a", 1.0)), now=10.0) == ["b", "a"]
        pointing = ProtoNode("pkg.v1.Pointing", [f("peer", "a"), f("bearing", -7.0)])
        tracker.update(ConversionResult("PointingUci", "pkg.v1.Pointing", ET.Element("x"), "", source=pointing), 12.0)
        links = tracker.links()
        assert [link.key for link in links] == ["a", "b"]
        a, b = links
        assert a.cells == {"Quality": "1.0", "Bearing": f"{math.degrees(-7.0) + 360:.1f}"}
        assert a.sources == {"RadioStatusUci", "PointingUci"}
        assert (a.updated, a.updates) == (12.0, 2)
        assert b.cells == {"Quality": "2.2"}

    def test_ignores_unrelated_and_incomplete(self) -> None:
        tracker = LinkTracker([STATUS])
        assert tracker.update(ConversionResult("X", "X", ET.Element("x"), ""), 1.0) == []  # no source
        other = ProtoNode("pkg.v1.Other", [])
        assert tracker.update(ConversionResult("X", "X", ET.Element("x"), "", source=other), 1.0) == []
        no_key = ProtoNode("t.Entry", [f("quality", 1.0)])
        assert tracker.update(status(no_key), 1.0) == []
        scalars = ProtoNode("pkg.v1.RadioStatus", [f("body", ProtoNode("t.Body", [f("entries", 1, 2)]))])
        assert tracker.update(ConversionResult("X", "X", ET.Element("x"), "", source=scalars), 1.0) == []
        assert tracker.links() == []
