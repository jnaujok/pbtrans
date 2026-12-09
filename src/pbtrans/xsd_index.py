"""A small, fast index of the UCI XSD: just what the converter needs.

Why not use a full XSD library for everything? ``xmlschema`` builds a complete
XSD 1.0 model of the 160,000-line A-GRA schema, which takes over a minute.
The converter only needs to know, for any type, its child elements in order,
their cardinality, and for simple types the built-in base type and allowed
enumeration values. Parsing the schema with :mod:`xml.etree.ElementTree` and
indexing those facts takes a couple of seconds. Full validation stays
available as an optional extra (see :mod:`pbtrans.validate`).

Supported XSD constructs (everything the A-GRA schema uses): global
``element``/``complexType``/``simpleType``, ``sequence``, ``choice``,
``complexContent/extension``, ``simpleType/restriction`` with facets, and
``include``. Anything else is reported as :class:`XsdError` rather than being
silently ignored.

Best practice: the index is built from immutable dataclasses so it can be
cached, shared between threads and compared in tests.
"""

from __future__ import annotations

import logging
import xml.etree.ElementTree as ET
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path

from .naming import canonical_key

__all__ = [
    "XS_NS",
    "Choice",
    "ComplexType",
    "ElementDecl",
    "Particle",
    "SchemaIndex",
    "Sequence",
    "SimpleType",
    "XsdError",
    "iter_elements",
    "resolve_include",
]

LOG = logging.getLogger(__name__)

#: The XML Schema namespace.
XS_NS = "http://www.w3.org/2001/XMLSchema"
_XS = f"{{{XS_NS}}}"
#: Prefix used internally for built-in types, e.g. ``xs:double``.
BUILTIN_PREFIX = "xs:"
#: Facets recorded on simple types (others are ignored as irrelevant to output).
_FACETS = frozenset(
    {
        "pattern",
        "length",
        "minLength",
        "maxLength",
        "minInclusive",
        "maxInclusive",
        "minExclusive",
        "maxExclusive",
        "whiteSpace",
        "totalDigits",
        "fractionDigits",
    }
)


class XsdError(ValueError):
    """Raised for unreadable schemas or unsupported XSD constructs."""


@dataclass(frozen=True, slots=True)
class ElementDecl:
    """A local element declaration inside a content model.

    Attributes:
        name: The element name (no prefix).
        type_name: Its type: a schema type name or ``xs:<builtin>``.
        min_occurs: Minimum occurrences.
        max_occurs: Maximum occurrences, ``None`` meaning unbounded.
    """

    name: str
    type_name: str
    min_occurs: int = 1
    max_occurs: int | None = 1

    @property
    def required(self) -> bool:
        """``True`` when the element must appear at least once."""
        return self.min_occurs > 0

    @property
    def repeatable(self) -> bool:
        """``True`` when the element may appear more than once."""
        return self.max_occurs is None or self.max_occurs > 1


@dataclass(frozen=True, slots=True)
class Sequence:
    """An ``xs:sequence``: items must appear in this order."""

    items: tuple[Particle, ...]
    min_occurs: int = 1
    max_occurs: int | None = 1


@dataclass(frozen=True, slots=True)
class Choice:
    """An ``xs:choice``: exactly one of the items appears (per occurrence)."""

    items: tuple[Particle, ...]
    min_occurs: int = 1
    max_occurs: int | None = 1


#: Anything that can appear in a content model.
Particle = ElementDecl | Sequence | Choice


@dataclass(frozen=True, slots=True)
class ComplexType:
    """A named complex type.

    Attributes:
        name: The type name.
        base: The base type for ``complexContent/extension``, else ``None``.
        content: The type's own content model (excluding the base's).
        abstract: Whether the type is abstract.
    """

    name: str
    base: str | None
    content: Sequence | Choice | None
    abstract: bool = False


