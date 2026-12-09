"""Tests for pbtrans.proto_compiler."""

from __future__ import annotations

from pathlib import Path
from typing import ClassVar

import pytest
from proto_schema_parser import ast
from protobuf.txtpb import message_from_text
from protobuf.wkt import FileDescriptorSet
from protobuf.wkt.google.protobuf import descriptor_pb

from pbtrans.proto_compiler import ProtoCompileError, ProtoCompiler, resolve_type_name, to_camel_case

_Type = descriptor_pb.FieldDescriptorProto.Type
_Label = descriptor_pb.FieldDescriptorProto.Label


def compile_source(source: str, name: str = "t.proto", **extra: str) -> list[descriptor_pb.FileDescriptorProto]:
    """Compile in-memory sources; ``extra`` registers additional importable files."""
    compiler = ProtoCompiler()
    for extra_name, extra_source in extra.items():
        compiler.parse_source(extra_name.replace("__", "/") + ".proto", extra_source)
    compiler.parse_source(name, source)
    return compiler.compile_sources([name])


def message(files: list[descriptor_pb.FileDescriptorProto], name: str) -> descriptor_pb.DescriptorProto:
    return next(m for m in files[-1].message_type if m.name == name)


class TestToCamelCase:
    @pytest.mark.parametrize(
        ("name", "expected"), [("labels", "Labels"), ("foo_bar", "FooBar"), ("a_b_c", "ABC"), ("x__y", "XY")]
    )
    def test_conversion(self, name: str, expected: str) -> None:
        assert to_camel_case(name) == expected


class TestResolveTypeName:
    SYMBOLS: ClassVar[dict[str, str]] = {
        "pkg.Outer": "message",
        "pkg.Outer.Inner": "message",
        "pkg.E": "enum",
        "Top": "message",
    }

    def test_innermost_scope_first(self) -> None:
        assert resolve_type_name("Inner", "pkg.Outer", self.SYMBOLS) == (".pkg.Outer.Inner", "message")

    def test_outer_scope(self) -> None:
        assert resolve_type_name("E", "pkg.Outer", self.SYMBOLS) == (".pkg.E", "enum")

    def test_root_scope(self) -> None:
        assert resolve_type_name("Top", "", self.SYMBOLS) == (".Top", "message")

    def test_absolute(self) -> None:
        assert resolve_type_name(".pkg.E", "x", self.SYMBOLS) == (".pkg.E", "enum")

    def test_unknown_absolute(self) -> None:
        with pytest.raises(ProtoCompileError, match="unknown type"):
            resolve_type_name(".pkg.Nope", "", self.SYMBOLS)

    def test_unknown_relative(self) -> None:
        with pytest.raises(ProtoCompileError, match="referenced from 'pkg'"):
            resolve_type_name("Nope", "pkg", self.SYMBOLS)


