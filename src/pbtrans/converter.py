"""Schema-driven conversion of decoded protobuf trees into UCI XML.

How it works
------------
The XSD drives the walk, not the protobuf. For the requested UCI message we
take its type's content model and visit each element declaration in schema
order (XSD sequences are ordered, so output order must follow the schema, not
the ``.proto``). For every element we look for a matching protobuf field:

1. an explicit override from the mapping config (``fields`` table);
2. a tolerant name match (``SystemID`` == ``system_id`` == ``systemId``) using
   :mod:`pbtrans.naming`, plus global ``aliases``.

Then:

* **simple elements** get the formatted field value (:mod:`pbtrans.values`);
* **complex elements** recurse into the matching sub-message;
* **choices** take the first branch that is backed by data the sender set;
* **wrapper elements** with no matching field (``MessageData`` when the proto
  has no ``message_data`` field) are filled from the *current* message
  ("pass-through"), so a flatter proto still converts;
* anything still missing comes from configured ``defaults``; required
  elements that remain empty produce a warning (an error in strict mode).

Shape mismatches handled automatically: a scalar protobuf field that targets
an ID-like complex element (``SystemID`` with a single required ``UUID``
child) is placed in that child; a single-field protobuf wrapper message that
targets a simple element is unwrapped.

Best practice: warnings produced while *trying* an option (a choice branch,
a pass-through attempt) are captured and discarded unless that option is
kept, so the report only contains problems with the actual output.
"""

from __future__ import annotations

import xml.etree.ElementTree as ET
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import Any

from .config import MappingConfig, MessageMapping, Transform
from .decoder import ProtoField, ProtoNode
from .naming import match_name
from .values import FormatOptions, SimpleTypeInfo, ValueConversionError, format_datetime, format_value
from .xsd_index import Choice, ElementDecl, Particle, SchemaIndex
from .xsd_index import Sequence as XsdSequence

__all__ = ["ConversionError", "ConversionResult", "Converter"]

#: How many nested pass-through levels are allowed. Two covers the UCI
#: pattern Message -> MessageData -> <Type>Data without risking a runaway walk.
MAX_PASSTHROUGH_DEPTH = 2


class ConversionError(ValueError):
    """Raised in strict mode, or when a message cannot be converted at all."""

    def __init__(self, message: str, warnings: Sequence[str] = ()) -> None:
        """Store the problems that caused the failure alongside the message."""
        super().__init__(message if not warnings else message + ":\n  " + "\n  ".join(warnings))
        self.warnings = list(warnings)


@dataclass(slots=True)
class ConversionResult:
    """The outcome of converting one payload.

    Attributes:
        uci_name: The UCI message produced.
        proto_name: The protobuf message it came from.
        element: The root XML element (namespaced).
        namespace: The UCI target namespace.
        warnings: Problems with the output (missing required data, values
            that could not be converted or were dropped).
        unmapped: Protobuf fields the sender set that did not end up in the
            XML. Usually a sign that a ``fields`` override is needed.
        source: The decoded payload the XML was built from. Kept so consumers
            such as the live link view can read fields that have no place in
            the UCI schema.
    """

    uci_name: str
    proto_name: str
    element: ET.Element
    namespace: str
    warnings: list[str] = field(default_factory=list)
    unmapped: list[str] = field(default_factory=list)
    source: ProtoNode | None = None

    @property
    def timestamp(self) -> str | None:
        """The message's own time (``MessageHeader/Timestamp``), as written in the XML.

        Every UCI message carries one; ``None`` if this one has none.
        """
        ns = f"{{{self.namespace}}}" if self.namespace else ""
        element = self.element.find(f"{ns}MessageHeader/{ns}Timestamp")
        return element.text if element is not None and element.text else None

    def to_xml(self, *, pretty: bool = True) -> str:
        """Serialize to an XML document string with the UCI default namespace."""
        root = self.element
        if pretty:
            root = _copy_element(root)
            ET.indent(root)
        body = ET.tostring(root, encoding="unicode", default_namespace=self.namespace or None)
        return '<?xml version="1.0" encoding="UTF-8"?>\n' + body + "\n"