@dataclass(frozen=True, slots=True)
class SimpleType:
    """A named simple type (a restriction of another simple type).

    Attributes:
        name: The type name.
        base: The restricted base (schema type name or ``xs:<builtin>``).
        enumerations: Allowed values, in schema order (empty if unrestricted).
        facets: Other facets, e.g. ``{"maxLength": "256"}``; patterns are
            joined in a tuple under ``"pattern"`` because there may be several.
    """

    name: str
    base: str
    enumerations: tuple[str, ...] = ()
    facets: dict[str, str | tuple[str, ...]] = field(default_factory=dict)


@dataclass
class SchemaIndex:
    """Lookup tables for one schema (and its includes).

    Build with :meth:`load`; query with the helper methods. All type names are
    local names without prefixes; built-ins are ``xs:<name>``.
    """

    target_namespace: str = ""
    version: str = ""
    elements: dict[str, str] = field(default_factory=dict)
    complex_types: dict[str, ComplexType] = field(default_factory=dict)
    simple_types: dict[str, SimpleType] = field(default_factory=dict)
    source_files: list[str] = field(default_factory=list)

    # ------------------------------------------------------------ building

    @classmethod
    def load(cls, path: str | Path) -> SchemaIndex:
        """Parse a schema file and everything it includes.

        Broken ``schemaLocation`` references are repaired when an obviously
        intended file exists next to the schema: the upstream A-GRA 6.0a
        schema includes ``A-GRA_SecurityMarkings_v6_0.xsd`` but ships
        ``A-GRA_SecurityMarkings_v6_0_a.xsd``. A warning is logged.

        Args:
            path: The main ``.xsd`` file.

        Returns:
            The populated index.

        Raises:
            XsdError: If a file cannot be parsed or uses unsupported constructs.
            FileNotFoundError: If ``path`` does not exist.
        """
        index = cls()
        main = Path(path)
        if not main.is_file():
            msg = f"schema not found: {main}"
            raise FileNotFoundError(msg)
        pending = [main.resolve()]
        seen: set[Path] = set()
        first = True
        while pending:
            current = pending.pop()
            if current in seen:
                continue
            seen.add(current)
            root = _parse_xml(current)
            if first:
                index.target_namespace = root.get("targetNamespace", "")
                index.version = root.get("version", "")
                first = False
            index.source_files.append(str(current))
            for child in root:
                if child.tag == f"{_XS}include":
                    pending.append(resolve_include(current, child.get("schemaLocation", "")))
                else:
                    index._add_global(child, current)
        return index

    def _add_global(self, node: ET.Element, source: Path) -> None:
        """Record one top-level schema component."""
        tag = _local(node.tag)
        name = node.get("name", "")
        match tag:
            case "element":
                type_name = node.get("type")
                if type_name is None:
                    msg = f"{source}: global element {name!r} without a type= attribute is not supported"
                    raise XsdError(msg)
                self.elements[name] = _strip_prefix(type_name)
            case "complexType":
                self.complex_types[name] = _parse_complex_type(node, source)
            case "simpleType":
                self.simple_types[name] = _parse_simple_type(node, source)
            case "annotation" | "import":
                pass
            case _:
                if not callable(node.tag):  # Comments/processing instructions.
                    msg = f"{source}: unsupported top-level construct xs:{tag}"
                    raise XsdError(msg)

    # ------------------------------------------------------------- queries

    def element_type(self, element_name: str) -> str:
        """Return the type of a global element.

        Raises:
            XsdError: If the element is unknown (with near-miss suggestions).
        """
        if element_name in self.elements:
            return self.elements[element_name]
        key = canonical_key(element_name)
        near = [name for name in self.elements if canonical_key(name) == key]
        if len(near) == 1:
            return self.elements[near[0]]
        msg = f"no global element {element_name!r} in schema"
        raise XsdError(msg)

    def resolve_element_name(self, element_name: str) -> str:
        """Return the schema's spelling of a global element name (tolerant)."""
        if element_name in self.elements:
            return element_name
        key = canonical_key(element_name)
        for name in self.elements:
            if canonical_key(name) == key:
                return name
        msg = f"no global element {element_name!r} in schema"
        raise XsdError(msg)

    def is_simple(self, type_name: str) -> bool:
        """``True`` for built-in and named simple types."""
        return type_name.startswith(BUILTIN_PREFIX) or type_name in self.simple_types

    def builtin_base(self, type_name: str) -> str:
        """Follow restriction chains down to the ``xs:`` built-in type.

        Raises:
            XsdError: For unknown types or restriction cycles.
        """
        seen: set[str] = set()
        current = type_name
        while not current.startswith(BUILTIN_PREFIX):
            if current in seen:
                msg = f"restriction cycle at {current!r}"
                raise XsdError(msg)
            seen.add(current)
            simple = self.simple_types.get(current)
            if simple is None:
                msg = f"unknown simple type {current!r}"
                raise XsdError(msg)
            current = simple.base
        return current

    def enumerations(self, type_name: str) -> tuple[str, ...]:
        """Return enumeration values for a simple type (nearest restriction wins)."""
        current = type_name
        while current in self.simple_types:
            simple = self.simple_types[current]
            if simple.enumerations:
                return simple.enumerations
            current = simple.base
        return ()

    def facets(self, type_name: str) -> dict[str, str | tuple[str, ...]]:
        """Merge facets along the restriction chain (derived types override)."""
        chain: list[SimpleType] = []
        current = type_name
        while current in self.simple_types:
            chain.append(self.simple_types[current])
            current = self.simple_types[current].base
        merged: dict[str, str | tuple[str, ...]] = {}
        for simple in reversed(chain):
            merged.update(simple.facets)
        return merged

    def content_model(self, type_name: str) -> Sequence:
        """Return the full content of a complex type, base content first.

        For ``complexContent/extension`` the effective model is the base's
        content followed by the extension's, exactly as XSD specifies.

        Raises:
            XsdError: If the type is unknown.
        """
        chain: list[ComplexType] = []
        current: str | None = type_name
        while current is not None:
            complex_type = self.complex_types.get(current)
            if complex_type is None:
                msg = f"unknown complex type {current!r}"
                raise XsdError(msg)
            chain.append(complex_type)
            current = complex_type.base
        items: list[Particle] = [ct.content for ct in reversed(chain) if ct.content is not None]
        return Sequence(items=tuple(items))

    def child_elements(self, type_name: str) -> list[ElementDecl]:
        """All element declarations reachable in a type's content, in order."""
        return list(iter_elements(self.content_model(type_name)))


