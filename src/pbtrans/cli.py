"""Command-line interface for pbtrans.

Subcommands:

* ``convert``: decode payload files and write UCI XML.
* ``list-messages``: show the messages defined by the protobuf schema.
* ``show-uci``: print a UCI message's element tree (handy when writing
  ``fields`` overrides, since override keys are these paths).

Best practice: ``main`` takes ``argv`` and returns an exit code instead of
calling ``sys.exit`` itself, so the whole CLI can be unit tested in-process.
"""

from __future__ import annotations

import argparse
import logging
import os
import signal
import sys
import threading
from collections.abc import Sequence
from pathlib import Path
from typing import TYPE_CHECKING, TextIO, cast

from . import __version__
from .config import MappingConfig, load_config
from .converter import ConversionError, ConversionResult
from .decoder import DecodeError, PayloadFormat
from .proto_compiler import ProtoCompileError
from .proto_loader import SchemaLoadError, iter_messages, load_registry
from .publish import HOST_ENV, PORT_ENV, Publisher, PublishError
from .server import DEFAULT_PATTERN, FAILED_DIR, PROCESSED_DIR
from .xsd_index import Choice, ElementDecl, Particle, SchemaIndex, XsdError

if TYPE_CHECKING:
    from .pipeline import Pipeline
    from .server import FolderServer

__all__ = ["build_parser", "main", "output_path_for", "render_uci_tree"]

#: Environment variable naming the default UCI schema file.
XSD_ENV = "PBTRANS_XSD"
EXIT_OK, EXIT_ERROR, EXIT_WARNINGS = 0, 1, 2


def build_parser() -> argparse.ArgumentParser:
    """Create the argument parser (exposed for tests and docs)."""
    parser = argparse.ArgumentParser(
        prog="pbtrans",
        description="Convert protobuf messages (text or binary) into UCI XML.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument("-v", "--verbose", action="store_true", help="show debug logging")
    sub = parser.add_subparsers(dest="command", required=True)

    schema = argparse.ArgumentParser(add_help=False)
    schema.add_argument(
        "-p",
        "--proto",
        action="append",
        required=True,
        metavar="FILE",
        help=".proto file or descriptor set (.binpb/.desc/.protoset); repeatable",
    )
    schema.add_argument(
        "-I",
        "--include",
        action="append",
        default=[],
        metavar="DIR",
        help="import search directory for .proto files; repeatable",
    )

    xsd = argparse.ArgumentParser(add_help=False)
    xsd.add_argument(
        "--xsd", default=os.environ.get(XSD_ENV), help=f"UCI message definitions XSD (default: ${XSD_ENV})"
    )

    convert = sub.add_parser("convert", parents=[schema, xsd], help="convert payload files to UCI XML")
    convert.add_argument("inputs", nargs="*", type=Path, help="payload files (omit with --server)")
    convert.add_argument("-c", "--config", type=Path, help="mapping config (TOML)")
    convert.add_argument("-m", "--message", help="top-level (envelope) message name")
    convert.add_argument(
        "-f",
        "--format",
        choices=[f.value for f in PayloadFormat],
        default="auto",
        help="payload encoding (default: auto-detect)",
    )
    convert.add_argument(
        "-o", "--output", type=Path, help="output .xml file (single result) or directory; default: stdout"
    )
    convert.add_argument("--strict", action="store_true", help="fail on any conversion warning")
    convert.add_argument(
        "--salvage",
        action="store_true",
        help="convert the complete part of truncated binary messages (e.g. cut off by a UDP packet limit)",
    )
    server = convert.add_argument_group("server mode")
    server.add_argument(
        "--server",
        type=Path,
        metavar="DIR",
        help="watch DIR and convert files as they arrive, until stopped (Ctrl-C or SIGTERM)",
    )
    server.add_argument(
        "--pattern", default=DEFAULT_PATTERN, help=f"files to pick up in server mode (default: {DEFAULT_PATTERN})"
    )
    server.add_argument(
        "--poll-interval", type=float, default=0.5, metavar="SEC", help="seconds between folder scans (default 0.5)"
    )
    server.add_argument(
        "--settle",
        type=float,
        default=0.5,
        metavar="SEC",
        help="seconds a file must be unchanged before it is read (default 0.5)",
    )
    server.add_argument(
        "--keep",
        action="store_true",
        help=f"leave handled files in place instead of moving them to {PROCESSED_DIR}/ or {FAILED_DIR}/",
    )
    server.add_argument(
        "--tui",
        action="store_true",
        help="show server activity in a terminal interface (needs the 'tui' extra)",
    )
    convert.add_argument(
        "--kafka",
        action="store_true",
        help="publish each converted message to Kafka (see [kafka] in the config); stdout is then quiet",
    )
    convert.add_argument(
        "--bootstrap-servers",
        metavar="HOST:PORT[,...]",
        help=f"Kafka brokers (default: ${HOST_ENV}:${PORT_ENV}, [kafka].bootstrap_servers, localhost:9092)",
    )
    convert.add_argument(
        "--validate", action="store_true", help="validate output with xmlschema (slow; needs the 'validate' extra)"
    )

    sub.add_parser("list-messages", parents=[schema], help="list protobuf messages in the schema")

    show = sub.add_parser("show-uci", parents=[xsd], help="print a UCI message's element tree")
    show.add_argument("name", help="UCI message name, e.g. PositionReportDetailed")
    show.add_argument("--depth", type=int, default=6, help="maximum depth to print (default 6)")
    return parser


def main(argv: Sequence[str] | None = None, stdout: TextIO | None = None, stderr: TextIO | None = None) -> int:
    """Run the CLI.

    Args:
        argv: Arguments (default: ``sys.argv[1:]``).
        stdout: Where results go (default: ``sys.stdout``).
        stderr: Where diagnostics go (default: ``sys.stderr``).

    Returns:
        0 on success, 1 on error, 2 when output was written with warnings
        (so scripts can tell "clean" from "needs a look").
    """
    out = stdout or sys.stdout
    err = stderr or sys.stderr
    args = build_parser().parse_args(_default_to_convert(sys.argv[1:] if argv is None else argv))
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.WARNING, format="%(levelname)s: %(message)s", stream=err
    )
    try:
        match args.command:
            case "convert":
                return _cmd_convert(args, out, err)
            case "list-messages":
                registry = load_registry(args.proto, args.include)
                for desc in iter_messages(registry):
                    if not desc.type_name.startswith("google.protobuf."):
                        print(desc.type_name, file=out)
                return EXIT_OK
            case "show-uci":
                index = _load_index(args.xsd)
                name = index.resolve_element_name(args.name)
                print(render_uci_tree(index, name, args.depth), file=out)
                return EXIT_OK
    except (
        ConversionError,
        DecodeError,
        ProtoCompileError,
        SchemaLoadError,
        XsdError,
        ValueError,
        FileNotFoundError,
        PublishError,
    ) as exc:
        print(f"error: {exc}", file=err)
        return EXIT_ERROR
    return EXIT_ERROR  # pragma: no cover - argparse enforces a command.


