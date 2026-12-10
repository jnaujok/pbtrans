"""A Textual terminal interface for server mode.

``pbtrans convert --server DIR --tui`` runs the same :class:`FolderServer` as
plain server mode, but shows what it is doing on one screen:

* a status bar: the watched folder, where output goes, and running totals,
* a table of recently handled files, newest last, with the messages each
  produced and where they went,
* a table of totals per UCI message type,
* a log panel with warnings and errors,
* when ``[[links]]`` is configured, a live table with one row per
  communication link (see :mod:`pbtrans.links`), refreshed as messages
  arrive, with the age of each link's last report.

How the pieces talk:

* The server runs in a worker thread, so a slow conversion or a Kafka flush
  never freezes the screen.
* The server reports each file through its *listener* hook
  (:class:`pbtrans.server.ServerEvent`). The listener runs on the worker
  thread, so it hands the event to the UI thread with
  ``App.call_from_thread``; widgets are only touched on the UI thread.
* Python ``logging`` records are routed into the log panel the same way.

Textual is a runtime dependency, but it is imported only when this module is,
so plain conversions start fast.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import ClassVar

from rich.text import Text
from textual import on
from textual.app import App, ComposeResult
from textual.binding import Binding, BindingType
from textual.message import Message
from textual.widgets import DataTable, Footer, Header, RichLog, Static, TabbedContent, TabPane

from .converter import ConversionResult
from .links import LinkTracker
from .server import FolderServer, ServerEvent

__all__ = ["Destination", "ServerApp", "Totals"]

#: Says where one result went (a topic, a file, "skipped"); shown per file.
Destination = Callable[[ConversionResult], str]

#: Rows kept in the recent-files table; older rows are dropped.
MAX_ROWS = 500

#: A link whose last report is older than these many seconds is shown as
#: stale (yellow), then lost (red).
STALE_AFTER, LOST_AFTER = 10.0, 60.0

#: Colours for the status column, by event kind.
_KIND_STYLE = {"converted": "green", "failed": "bold red", "retry": "yellow"}


@dataclass
class Totals:
    """Running counts shown in the status bar and the totals table.

    Kept separate from the widgets so the arithmetic is testable on its own.
    """

    converted: int = 0
    failed: int = 0
    retries: int = 0
    warnings: int = 0
    per_message: dict[str, int] = field(default_factory=dict)

    def add(self, event: ServerEvent) -> None:
        """Count one server event."""
        match event.kind:
            case "converted":
                self.converted += 1
                for result in event.results:
                    self.per_message[result.uci_name] = self.per_message.get(result.uci_name, 0) + 1
                    self.warnings += len(result.warnings)
            case "failed":
                self.failed += 1
            case "retry":
                self.retries += 1

    def summary(self) -> str:
        """One line for the status bar."""
        return f"{self.converted} converted · {self.failed} failed · {self.retries} retries · {self.warnings} warnings"


class _UiCall(Message):
    """Run a callback on the UI thread; posted from the server thread.

    ``post_message`` only queues, unlike ``call_from_thread``, which blocks
    until the UI has run the callback. A blocked server thread could never
    finish once the UI had stopped, which kept the process alive after quit.
    """

    def __init__(self, callback: Callable[..., object], args: tuple[object, ...]) -> None:
        super().__init__()
        self.callback = callback
        self.args = args


class _PanelLogHandler(logging.Handler):
    """Send log records to the app's log panel from any thread."""

    def __init__(self, app: ServerApp) -> None:
        super().__init__(logging.INFO)
        self._app = app
        self.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s", "%H:%M:%S"))

    def emit(self, record: logging.LogRecord) -> None:
        try:
            line = self.format(record)
            style = "red" if record.levelno >= logging.ERROR else "yellow" if record.levelno >= logging.WARNING else ""
            self._app.call_on_ui(self._app.write_log, Text(line, style=style))
        except Exception:  # a broken display must never break logging
            self.handleError(record)


