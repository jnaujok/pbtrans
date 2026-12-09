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
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import TextIO

from . import __version__
from .config import load_config
from .converter import ConversionError, ConversionResult
from .decoder import DecodeError, PayloadFormat
from .proto_compiler import ProtoCompileError
from .proto_loader import SchemaLoadError, iter_messages, load_registry
from .xsd_index import Choice, ElementDecl, Particle, SchemaIndex, XsdError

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
    convert.add_argument("inputs", nargs="+", type=Path, help="payload files")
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
    args = build_parser().parse_args(argv)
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
    ) as exc:
        print(f"error: {exc}", file=err)
        return EXIT_ERROR
    return EXIT_ERROR  # pragma: no cover - argparse enforces a command.


def _load_index(xsd: str | None) -> SchemaIndex:
    """Load the UCI schema or explain how to point at it."""
    if not xsd:
        msg = f"no UCI schema given: pass --xsd or set ${XSD_ENV}"
        raise ValueError(msg)
    return SchemaIndex.load(xsd)


def _cmd_convert(args: argparse.Namespace, out: TextIO, err: TextIO) -> int:
    """Implement ``pbtrans convert``."""
    # Imported here to keep `pbtrans --help` fast.
    from .pipeline import Pipeline  # noqa: PLC0415

    config = load_config(args.config)
    if args.strict:
        config.conversion.strict = True
    index = _load_index(args.xsd)
    registry = load_registry(args.proto, args.include)
    pipeline = Pipeline(registry, index, config, envelope=args.message)
    fmt = PayloadFormat(args.format)

    all_results: list[tuple[Path, int, ConversionResult]] = []
    had_warnings = False
    for input_path in args.inputs:
        results = pipeline.convert_file(input_path, fmt, salvage=args.salvage or config.conversion.salvage)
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
        target = output_path_for(args.output, input_path, number, result.uci_name, len(all_results))
        if target is None:
            out.write(xml_text)
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(xml_text, encoding="utf-8")
            print(f"wrote {target}", file=err)
    return EXIT_WARNINGS if had_warnings else EXIT_OK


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