@dataclass(slots=True)
class _Built:
    """Elements produced for one particle, and whether real data backed them."""

    elements: list[ET.Element] = field(default_factory=list)
    from_data: bool = False

    def extend(self, other: _Built) -> None:
        """Append another result, OR-ing the data flag."""
        self.elements.extend(other.elements)
        self.from_data = self.from_data or other.from_data


@dataclass(slots=True)
class _State:
    """Per-conversion mutable state (kept off the Converter so it is reusable)."""

    mapping: MessageMapping
    warnings: list[str] = field(default_factory=list)
    consumed: set[tuple[int, str]] = field(default_factory=set)
    passthrough_depth: int = 0


@dataclass(slots=True)
class _Trial:
    """The side effects of a tentative build, applied to the state only on commit."""

    warnings: list[str]
    consumed: set[tuple[int, str]]

    def commit(self, state: _State) -> None:
        """Keep this attempt's warnings and consumed-field marks."""
        state.warnings.extend(self.warnings)
        state.consumed |= self.consumed


class Converter:
    """Convert :class:`~pbtrans.decoder.ProtoNode` trees to UCI XML elements.

    A converter is cheap to call repeatedly: it holds only the schema index,
    configuration and a cache of simple-type lookups, never per-message state.
    """

    def __init__(self, index: SchemaIndex, config: MappingConfig, now: datetime | None = None) -> None:
        """Create a converter.

        Args:
            index: The loaded UCI schema.
            config: Mapping configuration.
            now: Time used for ``@now`` defaults (injectable for tests).
        """
        self._index = index
        self._config = config
        self._now = now
        self._ns = index.target_namespace
        self._simple_cache: dict[str, SimpleTypeInfo] = {}

    # ------------------------------------------------------------- public

    def convert(
        self,
        payload: ProtoNode,
        mapping: MessageMapping | None = None,
        context: Sequence[ProtoNode] = (),
    ) -> ConversionResult:
        """Convert one payload message.

        Args:
            payload: The decoded payload.
            mapping: Which UCI message to produce; looked up from the config
                by the payload's type name when omitted.
            context: Extra messages (typically the envelope) searched for the
                UCI message's *top-level* elements when the payload lacks
                them, e.g. a header carried by the envelope.

        Returns:
            The conversion result.

        Raises:
            ConversionError: If no mapping exists, or in strict mode when
                warnings were produced.
        """
        mapping = mapping or self._config.mapping_for(payload.type_name)
        if mapping is None:
            msg = f"no UCI mapping configured for protobuf message {payload.type_name}"
            raise ConversionError(msg)
        uci_name = self._index.resolve_element_name(mapping.uci)
        type_name = self._index.element_type(uci_name)
        state = _State(mapping=mapping)
        root, _ = self._build_complex(uci_name, type_name, [payload, *context], "", state)
        result = ConversionResult(
            uci_name=uci_name,
            proto_name=payload.type_name,
            element=root,
            namespace=self._ns,
            warnings=state.warnings,
            unmapped=_unmapped_fields(payload, state.consumed, payload.short_name),
            source=payload,
        )
        if self._config.conversion.strict and result.warnings:
            msg = f"{payload.type_name} -> {uci_name} failed in strict mode"
            raise ConversionError(msg, result.warnings)
        return result

    # ------------------------------------------------------ tree building

    def _tag(self, name: str) -> str:
        """Namespace-qualify an element name (UCI uses elementFormDefault=qualified)."""
        return f"{{{self._ns}}}{name}" if self._ns else name

    def _build_complex(
        self, name: str, type_name: str, scope: list[ProtoNode], path: str, state: _State
    ) -> tuple[ET.Element, bool]:
        """Build an element of a complex type from the messages in ``scope``.

        Returns:
            The element (possibly empty) and whether data backed any of it.
        """
        element = ET.Element(self._tag(name))
        built = self._build_particle(self._index.content_model(type_name), scope, path, state)
        element.extend(built.elements)
        return element, built.from_data

    def _build_particle(self, particle: Particle, scope: list[ProtoNode], path: str, state: _State) -> _Built:
        """Dispatch on the particle kind."""
        match particle:
            case ElementDecl():
                return self._build_element(particle, scope, path, state)
            case XsdSequence():
                result = _Built()
                for item in particle.items:
                    result.extend(self._build_particle(item, scope, path, state))
                return result
            case Choice():
                return self._build_choice(particle, scope, path, state)
        msg = f"unexpected particle {particle!r}"  # pragma: no cover - exhaustive above.
        raise TypeError(msg)

    def _build_choice(self, choice: Choice, scope: list[ProtoNode], path: str, state: _State) -> _Built:
        """Pick the first branch backed by data; fall back to defaults-only branches."""
        fallback: tuple[_Built, _Trial] | None = None
        touched: list[_Trial] = []  # Branches that matched data but built nothing.
        for branch in choice.items:
            with self._trial(state) as trial:
                built = self._build_particle(branch, scope, path, state)
            if built.from_data:
                trial.commit(state)
                return built
            if built.elements and fallback is None:
                fallback = (built, trial)
            if len(trial.consumed) > len(state.consumed):
                touched.append(trial)
        if fallback is not None:
            fallback[1].commit(state)
            return fallback[0]
        if choice.min_occurs > 0:
            for trial in touched:
                state.warnings.extend(trial.warnings)
            options = ", ".join(_particle_label(item) for item in choice.items)
            state.warnings.append(f"{path or '<root>'}: no data for required choice ({options})")
        return _Built()

    def _build_element(self, decl: ElementDecl, scope: list[ProtoNode], parent_path: str, state: _State) -> _Built:
        """Build zero or more occurrences of one element declaration."""
        path = f"{parent_path}/{decl.name}" if parent_path else decl.name
        proto_field = self._lookup(decl, scope, path, state)
        if self._index.is_simple(decl.type_name):
            return self._build_simple(decl, proto_field, path, state)
        return self._build_complex_element(decl, proto_field, scope, path, state)

    def _build_simple(self, decl: ElementDecl, proto_field: ProtoField | None, path: str, state: _State) -> _Built:
        """Build leaf elements from a scalar/enum field, a wrapper message or a default."""
        values: list[Any] = []
        implicit: list[Any] = []
        from_data = False
        if proto_field is not None:
            candidates = [_unwrap_scalar(v) for v in proto_field.values]
            candidates = [v for v in candidates if v is not None]
            if proto_field.present:
                values, from_data = candidates, bool(candidates)
            else:
                implicit = candidates
        if not values:
            default = self._default_for(path, state)
            if default is not None:
                values = default if isinstance(default, list) else [default]
        if not values and decl.required:
            # Proto3 implicit-presence scalars cannot tell "0" from "unset". With
            # no configured default, a required element gets the zero value
            # rather than nothing (empty strings are never useful, so skip them).
            values = [v for v in implicit if v != ""]
        if not values:
            if decl.required:
                state.warnings.append(f"{path}: required value missing")
            return _Built()
        values = self._limit(values, decl, path, state)
        info = self._simple_info(decl.type_name)
        options = self._format_options(path, state)
        result = _Built(from_data=from_data)
        for value in values:
            try:
                text = format_value(value, info, options)
            except ValueConversionError as exc:
                state.warnings.append(f"{path}: {exc}")
                continue
            leaf = ET.Element(self._tag(decl.name))
            leaf.text = text
            result.elements.append(leaf)
        return result

    def _build_complex_element(
        self,
        decl: ElementDecl,
        proto_field: ProtoField | None,
        scope: list[ProtoNode],
        path: str,
        state: _State,
    ) -> _Built:
        """Build complex elements from sub-messages, a wrapped scalar, pass-through or defaults."""
        result = _Built()
        if proto_field is not None and proto_field.present:
            nodes = [v for v in proto_field.values if isinstance(v, ProtoNode)]
            if nodes:
                for node in self._limit(nodes, decl, path, state):
                    element, from_data = self._build_complex(decl.name, decl.type_name, [node], path, state)
                    result.elements.append(element)
                    result.from_data = result.from_data or from_data
                return result
            wrapped = self._wrap_scalar(decl, proto_field, path, state)
            if wrapped is not None:
                return wrapped
        # No field: try filling the wrapper from the current message(s).
        attempt: _Trial | None = None
        if self._config.conversion.passthrough and state.passthrough_depth < MAX_PASSTHROUGH_DEPTH:
            state.passthrough_depth += 1
            try:
                with self._trial(state) as attempt:
                    element, from_data = self._build_complex(decl.name, decl.type_name, scope, path, state)
            finally:
                state.passthrough_depth -= 1
            if from_data:
                attempt.commit(state)
                return _Built([element], True)
        # Defaults only.
        with self._trial(state) as defaults:
            element, _ = self._build_complex(decl.name, decl.type_name, [], path, state)
        if len(element):
            defaults.commit(state)
            return _Built([element], False)
        if decl.required:
            # Explain *why* nothing could be built (e.g. a scalar where the XSD
            # wants structure), then report the missing element itself.
            if attempt is not None:
                state.warnings.extend(attempt.warnings)
            state.warnings.append(f"{path}: required element missing")
        return result

    def _wrap_scalar(self, decl: ElementDecl, proto_field: ProtoField, path: str, state: _State) -> _Built | None:
        """Place a scalar into an ID-like complex element's single required leaf.

        UCI wraps identifiers (``SystemID`` -> ``UUID`` + optional
        ``DescriptiveLabel``); protos often send the bare UUID.
        """
        children = self._index.child_elements(decl.type_name)
        required_simple = [c for c in children if c.required and self._index.is_simple(c.type_name)]
        required_complex = [c for c in children if c.required and not self._index.is_simple(c.type_name)]
        if len(required_simple) != 1 or required_complex:
            state.warnings.append(
                f"{path}: protobuf field {proto_field.name!r} is a scalar but the XSD element is complex"
            )
            return None
        # Let the leaf repeat as often as the wrapper may, so a repeated
        # scalar maps onto a repeated ID element one-to-one.
        target = replace(required_simple[0], max_occurs=decl.max_occurs)
        leaves = self._build_simple(target, proto_field, f"{path}/{target.name}", state)
        result = _Built(from_data=leaves.from_data)
        for leaf in leaves.elements:
            element = ET.Element(self._tag(decl.name))
            element.append(leaf)
            result.elements.append(element)
        return result

    # ------------------------------------------------------------ lookups

    def _lookup(self, decl: ElementDecl, scope: list[ProtoNode], path: str, state: _State) -> ProtoField | None:
        """Find the protobuf field for an XSD element (override, then name match)."""
        override = state.mapping.fields.get(path)
        for node in scope:
            if override:
                # An explicit override is authoritative: no fuzzy fallback, so
                # an unset override field never silently picks a different one.
                found = _resolve_dotted(node, override)
                if found is not None:
                    _mark_dotted_consumed(node, override, state.consumed)
                    return found
                continue
            found = _match_field(node, decl.name, self._config.aliases)
            if found is not None:
                state.consumed.add((id(node), found.name))
                return found
        return None

    def _simple_info(self, type_name: str) -> SimpleTypeInfo:
        """Cached built-in base and enumerations for a simple type."""
        info = self._simple_cache.get(type_name)
        if info is None:
            builtin = self._index.builtin_base(type_name).split(":", 1)[-1]
            info = SimpleTypeInfo(builtin, self._index.enumerations(type_name), type_name)
            self._simple_cache[type_name] = info
        return info

    def _format_options(self, path: str, state: _State) -> FormatOptions:
        """Options for one leaf: epoch unit, transform and enum aliases."""
        transform = state.mapping.transforms.get(path, Transform())
        enums = {**self._config.enums, **state.mapping.enums}
        return FormatOptions(
            epoch_unit=self._config.conversion.epoch_unit,
            scale=transform.scale,
            offset=transform.offset,
            wrap=transform.wrap,
            enum_aliases=enums or None,
        )

    def _default_for(self, path: str, state: _State) -> Any:
        """Configured default for an XSD path (message-specific wins), with tokens expanded."""
        value = state.mapping.defaults.get(path, self._config.defaults.get(path))
        if value == "@now":
            return format_datetime(self._now or datetime.now(UTC))
        if value == "@schema_version":
            return self._index.version or None
        return value

    def _limit(self, values: list[Any], decl: ElementDecl, path: str, state: _State) -> list[Any]:
        """Truncate to ``maxOccurs`` and warn about anything dropped."""
        if decl.max_occurs is not None and len(values) > decl.max_occurs:
            state.warnings.append(
                f"{path}: {len(values)} values but the XSD allows {decl.max_occurs}; extra values dropped"
            )
            return values[: decl.max_occurs]
        return values

    @contextmanager
    def _trial(self, state: _State) -> Iterator[_Trial]:
        """Run a tentative build whose warnings and consumed fields are kept only on commit.

        Choices and pass-through try several ways of building an element; only
        the one that is kept should affect the report.
        """
        saved_warnings, saved_consumed = state.warnings, state.consumed
        trial = _Trial(warnings=[], consumed=set(saved_consumed))
        state.warnings, state.consumed = trial.warnings, trial.consumed
        try:
            yield trial
        finally:
            state.warnings, state.consumed = saved_warnings, saved_consumed