# ------------------------------------------------------------------ helpers


def iter_elements(particle: Particle) -> Iterator[ElementDecl]:
    """Yield every :class:`ElementDecl` inside a particle, depth first."""
    if isinstance(particle, ElementDecl):
        yield particle
        return
    for item in particle.items:
        yield from iter_elements(item)


def _parse_xml(path: Path) -> ET.Element:
    """Parse an XML file, wrapping errors with the file name."""
    try:
        return ET.parse(path).getroot()
    except ET.ParseError as exc:
        msg = f"{path}: invalid XML: {exc}"
        raise XsdError(msg) from exc


def resolve_include(including: Path, location: str) -> Path:
    """Find the file an ``xs:include`` points to, repairing near misses.

    Raises:
        XsdError: If the location is empty or no plausible file exists.
    """
    if not location:
        msg = f"{including}: xs:include without schemaLocation"
        raise XsdError(msg)
    target = (including.parent / location).resolve()
    if target.is_file():
        return target
    # Look for a sibling whose name starts with the requested stem, e.g.
    # "..._v6_0.xsd" -> "..._v6_0_a.xsd".
    stem = Path(location).stem
    candidates = sorted(p for p in target.parent.glob(f"{stem}*{target.suffix}") if p.is_file())
    if len(candidates) == 1:
        LOG.warning("include %r not found; using %s instead", location, candidates[0].name)
        return candidates[0].resolve()
    msg = f"{including}: included schema {location!r} not found"
    raise XsdError(msg)


def _local(tag: str | Callable[..., object]) -> str:
    """Strip the ``{namespace}`` part of an ElementTree tag."""
    if not isinstance(tag, str):
        return ""
    return tag.rsplit("}", 1)[-1]


