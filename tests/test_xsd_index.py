"""Tests for pbtrans.xsd_index."""

from __future__ import annotations

import logging
from pathlib import Path

import pytest

from pbtrans.xsd_index import (
    Choice,
    ElementDecl,
    SchemaIndex,
    Sequence,
    XsdError,
    iter_elements,
    resolve_include,
)

XS = 'xmlns:xs="http://www.w3.org/2001/XMLSchema"'


def write_schema(tmp_path: Path, body: str, name: str = "s.xsd") -> Path:
    path = tmp_path / name
    path.write_text(f'<xs:schema {XS} xmlns:t="urn:t" targetNamespace="urn:t">{body}</xs:schema>')
    return path


class TestLoad:
    def test_header_and_counts(self, mini_index: SchemaIndex) -> None:
        assert mini_index.target_namespace == "urn:test:uci"
        assert mini_index.version == "001.0.TEST"
        assert set(mini_index.elements) == {"PositionReport", "LinkActivity"}
        assert "SecurityInformationType" in mini_index.complex_types  # from the include
        assert len(mini_index.source_files) == 2

    def test_include_repaired_with_warning(self, data_dir: Path, caplog: pytest.LogCaptureFixture) -> None:
        with caplog.at_level(logging.WARNING):
            SchemaIndex.load(data_dir / "mini_uci.xsd")
        assert "using mini_security_v1_a.xsd instead" in caplog.text

    def test_missing_file(self, tmp_path: Path) -> None:
        with pytest.raises(FileNotFoundError):
            SchemaIndex.load(tmp_path / "nope.xsd")

    def test_invalid_xml(self, tmp_path: Path) -> None:
        path = tmp_path / "bad.xsd"
        path.write_text("<xs:schema")
        with pytest.raises(XsdError, match="invalid XML"):
            SchemaIndex.load(path)

    def test_include_loop_loaded_once(self, tmp_path: Path) -> None:
        write_schema(
            tmp_path,
            '<xs:include schemaLocation="a.xsd"/><xs:simpleType name="B"><xs:restriction base="xs:string"/></xs:simpleType>',
            "b.xsd",
        )
        path = write_schema(tmp_path, '<xs:include schemaLocation="b.xsd"/>', "a.xsd")
        index = SchemaIndex.load(path)
        assert len(index.source_files) == 2

    @pytest.mark.parametrize(
        ("body", "message"),
        [
            ('<xs:element name="E"/>', "without a type"),
            ('<xs:group name="G"/>', "unsupported top-level construct xs:group"),
            (
                '<xs:complexType name="C"><xs:sequence><xs:element name="x"/></xs:sequence></xs:complexType>',
                "must have type",
            ),
            (
                '<xs:complexType name="C"><xs:sequence><xs:any/></xs:sequence></xs:complexType>',
                "unsupported content particle xs:any",
            ),
            ('<xs:complexType name="C"><xs:attribute name="a"/></xs:complexType>', "unsupported xs:attribute"),
            (
                '<xs:complexType name="C"><xs:complexContent><xs:restriction base="t:B"/></xs:complexContent></xs:complexType>',
                "only complexContent/extension",
            ),
            (
                '<xs:complexType name="C"><xs:complexContent><xs:extension base="t:B"><xs:attribute name="a"/></xs:extension></xs:complexContent></xs:complexType>',
                "unsupported xs:attribute in extension",
            ),
            ('<xs:simpleType name="S"><xs:list itemType="xs:int"/></xs:simpleType>', "only xs:restriction"),
            ("<xs:include/>", "without schemaLocation"),
            ('<xs:include schemaLocation="nope.xsd"/>', "not found"),
        ],
    )
    def test_unsupported_constructs(self, tmp_path: Path, body: str, message: str) -> None:
        with pytest.raises(XsdError, match=message):
            SchemaIndex.load(write_schema(tmp_path, body))

    def test_annotations_and_comments_ignored(self, tmp_path: Path) -> None:
        path = write_schema(
            tmp_path,
            "<!-- c --><xs:annotation><xs:documentation>d</xs:documentation></xs:annotation>"
            '<xs:complexType name="C"><xs:annotation/><xs:sequence><xs:annotation/>'
            '<xs:element name="a" type="xs:int"/></xs:sequence></xs:complexType>',
        )
        index = SchemaIndex.load(path)
        assert [e.name for e in index.child_elements("C")] == ["a"]

    def test_xsd_prefix_and_unprefixed_types(self, tmp_path: Path) -> None:
        path = tmp_path / "s.xsd"
        path.write_text(
            '<xsd:schema xmlns:xsd="http://www.w3.org/2001/XMLSchema"><xsd:complexType name="C"><xsd:sequence>'
            '<xsd:element name="a" type="xsd:int"/><xsd:element name="b" type="Local"/></xsd:sequence></xsd:complexType>'
            '<xsd:simpleType name="Local"><xsd:restriction base="xsd:string"/></xsd:simpleType></xsd:schema>'
        )
        index = SchemaIndex.load(path)
        assert [e.type_name for e in index.child_elements("C")] == ["xs:int", "Local"]


