"""End-to-end pipeline: schema files + payload file -> UCI XML documents.

Inputs arrive wrapped in an *envelope* message (one ``.proto`` defines the
envelope and every payload type). The pipeline decodes the envelope, finds the
payload(s) inside it, looks up each payload's UCI mapping and converts it.

Keeping orchestration here, separate from decoding and conversion, follows the
single-responsibility principle: the CLI only parses arguments, and library
users can call :class:`Pipeline` directly.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from protobuf import DescMessage, Registry

from .config import MappingConfig, MessageMapping
from .converter import ConversionError, ConversionResult, Converter
from .decoder import PayloadFormat, ProtoNode, decode, detect_format, message_to_node
from .naming import match_name
from .proto_loader import find_message
from .xsd_index import SchemaIndex

__all__ = ["ExtractedPayload", "Pipeline", "extract_payloads"]

LOG = logging.getLogger(__name__)


@dataclass(slots=True)
class ExtractedPayload:
    """A payload found inside an envelope, with the mapping that applies to it."""

    node: ProtoNode
    mapping: MessageMapping
    envelope: ProtoNode | None = None
    field_name: str = ""


def extract_payloads(envelope: ProtoNode, config: MappingConfig) -> list[ExtractedPayload]:
    """Find the mapped payload message(s) inside an envelope.

    Rules, in order:

    1. If the top-level message itself has a mapping, it *is* the payload
       (files without an envelope work too).
    2. If ``envelope.payload_field`` is configured, only that field is used.
    3. Otherwise every set message field (including oneof members and
       repeated fields) whose type, or field name, has a mapping is a payload.
       Other set message fields (headers and the like) are left alone; the
       converter can still read them as context.

    Args:
        envelope: The decoded top-level message.
        config: Mapping configuration.

    Returns:
        The payloads, in field order.

    Raises:
        ConversionError: If no mapped payload is found.
    """
    direct = config.mapping_for(envelope.type_name)
    if direct is not None:
        return [ExtractedPayload(envelope, direct)]
    candidates = [f for f in envelope.present_fields() if f.kind == "message"]
    if config.payload_field:
        chosen = match_name(config.payload_field, [f.name for f in candidates])
        candidates = [f for f in candidates if f.name == chosen]
    payloads: list[ExtractedPayload] = []
    skipped: list[str] = []
    for proto_field in candidates:
        for value in proto_field.values:
            if not isinstance(value, ProtoNode):
                continue
            mapping = config.mapping_for(value.type_name) or config.mapping_for(proto_field.name)
            if mapping is None:
                LOG.debug("envelope field %r (%s) is not a mapped payload", proto_field.name, value.type_name)
                skipped.append(f"unmapped envelope field {proto_field.name} ({value.type_name})")
                continue
            payloads.append(ExtractedPayload(value, mapping, envelope, proto_field.name))
    if not payloads:
        configured = ", ".join(sorted(m.proto for m in config.messages.values())) or "none"
        msg = f"no mapped payload found in {envelope.type_name} (configured payload messages: {configured})"
        raise ConversionError(msg, skipped)
    return payloads


class Pipeline:
    """Decode payload files and convert them into UCI XML.

    Example:
        >>> pipeline = Pipeline(registry, index, config, envelope="Envelope")
        >>> for result in pipeline.convert_file("message.binpb"):
        ...     print(result.to_xml())
    """

    def __init__(
        self,
        registry: Registry,
        index: SchemaIndex,
        config: MappingConfig,
        envelope: str | None = None,
    ) -> None:
        """Wire the pipeline together.

        Args:
            registry: Loaded protobuf schema.
            index: Loaded UCI schema.
            config: Mapping configuration.
            envelope: Top-level message name; overrides ``config.envelope_message``.

        Raises:
            ValueError: If no envelope/top-level message name is available.
            pbtrans.proto_loader.SchemaLoadError: If the message is not in the schema.
        """
        name = envelope or config.envelope_message
        if not name:
            msg = "the top-level message is unknown: pass --message or set [envelope].message in the config"
            raise ValueError(msg)
        self.envelope: DescMessage = find_message(registry, name)
        self.config = config
        self.converter = Converter(index, config)

    def convert_nodes(self, nodes: Sequence[ProtoNode]) -> list[ConversionResult]:
        """Convert already-decoded envelopes, one result per payload."""
        results: list[ConversionResult] = []
        for node in nodes:
            for payload in extract_payloads(node, self.config):
                context = [payload.envelope] if payload.envelope is not None else []
                results.append(self.converter.convert(payload.node, payload.mapping, context))
        return results

    def convert_file(
        self,
        path: str | Path,
        fmt: PayloadFormat = PayloadFormat.AUTO,
        *,
        salvage: bool = False,
    ) -> list[ConversionResult]:
        """Decode one payload file and convert every payload in it.

        Args:
            path: The payload file (text, binary or delimited).
            fmt: The encoding, or ``AUTO``.
            salvage: For binary input, keep the complete fields of a
                truncated message (for example one cut off by a UDP datagram
                limit) instead of failing. Every result from a salvaged file
                carries a warning naming the dropped fields.

        Returns:
            One result per payload.
        """
        file_path = Path(path)
        data = file_path.read_bytes()
        if fmt is PayloadFormat.AUTO:
            fmt = detect_format(data, file_path)
        notice: str | None = None
        if salvage and fmt is PayloadFormat.BINARY:
            # Imported lazily: salvage is an opt-in recovery path.
            from .salvage import salvage_truncated  # noqa: PLC0415

            salvaged = salvage_truncated(data, self.envelope)
            if salvaged.truncated:
                data = salvaged.data
                dropped = ", ".join(salvaged.dropped)
                notice = f"input was truncated at {file_path.stat().st_size} bytes; dropped incomplete {dropped}"
        nodes = [message_to_node(m) for m in decode(data, self.envelope, fmt, file_path)]
        results = self.convert_nodes(nodes)
        if notice is not None:
            for result in results:
                result.warnings.insert(0, notice)
        return results
