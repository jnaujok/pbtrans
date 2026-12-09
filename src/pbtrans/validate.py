"""Optional full XSD validation of generated XML, using ``xmlschema``.

The converter already follows the schema's structure, but only a complete XSD
processor checks every facet (patterns, ranges, lengths). ``xmlschema`` is an
*optional* dependency (``poetry install --extras validate``) because building
the full A-GRA model takes roughly a minute; the schema object is cached per
process so only the first validation pays that price.

Best practice: optional dependencies are imported lazily inside functions, so
importing :mod:`pbtrans` never fails just because an extra is missing.
"""

from __future__ import annotations

import functools
import re
from pathlib import Path
from typing import Any

from .xsd_index import resolve_include

__all__ = ["ValidationUnavailableError", "load_validator", "patched_schema_source", "validate_xml"]

_INCLUDE = re.compile(r'(<xs:include\s+schemaLocation=")([^"]+)(")')


class ValidationUnavailableError(RuntimeError):
    """Raised when validation is requested but ``xmlschema`` is not installed."""


def patched_schema_source(xsd_path: Path) -> str:
    """Return the schema text with broken ``xs:include`` locations repaired.

    The upstream A-GRA 6.0a schema includes ``A-GRA_SecurityMarkings_v6_0.xsd``
    but ships the file as ``A-GRA_SecurityMarkings_v6_0_a.xsd``. We reuse the
    index's repair rule (a single sibling file starting with the same stem) and
    rewrite the location in memory; the file on disk is never modified.

    Args:
        xsd_path: The main schema file.

    Returns:
        The (possibly patched) schema text.
    """
    text = xsd_path.read_text(encoding="utf-8")

    def repair(match: re.Match[str]) -> str:
        location = match.group(2)
        if (xsd_path.parent / location).is_file():
            return match.group(0)
        fixed = resolve_include(xsd_path, location)
        return f"{match.group(1)}{fixed.name}{match.group(3)}"

    return _INCLUDE.sub(repair, text)


@functools.cache
def load_validator(xsd_path: str) -> Any:
    """Build (once per process) an ``xmlschema`` validator for ``xsd_path``.

    Raises:
        ValidationUnavailableError: If ``xmlschema`` is not installed.
    """
    try:
        import xmlschema  # noqa: PLC0415 - optional dependency, imported lazily.
    except ImportError as exc:
        msg = "XSD validation needs the optional 'xmlschema' package: poetry install --extras validate"
        raise ValidationUnavailableError(msg) from exc
    path = Path(xsd_path)
    return xmlschema.XMLSchema(patched_schema_source(path), base_url=str(path.parent))


def validate_xml(xml_text: str, xsd_path: str | Path) -> list[str]:
    """Validate an XML document against the schema.

    Args:
        xml_text: The document.
        xsd_path: The main schema file.

    Returns:
        Human-readable validation errors; empty when the document is valid.
    """
    validator = load_validator(str(Path(xsd_path).resolve()))
    return [f"{error.path}: {error.reason}" for error in validator.iter_errors(xml_text)]
