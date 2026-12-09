"""Mapping configuration: how protobuf messages and fields line up with UCI XML.

Automatic name matching (see :mod:`pbtrans.naming`) handles most fields, but
real schemas always have a few that need a human decision: a field called
``snr_db`` that belongs in ``SignalToNoiseRatio``, a latitude sent in degrees
when UCI wants radians, a security marking the sender never transmits. Those
decisions live in a TOML file, never in code, so they can be reviewed and
changed without a release.

The built-in defaults (``default_config.toml`` in this package) are always
loaded first; a user file is merged on top, so it only needs the differences.

Example user file::

    [envelope]
    message = "acme.uci.Envelope"

    [messages.LinkMeasurements]
    uci = "CommTerminalActivity"

    [messages.LinkMeasurements.fields]
    "MessageData/Activity/LinkStatistics/SignalToNoiseRatio" = "snr_db"

    [messages.PositionReportDetailed.transforms]
    "MessageData/PositionReportData/Kinematics/Position/AbsolutePoint/Latitude" = { scale = 0.017453292519943295 }
"""

from __future__ import annotations

import math
import tomllib
from dataclasses import dataclass, field
from importlib import resources
from pathlib import Path
from typing import Any

from .naming import canonical_key

__all__ = [
    "WRAP_SHORTHANDS",
    "ConfigError",
    "Conversion",
    "KafkaSettings",
    "LinkColumn",
    "LinkSource",
    "MappingConfig",
    "MessageMapping",
    "Transform",
    "load_config",
    "merge_dicts",
]


class ConfigError(ValueError):
    """Raised for malformed configuration files."""


@dataclass(frozen=True, slots=True)
class Transform:
    """A numeric transform applied before formatting: ``value * scale + offset``.

    ``wrap`` (optional) then folds the result into the half-open range
    ``[low, high)``, which is how out-of-range angles such as -7 rad are
    brought back to about -0.72 rad. TOML accepts a ``[low, high]`` array or one of
    the shorthands in :data:`WRAP_SHORTHANDS`.
    """

    scale: float | None = None
    offset: float | None = None
    wrap: tuple[float, float] | None = None


# Named ranges for the ``wrap`` transform option. Keeping the full-precision
# constants here means users never have to type pi into a config file.
WRAP_SHORTHANDS: dict[str, tuple[float, float]] = {
    "pi": (-math.pi, math.pi),
    "2pi": (0.0, 2 * math.pi),
    "180": (-180.0, 180.0),
    "360": (0.0, 360.0),
}


@dataclass(slots=True)
class MessageMapping:
    """How one protobuf payload message becomes one UCI message.

    Attributes:
        proto: The protobuf message name this mapping applies to.
        uci: The UCI global element (message) name to produce.
        fields: XSD path -> protobuf field path overrides (dotted, relative to
            the proto message that matched the XSD parent element).
        defaults: XSD path -> literal value used when the payload has no data.
        transforms: XSD path -> numeric transform.
        enums: Protobuf enum value name -> XSD enumeration value.
    """

    proto: str
    uci: str
    fields: dict[str, str] = field(default_factory=dict)
    defaults: dict[str, Any] = field(default_factory=dict)
    transforms: dict[str, Transform] = field(default_factory=dict)
    enums: dict[str, str] = field(default_factory=dict)


@dataclass(slots=True)
class Conversion:
    """Global conversion options.

    Attributes:
        epoch_unit: Unit of numeric timestamps mapped to ``xs:dateTime``.
        passthrough: Allow an XSD wrapper element with no matching protobuf
            field to be filled from the current protobuf message (e.g.
            ``MessageData`` when the proto puts its fields at top level).
        strict: Treat warnings (missing required data, dropped values) as errors.
        pretty: Indent the XML output.
        salvage: Convert the complete part of truncated binary messages
            instead of failing (see :mod:`pbtrans.salvage`). Turn this on
            for feeds that routinely arrive cut off, such as one message per
            UDP datagram; ``--salvage`` does the same for one run.
    """

    epoch_unit: str = "s"
    passthrough: bool = True
    strict: bool = False
    pretty: bool = True
    salvage: bool = False


