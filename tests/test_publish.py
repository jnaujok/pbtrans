"""Tests for pbtrans.publish (with a fake producer; no broker needed)."""

from __future__ import annotations

import builtins
import sys
import types
import xml.etree.ElementTree as ET
from collections.abc import Callable
from typing import Any

import pytest

from pbtrans.config import KafkaSettings
from pbtrans.converter import ConversionResult
from pbtrans.publish import (
    HOST_ENV,
    PORT_ENV,
    KafkaUnavailableError,
    Publisher,
    PublishError,
    bootstrap_servers,
    key_for,
    make_producer,
    topic_for,
)

NS = "urn:test"


def result(uci: str = "PositionReport", uuid: str | None = "0F8FAD5BD9CB469FA16570867728950E") -> ConversionResult:
    root = ET.Element(f"{{{NS}}}{uci}")
    if uuid is not None:
        header = ET.SubElement(root, f"{{{NS}}}MessageHeader")
        system = ET.SubElement(header, f"{{{NS}}}SystemID")
        ET.SubElement(system, f"{{{NS}}}UUID").text = uuid
    return ConversionResult(uci_name=uci, proto_name=f"pkg.v1.{uci}Proto", element=root, namespace=NS)


class FakeMessage:
    def __init__(self, topic: str) -> None:
        self._topic = topic

    def topic(self) -> str:
        return self._topic


class FakeProducer:
    """Records produce() calls; can fail deliveries or refuse records."""

    def __init__(self, fail_topics: frozenset[str] = frozenset(), refuse: Exception | None = None) -> None:
        self.records: list[tuple[str, bytes | None, bytes | None]] = []
        self.pending: list[tuple[Callable[..., None], str]] = []
        self.fail_topics = fail_topics
        self.refuse = refuse
        self.polls = 0
        self.leftover = 0

    def produce(
        self,
        topic: str,
        *,
        value: str | bytes | None = None,
        key: str | bytes | None = None,
        on_delivery: Callable[..., None] | None = None,
    ) -> None:
        if self.refuse is not None:
            raise self.refuse
        assert isinstance(value, bytes)
        assert key is None or isinstance(key, bytes)
        self.records.append((topic, key, value))
        if on_delivery is not None:
            self.pending.append((on_delivery, topic))

    def poll(self, timeout: float = 0) -> int:
        self.polls += 1
        return 0

    def flush(self, timeout: float = 0) -> int:
        for callback, topic in self.pending:
            callback("broker said no" if topic in self.fail_topics else None, FakeMessage(topic))
        self.pending.clear()
        return self.leftover


class TestTopicFor:
    def test_template(self) -> None:
        assert topic_for(result(), KafkaSettings()) == "PositionReport"

    def test_proto_placeholder(self) -> None:
        assert (
            topic_for(result(), KafkaSettings(topic="raw-{proto}-{message}"))
            == "raw-PositionReportProto-PositionReport"
        )

    def test_override_wins(self) -> None:
        settings = KafkaSettings(topics={"PositionReport": "positions"})
        assert topic_for(result(), settings) == "positions"
        assert topic_for(result("Other"), settings) == "Other"


class TestKeyFor:
    def test_system_id(self) -> None:
        assert key_for(result(), KafkaSettings()) == b"0F8FAD5BD9CB469FA16570867728950E"

    def test_none_setting(self) -> None:
        assert key_for(result(), KafkaSettings(key="none")) is None

    def test_missing_header(self) -> None:
        assert key_for(result(uuid=None), KafkaSettings()) is None

    def test_empty_uuid(self) -> None:
        assert key_for(result(uuid=""), KafkaSettings()) is None

    def test_no_namespace(self) -> None:
        root = ET.fromstring("<M><MessageHeader><SystemID><UUID>AB</UUID></SystemID></MessageHeader></M>")
        plain = ConversionResult(uci_name="M", proto_name="M", element=root, namespace="")
        assert key_for(plain, KafkaSettings()) == b"AB"


