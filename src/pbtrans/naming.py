"""Tolerant name matching between protobuf identifiers and UCI XSD names.

Protobuf style guides recommend ``snake_case`` for field names and
``UPPER_SNAKE_CASE`` (usually prefixed with the enum's name) for enum values,
while the UCI schema uses ``PascalCase`` element names with occasional
underscores (``SystemID``, ``MA_PositionReport``, ``ID_Type``) and
``UPPER_SNAKE`` enum values without prefixes. A naive string comparison would
therefore miss almost every field.

Best practice: rather than trying to *convert* one style into the other (which
is lossy: is ``system_id`` ``SystemId`` or ``SystemID``?), we reduce every name
to a canonical *key* that ignores case and separators, and compare keys. The
functions here are pure (no I/O, no global state) so they are trivial to unit
test and safe to call from anywhere.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping

__all__ = [
    "canonical_key",
    "enum_value_candidates",
    "match_enum_value",
    "match_name",
    "split_words",
]

# Precompiled regular expressions. Compiling once at import time is cheaper
# than compiling on every call and documents the intent in one place.
_NON_ALNUM = re.compile(r"[^0-9A-Za-z]+")
# Splits "PositionReportDetailed" -> "Position Report Detailed" and
# "SystemIDType" -> "System ID Type" (an upper-case run followed by a
# capitalised word keeps the run together).
_WORD_BOUNDARY = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")


def canonical_key(name: str) -> str:
    """Return the comparison key for ``name``.

    The key is the name lower-cased with every non-alphanumeric character
    removed, so ``system_id``, ``SystemID``, ``systemId`` and ``SYSTEM-ID`` all
    produce ``"systemid"``.

    Args:
        name: Any identifier (protobuf field, XSD element, enum value...).

    Returns:
        The canonical key. An empty string is returned for an empty name.
    """
    return _NON_ALNUM.sub("", name).lower()


def split_words(name: str) -> list[str]:
    """Split an identifier into lower-case words.

    Handles snake_case, kebab-case, camelCase, PascalCase and acronym runs.

    Args:
        name: The identifier to split.

    Returns:
        The words in order, lower-cased. Empty segments are dropped.

    Example:
        >>> split_words("MA_PositionReportDetailed")
        ['ma', 'position', 'report', 'detailed']
    """
    words: list[str] = []
    for chunk in _NON_ALNUM.split(name):
        if chunk:
            words.extend(part.lower() for part in _WORD_BOUNDARY.split(chunk) if part)
    return words


def match_name(
    wanted: str,
    candidates: Iterable[str],
    aliases: Mapping[str, str] | None = None,
) -> str | None:
    """Find the candidate that corresponds to ``wanted``.

    Matching is attempted in decreasing order of strictness so that an exact
    match always wins over a fuzzy one:

    1. An explicit alias (``aliases[wanted]``) that names a candidate.
    2. An exact, case-sensitive match.
    3. A canonical-key match (see :func:`canonical_key`).

    Args:
        wanted: The name we are looking for (e.g. an XSD element name).
        candidates: The names available (e.g. protobuf field names).
        aliases: Optional user-supplied overrides mapping ``wanted`` to the
            candidate that should be used instead.

    Returns:
        The matching candidate, or ``None`` if nothing matches. If more than
        one candidate shares the canonical key, the first one wins; this is
        deterministic because callers pass candidates in declaration order.
    """
    pool = list(candidates)  # Materialise once: we may iterate several times.
    if aliases and wanted in aliases and aliases[wanted] in pool:
        return aliases[wanted]
    if wanted in pool:
        return wanted
    key = canonical_key(wanted)
    for candidate in pool:
        if canonical_key(candidate) == key:
            return candidate
    return None


def enum_value_candidates(proto_value_name: str, proto_enum_name: str) -> list[str]:
    """Produce the plausible spellings of a protobuf enum value.

    The protobuf style guide asks for enum values to be prefixed with the enum
    type name (``NAVIGATION_SOLUTION_STATE_ENUM_VALID``) to avoid C++ scoping
    collisions. UCI enumerations are unprefixed (``VALID``). We therefore try
    the full name first and then progressively strip the type-name prefix.

    Args:
        proto_value_name: The enum value as written in the .proto file.
        proto_enum_name: The short name of the enum type (``NavigationSolutionStateEnum``).

    Returns:
        Candidate spellings, most specific first, without duplicates.
    """
    candidates = [proto_value_name]
    value_words = split_words(proto_value_name)
    type_words = split_words(proto_enum_name)
    # Strip the longest leading run of words shared with the type name. We
    # also try a version without a trailing "enum"/"type" word, because the
    # prefix is often written without it (SYSTEM_SOURCE_ACTUAL for
    # SystemSourceEnum).
    prefixes = [type_words]
    if type_words and type_words[-1] in {"enum", "type"}:
        prefixes.append(type_words[:-1])
    for prefix in prefixes:
        if prefix and value_words[: len(prefix)] == prefix and len(value_words) > len(prefix):
            candidates.append("_".join(value_words[len(prefix) :]).upper())
    # De-duplicate while preserving order (dict keeps insertion order).
    return list(dict.fromkeys(candidates))


def match_enum_value(
    proto_value_name: str,
    proto_enum_name: str,
    xsd_values: Iterable[str],
    aliases: Mapping[str, str] | None = None,
) -> str | None:
    """Map a protobuf enum value name onto one of the XSD enumeration values.

    Args:
        proto_value_name: The protobuf enum value name.
        proto_enum_name: The short protobuf enum type name (used to strip prefixes).
        xsd_values: The enumeration values allowed by the XSD simple type.
        aliases: Optional explicit overrides, keyed by protobuf value name.

    Returns:
        The XSD value, or ``None`` when no candidate matches.
    """
    allowed = list(xsd_values)
    if aliases and proto_value_name in aliases:
        alias = aliases[proto_value_name]
        return alias if alias in allowed else None
    for candidate in enum_value_candidates(proto_value_name, proto_enum_name):
        found = match_name(candidate, allowed)
        if found is not None:
            return found
    return None
