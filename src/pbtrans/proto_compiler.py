"""Compile ``.proto`` source files into ``FileDescriptorProto`` messages, in pure Python.

``protobuf-py-pure`` works from *descriptors* (the same
``google.protobuf.FileDescriptorProto`` messages that ``protoc`` produces), not
from ``.proto`` text. Requiring users to install ``protoc`` or ``buf`` just to
convert a file would defeat the point of a pure-Python tool, so this module
parses ``.proto`` text with ``proto-schema-parser`` and builds the descriptors
itself.

Scope: the subset of the language used by message definitions, namely
proto2/proto3 syntax, packages, imports, messages (nested), enums, scalar,
message, enum and map fields, ``oneof``, proto3 ``optional``, and the
``packed``, ``default``, ``json_name`` and ``deprecated`` field options.
Services are parsed and ignored (they don't affect decoding). Groups,
extensions and Editions raise :class:`ProtoCompileError` with a clear message;
for those, compile with ``protoc --include_imports --descriptor_set_out`` and
pass the descriptor set instead.

Best practice: unsupported input fails loudly. Silently skipping a field would
make decoding drop data without anyone noticing.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from antlr4.error.ErrorListener import ErrorListener
from proto_schema_parser import ast
from proto_schema_parser.parser import Parser
from protobuf.wkt.google.protobuf import (
    any_pb,
    api_pb,
    descriptor_pb,
    duration_pb,
    empty_pb,
    field_mask_pb,
    source_context_pb,
    struct_pb,
    timestamp_pb,
    type_pb,
    wrappers_pb,
)

__all__ = ["ProtoCompileError", "ProtoCompiler", "resolve_type_name", "to_camel_case"]

# Short aliases keep the descriptor-building code readable.
_FDP = descriptor_pb.FieldDescriptorProto
_Type = _FDP.Type
_Label = _FDP.Label

#: Scalar type keywords and their descriptor type codes.
SCALAR_TYPES: dict[str, _Type] = {
    "double": _Type.DOUBLE,
    "float": _Type.FLOAT,
    "int64": _Type.INT64,
    "uint64": _Type.UINT64,
    "int32": _Type.INT32,
    "fixed64": _Type.FIXED64,
    "fixed32": _Type.FIXED32,
    "bool": _Type.BOOL,
    "string": _Type.STRING,
    "bytes": _Type.BYTES,
    "uint32": _Type.UINT32,
    "sfixed32": _Type.SFIXED32,
    "sfixed64": _Type.SFIXED64,
    "sint32": _Type.SINT32,
    "sint64": _Type.SINT64,
}

#: Well-known type files shipped inside protobuf-py-pure, keyed by import path.
#: Resolving these from the library means users never need a copy of them.
_WELL_KNOWN_MODULES = (
    any_pb,
    api_pb,
    descriptor_pb,
    duration_pb,
    empty_pb,
    field_mask_pb,
    source_context_pb,
    struct_pb,
    timestamp_pb,
    type_pb,
    wrappers_pb,
)


class ProtoCompileError(ValueError):
    """Raised when a ``.proto`` file cannot be compiled into a descriptor."""


class _RaisingErrorListener(ErrorListener):  # type: ignore[misc]
    """ANTLR listener that turns syntax errors into exceptions.

    By default ANTLR prints syntax errors to stderr and *recovers*, returning a
    partial tree. For a schema that would mean silently missing fields, so we
    fail on the first error instead.
    """

    def syntaxError(  # noqa: N802, PLR0917 - ANTLR's method name and signature.
        self, recognizer: object, offending_symbol: object, line: int, column: int, msg: str, e: object
    ) -> None:
        """Raise on any lexer or parser error."""
        raise ProtoCompileError(f"line {line}:{column}: {msg}")


def _strict(recognizer: object) -> None:
    """Replace a lexer's/parser's console error listener with the raising one."""
    recognizer.removeErrorListeners()  # type: ignore[attr-defined]
    recognizer.addErrorListener(_RaisingErrorListener())  # type: ignore[attr-defined]


def to_camel_case(name: str) -> str:
    """Convert a field name to the PascalCase name protoc uses for map entries.

    ``protoc`` names the synthetic message behind ``map<K, V> foo_bar = 1`` as
    ``FooBarEntry``; we must use the same rule so descriptors are identical.

    Args:
        name: The field name.

    Returns:
        The PascalCase form (underscores removed, following letter upper-cased).
    """
    out: list[str] = []
    upper_next = True
    for char in name:
        if char == "_":
            upper_next = True
        elif upper_next:
            out.append(char.upper())
            upper_next = False
        else:
            out.append(char)
    return "".join(out)


def resolve_type_name(name: str, scope: str, symbols: dict[str, str]) -> tuple[str, str]:
    """Resolve a type reference the way protoc does (innermost scope first).

    Args:
        name: The type as written (``Foo``, ``Outer.Foo``, ``.pkg.Foo``).
        scope: The fully-qualified scope of the referencing message, without a
            leading dot (``pkg.Outer``), or the package for top-level use.
        symbols: Known fully-qualified names (without leading dot) mapped to
            ``"message"`` or ``"enum"``.

    Returns:
        A ``(".fully.qualified.Name", kind)`` tuple.

    Raises:
        ProtoCompileError: If no symbol matches.
    """
    if name.startswith("."):
        absolute = name[1:]
        if absolute in symbols:
            return "." + absolute, symbols[absolute]
        msg = f"unknown type {name!r}"
        raise ProtoCompileError(msg)
    parts = scope.split(".") if scope else []
    # Walk outwards: pkg.Outer.Inner.Foo, pkg.Outer.Foo, pkg.Foo, Foo.
    for depth in range(len(parts), -1, -1):
        candidate = ".".join([*parts[:depth], name])
        if candidate in symbols:
            return "." + candidate, symbols[candidate]
    msg = f"unknown type {name!r} referenced from {scope or '<root>'!r}"
    raise ProtoCompileError(msg)


@dataclass
class _ParsedFile:
    """A parsed ``.proto`` file plus the facts we derive from it."""

    name: str  # Import path, e.g. "uci/position.proto".
    tree: ast.File
    package: str = ""
    imports: list[str] = field(default_factory=list)


class ProtoCompiler:
    """Compile ``.proto`` files (and their imports) into descriptors.

    Example:
        >>> compiler = ProtoCompiler(include_paths=["protos"])
        >>> files = compiler.compile(["protos/uci/position.proto"])
        >>> [f.name for f in files][-1]
        'uci/position.proto'

    Instances cache parsed files, so compiling several roots that share
    imports parses each import once.
    """

    def __init__(self, include_paths: Iterable[str | Path] = ()) -> None:
        """Create a compiler.

        Args:
            include_paths: Directories searched, in order, for imported files
                (like ``protoc -I``). The directory of each root file is
                searched as a fallback.
        """
        self._include_paths = [Path(p) for p in include_paths]
        self._parser = Parser(setup_lexer=_strict, setup_parser=_strict)
        self._parsed: dict[str, _ParsedFile] = {}
        self._well_known = {module.desc().name: module.desc().proto for module in _WELL_KNOWN_MODULES}

    # ------------------------------------------------------------------ API

    def compile(self, roots: Sequence[str | Path]) -> list[descriptor_pb.FileDescriptorProto]:
        """Compile root files and all transitive imports.

        Args:
            roots: Paths to ``.proto`` files on disk.

        Returns:
            File descriptors in dependency order (each file appears after
            everything it imports), ready for a ``FileDescriptorSet``.

        Raises:
            ProtoCompileError: On syntax errors, missing imports, unknown types
                or unsupported language features.
            FileNotFoundError: If a root file does not exist.
        """
        root_names = [self._load_root(Path(root)) for root in roots]
        order = self._dependency_order(root_names)
        symbols = self._collect_symbols(order)
        result: list[descriptor_pb.FileDescriptorProto] = []
        for name in order:
            if name in self._well_known:
                result.append(self._well_known[name])
            else:
                result.append(self._build_file(self._parsed[name], symbols))
        return result

    def parse_source(self, name: str, source: str) -> None:
        """Register in-memory ``.proto`` source under an import path.

        Useful for tests and for callers that obtain schemas from somewhere
        other than the file system.

        Args:
            name: The import path other files use to import this one.
            source: The ``.proto`` text.

        Raises:
            ProtoCompileError: If the source cannot be parsed.
        """
        self._parsed[name] = self._parse(name, source)

    def compile_sources(self, names: Sequence[str]) -> list[descriptor_pb.FileDescriptorProto]:
        """Compile files previously registered with :meth:`parse_source`.

        Args:
            names: Import paths of the root files.

        Returns:
            File descriptors in dependency order.
        """
        order = self._dependency_order(list(names))
        symbols = self._collect_symbols(order)
        return [
            self._well_known[n] if n in self._well_known else self._build_file(self._parsed[n], symbols) for n in order
        ]

    # ------------------------------------------------------------- loading

    def _load_root(self, path: Path) -> str:
        """Parse a root file and return its import name.

        The import name is the path relative to the first include directory
        that contains it, or just the file name.
        """
        if not path.is_file():
            msg = f"proto file not found: {path}"
            raise FileNotFoundError(msg)
        name = path.name
        resolved = path.resolve()
        for include in self._include_paths:
            try:
                name = resolved.relative_to(include.resolve()).as_posix()
                break
            except ValueError:
                continue
        if path.parent not in self._include_paths:
            # Let sibling imports resolve without an explicit -I.
            self._include_paths.append(path.parent)
        if name not in self._parsed:
            self._parsed[name] = self._parse(name, path.read_text(encoding="utf-8"))
        return name

    def _parse(self, name: str, source: str) -> _ParsedFile:
        """Parse ``.proto`` text and pull out package and imports."""
        try:
            tree = self._parser.parse(source)
        except Exception as exc:  # The parser raises several exception types.
            msg = f"{name}: cannot parse .proto source: {exc}"
            raise ProtoCompileError(msg) from exc
        if tree.edition is not None:
            msg = f"{name}: Editions syntax is not supported; supply a descriptor set instead"
            raise ProtoCompileError(msg)
        parsed = _ParsedFile(name=name, tree=tree)
        for element in tree.file_elements:
            if isinstance(element, ast.Package):
                parsed.package = element.name
            elif isinstance(element, ast.Import):
                parsed.imports.append(element.name)
        return parsed

    def _ensure_loaded(self, name: str) -> None:
        """Make sure an imported file is parsed (or is a well-known type)."""
        if name in self._parsed or name in self._well_known:
            return
        for include in self._include_paths:
            candidate = include / name
            if candidate.is_file():
                self._parsed[name] = self._parse(name, candidate.read_text(encoding="utf-8"))
                return
        msg = f"cannot find import {name!r} in include paths {[str(p) for p in self._include_paths]}"
        raise ProtoCompileError(msg)

    def _imports_of(self, name: str) -> list[str]:
        """Return the import list of a parsed or well-known file."""
        if name in self._well_known:
            return list(self._well_known[name].dependency)
        return self._parsed[name].imports

    def _dependency_order(self, roots: list[str]) -> list[str]:
        """Depth-first topological sort of the import graph.

        Raises:
            ProtoCompileError: On an import cycle (protoc rejects these too).
        """
        order: list[str] = []
        state: dict[str, str] = {}  # "visiting" | "done"

        def visit(name: str, chain: list[str]) -> None:
            if state.get(name) == "done":
                return
            if state.get(name) == "visiting":
                msg = "import cycle: " + " -> ".join([*chain, name])
                raise ProtoCompileError(msg)
            state[name] = "visiting"
            self._ensure_loaded(name)
            for dep in self._imports_of(name):
                visit(dep, [*chain, name])
            state[name] = "done"
            order.append(name)

        for root in roots:
            visit(root, [])
        return order

    # ------------------------------------------------------------- symbols

    def _collect_symbols(self, order: list[str]) -> dict[str, str]:
        """Map every fully-qualified message/enum name to its kind.

        Visibility is simplified: any loaded file's symbols are visible to
        every other file. protoc is stricter (only direct and public
        imports), but the extra leniency never changes a valid file's meaning.
        """
        symbols: dict[str, str] = {}
        for name in order:
            if name in self._well_known:
                proto = self._well_known[name]
                _collect_descriptor_symbols(proto.package, proto.message_type, proto.enum_type, symbols)
            else:
                parsed = self._parsed[name]
                _collect_ast_symbols(parsed.package, parsed.tree.file_elements, symbols)
        return symbols

    # ------------------------------------------------------------ building

    def _build_file(self, parsed: _ParsedFile, symbols: dict[str, str]) -> descriptor_pb.FileDescriptorProto:
        """Convert one parsed file into a ``FileDescriptorProto``."""
        syntax = parsed.tree.syntax or "proto2"  # protoc's default when omitted.
        proto = descriptor_pb.FileDescriptorProto(
            name=parsed.name,
            package=parsed.package,
            dependency=list(parsed.imports),
            syntax=syntax,
        )
        for element in parsed.tree.file_elements:
            if isinstance(element, ast.Message):
                proto.message_type.append(self._build_message(element, parsed.package, syntax, symbols, parsed.name))
            elif isinstance(element, ast.Enum):
                proto.enum_type.append(_build_enum(element))
            elif isinstance(element, ast.Extension):
                msg = f"{parsed.name}: extensions are not supported; supply a descriptor set instead"
                raise ProtoCompileError(msg)
        return proto

    def _build_message(
        self,
        message: ast.Message,
        scope: str,
        syntax: str,
        symbols: dict[str, str],
        file_name: str,
    ) -> descriptor_pb.DescriptorProto:
        """Convert a message (recursively) into a ``DescriptorProto``."""
        full_name = f"{scope}.{message.name}" if scope else message.name
        proto = descriptor_pb.DescriptorProto(name=message.name)
        synthetic_oneofs: list[str] = []  # proto3 optional; must follow real oneofs.

        for element in message.elements:
            match element:
                case ast.Message():
                    proto.nested_type.append(self._build_message(element, full_name, syntax, symbols, file_name))
                case ast.Enum():
                    proto.enum_type.append(_build_enum(element))
                case ast.Field():
                    field_proto = self._build_field(element, full_name, syntax, symbols)
                    if syntax == "proto3" and element.cardinality == ast.FieldCardinality.OPTIONAL:
                        field_proto.proto3_optional = True
                        synthetic_oneofs.append(element.name)
                        # Index fixed up after real oneofs are known.
                        field_proto.oneof_index = -len(synthetic_oneofs)
                    proto.field.append(field_proto)
                case ast.MapField():
                    entry = self._build_map_entry(element, full_name, symbols)
                    proto.nested_type.append(entry)
                    proto.field.append(
                        _FDP(
                            name=element.name,
                            number=element.number,
                            label=_Label.REPEATED,
                            type=_Type.MESSAGE,
                            type_name=f".{full_name}.{entry.name}",
                        )
                    )
                case ast.OneOf():
                    index = len(proto.oneof_decl)
                    proto.oneof_decl.append(descriptor_pb.OneofDescriptorProto(name=element.name))
                    for member in element.elements:
                        if isinstance(member, ast.Field):
                            field_proto = self._build_field(member, full_name, syntax, symbols)
                            field_proto.oneof_index = index
                            proto.field.append(field_proto)
                        elif isinstance(member, ast.Group):
                            msg = f"{file_name}: groups are not supported ({full_name})"
                            raise ProtoCompileError(msg)
                case ast.Group():
                    msg = f"{file_name}: groups are not supported ({full_name}.{element.name})"
                    raise ProtoCompileError(msg)
                case ast.Extension():
                    msg = f"{file_name}: extensions are not supported ({full_name})"
                    raise ProtoCompileError(msg)
                case _:
                    # Reserved ranges, options and comments carry no data we need.
                    pass

        # Synthetic oneofs (one per proto3 optional field) come after real ones.
        real_count = len(proto.oneof_decl)
        for offset, name in enumerate(synthetic_oneofs):
            proto.oneof_decl.append(descriptor_pb.OneofDescriptorProto(name=f"_{name}"))
            for field_proto in proto.field:
                if field_proto.proto3_optional and field_proto.oneof_index == -(offset + 1):
                    field_proto.oneof_index = real_count + offset
        return proto

    def _build_field(
        self, element: ast.Field, scope: str, syntax: str, symbols: dict[str, str]
    ) -> descriptor_pb.FieldDescriptorProto:
        """Convert a field declaration into a ``FieldDescriptorProto``."""
        proto = _FDP(name=element.name, number=element.number)
        match element.cardinality:
            case ast.FieldCardinality.REPEATED:
                proto.label = _Label.REPEATED
            case ast.FieldCardinality.REQUIRED:
                if syntax == "proto3":
                    msg = f"{scope}.{element.name}: 'required' is not allowed in proto3"
                    raise ProtoCompileError(msg)
                proto.label = _Label.REQUIRED
            case _:
                proto.label = _Label.OPTIONAL
        _set_field_type(proto, element.type, scope, symbols)
        options = {option.name: option.value for option in element.options}
        field_options = descriptor_pb.FieldOptions()
        has_options = False
        if "packed" in options:
            field_options.packed = bool(options["packed"])
            has_options = True
        if "deprecated" in options:
            field_options.deprecated = bool(options["deprecated"])
            has_options = True
        if has_options:
            proto.options = field_options
        if "json_name" in options:
            proto.json_name = str(options["json_name"])
        if "default" in options:
            proto.default_value = _format_default(options["default"])
        return proto

    def _build_map_entry(
        self, element: ast.MapField, scope: str, symbols: dict[str, str]
    ) -> descriptor_pb.DescriptorProto:
        """Build the synthetic ``XxxEntry`` message protoc generates for a map."""
        if element.key_type not in SCALAR_TYPES or element.key_type in {"double", "float", "bytes"}:
            msg = f"{scope}.{element.name}: invalid map key type {element.key_type!r}"
            raise ProtoCompileError(msg)
        key = _FDP(name="key", number=1, label=_Label.OPTIONAL, type=SCALAR_TYPES[element.key_type])
        value = _FDP(name="value", number=2, label=_Label.OPTIONAL)
        _set_field_type(value, element.value_type, scope, symbols)
        return descriptor_pb.DescriptorProto(
            name=to_camel_case(element.name) + "Entry",
            field=[key, value],
            options=descriptor_pb.MessageOptions(map_entry=True),
        )


# --------------------------------------------------------------- helpers


def _set_field_type(
    proto: descriptor_pb.FieldDescriptorProto, type_name: str, scope: str, symbols: dict[str, str]
) -> None:
    """Fill ``type``/``type_name`` on a field from the declared type string."""
    if type_name in SCALAR_TYPES:
        proto.type = SCALAR_TYPES[type_name]
        return
    resolved, kind = resolve_type_name(type_name, scope, symbols)
    proto.type = _Type.MESSAGE if kind == "message" else _Type.ENUM
    proto.type_name = resolved


def _format_default(value: object) -> str:
    """Render a ``[default = ...]`` option the way descriptors store it (as text)."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, ast.Identifier):
        return value.name
    return str(value)