class ServerApp(App[None]):
    """Run a :class:`FolderServer` and show its activity live.

    Args:
        server: The server to run. The app adds itself as a listener.
        poll_interval: Seconds between folder scans.
        destination: Describes where a result went, for the table. ``None``
            shows nothing in that column.
        output: One line naming where output goes (for the status bar).
        links: Tracks links for the Links tab; ``None`` hides the tab.
        clock: Wall-clock time source; replaced in tests. Link ages are
            measured in *message* time (see :class:`MessageClock`) and fall
            back to this only to keep ages moving when the feed goes quiet.
        on_stop: Called on the UI thread as soon as the user quits, before the
            screen closes; used to abort a Kafka flush that would otherwise
            keep the server thread busy.
    """

    TITLE = "pbtrans"
    SUB_TITLE = "server mode"
    CSS = """
    #status { height: 1; padding: 0 1; background: $boost; }
    #recent { height: 1fr; }
    #log { height: 1fr; border-top: solid $primary; }
    """
    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("q", "quit", "Quit"),
        Binding("p", "toggle_pause", "Pause/resume"),
        Binding("c", "clear_log", "Clear log"),
    ]

    def __init__(
        self,
        server: FolderServer,
        *,
        poll_interval: float = 0.5,
        destination: Destination | None = None,
        output: str = "",
        links: LinkTracker | None = None,
        clock: Callable[[], float] = time.time,
        on_stop: Callable[[], None] | None = None,
    ) -> None:
        super().__init__()
        self.server = server
        self.poll_interval = poll_interval
        self.destination = destination
        self.output = output
        self.links = links
        self.clock = clock
        self.message_clock = MessageClock(clock)
        self.totals = Totals()
        self.paused = False
        self.on_stop = on_stop
        self.stop_event = threading.Event()
        #: Clear while the server thread runs; the CLI waits for it to be set.
        self.finished = threading.Event()
        self.finished.set()
        self._log_handler = _PanelLogHandler(self)
        self._saved_logging: tuple[int, bool] = (logging.NOTSET, True)
        server.listeners.append(self._on_server_event)

    # ------------------------------------------------------------ layout

    def compose(self) -> ComposeResult:
        """Build the screen."""
        yield Header()
        yield Static(id="status")
        with TabbedContent(initial="activity"):
            with TabPane("Activity", id="activity"):
                yield DataTable(id="recent", cursor_type="row", zebra_stripes=True)
                yield RichLog(id="log", markup=False, wrap=True, max_lines=2000)
            if self.links is not None:
                with TabPane("Links", id="links-tab"):
                    yield DataTable(id="links", cursor_type="row", zebra_stripes=True)
            with TabPane("Totals", id="totals-tab"):
                yield DataTable(id="totals", cursor_type="row")
        yield Footer()

    def on_mount(self) -> None:
        """Set up tables, attach logging and start the server thread."""
        self.query_one("#recent", DataTable).add_columns(
            "Time", "Message time (UTC)", "File", "Status", "Messages", "Sent to"
        )
        self.query_one("#totals", DataTable).add_columns("UCI message", "Count")
        if self.links is not None:
            table = self.query_one("#links", DataTable)
            table.add_column("Link", key="link")
            for label in self.links.columns:
                table.add_column(label, key=f"col:{label}")
            table.add_column("From", key="from")
            table.add_column("Reports", key="reports")
            table.add_column("Age", key="age")
            self.set_interval(1.0, self._refresh_link_ages)
        self._attach_logging()
        self.write_log(Text(f"{datetime.now():%H:%M:%S} starting server mode {self.output}".rstrip()))
        self._refresh_status()
        self.set_interval(0.5, self._refresh_status)  # backlog moves between events too
        self.finished.clear()
        self.run_worker(self._serve, thread=True, exclusive=True, name="server")

    def on_unmount(self) -> None:
        """Stop the server thread and detach logging."""
        self.stop()
        self._detach_logging()

    def _attach_logging(self) -> None:
        """Send pbtrans logging to the log panel, progress (INFO) included.

        Records stop propagating to the console handler meanwhile: it writes
        to the real terminal and would scribble over the screen.
        """
        logger = logging.getLogger("pbtrans")
        self._saved_logging = (logger.level, logger.propagate)
        if logger.getEffectiveLevel() > logging.INFO:
            logger.setLevel(logging.INFO)
        logger.propagate = False
        logger.addHandler(self._log_handler)

    def _detach_logging(self) -> None:
        logger = logging.getLogger("pbtrans")
        logger.removeHandler(self._log_handler)
        level, logger.propagate = self._saved_logging
        logger.setLevel(level)

    def stop(self) -> None:
        """Tell the server thread to finish: no new files, abort waits."""
        if self.stop_event.is_set():
            return
        self.stop_event.set()
        if self.on_stop is not None:
            self.on_stop()

    async def action_quit(self) -> None:
        """Stop the server first, then close the screen."""
        self.stop()
        self.exit()

    # ---------------------------------------------------------- server

    def _serve(self) -> None:
        """Worker thread: scan until the app stops; skip scans while paused."""
        try:
            while not self.stop_event.is_set():
                if not self.paused:
                    self.server.scan_once(self.stop_event)
                self.stop_event.wait(self.poll_interval)
        finally:
            self.finished.set()

    def _on_server_event(self, event: ServerEvent) -> None:
        """Listener, called on the server thread."""
        self.call_on_ui(self.record_event, event)

    def call_on_ui(self, callback: Callable[..., object], *args: object) -> None:
        """Run ``callback`` on the UI thread, from whichever thread we are on."""
        if threading.get_ident() == self._thread_id:
            callback(*args)
        elif not self.stop_event.is_set():  # nobody is watching any more
            self.post_message(_UiCall(callback, args))

    @on(_UiCall)
    def _run_ui_call(self, message: _UiCall) -> None:
        message.callback(*message.args)

    # ------------------------------------------------------ UI updates

    def record_event(self, event: ServerEvent) -> None:
        """Show one handled file. Runs on the UI thread."""
        self.totals.add(event)
        names = ", ".join(r.uci_name for r in event.results) or "-"
        if self.destination is not None and event.kind == "converted":
            sent = ", ".join(dict.fromkeys(self.destination(r) for r in event.results)) or "-"
        else:
            sent = event.error or "-"
        table = self.query_one("#recent", DataTable)
        status = Text(event.kind, style=_KIND_STYLE.get(event.kind, ""))
        stamps = ", ".join(dict.fromkeys(_short_timestamp(r.timestamp) for r in event.results if r.timestamp)) or "-"
        table.add_row(datetime.now().strftime("%H:%M:%S"), stamps, event.path.name, status, names, sent)
        # Newest last, like a log; keep the table bounded and the newest row in view.
        while table.row_count > MAX_ROWS:
            table.remove_row(table.ordered_rows[0].key)
        table.scroll_end(animate=False)
        if event.kind == "converted" and self.links is not None:
            changed: set[str] = set()
            for result in event.results:
                when = self.message_clock.observe(result.timestamp)
                changed.update(self.links.update(result, when))
            if changed:
                self._refresh_links(changed)
                self._refresh_link_ages()  # message time moved: every link's age did too
        if event.kind != "converted":
            self.write_log(Text(f"{event.path.name}: {event.kind}: {event.error}", style=_KIND_STYLE[event.kind]))
        self._refresh_totals()
        self._refresh_status()

    def _refresh_links(self, keys: set[str]) -> None:
        """Add or update the rows for these links. Runs on the UI thread."""
        assert self.links is not None
        table = self.query_one("#links", DataTable)
        columns = self.links.columns
        now = self.message_clock.now()
        for link in self.links.links():
            if link.key not in keys:
                continue
            cells: list[str | Text] = [
                link.key,
                *(link.cells.get(label, "") for label in columns),
                ", ".join(sorted(link.sources)),
                str(link.updates),
                _age_text(now - link.updated),
            ]
            if link.key in table.rows:
                for column_key, value in zip(table.columns, cells, strict=True):
                    table.update_cell(link.key, column_key, value, update_width=True)
            else:
                table.add_row(*cells, key=link.key)
        table.sort("link")

    def _refresh_link_ages(self) -> None:
        """Timer: keep the Age column current so silent links show up."""
        if self.links is None:  # pragma: no cover - the timer only runs with links
            return
        table = self.query_one("#links", DataTable)
        now = self.message_clock.now()
        for link in self.links.links():
            if link.key in table.rows:
                table.update_cell(link.key, "age", _age_text(now - link.updated), update_width=True)

    def write_log(self, line: Text) -> None:
        """Append a line to the log panel. Runs on the UI thread."""
        self.query_one("#log", RichLog).write(line)

    def _refresh_totals(self) -> None:
        table = self.query_one("#totals", DataTable)
        table.clear()
        for name, count in sorted(self.totals.per_message.items()):
            table.add_row(name, count)
        # Warnings by kind: each is logged once, so the counts live here.
        for kind, count in self.server.warning_counts.most_common():
            table.add_row(Text(f"⚠ {kind}", style="yellow"), count)

    def _refresh_status(self) -> None:
        state = "PAUSED" if self.paused else "watching"
        parts = [f"{state} {self.server.watch_dir} ({self.server.pattern})"]
        if self.output:
            parts.append(self.output)
        parts.append(self.totals.summary())
        parts.append(self._backlog_text())
        for status in self.query("#status").results(Static):  # gone while closing
            status.update(" │ ".join(parts))

    def _backlog_text(self) -> str:
        """What is waiting: a first look at a big folder can take a while."""
        server = self.server
        if server.scans == 0:
            return f"looking at the folder… {server.pending:,} matching" if server.pending else "looking at the folder…"
        return f"{server.pending:,} queued"

    # --------------------------------------------------------- actions

    def action_toggle_pause(self) -> None:
        """Stop or resume scanning (files keep arriving and wait)."""
        self.paused = not self.paused
        self._refresh_status()

    def action_clear_log(self) -> None:
        """Empty the log panel."""
        self.query_one("#log", RichLog).clear()


