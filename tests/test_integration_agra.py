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


# Made-up values (not from any feed): azimuth 7.0 rad is unwrapped, so the
# config must fold it into [-pi, pi).
FEED_LINK_MEASUREMENTS = """
link_measurements {
  security_information { classification: "U" owner_producer { government_identifier: "USA" } }
  message_header {
    system_id { uuid: "00000000000000000000000000000001" descriptive_label: "A" }
    timestamp: "2030-01-01T00:00:00Z" schema_version: "006.0" mode: "EXERCISE"
  }
  message_data {
    ownship_id { uuid: "00000000000000000000000000000001" descriptive_label: "A" }
    reference_timestamp: "2030-01-01T00:00:00Z"
    message {
      neighbor_id { uuid: "00000000000000000000000000000002" descriptive_label: "B" }
      measurement {
        time { time_of_flight: 1e-6 time_of_flight_rate: 0 clock_offset: 0 time_skew_ratio: 1 }
        angle { azimuth: 7.0 elevation: 0.1 azimuth_rate: 0 elevation_rate: 0 }
      }
      covariance {
        time_covariance { tof_tof: 1 tof_tofr: 0 tof_co: 0 tof_cor: 0 tofr_tofr: 1 tofr_co: 0 tofr_cor: 0
                          co_co: 1 co_cor: 0 cor_cor: 1 }
        angle_covariance { az_az: 1 az_azr: 0 az_el: 0 az_elr: 0 azr_azr: 1 azr_el: 0 azr_elr: 0
                           el_el: 1 el_elr: 0 elr_elr: 1 }
      }
      metrics { number_neighbor_timestamps: 1 number_ownship_timestamps: 1 average_snr: 10 }
    }
  }
}
"""


def test_feed_example_with_mock_link_schema(tmp_path: Path) -> None:
    """examples/feed.* plus the mock schema, copied next to the A-GRA XSDs, convert LinkMeasurements."""
    import math
    import shutil

    assert AGRA_XSD is not None
    for xsd in Path(AGRA_XSD).parent.glob("*.xsd"):
        shutil.copy(xsd, tmp_path)
    shutil.copy(EXAMPLES / "UCI_LinkMeasurements_mock.xsd", tmp_path)
    pipeline = Pipeline(
        load_registry([EXAMPLES / "feed.proto"]),
        SchemaIndex.load(tmp_path / "UCI_LinkMeasurements_mock.xsd"),
        load_config(EXAMPLES / "feed.toml"),
    )
    payload = tmp_path / "link.txtpb"
    payload.write_text(FEED_LINK_MEASUREMENTS)
    [result] = pipeline.convert_file(payload)
    assert result.uci_name == "LinkMeasurements"
    assert result.warnings == []
    xml = result.to_xml()
    azimuth = float(xml.split("<Azimuth>")[1].split("<")[0])
    assert azimuth == pytest.approx(7.0 - 2 * math.pi)