def _build_enum(element: ast.Enum) -> descriptor_pb.EnumDescriptorProto:
    """Convert an enum declaration into an ``EnumDescriptorProto``."""
    proto = descriptor_pb.EnumDescriptorProto(name=element.name)
    for member in element.elements:
        if isinstance(member, ast.EnumValue):
            proto.value.append(descriptor_pb.EnumValueDescriptorProto(name=member.name, number=member.number))
        elif isinstance(member, ast.Option) and member.name == "allow_alias":
            proto.options = descriptor_pb.EnumOptions(allow_alias=bool(member.value))
    return proto


def _collect_ast_symbols(scope: str, elements: Sequence[object], symbols: dict[str, str]) -> None:
    """Record message/enum names declared in parsed source (recursively)."""
    for element in elements:
        if isinstance(element, ast.Message):
            full = f"{scope}.{element.name}" if scope else element.name
            symbols[full] = "message"
            _collect_ast_symbols(full, element.elements, symbols)
            for child in element.elements:
                if isinstance(child, ast.MapField):
                    symbols[f"{full}.{to_camel_case(child.name)}Entry"] = "message"
        elif isinstance(element, ast.Enum):
            full = f"{scope}.{element.name}" if scope else element.name
            symbols[full] = "enum"


def _collect_descriptor_symbols(
    scope: str,
    messages: Sequence[descriptor_pb.DescriptorProto],
    enums: Sequence[descriptor_pb.EnumDescriptorProto],
    symbols: dict[str, str],
) -> None:
    """Record message/enum names declared in an existing descriptor (recursively)."""
    for enum in enums:
        symbols[f"{scope}.{enum.name}" if scope else enum.name] = "enum"
    for message in messages:
        full = f"{scope}.{message.name}" if scope else message.name
        symbols[full] = "message"
        _collect_descriptor_symbols(full, message.nested_type, message.enum_type, symbols)
