"""End-to-end tests against the real OpenArsenal A-GRA schema.

These are skipped unless ``PBTRANS_AGRA_XSD`` points at
``A-GRA_MessageDefinitions_v6_0_a.xsd`` (CI downloads it). They convert the
examples in ``examples/`` and, when ``xmlschema`` is installed and
``PBTRANS_FULL_VALIDATION=1``, validate the output against the full schema
(about half a minute, so it is opt-in).
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from pbtrans.config import load_config
from pbtrans.pipeline import Pipeline
from pbtrans.proto_loader import load_registry
from pbtrans.xsd_index import SchemaIndex

AGRA_XSD = os.environ.get("PBTRANS_AGRA_XSD")
EXAMPLES = Path(__file__).parent.parent / "examples"

pytestmark = pytest.mark.skipif(not AGRA_XSD, reason="set PBTRANS_AGRA_XSD to run A-GRA integration tests")


@pytest.fixture(scope="module")
def pipeline() -> Pipeline:
    assert AGRA_XSD is not None
    registry = load_registry([EXAMPLES / "envelope.proto"])
    return Pipeline(registry, SchemaIndex.load(AGRA_XSD), load_config(EXAMPLES / "pbtrans.toml"))


@pytest.mark.parametrize(
    ("example", "uci"),
    [("position_report.txtpb", "PositionReportDetailed"), ("link_measurements.txtpb", "CommTerminalActivity")],
)
def test_example_converts_cleanly(pipeline: Pipeline, example: str, uci: str) -> None:
    [result] = pipeline.convert_file(EXAMPLES / example)
    assert result.uci_name == uci
    assert result.warnings == []
    assert result.unmapped == []
    if os.environ.get("PBTRANS_FULL_VALIDATION") == "1":
        pytest.importorskip("xmlschema")
        from pbtrans.validate import validate_xml

        assert AGRA_XSD is not None
        assert validate_xml(result.to_xml(), AGRA_XSD) == []