class TestCompileSources:
    def test_scalar_fields_and_labels(self) -> None:
        files = compile_source('syntax = "proto3"; package p; message M { int32 a = 1; repeated string b = 2; }')
        m = message(files, "M")
        assert [(f.name, f.type, f.label) for f in m.field] == [
            ("a", _Type.INT32, _Label.OPTIONAL),
            ("b", _Type.STRING, _Label.REPEATED),
        ]
        assert files[-1].package == "p"
        assert files[-1].syntax == "proto3"

    def test_message_and_enum_references(self) -> None:
        files = compile_source(
            'syntax = "proto3"; package p; enum E { E_A = 0; } message Outer { message In { E e = 1; } In inner = 1; }'
        )
        outer = message(files, "Outer")
        assert outer.field[0].type == _Type.MESSAGE
        assert outer.field[0].type_name == ".p.Outer.In"
        assert outer.nested_type[0].field[0].type == _Type.ENUM
        assert outer.nested_type[0].field[0].type_name == ".p.E"
        assert files[-1].enum_type[0].value[0].name == "E_A"

    def test_map_field(self) -> None:
        files = compile_source('syntax = "proto3"; message M { map<string, int64> my_map = 3; }')
        m = message(files, "M")
        entry = m.nested_type[0]
        assert entry.name == "MyMapEntry"
        assert entry.options.map_entry is True
        assert m.field[0].label == _Label.REPEATED
        assert m.field[0].type_name == ".M.MyMapEntry"

    def test_map_with_message_value(self) -> None:
        files = compile_source('syntax = "proto3"; message V {} message M { map<int32, V> m = 1; }')
        entry = message(files, "M").nested_type[0]
        assert entry.field[1].type_name == ".V"

    def test_invalid_map_key_rejected_by_grammar(self) -> None:
        with pytest.raises(ProtoCompileError):
            compile_source('syntax = "proto3"; message M { map<double, int32> m = 1; }')

    def test_invalid_map_key_rejected_by_builder(self) -> None:
        """Defence in depth: the builder checks key types even if the grammar did not."""
        field = ast.MapField(name="m", number=1, key_type="bytes", value_type="int32", options=[])
        with pytest.raises(ProtoCompileError, match="invalid map key"):
            ProtoCompiler()._build_map_entry(field, "M", {})

    def test_oneof_and_proto3_optional(self) -> None:
        files = compile_source(
            'syntax = "proto3"; message M { optional int32 o = 1; oneof k { string a = 2; int32 b = 3; } }'
        )
        m = message(files, "M")
        assert [o.name for o in m.oneof_decl] == ["k", "_o"]
        by_name = {f.name: f for f in m.field}
        assert by_name["o"].proto3_optional is True
        assert by_name["o"].oneof_index == 1
        assert by_name["a"].oneof_index == 0
        assert by_name["b"].oneof_index == 0

    def test_proto2_required_and_options(self) -> None:
        files = compile_source(
            'syntax = "proto2"; enum E { A = 0; B = 1; } message M { '
            "required int32 r = 1 [default = 5]; optional bool f = 2 [default = true]; "
            'repeated int32 p = 3 [packed = true, deprecated = true]; optional string j = 4 [json_name = "jj"]; '
            "optional E e = 5 [default = B]; }"
        )
        by_name = {f.name: f for f in message(files, "M").field}
        assert by_name["r"].label == _Label.REQUIRED
        assert by_name["r"].default_value == "5"
        assert by_name["f"].default_value == "true"
        assert by_name["p"].options.packed is True
        assert by_name["p"].options.deprecated is True
        assert by_name["j"].json_name == "jj"
        assert by_name["e"].default_value == "B"

    def test_missing_syntax_defaults_to_proto2(self) -> None:
        files = compile_source("message M { optional int32 a = 1; }")
        assert files[-1].syntax == "proto2"

    def test_required_rejected_in_proto3(self) -> None:
        with pytest.raises(ProtoCompileError, match="not allowed in proto3"):
            compile_source('syntax = "proto3"; message M { required int32 a = 1; }')

    def test_enum_allow_alias(self) -> None:
        files = compile_source('syntax = "proto3"; enum E { option allow_alias = true; A = 0; B = 0; }')
        assert files[-1].enum_type[0].options.allow_alias is True

    def test_groups_rejected(self) -> None:
        with pytest.raises(ProtoCompileError, match="groups are not supported"):
            compile_source('syntax = "proto2"; message M { optional group G = 1 { optional int32 a = 1; } }')

    def test_groups_in_oneof_rejected(self) -> None:
        with pytest.raises(ProtoCompileError, match="groups are not supported"):
            compile_source('syntax = "proto2"; message M { oneof o { group G = 1 { optional int32 a = 1; } } }')

    def test_extensions_rejected(self) -> None:
        with pytest.raises(ProtoCompileError, match="extensions are not supported"):
            compile_source('syntax = "proto2"; message M { extensions 10 to 20; } extend M { optional int32 x = 10; }')

    def test_nested_extensions_rejected(self) -> None:
        with pytest.raises(ProtoCompileError, match="extensions are not supported"):
            compile_source(
                'syntax = "proto2"; message M { extensions 10 to 20; } message N { extend M { optional int32 x = 10; } }'
            )

    def test_editions_rejected(self) -> None:
        with pytest.raises(ProtoCompileError, match="Editions"):
            compile_source('edition = "2023"; message M { int32 a = 1; }')

    def test_syntax_error(self) -> None:
        with pytest.raises(ProtoCompileError, match="cannot parse"):
            compile_source("message {")

    def test_unknown_type(self) -> None:
        with pytest.raises(ProtoCompileError, match="unknown type 'Nope'"):
            compile_source('syntax = "proto3"; message M { Nope n = 1; }')

    def test_imports_resolved_in_dependency_order(self) -> None:
        files = compile_source(
            'syntax = "proto3"; package p; import "dep/a.proto"; import "google/protobuf/timestamp.proto"; '
            "message M { d.A a = 1; google.protobuf.Timestamp t = 2; }",
            dep__a='syntax = "proto3"; package d; message A {}',
        )
        assert [f.name for f in files] == ["dep/a.proto", "google/protobuf/timestamp.proto", "t.proto"]
        assert message(files, "M").field[0].type_name == ".d.A"

    def test_import_cycle(self) -> None:
        compiler = ProtoCompiler()
        compiler.parse_source("a.proto", 'syntax = "proto3"; import "b.proto";')
        compiler.parse_source("b.proto", 'syntax = "proto3"; import "a.proto";')
        with pytest.raises(ProtoCompileError, match=r"import cycle: a\.proto -> b\.proto -> a\.proto"):
            compiler.compile_sources(["a.proto"])

    def test_missing_import(self) -> None:
        with pytest.raises(ProtoCompileError, match="cannot find import"):
            compile_source('syntax = "proto3"; import "missing.proto";')

    def test_services_ignored(self) -> None:
        files = compile_source('syntax = "proto3"; message M {} service S { rpc F(M) returns (M); }')
        assert [m.name for m in files[-1].message_type] == ["M"]