#: Subcommand names, and top-level options that may come before one.
COMMANDS = frozenset({"convert", "list-messages", "show-uci"})
TOP_LEVEL_OPTIONS = frozenset({"-h", "--help", "--version", "-v", "--verbose"})


def _default_to_convert(argv: Sequence[str]) -> list[str]:
    """Insert ``convert`` when the user left the subcommand out.

    ``convert`` is what people run nearly every time, so ``pbtrans --server DIR
    -o OUT ...`` should just work. Without this, argparse took the first
    unknown word (often a path) as the subcommand and failed with "invalid
    choice", which read as if the path itself were wrong.

    Top-level options (``-v``, ``--help``, ``--version``) are left in front;
    an empty command line is left alone so argparse still prints usage.
    """
    args = list(argv)
    for position, token in enumerate(args):
        if token in TOP_LEVEL_OPTIONS:
            continue
        if token not in COMMANDS:
            args.insert(position, "convert")
        break
    return args


def _load_index(xsd: str | None) -> SchemaIndex:
    """Load the UCI schema or explain how to point at it."""
    if not xsd:
        msg = f"no UCI schema given: pass --xsd or set ${XSD_ENV}"
        raise ValueError(msg)
    return SchemaIndex.load(xsd)


def _cmd_convert(args: argparse.Namespace, out: TextIO, err: TextIO) -> int:
    """Implement ``pbtrans convert`` (files, or a watched folder with ``--server``)."""
    # Imported here to keep `pbtrans --help` fast.
    from .pipeline import Pipeline  # noqa: PLC0415

    if bool(args.inputs) == bool(args.server):
        msg = "give either payload files or --server DIR, not both"
        raise ValueError(msg)
    config = load_config(args.config)
    if args.strict:
        config.conversion.strict = True
    index = _load_index(args.xsd)
    registry = load_registry(args.proto, args.include)
    pipeline = Pipeline(registry, index, config, envelope=args.message)
    fmt = PayloadFormat(args.format)
    salvage = args.salvage or config.conversion.salvage
    publisher = _make_publisher(args, config) if args.kafka else None
    if args.server:
        return _serve(args, pipeline, out, err, fmt=fmt, salvage=salvage, publisher=publisher)

    all_results: list[tuple[Path, int, ConversionResult]] = []
    had_warnings = False
    for input_path in args.inputs:
        results = pipeline.convert_file(input_path, fmt, salvage=salvage)
        for number, result in enumerate(results, start=1):
            all_results.append((input_path, number, result))
            for warning in result.warnings:
                had_warnings = True
                print(f"warning: {input_path}: {result.uci_name}: {warning}", file=err)
            for field_path in result.unmapped:
                print(f"note: {input_path}: {result.uci_name}: unmapped protobuf field {field_path}", file=err)

    for input_path, number, result in all_results:
        xml_text = result.to_xml(pretty=config.conversion.pretty)
        if args.validate:
            from .validate import validate_xml  # noqa: PLC0415

            for problem in validate_xml(xml_text, args.xsd):
                had_warnings = True
                print(f"invalid: {input_path}: {result.uci_name}: {problem}", file=err)
        if publisher is not None:
            _publish(publisher, input_path, result, err)
        target = output_path_for(args.output, input_path, number, result.uci_name, len(all_results))
        if target is not None or publisher is None:  # with --kafka, stdout stays quiet unless -o is given
            _write(xml_text, target, out, err)
    if publisher is not None:
        publisher.close()  # raises PublishError if any record was not delivered
        print(f"delivered {publisher.sent} message(s) to Kafka", file=err)
    return EXIT_WARNINGS if had_warnings else EXIT_OK


