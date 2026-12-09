"""Tests for pbtrans.validate (skipped when the optional xmlschema is missing)."""

from __future__ import annotations

import builtins
from pathlib import Path

import pytest

from pbtrans import validate
from pbtrans.validate import ValidationUnavailableError, patched_schema_source, validate_xml

VALID = """<?xml version="1.0"?>
<LinkActivity xmlns="urn:test:uci">
  <SecurityInformation><Classification>U</Classification><OwnerProducer><GovernmentIdentifier>USA</GovernmentIdentifier></OwnerProducer></SecurityInformation>
  <MessageHeader><SystemID><UUID>00112233445566778899AABBCCDDEEFF</UUID></SystemID><Timestamp>2026-01-01T00:00:00Z</Timestamp><SchemaVersion>1</SchemaVersion><Mode>LIVE</Mode></MessageHeader>
  <MessageData><SubsystemID><UUID>00112233445566778899AABBCCDDEEFF</UUID></SubsystemID><Activity><ActivityID><UUID>00112233445566778899AABBCCDDEEFF</UUID></ActivityID></Activity></MessageData>
</LinkActivity>"""


class TestPatchedSchemaSource:
    def test_broken_include_rewritten(self, data_dir: Path) -> None:
        text = patched_schema_source(data_dir / "mini_uci.xsd")
        assert 'schemaLocation="mini_security_v1_a.xsd"' in text
        assert 'schemaLocation="mini_security_v1.xsd"' not in text

    def test_good_include_untouched(self, tmp_path: Path) -> None:
        (tmp_path / "inc.xsd").write_text("<x/>")
        main = tmp_path / "main.xsd"
        main.write_text('<xs:include schemaLocation="inc.xsd"/>')
        assert patched_schema_source(main) == '<xs:include schemaLocation="inc.xsd"/>'


class TestValidateXml:
    @pytest.fixture(autouse=True)
    def _needs_xmlschema(self) -> None:
        pytest.importorskip("xmlschema")

    def test_valid_document(self, data_dir: Path) -> None:
        assert validate_xml(VALID, data_dir / "mini_uci.xsd") == []

    def test_invalid_document(self, data_dir: Path) -> None:
        bad = VALID.replace("<Mode>LIVE</Mode>", "<Mode>NOPE</Mode>")
        errors = validate_xml(bad, data_dir / "mini_uci.xsd")
        assert errors and "Mode" in errors[0]


class TestLoadValidator:
    def test_missing_dependency(self, monkeypatch: pytest.MonkeyPatch, data_dir: Path) -> None:
        real_import = builtins.__import__

        def fake_import(name: str, *args: object, **kwargs: object):  # type: ignore[no-untyped-def]
            if name == "xmlschema":
                raise ImportError(name)
            return real_import(name, *args, **kwargs)

        validate.load_validator.cache_clear()
        monkeypatch.setattr(builtins, "__import__", fake_import)
        with pytest.raises(ValidationUnavailableError, match="poetry install --extras validate"):
            validate.load_validator(str(data_dir / "mini_uci.xsd"))
        validate.load_validator.cache_clear()