class TestCompileFiles:
    def test_compile_from_disk_with_include_path(self, data_dir: Path) -> None:
        files = ProtoCompiler([data_dir]).compile([data_dir / "envelope.proto"])
        names = [f.name for f in files]
        assert names[-1] == "envelope.proto"
        assert "common.proto" in names
        assert names.index("common.proto") < names.index("envelope.proto")

    def test_sibling_imports_without_include_path(self, data_dir: Path) -> None:
        files = ProtoCompiler().compile([data_dir / "envelope.proto"])
        assert files[-1].name == "envelope.proto"

    def test_relative_name_under_include(self, tmp_path: Path) -> None:
        (tmp_path / "pkg").mkdir()
        (tmp_path / "pkg" / "x.proto").write_text('syntax = "proto3"; message X {}')
        files = ProtoCompiler([tmp_path]).compile([tmp_path / "pkg" / "x.proto"])
        assert files[-1].name == "pkg/x.proto"

    def test_missing_root(self, tmp_path: Path) -> None:
        with pytest.raises(FileNotFoundError):
            ProtoCompiler().compile([tmp_path / "nope.proto"])

    def test_result_round_trips_through_protobuf_py(self, data_dir: Path) -> None:
        """The descriptors we build must be usable by protobuf-py-pure for decoding."""
        files = ProtoCompiler([data_dir]).compile([data_dir / "envelope.proto"])
        registry = FileDescriptorSet(file=files).to_registry()
        envelope = registry.message("test.v1.Envelope")
        assert envelope is not None
        msg = message_from_text(envelope.type, 'labels { key: "k" value: "v" } link_measurements { activity_id: "x" }')
        again = envelope.type.from_binary(msg.to_binary())
        assert again == msg


def test_feed_example_compiles() -> None:
    """examples/feed.proto stays loadable, with the envelope numbers from the test documents."""
    from pathlib import Path

    from pbtrans.proto_loader import load_registry

    registry = load_registry([Path(__file__).parent.parent / "examples" / "feed.proto"], [])
    envelope = registry.message("Envelope")
    assert envelope is not None
    numbers = {f.name: f.number for f in envelope.fields}
    assert numbers == {"position_report_detailed": 2, "subsystem_status": 3, "link_measurements": 7}