class MessageClock:
    """ "Now" for link ages, in the feed's own time.

    Each converted message moves the clock to its header timestamp (never
    backwards). Between messages the clock runs on with the wall clock from
    there, so while messages stream in, ages are message time minus the
    link's last report, and a backlog replayed at speed shows the ages the
    feed really had; only once the feed goes quiet does the wall clock carry
    the ages on. Messages without a usable timestamp count as arriving "now".

    Args:
        wall: Wall-clock time source (seconds since the epoch).
    """

    def __init__(self, wall: Callable[[], float] = time.time) -> None:
        self._wall = wall
        self._latest: float | None = None  # newest message time seen
        self._seen_at = 0.0  # wall time when it was seen

    def now(self) -> float:
        """Current time on the message clock (wall time until a message arrives)."""
        wall = self._wall()
        if self._latest is None:
            return wall
        return self._latest + (wall - self._seen_at)

    def observe(self, stamp: str | None) -> float:
        """Record a message's header time; return the time to file it under."""
        when = _parse_timestamp(stamp)
        if when is None:
            return self.now()
        wall = self._wall()
        if self._latest is None or when >= self._latest:
            self._latest, self._seen_at = when, wall
        else:  # an older message (out of order): don't wind the clock back
            self._seen_at = wall
        return when