# ------------------------------------------------------------------ helpers


def _match_field(node: ProtoNode, xsd_name: str, aliases: dict[str, str]) -> ProtoField | None:
    """Tolerantly find the field of ``node`` that corresponds to ``xsd_name``."""
    names = [f.name for f in node.fields]
    found = match_name(xsd_name, names, aliases)
    if found is not None:
        return node.get(found)
    by_json = {f.json_name: f for f in node.fields}
    found = match_name(xsd_name, list(by_json))
    return by_json[found] if found is not None else None


def _resolve_dotted(node: ProtoNode, dotted: str) -> ProtoField | None:
    """Follow ``a.b.c`` through singular sub-messages; ``None`` if any link is missing."""
    current: ProtoNode | None = node
    parts = dotted.split(".")
    for index, part in enumerate(parts):
        if current is None:
            return None
        found = current.get(part)
        if found is None:
            found = _match_field(current, part, {})
        if found is None:
            return None
        if index == len(parts) - 1:
            return found
        nested = [v for v in found.values if isinstance(v, ProtoNode)]
        current = nested[0] if nested else None
    return None


def _mark_dotted_consumed(node: ProtoNode, dotted: str, consumed: set[tuple[int, str]]) -> None:
    """Mark each link of a dotted override path as consumed."""
    current: ProtoNode | None = node
    for part in dotted.split("."):
        if current is None:
            return
        found = current.get(part) or _match_field(current, part, {})
        if found is None:
            return
        consumed.add((id(current), found.name))
        nested = [v for v in found.values if isinstance(v, ProtoNode)]
        current = nested[0] if nested else None