class TestPublisher:
    def test_publish_and_close(self) -> None:
        producer = FakeProducer()
        publisher = Publisher(producer, KafkaSettings())
        assert publisher.publish(result()) == "PositionReport"
        assert publisher.publish(result("Other", uuid=None)) == "Other"
        publisher.close()
        assert publisher.sent == 2
        assert producer.polls == 2
        topic, key, value = producer.records[0]
        assert (topic, key) == ("PositionReport", b"0F8FAD5BD9CB469FA16570867728950E")
        assert value is not None and value.startswith(b'<?xml version="1.0" encoding="UTF-8"?>')
        assert b"\n  " not in value  # compact by default

    def test_pretty(self) -> None:
        producer = FakeProducer()
        Publisher(producer, KafkaSettings(), pretty=True).publish(result())
        assert b"\n  " in (producer.records[0][2] or b"")

    def test_delivery_failures_reported(self) -> None:
        publisher = Publisher(FakeProducer(fail_topics=frozenset({"Other"})), KafkaSettings())
        publisher.publish(result())
        publisher.publish(result("Other"))
        with pytest.raises(PublishError, match=r"1 Kafka delivery problem\(s\): Other: broker said no"):
            publisher.close()

    def test_undelivered_at_timeout(self) -> None:
        producer = FakeProducer()
        producer.leftover = 3
        with pytest.raises(PublishError, match=r"3 record\(s\) still undelivered after 0.3 s"):
            Publisher(producer, KafkaSettings()).close(timeout=0.3)

    def test_refused_record(self) -> None:
        publisher = Publisher(FakeProducer(refuse=BufferError("queue full")), KafkaSettings())
        with pytest.raises(PublishError, match=r"PositionReport: cannot queue PositionReport: queue full"):
            publisher.publish(result())
        assert publisher.sent == 0

    def test_flush_resets_failures(self) -> None:
        publisher = Publisher(FakeProducer(fail_topics=frozenset({"Other"})), KafkaSettings())
        publisher.publish(result("Other"))
        with pytest.raises(PublishError):
            publisher.flush()
        publisher.publish(result())
        publisher.flush()  # the earlier failure is not reported again
        assert publisher.failures == []

    def test_skipped_message_not_sent(self) -> None:
        producer = FakeProducer()
        publisher = Publisher(producer, KafkaSettings(skip=frozenset({"LinkMeasurements"})))
        assert publisher.publish(result("LinkMeasurements")) is None
        assert producer.records == []
        assert publisher.sent == 0

    def test_failure_without_message(self) -> None:
        publisher = Publisher(FakeProducer(), KafkaSettings())
        publisher._delivered("boom", None)
        assert publisher.failures == ["?: boom"]


