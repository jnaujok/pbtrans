"""Server mode: watch a folder and convert payload files as they arrive.

How it works:

* Every ``poll_interval`` seconds the folder is listed (no third-party file
  watcher, so it behaves the same on every OS and on network mounts, where
  inotify-style events are unreliable).
* A file is processed only once it is *settled*: its size and modification
  time have not changed between two scans and it is at least ``settle``
  seconds old. This avoids reading a file the sender is still writing.
* Each settled file is converted and handed to every *sink* (a callable that
  receives the file and its results: write XML to a folder, publish, ...).
* Afterwards the file is moved to ``processed/`` (or ``failed/`` if it could
  not be converted) inside the watched folder, so a restart never converts a
  file twice and failures are kept for inspection. With ``archive=False``
  files stay put and are remembered for the life of the process instead.

If a sink fails (for example, the destination is unreachable) the file is
left in place and retried on the next scan: losing a message is worse than
sending it late.

Listeners receive a :class:`ServerEvent` for every file handled (converted,
failed or deferred for retry). They are how a user interface follows the
server live without the server knowing anything about the UI. Listener
errors are logged and ignored, so a broken display never stops conversion.
"""

from __future__ import annotations

import fnmatch
import logging
import math
import os
import re
import threading
import time as _time
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from time import time

from .converter import ConversionResult
from .decoder import PayloadFormat
from .pipeline import Pipeline

__all__ = [
    "DEFAULT_PATTERN",
    "FAILED_DIR",
    "PROCESSED_DIR",
    "FolderServer",
    "Listener",
    "ServerEvent",
    "Sink",
    "creation_time",
    "name_timestamp",
]

LOG = logging.getLogger(__name__)

#: Files the server picks up by default (the feed names them
#: ``message-PROTOBUF_ENVELOPE-<timestamp>.xml``).
DEFAULT_PATTERN = "*PROTOBUF*"
#: Sub-folders (of the watched folder) that converted and failed files move to.
PROCESSED_DIR, FAILED_DIR = "processed", "failed"

#: Numbers vary between otherwise identical warnings (byte offsets, list
#: indexes); they are masked so such warnings count as one kind.
_NUMBERS = re.compile(r"\d+")

#: During the first look at a folder, log progress this often (seconds), so a
#: big backlog on a slow mount does not look like a hang.
PROGRESS_EVERY = 5.0

#: Receives one converted file: its path and the results converted from it.
Sink = Callable[[Path, Sequence[ConversionResult]], None]


@dataclass(frozen=True, slots=True)
class ServerEvent:
    """Something that happened to one file.

    Attributes:
        kind: ``converted``, ``failed`` (could not be converted; moved to
            ``failed/``) or ``retry`` (a sink failed; the file stays put).
        path: The file, at the location it had when it was read.
        results: The conversion results (empty when ``failed``).
        error: What went wrong, for ``failed`` and ``retry``.
    """

    kind: str
    path: Path
    results: Sequence[ConversionResult] = ()
    error: str = ""


#: Receives every :class:`ServerEvent`.
Listener = Callable[[ServerEvent], None]


@dataclass
class _Seen:
    """What a file looked like at the previous scan."""

    size: int
    mtime: float


#: A date and time in a file name, e.g. ``message-20301231-235959-123.bin``.
_NAME_STAMP = re.compile(r"(?<!\d)(\d{8})-(\d{6})(?!\d)")


def name_timestamp(name: str) -> float:
    """The ``YYYYmmdd-HHMMss`` date and time in a file name, as UTC seconds.

    Used for ordering where the filesystem has no creation time: many feeds
    name files by when they were written, which survives copying when file
    times don't. Returns ``inf`` when there is none.
    """
    for match in _NAME_STAMP.finditer(name):
        try:
            when = datetime.strptime(match.group(1) + match.group(2), "%Y%m%d%H%M%S").replace(tzinfo=UTC)
        except ValueError:  # eight digits that aren't a date
            continue
        return when.timestamp()
    return math.inf


def creation_time(stat: os.stat_result, name: str = "") -> float:
    """When a file was created, as well as can be told.

    In order of preference:

    1. ``st_birthtime``, on Windows, macOS and the BSDs.
    2. The ``YYYYmmdd-HHMMss`` stamp in the file name (:func:`name_timestamp`).
       Linux (WSL included) doesn't report creation time through ``os.stat``,
       and ``st_ctime`` there is the last metadata change, not creation. The
       name is next best: plain ``cp`` or unzipping resets modification
       times to when the copy ran, but the name keeps when the file was made.
    3. The modification time, for names without a stamp.
    """
    birth = getattr(stat, "st_birthtime", None)
    if birth is not None:
        return float(birth)
    stamp = name_timestamp(name)
    return stamp if stamp != math.inf else stat.st_mtime


