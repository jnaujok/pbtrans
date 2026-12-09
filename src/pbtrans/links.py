"""Track communication links for the live link view.

A *link* is a connection to one neighbour node. Feeds report links in
different messages (a status message might carry signal strength and data
rates, a measurement message pointing angles), each with a list of per-link
entries. Which messages, which list, which field identifies the link and
what to show are all configuration (``[[links]]``, see
:class:`pbtrans.config.LinkSource`), so this module knows nothing about any
particular feed.

The tracker reads the decoded protobuf payload kept on each
:class:`~pbtrans.converter.ConversionResult` (``result.source``), not the
XML, because link details often have no place in the UCI schema.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from .config import LinkColumn, LinkSource
from .converter import ConversionResult
from .decoder import EnumValue, ProtoNode
from .naming import canonical_key
from .values import FormatOptions, apply_numeric_transform

__all__ = ["Link", "LinkTracker", "format_cell", "node_values"]


@dataclass
class Link:
    """What is known about one link.

    Attributes:
        key: The link's identity (the configured ``key`` field).
        cells: Column label -> display text.
        sources: UCI messages that have reported this link.
        updated: When it was last reported (tracker clock).
        updates: How many reports have been seen.
    """

    key: str
    cells: dict[str, str] = field(default_factory=dict)
    sources: set[str] = field(default_factory=set)
    updated: float = 0.0
    updates: int = 0


class LinkTracker:
    """Merge link reports from converted messages into one row per link.

    Args:
        sources: Where to find links (from ``config.links``).

    Example:
        >>> tracker = LinkTracker(config.links)
        >>> changed = tracker.update(result, now=time.time())
        >>> for link in tracker.links(): print(link.key, link.cells)
    """

    def __init__(self, sources: Sequence[LinkSource]) -> None:
        self._sources = list(sources)
        self._links: dict[str, Link] = {}

    @property
    def columns(self) -> list[str]:
        """Every column label, in configuration order, without duplicates."""
        return list(dict.fromkeys(label for source in self._sources for label in source.columns))

    def links(self) -> list[Link]:
        """All known links, sorted by key."""
        return [self._links[key] for key in sorted(self._links)]

    def update(self, result: ConversionResult, now: float) -> list[str]:
        """Read the links in one converted message.

        Args:
            result: A conversion result; ignored unless it has a ``source``
                payload matching a configured message.
            now: Timestamp to record as the update time.

        Returns:
            Keys of the links that were added or updated.
        """
        node = result.source
        if node is None:
            return []
        changed: list[str] = []
        for source in self._sources:
            if not _matches(source.message, node.type_name):
                continue
            items = node_values(node, source.items) if source.items else [node]
            for item in items:
                if not isinstance(item, ProtoNode):
                    continue
                keys = node_values(item, source.key)
                if not keys:
                    continue  # an entry without an identity cannot be tracked
                key = format_cell(keys[0])
                link = self._links.setdefault(key, Link(key))
                for label, column in source.columns.items():
                    values = node_values(item, column.path)
                    if values:
                        link.cells[label] = format_cell(values[0], column)
                link.sources.add(result.uci_name)
                link.updated = now
                link.updates += 1
                changed.append(key)
        return changed


def node_values(node: ProtoNode, path: str) -> list[Any]:
    """Collect the values at a dotted field path, flattening repeated fields.

    Field names match exactly first, then by canonical form, so ``LinkQuality``
    finds ``link_quality``.

    Args:
        node: Where to start.
        path: Dotted field names, e.g. ``status.entries.signal``.

    Returns:
        Every value found (empty when any step is missing or unset).
    """
    current: list[Any] = [node]
    for name in path.split("."):
        found: list[Any] = []
        for value in current:
            if isinstance(value, ProtoNode):
                proto_field = _field(value, name)
                if proto_field is not None and proto_field.present:
                    found.extend(proto_field.values)
        current = found
    return current


def format_cell(value: Any, column: LinkColumn | None = None) -> str:
    """Turn one field value into table text.

    Numbers get the column's transform and format; enums show their value
    name, timestamps their UTC time of day, durations their seconds.
    """
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, int | float):
        if column is None:
            return format(value, ".4g") if isinstance(value, float) else str(value)
        transform = column.transform
        options = FormatOptions(scale=transform.scale, offset=transform.offset, wrap=transform.wrap)
        number = apply_numeric_transform(value, options)
        if isinstance(number, int):
            return str(number)
        return format(number, column.format)
    if isinstance(value, EnumValue):
        return value.name
    if isinstance(value, datetime):
        return value.strftime("%H:%M:%S.%f")[:-3]
    if isinstance(value, timedelta):
        return f"{value.total_seconds():g} s"
    if isinstance(value, ProtoNode):
        return _summarize(value.present_fields())
    return str(value)


def _summarize(fields: Iterable[Any]) -> str:
    """A compact ``name=value`` rendering of a message, for odd configurations."""
    return " ".join(f"{f.name}={format_cell(f.values[0])}" for f in fields if f.values)


def _field(node: ProtoNode, name: str) -> Any:
    """Find a field by exact, then canonical, name."""
    exact = node.get(name)
    if exact is not None:
        return exact
    wanted = canonical_key(name)
    return next((f for f in node.fields if canonical_key(f.name) == wanted), None)


def _matches(configured: str, type_name: str) -> bool:
    """Whether a configured message name refers to ``type_name``."""
    short = type_name.rsplit(".", 1)[-1]
    return canonical_key(configured) in {canonical_key(type_name), canonical_key(short)}