class TestBootstrapServers:
    @pytest.fixture(autouse=True)
    def clean_env(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv(HOST_ENV, raising=False)
        monkeypatch.delenv(PORT_ENV, raising=False)

    def test_default(self) -> None:
        assert bootstrap_servers(KafkaSettings()) == "localhost:9092"

    def test_config(self) -> None:
        assert bootstrap_servers(KafkaSettings(bootstrap_servers="a:1")) == "a:1"

    def test_environment_beats_config(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv(HOST_ENV, "kafka.local")
        monkeypatch.setenv(PORT_ENV, "29092")
        assert bootstrap_servers(KafkaSettings(bootstrap_servers="a:1")) == "kafka.local:29092"

    def test_host_only_uses_default_port(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv(HOST_ENV, "kafka.local")
        assert bootstrap_servers(KafkaSettings()) == "kafka.local:9092"

    def test_port_only_uses_default_host(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv(PORT_ENV, "29092")
        assert bootstrap_servers(KafkaSettings()) == "localhost:29092"

    def test_override_beats_everything(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv(HOST_ENV, "kafka.local")
        assert bootstrap_servers(KafkaSettings(), "arg:1") == "arg:1"


class TestMakeProducer:
    @pytest.fixture
    def fake_kafka(self, monkeypatch: pytest.MonkeyPatch) -> list[dict[str, str]]:
        configs: list[dict[str, str]] = []
        module = types.ModuleType("confluent_kafka")

        def producer(config: dict[str, str]) -> FakeProducer:
            configs.append(config)
            return FakeProducer()

        module.Producer = producer  # type: ignore[attr-defined]
        monkeypatch.setitem(sys.modules, "confluent_kafka", module)
        monkeypatch.delenv(HOST_ENV, raising=False)
        monkeypatch.delenv(PORT_ENV, raising=False)
        return configs

    def test_client_options_and_servers(self, fake_kafka: list[dict[str, str]]) -> None:
        settings = KafkaSettings(
            bootstrap_servers="a:9092", client={"security.protocol": "SSL", "bootstrap.servers": "ignored"}
        )
        assert isinstance(make_producer(settings), FakeProducer)
        assert fake_kafka == [{"security.protocol": "SSL", "bootstrap.servers": "a:9092"}]

    def test_override(self, fake_kafka: list[dict[str, str]]) -> None:
        make_producer(KafkaSettings(), "arg:9092")
        assert fake_kafka[0]["bootstrap.servers"] == "arg:9092"

    def test_library_missing(self, monkeypatch: pytest.MonkeyPatch) -> None:
        real_import = builtins.__import__

        def no_kafka(name: str, *args: Any, **kwargs: Any) -> Any:
            if name == "confluent_kafka":
                raise ImportError(name)
            return real_import(name, *args, **kwargs)

        monkeypatch.setattr(builtins, "__import__", no_kafka)
        with pytest.raises(KafkaUnavailableError, match="confluent-kafka, which is not installed"):
            make_producer(KafkaSettings())

    def test_real_library_builds_producer(self) -> None:
        # Building a producer does not connect, so this runs without a broker.
        pytest.importorskip("confluent_kafka")
        producer = make_producer(KafkaSettings(), "localhost:1")
        assert hasattr(producer, "produce")


class PurgingProducer(FakeProducer):
    """A producer whose records never arrive, with confluent-kafka's purge()."""

    def __init__(self, purge_error: Exception | None = None) -> None:
        super().__init__()
        self.leftover = 2
        self.purged = 0
        self.purge_error = purge_error

    def purge(self) -> None:
        self.purged += 1
        if self.purge_error is not None:
            raise self.purge_error
        self.leftover = 0


class TestAbort:
    def test_abort_ends_a_long_flush_quickly(self) -> None:
        import threading
        import time

        producer = PurgingProducer()
        publisher = Publisher(producer, KafkaSettings())
        threading.Timer(0.1, publisher.abort).start()
        start = time.monotonic()
        with pytest.raises(PublishError, match=r"2 record\(s\) still undelivered when stopped"):
            publisher.flush(timeout=30)
        assert time.monotonic() - start < 2
        assert producer.purged == 1

    def test_after_abort_close_does_not_wait(self) -> None:
        producer = PurgingProducer()
        publisher = Publisher(producer, KafkaSettings())
        publisher.abort()
        with pytest.raises(PublishError, match="when stopped"):
            publisher.close(timeout=30)
        publisher.close()  # purged: nothing left, so nothing to report

    def test_purge_failure_is_ignored(self) -> None:
        publisher = Publisher(PurgingProducer(RuntimeError("gone")), KafkaSettings())
        publisher.abort()
        with pytest.raises(PublishError, match="when stopped"):
            publisher.flush()

    def test_producer_without_purge(self) -> None:
        producer = FakeProducer()
        producer.leftover = 1
        publisher = Publisher(producer, KafkaSettings())
        publisher.abort()
        with pytest.raises(PublishError, match="1 record"):
            publisher.flush()