@dataclass
class FolderServer:
    """Convert files dropped into a folder, as they arrive.

    Attributes:
        pipeline: Converts one file into results.
        watch_dir: The folder to watch (not recursive).
        sinks: Where results go, in order. A sink that raises leaves the
            file in place to be retried.
        listeners: Notified of every handled file (for user interfaces).
        pattern: Glob pattern for files to pick up, matched without regard
            to case (feeds often come from Windows machines).
        fmt: Payload encoding, or ``AUTO``.
        salvage: Recover truncated binary messages (see
            :mod:`pbtrans.salvage`).
        settle: Seconds a file must be unchanged before it is read.
        archive: Move handled files to ``processed/`` or ``failed/``.
        clock: Time source (seconds); replaced in tests.

    Example:
        >>> server = FolderServer(pipeline, Path("/data/in"), sinks=[write_xml])
        >>> server.run(stop_event, poll_interval=0.5)
    """

    pipeline: Pipeline
    watch_dir: Path
    sinks: list[Sink] = field(default_factory=list)
    listeners: list[Listener] = field(default_factory=list)
    pattern: str = DEFAULT_PATTERN
    fmt: PayloadFormat = PayloadFormat.AUTO
    salvage: bool = False
    settle: float = 0.5
    archive: bool = True
    clock: Callable[[], float] = time
    converted: int = 0
    failed: int = 0
    #: Matching files in the folder that are not handled yet, kept current
    #: during a scan so a user interface can show the backlog shrinking.
    pending: int = 0
    #: Completed scans; the first one only takes stock of what is there.
    scans: int = 0
    #: How often each kind of conversion warning has occurred. Each kind is
    #: logged once, the first time; a backlog of thousands of files with the
    #: same gap would otherwise bury everything else in the log.
    warning_counts: Counter[str] = field(default_factory=Counter)
    _seen: dict[Path, _Seen] = field(default_factory=dict, repr=False)
    _done: set[Path] = field(default_factory=set, repr=False)
    _ignored: set[Path] = field(default_factory=set, repr=False)

    def ignore(self, path: Path) -> None:
        """Never pick up ``path``, e.g. an output file written into the watched folder.

        Output names keep the input's stem, so they match the watch pattern
        too; without this, writing output into the watched folder would feed
        the server its own XML. Paths are compared resolved, so ``out/x`` and
        ``/abs/out/x`` are the same file.
        """
        self._ignored.add(path.resolve())

    def scan_once(self, stop: threading.Event | None = None) -> int:
        """Look at the folder once and handle every settled file.

        Files are handled oldest first by :func:`creation_time` (birth
        time, else the date and time in the name, else modification time),
        then modification time, then the name itself. Order is kept strictly: the scan stops
        at the first file that isn't ready yet (still being written) or whose
        output failed (to be retried), rather than skipping ahead to newer
        files. Converting a file that fails goes to ``failed/`` and does not
        hold up the rest.

        Args:
            stop: When set, the scan ends before the next file, so a quit
                takes effect after at most one file instead of a whole backlog.

        Returns:
            How many files were handled (converted or failed) in this scan.
        """
        handled = 0
        now = self.clock()
        current: dict[Path, _Seen] = {}
        first = self.scans == 0
        if first:
            LOG.info("reading %s for %s ...", self.watch_dir, self.pattern)
        candidates = self._list_candidates()
        self.pending = len(candidates)
        if first and candidates:
            LOG.info("checking %s matching file(s) ...", f"{len(candidates):,}")
        # Pass 1: look at every file (the bookkeeping for "unchanged since the
        # last scan" needs them all) and note when each was created.
        next_report = _time.monotonic() + PROGRESS_EVERY
        queue: list[tuple[float, float, str, Path]] = []
        for checked, path in enumerate(candidates):
            if stop is not None and stop.is_set():
                break
            if first and _time.monotonic() >= next_report:
                LOG.info("checked %s of %s file(s)", f"{checked:,}", f"{len(candidates):,}")
                next_report += PROGRESS_EVERY
            try:
                stat = path.stat()
            except FileNotFoundError:  # removed between listing and stat
                self.pending -= 1
                continue
            current[path] = _Seen(stat.st_size, stat.st_mtime)
            queue.append((creation_time(stat, path.name), stat.st_mtime, path.name, path))
        # Pass 2: handle them oldest first, without skipping ahead.
        queue.sort()
        for *_, path in queue:
            if stop is not None and stop.is_set():
                break
            seen = current[path]
            if self._seen.get(path) != seen or now - seen.mtime < self.settle:
                break  # new, still growing, or too fresh: wait for it before newer files
            if not self._handle(path):
                break  # output failed; retry this file before any newer one
            handled += 1
            self.pending -= 1
            current.pop(path)
        # Forget files that vanished, so the bookkeeping cannot grow forever.
        self._seen = current
        if self.scans == 0:
            self._report_first_scan(len(candidates))
        self.scans += 1
        return handled

    def _list_candidates(self) -> list[Path]:
        """Matching, not yet handled files in the folder (unordered).

        One directory read with ``os.scandir``: its entries know whether they
        are files without a separate ``stat``, which matters on slow mounts
        (a Windows drive under WSL can take a millisecond or more per call,
        so a folder of 50,000 files would otherwise cost minutes per scan).
        """
        pattern = self.pattern.lower()
        found: list[Path] = []
        with os.scandir(self.watch_dir) as entries:
            for entry in entries:
                if not fnmatch.fnmatchcase(entry.name.lower(), pattern):
                    continue
                if not entry.is_file():  # folders, dangling links; never raises
                    continue
                path = self.watch_dir / entry.name
                if path in self._done or (self._ignored and path.resolve() in self._ignored):
                    continue
                found.append(path)
        return found

    def _report_first_scan(self, matched: int) -> None:
        """Say what the first look found; explain an empty match."""
        if matched:
            LOG.info(
                "found %s matching file(s) in %s; converting them once they are unchanged on the next look",
                f"{matched:,}",
                self.watch_dir,
            )
            return
        try:
            with os.scandir(self.watch_dir) as entries:
                others = sorted(e.name for e in entries if e.is_file())
        except OSError:  # pragma: no cover - the folder vanished mid-run
            return
        if not others:
            LOG.info("%s is empty; waiting for files", self.watch_dir)
        else:
            LOG.warning(
                "no files in %s match %r (%d other file(s), e.g. %s); set --pattern to match them",
                self.watch_dir,
                self.pattern,
                len(others),
                others[0],
            )

    def _count_warning(self, path: Path, uci_name: str, warning: str) -> None:
        """Log a kind of warning the first time it is seen; count it always."""
        kind = f"{uci_name}: {_NUMBERS.sub('N', warning)}"
        first = kind not in self.warning_counts
        self.warning_counts[kind] += 1
        if first:
            LOG.warning("%s: %s: %s (shown once; repeats are counted)", path.name, uci_name, warning)
        else:
            LOG.debug("%s: %s: %s", path.name, uci_name, warning)

    def warning_summary(self, limit: int = 10) -> list[str]:
        """The most frequent warning kinds, as ``"<count> x <kind>"`` lines."""
        lines = [f"{count:,} x {kind}" for kind, count in self.warning_counts.most_common(limit)]
        if len(self.warning_counts) > limit:
            lines.append(f"... and {len(self.warning_counts) - limit} more kind(s)")
        return lines

    def run(self, stop: threading.Event, poll_interval: float = 0.5) -> None:
        """Scan until ``stop`` is set.

        Args:
            stop: Set it (for example from a signal handler) to stop after
                the current scan.
            poll_interval: Seconds between scans.
        """
        LOG.info("watching %s for %s", self.watch_dir, self.pattern)
        while not stop.is_set():
            self.scan_once(stop)
            stop.wait(poll_interval)

    def _handle(self, path: Path) -> bool:
        """Convert one file and pass it to the sinks.

        Returns:
            ``True`` if the file is finished with (converted or failed), and
            ``False`` if a sink failed and it should be retried.
        """
        try:
            results = self.pipeline.convert_file(path, self.fmt, salvage=self.salvage)
        except Exception as exc:  # one bad file must never stop the server
            LOG.error("%s: cannot convert: %s", path.name, exc)
            self.failed += 1
            self._notify(ServerEvent("failed", path, error=str(exc)))
            self._finish(path, FAILED_DIR)
            return True
        for result in results:
            for warning in result.warnings:
                self._count_warning(path, result.uci_name, warning)
        try:
            for sink in self.sinks:
                sink(path, results)
        except Exception as exc:
            LOG.error("%s: output failed, will retry: %s", path.name, exc)
            self._notify(ServerEvent("retry", path, results, str(exc)))
            return False
        self.converted += 1
        LOG.info("%s: converted %s", path.name, ", ".join(r.uci_name for r in results) or "nothing")
        self._notify(ServerEvent("converted", path, results))
        self._finish(path, PROCESSED_DIR)
        return True

    def _notify(self, event: ServerEvent) -> None:
        """Tell every listener; a failing listener is logged, never fatal."""
        for listener in self.listeners:
            try:
                listener(event)
            except Exception:
                LOG.exception("listener failed on %s event for %s", event.kind, event.path.name)

    def _finish(self, path: Path, folder: str) -> None:
        """Archive a handled file, or remember it when archiving is off."""
        if not self.archive:
            self._done.add(path)
            return
        target_dir = self.watch_dir / folder
        target_dir.mkdir(exist_ok=True)
        try:
            path.replace(target_dir / path.name)
        except OSError as exc:
            # Cannot move it (permissions, read-only mount): remember it so
            # it is not converted again in a loop.
            LOG.error("%s: cannot move to %s/: %s", path.name, folder, exc)
            self._done.add(path)
