"""Load protobuf schemas into a ``protobuf-py-pure`` :class:`~protobuf.Registry`.

Two input forms are accepted:

* ``.proto`` source files, compiled in pure Python by
  :mod:`pbtrans.proto_compiler`;
* serialized ``FileDescriptorSet`` files (``protoc --include_imports
  --descriptor_set_out=x.binpb`` or ``buf build -o x.binpb``), which cover every
  language feature, including the few the built-in compiler does not.

Best practice: callers ask for messages by name through
:func:`find_message`, which accepts the fully-qualified name, the short name or
a differently-cased spelling. That keeps configuration files readable and
avoids hard-coding package names that may change.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from pathlib import Path

from protobuf import DescMessage, Registry
from protobuf.wkt import FileDescriptorSet

from .naming import canonical_key
from .proto_compiler import ProtoCompiler

__all__ = [
    "DESCRIPTOR_SET_SUFFIXES",
    "SchemaLoadError",
    "find_message",
    "iter_messages",
    "load_registry",
]

#: File suffixes treated as serialized ``FileDescriptorSet`` files.
DESCRIPTOR_SET_SUFFIXES = frozenset({".binpb", ".pb", ".desc", ".protoset", ".dsc", ".fds"})


class SchemaLoadError(ValueError):
    """Raised when a schema cannot be loaded or a message cannot be found."""


def load_registry(paths: Sequence[str | Path], include_paths: Iterable[str | Path] = ()) -> Registry:
    """Build a registry from ``.proto`` files and/or descriptor sets.

    Args:
        paths: Schema files. ``.proto`` files are compiled; files with a suffix
            in :data:`DESCRIPTOR_SET_SUFFIXES` are read as descriptor sets.
        include_paths: Import search directories for ``.proto`` files.

    Returns:
        A registry containing every message and enum from the inputs and their
        imports.

    Raises:
        SchemaLoadError: If no paths are given, a suffix is unrecognised or a
            descriptor set is corrupt.
        pbtrans.proto_compiler.ProtoCompileError: If a ``.proto`` file is invalid.
    """
    if not paths:
        msg = "at least one schema file (.proto or descriptor set) is required"
        raise SchemaLoadError(msg)
    proto_files: list[Path] = []
    registry = Registry()
    for raw in paths:
        path = Path(raw)
        suffix = path.suffix.lower()
        if suffix == ".proto":
            proto_files.append(path)
        elif suffix in DESCRIPTOR_SET_SUFFIXES:
            registry.add(_load_descriptor_set(path))
        else:
            expected = ", ".join(sorted(DESCRIPTOR_SET_SUFFIXES))
            msg = f"{path}: unrecognised schema suffix {suffix!r} (expected .proto or one of {expected})"
            raise SchemaLoadError(msg)
    if proto_files:
        compiled = ProtoCompiler(include_paths).compile(proto_files)
        registry.add(FileDescriptorSet(file=compiled).to_registry())
    return registry


def _load_descriptor_set(path: Path) -> Registry:
    """Read one serialized ``FileDescriptorSet`` into a registry."""
    try:
        descriptor_set = FileDescriptorSet.from_binary(path.read_bytes())
        return descriptor_set.to_registry()
    except FileNotFoundError:
        raise
    except Exception as exc:  # Corrupt input can fail in many ways.
        msg = f"{path}: not a valid FileDescriptorSet: {exc}"
        raise SchemaLoadError(msg) from exc


def iter_messages(registry: Registry) -> list[DescMessage]:
    """Return every message descriptor in the registry, sorted by full name.

    Sorting makes error messages and ``--list`` output stable across runs.
    """
    return sorted(
        (item for item in registry if isinstance(item, DescMessage)),
        key=lambda desc: desc.type_name,
    )


def find_message(registry: Registry, name: str) -> DescMessage:
    """Look up a message by full name, short name or tolerant spelling.

    Resolution order (first unique hit wins):

    1. Exact fully-qualified name (``uci.v1.PositionReportDetailed``).
    2. Exact short name (``PositionReportDetailed``).
    3. Canonical key of the short name (``position_report_detailed``).

    Args:
        registry: Where to look.
        name: The name to find. A leading dot is ignored.

    Returns:
        The message descriptor.

    Raises:
        SchemaLoadError: If nothing matches, or a short name is ambiguous
            (the error lists the candidates so the user can qualify it).
    """
    wanted = name.lstrip(".")
    exact = registry.message(wanted)
    if exact is not None:
        return exact
    messages = iter_messages(registry)
    for matcher in (
        lambda d: d.name == wanted,
        lambda d: canonical_key(d.name) == canonical_key(wanted),
    ):
        hits = [desc for desc in messages if matcher(desc)]
        if len(hits) == 1:
            return hits[0]
        if len(hits) > 1:
            names = ", ".join(desc.type_name for desc in hits)
            msg = f"message name {name!r} is ambiguous; use one of: {names}"
            raise SchemaLoadError(msg)
    msg = f"message {name!r} not found in the loaded schema"
    raise SchemaLoadError(msg)