def _write(xml_text: str, target: Path | None, out: TextIO, err: TextIO) -> None:
    """Write one document to ``target``, or to stdout when it is ``None``."""
    if target is None:
        out.write(xml_text)
        out.flush()  # server mode: show each message as it is converted
        return
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(xml_text, encoding="utf-8")
    print(f"wrote {target}", file=err)


def _publish(publisher: Publisher, input_path: Path, result: ConversionResult, err: TextIO) -> None:
    """Queue one result on Kafka and say where it went."""
    topic = publisher.publish(result)
    if topic is None:
        print(f"skipped {input_path.name} ({result.uci_name}): listed in [kafka].skip", file=err)
    else:
        print(f"published {input_path.name} ({result.uci_name}) to {topic}", file=err)


def _make_publisher(args: argparse.Namespace, config: MappingConfig) -> Publisher:
    """Create the Kafka publisher before converting anything, so setup errors fail fast."""
    # Looked up through the module so tests can substitute a fake producer.
    from . import publish  # noqa: PLC0415

    producer = publish.make_producer(config.kafka, args.bootstrap_servers)
    return publish.Publisher(producer, config.kafka, pretty=config.conversion.pretty)


def _serve(
    args: argparse.Namespace,
    pipeline: Pipeline,
    out: TextIO,
    err: TextIO,
    *,
    fmt: PayloadFormat,
    salvage: bool,
    publisher: Publisher | None = None,
) -> int:
    """Run server mode until interrupted."""
    from .server import FolderServer, Sink  # noqa: PLC0415

    if not args.server.is_dir():
        msg = f"--server: {args.server} is not a directory"
        raise ValueError(msg)
    if args.output is not None and args.output.suffix.lower() == ".xml":
        msg = "-o must be a directory in server mode"
        raise ValueError(msg)
    pretty = pipeline.config.conversion.pretty
    if args.tui:
        # The interface owns the terminal: XML on stdout or progress lines on
        # stderr would scribble over it, so progress goes to its log panel.
        if publisher is None and args.output is None:
            msg = "--tui needs somewhere to send output: add -o DIR and/or --kafka"
            raise ValueError(msg)
        console, err = err, cast("TextIO", _LogStream(logging.getLogger("pbtrans.server")))

    def write_results(path: Path, results: Sequence[ConversionResult]) -> None:
        for number, result in enumerate(results, start=1):
            target = output_path_for(args.output, path, number, result.uci_name, 2) if args.output else None
            if target is not None:
                server.ignore(target)  # in case -o is the watched folder itself
            _write(result.to_xml(pretty=pretty), target, out, err)

    def publish_results(path: Path, results: Sequence[ConversionResult]) -> None:
        assert publisher is not None  # only installed when publishing
        for result in results:
            _publish(publisher, path, result, err)
        # Wait for the broker before the file is archived. If delivery fails
        # this raises, and the server keeps the file and retries it later.
        publisher.flush()

    sinks: list[Sink] = []
    if publisher is not None:
        sinks.append(publish_results)
    if publisher is None or args.output is not None:  # with --kafka, stdout stays quiet unless -o is given
        sinks.append(write_results)
    server = FolderServer(
        pipeline,
        args.server,
        sinks=sinks,
        pattern=args.pattern,
        fmt=fmt,
        salvage=salvage,
        settle=args.settle,
        archive=not args.keep,
    )
    if args.tui:
        return _run_tui(server, args, publisher, console)
    stop = threading.Event()
    _stop_on_sigterm(stop)
    print(f"watching {args.server} for {args.pattern} (Ctrl-C to stop)", file=err)
    try:
        server.run(stop, args.poll_interval)
    except KeyboardInterrupt:
        stop.set()
    _print_stop_summary(server, err)
    return EXIT_OK