def _parse_timestamp(stamp: str | None) -> float | None:
    """UCI ``DateTimeType`` text to epoch seconds; ``None`` if missing or odd.

    Fractions beyond microseconds (UCI allows nanoseconds) are cut, since
    ``datetime`` stops at microseconds; a bare time is taken as UTC.
    """
    if not stamp:
        return None
    text = stamp.strip().replace("Z", "+00:00")
    date_part, sep, rest = text.partition(".")
    if sep:
        digits = len(rest) - len(rest.lstrip("0123456789"))
        text = f"{date_part}.{rest[: min(digits, 6)]}{rest[digits:]}"
    try:
        when = datetime.fromisoformat(text)
    except ValueError:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    return when.timestamp()


def _age_text(seconds: float) -> Text:
    """Age of a link's last report, coloured by staleness."""
    seconds = max(seconds, 0.0)
    style = "red" if seconds >= LOST_AFTER else "yellow" if seconds >= STALE_AFTER else "green"
    label = f"{seconds:.0f} s" if seconds < 120 else f"{seconds / 60:.0f} min"
    return Text(label, style=style)


def _short_timestamp(stamp: str | None) -> str:
    """``2030-01-02T03:04:05.123456789Z`` -> ``2030-01-02 03:04:05.123``.

    UCI timestamps are UTC with up to nanoseconds; milliseconds are plenty on
    screen. Anything that doesn't look like that is shown as it is.
    """
    if not stamp:
        return "-"
    date, sep, time_part = stamp.partition("T")
    if not sep:
        return stamp
    time_part = time_part.removesuffix("Z")
    whole, dot, fraction = time_part.partition(".")
    return f"{date} {whole}{dot}{fraction[:3]}" if dot else f"{date} {whole}"