#: Placeholders allowed in ``[kafka].topic``. ``message`` is the UCI message
#: name (e.g. ``PositionReportDetailed``); ``proto`` is the short protobuf
#: message name it came from.
TOPIC_PLACEHOLDERS = frozenset({"message", "proto"})

#: Default ``[kafka].topic`` template.
DEFAULT_TOPIC = "{message}"

#: Values accepted for ``[kafka].key``.
KAFKA_KEYS = frozenset({"system_id", "none"})


@dataclass(slots=True)
class KafkaSettings:
    """Where and how converted messages are published.

    Attributes:
        bootstrap_servers: Comma-separated ``host:port`` list. The
            ``KAFKA_HOST``/``KAFKA_PORT`` environment variables and
            ``--bootstrap-servers`` override it; the fallback is
            ``localhost:9092``.
        topic: Topic name template. The default, ``{message}``, names each
            topic after its UCI message (``PositionReportDetailed``). See
            :data:`TOPIC_PLACEHOLDERS`.
        topics: UCI message name -> fixed topic, overriding ``topic``.
        skip: UCI message names that are converted but never published.
        key: ``system_id`` keys each record on the sending system's UUID
            (``MessageHeader/SystemID/UUID``) so one system's messages stay in
            order within a partition; ``none`` sends unkeyed records.
        client: Extra settings passed unchanged to the Kafka client, for
            example ``"security.protocol" = "SASL_SSL"``. Keep secrets out
            of committed files; use environment-specific configs.
    """

    bootstrap_servers: str = ""
    topic: str = DEFAULT_TOPIC
    topics: dict[str, str] = field(default_factory=dict)
    skip: frozenset[str] = frozenset()
    key: str = "system_id"
    client: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class LinkColumn:
    """One column of the live link view.

    Attributes:
        path: Dotted protobuf field path, relative to one link item.
        transform: Applied to numbers before display (e.g. radians to
            degrees with ``scale`` and ``wrap``).
        format: A :func:`format` spec for numbers, e.g. ``".2f"``.
    """

    path: str
    transform: Transform = field(default_factory=Transform)
    format: str = ".4g"


@dataclass(slots=True)
class LinkSource:
    """Where the live link view finds links in one protobuf message.

    Several sources can describe the same links (for example status and
    measurement messages); rows are merged by ``key``.

    Attributes:
        message: Protobuf message name (full, short or any case).
        items: Dotted path to the repeated field holding one entry per link.
            Empty means the message itself is one link.
        key: Dotted path, relative to an item, that identifies the link.
        columns: Column label -> what to show.
    """

    message: str
    items: str
    key: str
    columns: dict[str, LinkColumn] = field(default_factory=dict)


@dataclass(slots=True)
class MappingConfig:
    """The complete, merged configuration.

    Attributes:
        envelope_message: The top-level protobuf message in each input file.
        payload_field: Envelope field holding the payload; empty means "find
            the set message field whose type is mapped".
        messages: Message mappings keyed by canonical protobuf name.
        aliases: XSD element name -> protobuf field name, applied everywhere.
        defaults: XSD path -> value, applied to every UCI message.
        enums: Protobuf enum value -> XSD value, applied everywhere.
        conversion: Global options.
        kafka: Publishing options (``[kafka]``).
        links: Sources for the live link view (``[[links]]``).
    """

    envelope_message: str = ""
    payload_field: str = ""
    messages: dict[str, MessageMapping] = field(default_factory=dict)
    aliases: dict[str, str] = field(default_factory=dict)
    defaults: dict[str, Any] = field(default_factory=dict)
    enums: dict[str, str] = field(default_factory=dict)
    conversion: Conversion = field(default_factory=Conversion)
    kafka: KafkaSettings = field(default_factory=KafkaSettings)
    links: list[LinkSource] = field(default_factory=list)

    def mapping_for(self, proto_name: str) -> MessageMapping | None:
        """Find the mapping for a protobuf message (full or short name, any case).

        Args:
            proto_name: Fully-qualified or short message name.

        Returns:
            The mapping, or ``None`` if the message is not configured.
        """
        for candidate in (proto_name, proto_name.rsplit(".", 1)[-1]):
            found = self.messages.get(canonical_key(candidate))
            if found is not None:
                return found
        return None


