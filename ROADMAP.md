# pbtrans roadmap

pbtrans turns protobuf messages (text or binary) into UCI XML that conforms to
the [OpenArsenal A-GRA](https://github.com/open-arsenal/a-gra) schema. This
file lays out the plan, what is done, and what comes next.

Status key: ✅ done · 🚧 in progress · 📋 planned

## Goals

1. **Pure Python.** No `protoc`, no C extensions. Protobuf handling uses
   [`protobuf-py-pure`](https://pypi.org/project/protobuf-py-pure/) (Buf's
   pure-Python runtime), and `.proto` files are compiled in Python.
2. **Schema-driven.** The UCI XSD decides structure, element order and value
   formats, so a new schema version (for example 7.0) is a file swap, not a
   code change.
3. **Tolerant naming.** Protobuf and XSD names won't match exactly
   (`system_id` vs `SystemID`, prefixed enum values vs bare ones). Matching
   ignores case and separators, and anything else is fixed in config, not code.
4. **Honest output.** Every required element the converter couldn't fill, and
   every protobuf field it couldn't place, is reported. Strict mode turns
   those reports into failures.

## Architecture

```
 .proto / descriptor set ──► proto_compiler ──► proto_loader (Registry)
                                                     │
 payload file (text/binary/delimited) ──► decoder ──► ProtoNode tree
                                                     │
 UCI XSD ──► xsd_index (fast) ───────────────────────┤
 mapping TOML ──► config ────────────────────────────┤
                                                     ▼
                     pipeline (envelope unwrap) ──► converter ──► UCI XML
                                                                    │
                                    validate (optional, xmlschema) ◄┘
```

| Module | Responsibility |
| --- | --- |
| `proto_compiler` | `.proto` text → `FileDescriptorProto`, imports and well-known types included |
| `proto_loader` | Builds a `protobuf-py-pure` registry from `.proto` files or descriptor sets; tolerant message lookup |
| `decoder` | Format detection, text/binary/length-delimited decoding, conversion to a neutral `ProtoNode` tree |
| `xsd_index` | Indexes the 160k-line A-GRA XSD in about 2 s (a full XSD model takes over a minute) |
| `naming` | Case- and separator-insensitive matching, enum prefix stripping |
| `values` | Lexical formatting per XSD built-in (`dateTime` with `Z`, `hexBinary` UUIDs, `duration`, ...) |
| `config` | Mapping TOML: message targets, field overrides, defaults, transforms, enum aliases |
| `converter` | Walks the XSD content model and fills it from the protobuf tree |
| `pipeline` | Decodes envelopes, finds payloads, runs the converter |
| `validate` | Optional full XSD validation |
| `cli` | `pbtrans convert`, `list-messages`, `show-uci` |

## Phase 1: Foundation ✅

- ✅ Poetry project, `src/` layout, MIT license, GitHub repository
- ✅ Pure-Python `.proto` compiler: proto2/proto3, nested types, enums, maps,
  `oneof`, proto3 `optional`, imports with include paths, well-known types
- ✅ Descriptor-set input (`protoc --include_imports --descriptor_set_out`,
  `buf build -o`) for anything the built-in compiler doesn't cover
- ✅ Decoding of text format, binary and varint-length-delimited streams, with
  auto-detection
- ✅ Fast XSD index, with an automatic fix for the upstream A-GRA 6.0a include
  name mismatch (`..._v6_0.xsd` vs `..._v6_0_a.xsd`)

## Phase 2: Conversion engine ✅

- ✅ XSD-ordered output, `complexContent/extension`, sequences and choices
- ✅ Tolerant field matching plus `aliases` and per-path `fields` overrides,
  including dotted paths into nested messages
- ✅ Shape adapters: scalar → ID wrapper (`SystemID/UUID`), single-field
  wrapper message → scalar, pass-through of wrapper elements (`MessageData`)
- ✅ Value formatting: `xs:dateTime` (UTC, `Z`), `xs:duration`, `hexBinary`
  UUIDs, booleans, numbers, enumerations with prefix stripping
- ✅ Defaults (`@now`, `@schema_version`), numeric transforms (scale/offset)
- ✅ Warnings for missing required data and unconvertible values; report of
  unmapped protobuf fields; strict mode
- ✅ Optional full validation with `xmlschema`

## Phase 3: First two messages ✅

Both messages arrive inside a single envelope message (one `.proto` defines
the envelope and every payload).

| Protobuf payload | UCI message (A-GRA 6.0a) | Status |
| --- | --- | --- |
| `PositionReportDetailed` | `PositionReportDetailed` | ✅ example converts and validates against the full XSD |
| `LinkMeasurements` | `CommTerminalActivity` (link statistics live in `MessageData/Activity/LinkStatistics`) | ✅ example converts and validates against the full XSD |

The examples in `examples/` use an illustrative envelope. **Next step:** run
the real envelope `.proto` and sample payloads through `pbtrans convert`, then
add any `fields`/`transforms` overrides the report asks for (for example
degrees → radians if the feed sends degrees).

## Phase 4: Hardening 📋

- 📋 Golden-file tests built from real (sanitized) payloads for both messages
- 📋 Unit-aware transforms (declare `unit = "deg"` instead of a raw scale)
- 📋 Per-message default security markings and header IDs from config profiles
- 📋 Cache the XSD index on disk, keyed by file hash, to drop the 2 s startup
- 📋 Clear diagnostics for proto3 implicit-presence zeros in required elements

## Phase 5: Scale-out 📋

- 📋 More UCI messages: each is a `[messages.X]` entry plus overrides; no new
  code is expected
- 📋 A-GRA 7.0 schema when published (`LinkMeasurements` may get a native
  message there; the mapping is one config line)
- 📋 Streaming mode: read a delimited stream on stdin and write one XML
  document per payload
- 📋 Reverse direction (UCI XML → protobuf) if needed
- 📋 Publish to PyPI

## Phase 6: Live operation ✅

Driven by the live test feed, in this order:

1. ✅ **Server mode.** `--server DIR` watches a folder and converts files as they
   arrive, archiving them to `processed/` or `failed/`. The server reports each file
   as a `ServerEvent` to listeners, which is how a UI follows it.
2. ✅ **Kafka publishing.** Publish each converted message to a topic named after
   its UCI message (`PositionReportDetailed`). The broker comes from
   `KAFKA_HOST`/`KAFKA_PORT`. LinkMeasurements is held back for now (`[kafka].skip`);
   it gets special handling later.
3. ✅ **Textual interface.** A terminal UI built with [Textual](https://textual.textualize.io/)
   that runs the server and shows its activity live: files converted, failures,
   where each message went, and totals (`--tui`).
4. ✅ **Live link view.** Show each link as its own item on that screen, with its
   pointing angles, signal strength (RSSI and SNR), latency and data rates,
   updated as messages arrive (`[[links]]` config, Links tab).

## Known limitations

- The built-in `.proto` compiler rejects groups, extensions and Editions; use a
  descriptor set for those schemas.
- XSD support covers what A-GRA uses (no attributes, `xs:any`, groups,
  lists/unions, or anonymous types); anything else fails loudly.
- Proto3 scalars without `optional` can't distinguish `0` from unset. A
  configured default wins; otherwise required elements get the zero value.