def _unwrap_scalar(value: Any) -> Any:
    """Turn a single-field wrapper message into its value; other values pass through."""
    if not isinstance(value, ProtoNode):
        return value
    present = value.present_fields()
    if len(present) == 1 and present[0].kind != "message" and len(present[0].values) == 1:
        return present[0].values[0]
    return None


def _unmapped_fields(node: ProtoNode, consumed: set[tuple[int, str]], path: str) -> list[str]:
    """List set protobuf fields that never made it into the XML (top-most only)."""
    missing: list[str] = []
    for proto_field in node.present_fields():
        field_path = f"{path}.{proto_field.name}"
        if (id(node), proto_field.name) not in consumed:
            missing.append(field_path)
        elif proto_field.kind == "message":
            for child in proto_field.values:
                if isinstance(child, ProtoNode):
                    missing.extend(_unmapped_fields(child, consumed, field_path))
    return missing


def _particle_label(particle: Particle) -> str:
    """Human-readable name of a choice branch for messages."""
    if isinstance(particle, ElementDecl):
        return particle.name
    return "(" + " ".join(_particle_label(item) for item in particle.items) + ")"


def _copy_element(element: ET.Element) -> ET.Element:
    """Deep-copy an element so pretty-printing never mutates the result."""
    return ET.fromstring(ET.tostring(element))
