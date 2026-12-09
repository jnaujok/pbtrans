"""pbtrans: convert protobuf messages (text or binary) into UCI XML.

Public API, in pipeline order:

* :func:`load_registry` / :func:`find_message` load the protobuf schema
  (``.proto`` files or descriptor sets) with ``protobuf-py-pure``.
* :func:`decode_file` decodes payloads into neutral :class:`ProtoNode` trees.
* :class:`SchemaIndex` indexes the UCI XSD.
* :class:`Converter` turns trees into XML, guided by a :class:`MappingConfig`.
* :class:`Pipeline` wires it all together, including envelope unwrapping.
"""

from __future__ import annotations

__version__ = "0.1.0"

from .config import MappingConfig, MessageMapping, load_config
from .converter import ConversionError, ConversionResult, Converter
from .decoder import PayloadFormat, ProtoNode, decode_file
from .pipeline import Pipeline
from .proto_loader import find_message, load_registry
from .xsd_index import SchemaIndex

__all__ = [
    "ConversionError",
    "ConversionResult",
    "Converter",
    "MappingConfig",
    "MessageMapping",
    "PayloadFormat",
    "Pipeline",
    "ProtoNode",
    "SchemaIndex",
    "__version__",
    "decode_file",
    "find_message",
    "load_config",
    "load_registry",
]