def _strip_prefix(qname: str) -> str:
    """Turn ``uci:Foo`` into ``Foo`` and ``xs:double`` into ``xs:double``.

    The A-GRA schema uses ``xs`` for XML Schema and ``uci`` for its own
    namespace; we keep the ``xs:`` marker for built-ins and drop the rest.
    """
    if ":" not in qname:
        return qname
    prefix, local = qname.split(":", 1)
    return f"{BUILTIN_PREFIX}{local}" if prefix in {"xs", "xsd"} else local


def _occurs(node: ET.Element) -> tuple[int, int | None]:
    """Read ``minOccurs``/``maxOccurs`` (defaults 1/1, ``unbounded`` -> None)."""
    min_occurs = int(node.get("minOccurs", "1"))
    raw_max = node.get("maxOccurs", "1")
    max_occurs = None if raw_max == "unbounded" else int(raw_max)
    return min_occurs, max_occurs


def _parse_particle(node: ET.Element, source: Path) -> Particle:
    """Parse ``element``, ``sequence`` or ``choice`` recursively."""
    tag = _local(node.tag)
    min_occurs, max_occurs = _occurs(node)
    if tag == "element":
        type_name = node.get("type")
        if type_name is None:
            label = node.get("name") or node.get("ref")
            msg = f"{source}: local element {label!r} must have type= (anonymous types and ref= are not supported)"
            raise XsdError(msg)
        return ElementDecl(node.get("name", ""), _strip_prefix(type_name), min_occurs, max_occurs)
    if tag in {"sequence", "choice"}:
        items = tuple(_parse_particle(child, source) for child in node if _local(child.tag) not in {"annotation", ""})
        cls = Sequence if tag == "sequence" else Choice
        return cls(items=items, min_occurs=min_occurs, max_occurs=max_occurs)
    msg = f"{source}: unsupported content particle xs:{tag}"
    raise XsdError(msg)


def _parse_complex_type(node: ET.Element, source: Path) -> ComplexType:
    """Parse a named ``xs:complexType``."""
    name = node.get("name", "")
    abstract = node.get("abstract", "false") == "true"
    base: str | None = None
    content: Sequence | Choice | None = None
    for child in node:
        tag = _local(child.tag)
        if tag in {"annotation", ""}:
            continue
        if tag in {"sequence", "choice"}:
            particle = _parse_particle(child, source)
            assert not isinstance(particle, ElementDecl)
            content = particle
        elif tag == "complexContent":
            extension = child.find(f"{_XS}extension")
            if extension is None:
                msg = f"{source}: complexType {name!r}: only complexContent/extension is supported"
                raise XsdError(msg)
            base = _strip_prefix(extension.get("base", ""))
            for ext_child in extension:
                if _local(ext_child.tag) in {"sequence", "choice"}:
                    particle = _parse_particle(ext_child, source)
                    assert not isinstance(particle, ElementDecl)
                    content = particle
                elif _local(ext_child.tag) not in {"annotation", ""}:
                    msg = f"{source}: complexType {name!r}: unsupported xs:{_local(ext_child.tag)} in extension"
                    raise XsdError(msg)
        else:
            msg = f"{source}: complexType {name!r}: unsupported xs:{tag}"
            raise XsdError(msg)
    return ComplexType(name=name, base=base, content=content, abstract=abstract)


def _parse_simple_type(node: ET.Element, source: Path) -> SimpleType:
    """Parse a named ``xs:simpleType`` (restrictions only)."""
    name = node.get("name", "")
    restriction = node.find(f"{_XS}restriction")
    if restriction is None:
        msg = f"{source}: simpleType {name!r}: only xs:restriction is supported"
        raise XsdError(msg)
    enumerations: list[str] = []
    patterns: list[str] = []
    facets: dict[str, str | tuple[str, ...]] = {}
    for facet in restriction:
        tag = _local(facet.tag)
        value = facet.get("value", "")
        if tag == "enumeration":
            enumerations.append(value)
        elif tag == "pattern":
            patterns.append(value)
        elif tag in _FACETS:
            facets[tag] = value
    if patterns:
        facets["pattern"] = tuple(patterns)
    return SimpleType(
        name=name,
        base=_strip_prefix(restriction.get("base", "xs:string")),
        enumerations=tuple(enumerations),
        facets=facets,
    )
