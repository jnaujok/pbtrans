"""Tests for pbtrans.proto_loader."""

from __future__ import annotations

from pathlib import Path

import pytest
from protobuf import Registry
from protobuf.wkt import FileDescriptorSet

from pbtrans.proto_compiler import ProtoCompiler
from pbtrans.proto_loader import SchemaLoadError, find_message, iter_messages, load_registry


class TestLoadRegistry:
    def test_from_proto(self, data_dir: Path) -> None:
        registry = load_registry([data_dir / "envelope.proto"], [data_dir])
        assert registry.message("test.v1.Envelope") is not None
        assert registry.message("common.v1.Id") is not None

    def test_from_descriptor_set(self, data_dir: Path, tmp_path: Path) -> None:
        files = ProtoCompiler([data_dir]).compile([data_dir / "envelope.proto"])
        path = tmp_path / "schema.binpb"
        path.write_bytes(FileDescriptorSet(file=files).to_binary())
        registry = load_registry([path])
        assert registry.message("test.v1.PositionReport") is not None

    def test_mixed_inputs(self, data_dir: Path, tmp_path: Path) -> None:
        files = ProtoCompiler().compile([data_dir / "common.proto"])
        path = tmp_path / "common.desc"
        path.write_bytes(FileDescriptorSet(file=files).to_binary())
        registry = load_registry([path, data_dir / "envelope.proto"], [data_dir])
        assert registry.message("common.v1.Id") is not None
        assert registry.message("test.v1.Envelope") is not None

    def test_no_paths(self) -> None:
        with pytest.raises(SchemaLoadError, match="at least one"):
            load_registry([])

    def test_unknown_suffix(self, tmp_path: Path) -> None:
        with pytest.raises(SchemaLoadError, match="unrecognised schema suffix"):
            load_registry([tmp_path / "schema.json"])

    def test_corrupt_descriptor_set(self, tmp_path: Path) -> None:
        path = tmp_path / "bad.pb"
        path.write_bytes(b"\xff\xff\xff\xff")
        with pytest.raises(SchemaLoadError, match="not a valid FileDescriptorSet"):
            load_registry([path])

    def test_missing_descriptor_set(self, tmp_path: Path) -> None:
        with pytest.raises(FileNotFoundError):
            load_registry([tmp_path / "missing.pb"])


class TestIterMessages:
    def test_sorted_and_complete(self, registry: Registry) -> None:
        names = [d.type_name for d in iter_messages(registry)]
        assert names == sorted(names)
        assert "test.v1.Envelope.LabelsEntry" in names
        assert "google.protobuf.Timestamp" in names


class TestFindMessage:
    def test_full_name(self, registry: Registry) -> None:
        assert find_message(registry, "test.v1.Envelope").name == "Envelope"

    def test_leading_dot(self, registry: Registry) -> None:
        assert find_message(registry, ".test.v1.Envelope").name == "Envelope"

    def test_short_name(self, registry: Registry) -> None:
        assert find_message(registry, "LinkMeasurements").type_name == "test.v1.LinkMeasurements"

    def test_tolerant_name(self, registry: Registry) -> None:
        assert find_message(registry, "link_measurements").type_name == "test.v1.LinkMeasurements"

    def test_not_found(self, registry: Registry) -> None:
        with pytest.raises(SchemaLoadError, match="not found"):
            find_message(registry, "Nope")

    def test_ambiguous(self, tmp_path: Path) -> None:
        (tmp_path / "a.proto").write_text('syntax = "proto3"; package a; message Dup {}')
        (tmp_path / "b.proto").write_text('syntax = "proto3"; package b; message Dup {}')
        registry = load_registry([tmp_path / "a.proto", tmp_path / "b.proto"])
        with pytest.raises(SchemaLoadError, match=r"ambiguous; use one of: a\.Dup, b\.Dup"):
            find_message(registry, "Dup")
