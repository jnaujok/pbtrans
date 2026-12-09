"""Publish converted UCI messages to Kafka topics.

Design notes:

* The Kafka client (``confluent-kafka``) is a runtime dependency, imported only
  when a real producer is built. Everything else here works with any object
  that has ``produce``/``poll``/``flush`` (the :class:`Producer` protocol), so
  tests use a fake and never need a broker.
* Topic names come from a template (by default the bare UCI message name,
  e.g. ``PositionReportDetailed``) or a per-message override. Messages listed
  in ``[kafka].skip`` are never published. See
  :class:`pbtrans.config.KafkaSettings`.
* Records are keyed on the sending system's UUID by default. Kafka keeps
  records with the same key in one partition, in order, so each system's
  message stream stays ordered.
* Delivery is asynchronous: ``produce`` only queues. :meth:`Publisher.close`
  flushes and reports any records the broker rejected, so a run never ends
  silently with lost messages.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Protocol

from .config import KafkaSettings
from .converter import ConversionResult

__all__ = [
    "HOST_ENV",
    "PORT_ENV",
    "KafkaUnavailableError",
    "Producer",
    "PublishError",
    "Publisher",
    "bootstrap_servers",
    "key_for",
    "make_producer",
    "topic_for",
]

#: Environment variables naming the broker; they override
#: ``[kafka].bootstrap_servers``. A missing port defaults to 9092.
HOST_ENV, PORT_ENV = "KAFKA_HOST", "KAFKA_PORT"
DEFAULT_HOST, DEFAULT_PORT = "localhost", "9092"

#: How long :meth:`Publisher.close` waits for outstanding deliveries.
FLUSH_TIMEOUT_SECONDS = 30.0

LOG = logging.getLogger(__name__)

#: Flushes wait in slices this long, so :meth:`Publisher.abort` takes effect quickly.
FLUSH_STEP_SECONDS = 0.25


class PublishError(RuntimeError):
    """Raised when messages could not be delivered or the setup is incomplete."""


class KafkaUnavailableError(PublishError):
    """Raised when the optional ``confluent-kafka`` package is missing."""


class Producer(Protocol):
    """The subset of ``confluent_kafka.Producer`` that pbtrans uses."""

    def produce(
        self,
        topic: str,
        *,
        value: str | bytes | None = ...,
        key: str | bytes | None = ...,
        on_delivery: Callable[..., None] | None = ...,
    ) -> None:
        """Queue one record."""

    def poll(self, timeout: float = ...) -> int:
        """Serve delivery callbacks; return how many were served."""

    def flush(self, timeout: float = ...) -> int:
        """Wait for queued records; return how many are still queued."""


def topic_for(result: ConversionResult, settings: KafkaSettings) -> str:
    """Pick the topic for one converted message.

    Args:
        result: The conversion result.
        settings: Publishing settings.

    Returns:
        ``settings.topics[uci_name]`` when set, otherwise the ``topic``
        template filled with ``message`` (UCI name) and ``proto`` (short
        protobuf name).
    """
    override = settings.topics.get(result.uci_name)
    if override:
        return override
    return settings.topic.format(message=result.uci_name, proto=result.proto_name.rsplit(".", 1)[-1])


def key_for(result: ConversionResult, settings: KafkaSettings) -> bytes | None:
    """Pick the record key for one converted message.

    Args:
        result: The conversion result.
        settings: Publishing settings.

    Returns:
        The UTF-8 UUID text of ``MessageHeader/SystemID/UUID`` when
        ``key = "system_id"`` and the element is present; otherwise ``None``
        (an unkeyed record, spread across partitions).
    """
    if settings.key != "system_id":
        return None
    ns = f"{{{result.namespace}}}" if result.namespace else ""
    uuid = result.element.find(f"{ns}MessageHeader/{ns}SystemID/{ns}UUID")
    if uuid is None or not uuid.text:
        return None
    return uuid.text.encode("utf-8")


def bootstrap_servers(settings: KafkaSettings, override: str | None = None) -> str:
    """Decide which brokers to use.

    Precedence, highest first: ``override`` (``--bootstrap-servers``), the
    ``KAFKA_HOST``/``KAFKA_PORT`` environment variables, the config's
    ``bootstrap_servers``, then ``localhost:9092``.

    Args:
        settings: Publishing settings.
        override: Explicit server list, if any.

    Returns:
        A ``host:port[,host:port...]`` string.
    """
    if override:
        return override
    host, port = os.environ.get(HOST_ENV), os.environ.get(PORT_ENV)
    if host or port:
        return f"{host or DEFAULT_HOST}:{port or DEFAULT_PORT}"
    return settings.bootstrap_servers or f"{DEFAULT_HOST}:{DEFAULT_PORT}"


def make_producer(settings: KafkaSettings, servers: str | None = None) -> Producer:
    """Build a real ``confluent_kafka.Producer``.

    Building one does not connect yet; the client connects in the background
    and reports broker problems through delivery callbacks.

    Args:
        settings: Publishing settings; ``client`` entries are passed through.
        servers: Explicit override (``--bootstrap-servers``).

    Returns:
        A producer.

    Raises:
        KafkaUnavailableError: If ``confluent-kafka`` is not installed.
    """
    try:
        import confluent_kafka  # noqa: PLC0415 - optional dependency
    except ImportError as exc:
        msg = "Kafka publishing needs confluent-kafka, which is not installed (reinstall pbtrans with its dependencies)"
        raise KafkaUnavailableError(msg) from exc
    # Client settings first, so the chosen server list always wins.
    config: dict[str, str] = {**settings.client, "bootstrap.servers": bootstrap_servers(settings, servers)}
    producer: Producer = confluent_kafka.Producer(config)
    return producer


@dataclass
class Publisher:
    """Send conversion results to Kafka, tracking delivery.

    Attributes:
        producer: Anything implementing :class:`Producer`.
        settings: Publishing settings.
        pretty: Indent the published XML.
        sent: Number of records queued.
        failures: ``"topic: reason"`` for every record the broker rejected.

    Example:
        >>> publisher = Publisher(make_producer(config.kafka), config.kafka)
        >>> for result in results:
        ...     publisher.publish(result)
        >>> publisher.close()  # raises PublishError if anything failed
    """

    producer: Producer
    settings: KafkaSettings
    pretty: bool = False
    sent: int = 0
    failures: list[str] = field(default_factory=list)
    _aborted: threading.Event = field(default_factory=threading.Event, repr=False)

    def abort(self) -> None:
        """Stop waiting for the broker: the current and later flushes give up.

        Called when the user quits. Without it a flush against an unreachable
        broker would hold the server thread for the full timeout, once per
        queued file, so the program seemed to ignore the quit. Records still
        queued are purged, so their files stay in the folder and are sent on
        the next run (at-least-once delivery is unchanged).
        """
        self._aborted.set()

    def publish(self, result: ConversionResult) -> str | None:
        """Queue one result; return its topic, or ``None`` if it is skipped.

        Raises:
            PublishError: If the client refuses the record immediately (for
                example, its local queue is full or the record is too big).
        """
        if result.uci_name in self.settings.skip:
            return None
        topic = topic_for(result, self.settings)
        value = result.to_xml(pretty=self.pretty).encode("utf-8")
        try:
            self.producer.produce(topic, value=value, key=key_for(result, self.settings), on_delivery=self._delivered)
        # BufferError (queue full), KafkaException and friends: the optional
        # library's exception types can't be imported here, so catch broadly.
        except Exception as exc:
            msg = f"{topic}: cannot queue {result.uci_name}: {exc}"
            raise PublishError(msg) from exc
        self.sent += 1
        # Serve callbacks for earlier records without blocking, so the
        # client's internal queue keeps draining during long runs.
        self.producer.poll(0)
        return topic

    def flush(self, timeout: float | None = None) -> None:
        """Wait for every queued record and report failures since the last flush.

        Server mode calls this after each file, so a file is archived only
        once its messages are on the broker. Delivery is *at least once*: if
        some records of a file fail, the whole file is retried and the
        records that did arrive are sent again.

        Args:
            timeout: Seconds to wait; default :data:`FLUSH_TIMEOUT_SECONDS`.

        Raises:
            PublishError: If records were rejected or still queued at timeout.
        """
        if timeout is None:
            timeout = FLUSH_TIMEOUT_SECONDS
        deadline = time.monotonic() + timeout
        remaining = self.producer.flush(0)
        while remaining and not self._aborted.is_set():
            left = deadline - time.monotonic()
            if left <= 0:
                break
            remaining = self.producer.flush(min(FLUSH_STEP_SECONDS, left))
        if remaining and self._aborted.is_set():
            self._purge()
        problems, self.failures = self.failures, []
        if remaining:
            why = "when stopped" if self._aborted.is_set() else f"after {timeout:g} s"
            problems.append(f"{remaining} record(s) still undelivered {why}")
        if problems:
            msg = f"{len(problems)} Kafka delivery problem(s): " + "; ".join(problems)
            raise PublishError(msg)

    def close(self, timeout: float | None = None) -> None:
        """Flush before exiting; same errors as :meth:`flush`."""
        self.flush(timeout)

    def _purge(self) -> None:
        """Drop queued records so the client's threads have nothing left to send."""
        purge = getattr(self.producer, "purge", None)
        if purge is None:
            return
        try:
            purge()
            self.producer.poll(0)  # deliver the purge callbacks
        except Exception:  # best effort while shutting down
            LOG.debug("purging the Kafka queue failed", exc_info=True)

    def _delivered(self, error: Any, message: Any) -> None:
        """Delivery callback: remember failures, ignore successes."""
        if error is not None:
            topic = message.topic() if message is not None else "?"
            self.failures.append(f"{topic}: {error}")