def merge_dicts(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    """Recursively merge two TOML-like dictionaries; ``override`` wins.

    Args:
        base: The lower-priority values (not modified).
        override: The higher-priority values (not modified).

    Returns:
        A new merged dictionary.
    """
    merged = dict(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = merge_dicts(merged[key], value)
        else:
            merged[key] = value
    return merged


def load_config(path: str | Path | None = None, *, use_defaults: bool = True) -> MappingConfig:
    """Load the built-in defaults, then merge an optional user file on top.

    Args:
        path: A TOML file, or ``None`` for defaults only.
        use_defaults: Set ``False`` to ignore the built-in defaults (tests).

    Returns:
        The parsed configuration.

    Raises:
        ConfigError: If the TOML is invalid or has wrongly typed values.
        FileNotFoundError: If ``path`` does not exist.
    """
    data: dict[str, Any] = {}
    if use_defaults:
        text = resources.files("pbtrans").joinpath("default_config.toml").read_text(encoding="utf-8")
        data = _parse_toml(text, "default_config.toml")
    if path is not None:
        user_path = Path(path)
        data = merge_dicts(data, _parse_toml(user_path.read_text(encoding="utf-8"), str(user_path)))
    return config_from_dict(data)


def _parse_toml(text: str, source: str) -> dict[str, Any]:
    """Parse TOML text, wrapping syntax errors with the source name."""
    try:
        return tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        msg = f"{source}: invalid TOML: {exc}"
        raise ConfigError(msg) from exc


def _str_dict(value: Any, where: str) -> dict[str, str]:
    """Validate a table of string -> string."""
    if not isinstance(value, dict) or not all(isinstance(v, str) for v in value.values()):
        msg = f"{where} must be a table of strings"
        raise ConfigError(msg)
    return dict(value)


def _transforms(value: Any, where: str) -> dict[str, Transform]:
    """Validate a table of path -> {scale, offset, wrap}."""
    if not isinstance(value, dict):
        msg = f"{where} must be a table"
        raise ConfigError(msg)
    result: dict[str, Transform] = {}
    for path, spec in value.items():
        if not isinstance(spec, dict) or not spec or not set(spec) <= {"scale", "offset", "wrap"}:
            msg = f"{where}.{path} must be a table with 'scale', 'offset' and/or 'wrap'"
            raise ConfigError(msg)
        try:
            scale = float(spec["scale"]) if "scale" in spec else None
            offset = float(spec["offset"]) if "offset" in spec else None
        except (TypeError, ValueError) as exc:
            msg = f"{where}.{path}: scale/offset must be numbers"
            raise ConfigError(msg) from exc
        wrap = _wrap_range(spec["wrap"], f"{where}.{path}.wrap") if "wrap" in spec else None
        result[path] = Transform(scale=scale, offset=offset, wrap=wrap)
    return result


def _wrap_range(value: Any, where: str) -> tuple[float, float]:
    """Validate a ``wrap`` option: a shorthand name or a ``[low, high]`` pair."""
    if isinstance(value, str):
        if value not in WRAP_SHORTHANDS:
            names = ", ".join(repr(name) for name in WRAP_SHORTHANDS)
            msg = f"{where}: unknown range {value!r} (use {names} or [low, high])"
            raise ConfigError(msg)
        return WRAP_SHORTHANDS[value]
    # bool is an int subclass; reject it explicitly so `wrap = [true, 2]` fails.
    if (
        not isinstance(value, list)
        or len(value) != 2
        or not all(isinstance(v, int | float) and not isinstance(v, bool) for v in value)
    ):
        msg = f"{where} must be a range name or a [low, high] pair of numbers"
        raise ConfigError(msg)
    low, high = float(value[0]), float(value[1])
    if not low < high:
        msg = f"{where}: low ({low}) must be less than high ({high})"
        raise ConfigError(msg)
    return (low, high)


def config_from_dict(data: dict[str, Any]) -> MappingConfig:
    """Build a :class:`MappingConfig` from parsed TOML, validating types.

    Args:
        data: The parsed (and merged) TOML document.

    Returns:
        The configuration object.

    Raises:
        ConfigError: On unknown sections or wrongly typed values.
    """
    known = {"envelope", "messages", "aliases", "defaults", "enums", "conversion", "kafka", "links"}
    unknown = set(data) - known
    if unknown:
        msg = f"unknown configuration section(s): {sorted(unknown)}"
        raise ConfigError(msg)
    config = MappingConfig()
    envelope = data.get("envelope", {})
    config.envelope_message = str(envelope.get("message", ""))
    config.payload_field = str(envelope.get("payload_field", ""))
    config.aliases = _str_dict(data.get("aliases", {}), "aliases")
    config.enums = _str_dict(data.get("enums", {}), "enums")
    defaults = data.get("defaults", {})
    if not isinstance(defaults, dict):
        msg = "defaults must be a table"
        raise ConfigError(msg)
    config.defaults = dict(defaults)
    conversion = data.get("conversion", {})
    allowed = {"epoch_unit", "passthrough", "strict", "pretty", "salvage"}
    if set(conversion) - allowed:
        msg = f"unknown conversion option(s): {sorted(set(conversion) - allowed)}"
        raise ConfigError(msg)
    config.conversion = Conversion(
        epoch_unit=str(conversion.get("epoch_unit", "s")),
        passthrough=bool(conversion.get("passthrough", True)),
        strict=bool(conversion.get("strict", False)),
        pretty=bool(conversion.get("pretty", True)),
        salvage=bool(conversion.get("salvage", False)),
    )
    for proto_name, spec in data.get("messages", {}).items():
        if not isinstance(spec, dict) or "uci" not in spec:
            msg = f"messages.{proto_name} must be a table with a 'uci' key"
            raise ConfigError(msg)
        where = f"messages.{proto_name}"
        config.messages[canonical_key(proto_name)] = MessageMapping(
            proto=proto_name,
            uci=str(spec["uci"]),
            fields=_str_dict(spec.get("fields", {}), f"{where}.fields"),
            defaults=dict(spec.get("defaults", {})),
            transforms=_transforms(spec.get("transforms", {}), f"{where}.transforms"),
            enums=_str_dict(spec.get("enums", {}), f"{where}.enums"),
        )
    config.kafka = _kafka_settings(data.get("kafka", {}))
    config.links = _link_sources(data.get("links", []))
    return config


def _link_sources(value: Any) -> list[LinkSource]:
    """Validate ``[[links]]``: a list of link source tables."""
    if not isinstance(value, list):
        msg = "links must be an array of tables ([[links]])"
        raise ConfigError(msg)
    sources: list[LinkSource] = []
    for index, spec in enumerate(value):
        where = f"links[{index}]"
        if not isinstance(spec, dict) or "message" not in spec or "key" not in spec:
            msg = f"{where} must be a table with 'message' and 'key'"
            raise ConfigError(msg)
        unknown = set(spec) - {"message", "items", "key", "columns"}
        if unknown:
            msg = f"{where}: unknown option(s) {sorted(unknown)}"
            raise ConfigError(msg)
        columns = spec.get("columns", {})
        if not isinstance(columns, dict):
            msg = f"{where}.columns must be a table"
            raise ConfigError(msg)
        sources.append(
            LinkSource(
                message=str(spec["message"]),
                items=str(spec.get("items", "")),
                key=str(spec["key"]),
                columns={label: _link_column(col, f"{where}.columns.{label}") for label, col in columns.items()},
            )
        )
    return sources


def _link_column(value: Any, where: str) -> LinkColumn:
    """A column is a field path, or a table with ``path`` plus transform/format options."""
    if isinstance(value, str):
        return LinkColumn(value)
    if not isinstance(value, dict) or "path" not in value:
        msg = f"{where} must be a field path or a table with 'path'"
        raise ConfigError(msg)
    unknown = set(value) - {"path", "scale", "offset", "wrap", "format"}
    if unknown:
        msg = f"{where}: unknown option(s) {sorted(unknown)}"
        raise ConfigError(msg)
    numeric = {k: v for k, v in value.items() if k in {"scale", "offset", "wrap"}}
    transform = _transforms({"t": numeric}, where)["t"] if numeric else Transform()
    fmt = str(value.get("format", ".4g"))
    try:
        format(1.5, fmt)
    except ValueError as exc:
        msg = f"{where}.format {fmt!r}: {exc}"
        raise ConfigError(msg) from exc
    return LinkColumn(str(value["path"]), transform, fmt)


def _kafka_settings(value: Any) -> KafkaSettings:
    """Validate the ``[kafka]`` table."""
    if not isinstance(value, dict):
        msg = "kafka must be a table"
        raise ConfigError(msg)
    allowed = {"bootstrap_servers", "topic", "topics", "skip", "key", "client"}
    if set(value) - allowed:
        msg = f"unknown kafka option(s): {sorted(set(value) - allowed)}"
        raise ConfigError(msg)
    settings = KafkaSettings(
        bootstrap_servers=str(value.get("bootstrap_servers", "")),
        topic=str(value.get("topic", DEFAULT_TOPIC)),
        topics=_str_dict(value.get("topics", {}), "kafka.topics"),
        skip=_str_set(value.get("skip", []), "kafka.skip"),
        key=str(value.get("key", "system_id")),
        # Client values may be numbers or booleans in TOML; the client
        # library wants strings, so normalize once here.
        client=_client_settings(value.get("client", {})),
    )
    _check_topic_template(settings.topic)
    if settings.key not in KAFKA_KEYS:
        msg = f"kafka.key must be one of {sorted(KAFKA_KEYS)}, not {settings.key!r}"
        raise ConfigError(msg)
    return settings


def _str_set(value: Any, where: str) -> frozenset[str]:
    """Validate a list of strings."""
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        msg = f"{where} must be a list of strings"
        raise ConfigError(msg)
    return frozenset(value)


def _client_settings(value: Any) -> dict[str, str]:
    """Validate ``[kafka.client]``: a flat table of scalars, as strings."""
    if not isinstance(value, dict) or not all(isinstance(v, str | int | float | bool) for v in value.values()):
        msg = "kafka.client must be a table of strings, numbers or booleans"
        raise ConfigError(msg)
    return {key: (str(v).lower() if isinstance(v, bool) else str(v)) for key, v in value.items()}


def _check_topic_template(template: str) -> None:
    """Reject templates with unknown placeholders or bad braces at load time.

    Failing here, rather than on the first message, means a typo such as
    ``uci.{mesage}`` is reported before anything is published.
    """
    import string  # noqa: PLC0415 - only needed for this check

    try:
        names = {name for _, name, _, _ in string.Formatter().parse(template) if name is not None}
    except ValueError as exc:
        msg = f"kafka.topic {template!r}: {exc}"
        raise ConfigError(msg) from exc
    unknown = names - TOPIC_PLACEHOLDERS
    if unknown:
        msg = f"kafka.topic {template!r}: unknown placeholder(s) {sorted(unknown)}; use {sorted(TOPIC_PLACEHOLDERS)}"
        raise ConfigError(msg)