#: How long quitting waits for the server thread and for Kafka.
SHUTDOWN_WAIT_SECONDS = 5.0


def _run_tui(server: FolderServer, args: argparse.Namespace, publisher: Publisher | None, err: TextIO) -> int:
    """Run server mode inside the Textual interface."""
    try:
        from .tui import ServerApp  # noqa: PLC0415 - optional dependency
    except ImportError as exc:
        msg = "--tui needs Textual, which is not installed (reinstall pbtrans with its dependencies)"
        raise ValueError(msg) from exc
    from .publish import topic_for  # noqa: PLC0415

    destinations: list[str] = []
    if publisher is not None:
        destinations.append("Kafka")
    if args.output is not None:
        destinations.append(f"files in {args.output}")

    def destination(result: ConversionResult) -> str:
        if publisher is None:
            return str(args.output)
        if result.uci_name in publisher.settings.skip:
            return "not published"
        return topic_for(result, publisher.settings)

    from .links import LinkTracker  # noqa: PLC0415

    link_sources = server.pipeline.config.links
    app = ServerApp(
        server,
        poll_interval=args.poll_interval,
        destination=destination,
        output="→ " + " and ".join(destinations),
        links=LinkTracker(link_sources) if link_sources else None,
        on_stop=publisher.abort if publisher is not None else None,
    )
    app.run()
    app.stop()  # also covers the app ending some other way (e.g. a crash)
    # The server thread ends within one file (a Kafka flush is aborted), so
    # this wait is short; never close the producer while it may still be used.
    if not app.finished.wait(SHUTDOWN_WAIT_SECONDS):
        print("warning: the server thread did not stop in time", file=err)
    if publisher is not None:
        publisher.close(SHUTDOWN_WAIT_SECONDS)
    _print_stop_summary(server, err)
    return EXIT_OK


class _LogStream:
    """A write-only text stream that turns each printed line into a log record."""

    def __init__(self, logger: logging.Logger) -> None:
        self._logger = logger
        self._buffer = ""

    def write(self, text: str) -> int:
        self._buffer += text
        while "\n" in self._buffer:
            line, self._buffer = self._buffer.split("\n", 1)
            if line:
                self._logger.info(line)
        return len(text)

    def flush(self) -> None:
        """Nothing is buffered beyond an unfinished line."""


def _print_stop_summary(server: FolderServer, err: TextIO) -> None:
    """Say what the run did, with warnings totalled by kind."""
    print(f"stopped: {server.converted} converted, {server.failed} failed", file=err)
    for line in server.warning_summary():
        print(f"  warning: {line}", file=err)


def _stop_on_sigterm(stop: threading.Event) -> None:
    """Make SIGTERM (``docker stop``, systemd) stop the server cleanly."""
    if threading.current_thread() is threading.main_thread():  # signals only work there
        signal.signal(signal.SIGTERM, lambda *_: stop.set())


def output_path_for(output: Path | None, input_path: Path, number: int, uci_name: str, total: int) -> Path | None:
    """Decide where one result is written.

    Args:
        output: The ``-o`` argument.
        input_path: The payload file the result came from.
        number: 1-based index of the result within that file.
        uci_name: The UCI message name.
        total: Total results across all inputs.

    Returns:
        ``None`` for stdout; the file itself when ``-o`` names an ``.xml`` file
        and there is a single result; otherwise
        ``<dir>/<input-stem>_<n>_<UciName>.xml``.
    """
    if output is None:
        return None
    if output.suffix.lower() == ".xml" and total == 1:
        return output
    directory = output.with_suffix("") if output.suffix.lower() == ".xml" else output
    return directory / f"{input_path.stem}_{number}_{uci_name}.xml"


def render_uci_tree(index: SchemaIndex, element_name: str, max_depth: int = 6) -> str:
    """Render a UCI message as an indented tree of XSD paths and cardinalities.

    Each line shows ``name [min..max] type``; choices are marked ``(choice)``.
    """
    lines = [f"{element_name}  {index.element_type(element_name)}"]

    def walk(particle: Particle, depth: int) -> None:
        if depth > max_depth:
            return
        pad = "  " * depth
        if isinstance(particle, ElementDecl):
            upper = "*" if particle.max_occurs is None else str(particle.max_occurs)
            lines.append(f"{pad}{particle.name} [{particle.min_occurs}..{upper}] {particle.type_name}")
            if not index.is_simple(particle.type_name):
                walk(index.content_model(particle.type_name), depth + 1)
            return
        if isinstance(particle, Choice):
            lines.append(f"{pad}(choice)")
            for item in particle.items:
                walk(item, depth + 1)
            return
        for item in particle.items:
            walk(item, depth)

    walk(index.content_model(index.element_type(element_name)), 1)
    return "\n".join(lines)


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