class TestQueries:
    def test_element_type(self, mini_index: SchemaIndex) -> None:
        assert mini_index.element_type("PositionReport") == "PositionReportMT"

    def test_element_type_tolerant(self, mini_index: SchemaIndex) -> None:
        assert mini_index.element_type("position_report") == "PositionReportMT"

    def test_element_type_unknown(self, mini_index: SchemaIndex) -> None:
        with pytest.raises(XsdError, match="no global element"):
            mini_index.element_type("Nope")

    def test_resolve_element_name(self, mini_index: SchemaIndex) -> None:
        assert mini_index.resolve_element_name("LinkActivity") == "LinkActivity"
        assert mini_index.resolve_element_name("link_activity") == "LinkActivity"
        with pytest.raises(XsdError):
            mini_index.resolve_element_name("Nope")

    def test_is_simple(self, mini_index: SchemaIndex) -> None:
        assert mini_index.is_simple("xs:double")
        assert mini_index.is_simple("AngleType")
        assert not mini_index.is_simple("PointType")

    def test_builtin_base_follows_chain(self, mini_index: SchemaIndex) -> None:
        assert mini_index.builtin_base("SpeedType") == "xs:double"
        assert mini_index.builtin_base("xs:string") == "xs:string"

    def test_builtin_base_unknown(self, mini_index: SchemaIndex) -> None:
        with pytest.raises(XsdError, match="unknown simple type"):
            mini_index.builtin_base("Nope")

    def test_builtin_base_cycle(self, tmp_path: Path) -> None:
        path = write_schema(
            tmp_path,
            '<xs:simpleType name="A"><xs:restriction base="t:B"/></xs:simpleType>'
            '<xs:simpleType name="B"><xs:restriction base="t:A"/></xs:simpleType>',
        )
        with pytest.raises(XsdError, match="cycle"):
            SchemaIndex.load(path).builtin_base("A")

    def test_enumerations(self, mini_index: SchemaIndex) -> None:
        assert mini_index.enumerations("MessageModeEnum") == ("LIVE", "SIMULATION")
        assert mini_index.enumerations("AngleType") == ()

    def test_enumerations_inherited(self, tmp_path: Path) -> None:
        path = write_schema(
            tmp_path,
            '<xs:simpleType name="A"><xs:restriction base="xs:string"><xs:enumeration value="X"/></xs:restriction></xs:simpleType>'
            '<xs:simpleType name="B"><xs:restriction base="t:A"/></xs:simpleType>',
        )
        assert SchemaIndex.load(path).enumerations("B") == ("X",)

    def test_facets_merged(self, mini_index: SchemaIndex) -> None:
        assert mini_index.facets("SpeedType") == {"minInclusive": "0"}
        assert mini_index.facets("DateTimeType") == {"pattern": (".+Z",)}
        assert mini_index.facets("UniversallyUniqueIdentifierType") == {"length": "16"}

    def test_content_model_includes_base_first(self, mini_index: SchemaIndex) -> None:
        names = [e.name for e in mini_index.child_elements("PositionReportMT")]
        assert names == ["SecurityInformation", "MessageHeader", "MessageData"]

    def test_content_model_empty_extension(self, mini_index: SchemaIndex) -> None:
        assert [e.name for e in mini_index.child_elements("SystemID_Type")] == ["UUID", "DescriptiveLabel"]

    def test_content_model_unknown(self, mini_index: SchemaIndex) -> None:
        with pytest.raises(XsdError, match="unknown complex type"):
            mini_index.content_model("Nope")

    def test_choice_parsed(self, mini_index: SchemaIndex) -> None:
        model = mini_index.content_model("PointChoiceType")
        assert isinstance(model.items[0], Choice)

    def test_occurs(self, mini_index: SchemaIndex) -> None:
        tag = next(e for e in mini_index.child_elements("PositionReportDataType") if e.name == "Tag")
        assert (tag.min_occurs, tag.max_occurs) == (0, None)
        assert not tag.required and tag.repeatable


class TestHelpers:
    def test_element_decl_properties(self) -> None:
        assert ElementDecl("a", "xs:int").required
        assert not ElementDecl("a", "xs:int").repeatable
        assert ElementDecl("a", "xs:int", 0, 2).repeatable

    def test_iter_elements_depth_first(self) -> None:
        a, b, c = ElementDecl("a", "x"), ElementDecl("b", "x"), ElementDecl("c", "x")
        tree = Sequence((a, Choice((b, Sequence((c,))))))
        assert [e.name for e in iter_elements(tree)] == ["a", "b", "c"]

    def test_resolve_include_exact(self, data_dir: Path) -> None:
        assert resolve_include(data_dir / "mini_uci.xsd", "mini_security_v1_a.xsd").name == "mini_security_v1_a.xsd"

    def test_resolve_include_ambiguous(self, tmp_path: Path) -> None:
        (tmp_path / "x_a.xsd").write_text("")
        (tmp_path / "x_b.xsd").write_text("")
        with pytest.raises(XsdError, match="not found"):
            resolve_include(tmp_path / "main.xsd", "x.xsd")
