"""Shared pytest fixtures.

Fixtures are session-scoped where building them is expensive and the result
is immutable (schema index, protobuf registry); tests must not mutate them.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest
from protobuf import Registry

from pbtrans.config import MappingConfig, config_from_dict
from pbtrans.converter import Converter
from pbtrans.proto_loader import load_registry
from pbtrans.xsd_index import SchemaIndex

DATA = Path(__file__).parent / "data"
FIXED_NOW = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)


@pytest.fixture(scope="session")
def data_dir() -> Path:
    """Directory holding the test schemas and payloads."""
    return DATA


@pytest.fixture(scope="session")
def mini_index() -> SchemaIndex:
    """Index of the miniature UCI-like schema."""
    return SchemaIndex.load(DATA / "mini_uci.xsd")


@pytest.fixture(scope="session")
def registry() -> Registry:
    """Registry built from the test envelope .proto (compiled in pure Python)."""
    return load_registry([DATA / "envelope.proto"], [DATA])


def make_config(**overrides: object) -> MappingConfig:
    """Build a config for the mini schema, with optional top-level overrides."""
    data: dict[str, object] = {
        "envelope": {"message": "Envelope"},
        "messages": {
            "PositionReport": {"uci": "PositionReport"},
            "LinkMeasurements": {
                "uci": "LinkActivity",
                "fields": {"MessageData/Activity/LinkStatistics/SignalToNoiseRatio": "snr_db"},
            },
        },
        "defaults": {
            "MessageHeader/SchemaVersion": "@schema_version",
            "MessageHeader/Mode": "LIVE",
            "SecurityInformation/Classification": "U",
            "SecurityInformation/OwnerProducer/GovernmentIdentifier": "USA",
        },
    }
    data.update(overrides)
    return config_from_dict(data)


@pytest.fixture
def config() -> MappingConfig:
    """A fresh (mutable) config for each test."""
    return make_config()


@pytest.fixture
def converter(mini_index: SchemaIndex, config: MappingConfig) -> Converter:
    """A converter over the mini schema with a fixed clock."""
    return Converter(mini_index, config, now=FIXED_NOW)
