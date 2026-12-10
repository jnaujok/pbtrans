# pbtrans

[![CI](https://github.com/jnaujok/pbtrans/actions/workflows/ci.yml/badge.svg)](https://github.com/jnaujok/pbtrans/actions/workflows/ci.yml)
[![Python](https://img.shields.io/badge/python-3.12%20%7C%203.13-blue)](https://www.python.org/)
[![License: MIT](https://img.shields.io/badge/license-MIT-green)](LICENSE)
[![Poetry](https://img.shields.io/badge/packaging-poetry-cyan)](https://python-poetry.org/)
[![Ruff](https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/astral-sh/ruff/main/assets/badge/v2.json)](https://github.com/astral-sh/ruff)
[![Checked with mypy](https://img.shields.io/badge/mypy-strict-blue)](https://mypy-lang.org/)

Convert protobuf messages, in text or binary form, into **UCI XML** that conforms to
the [OpenArsenal A-GRA](https://github.com/open-arsenal/a-gra) schema.

* **Pure Python.** It uses [`protobuf-py-pure`](https://pypi.org/project/protobuf-py-pure/)
  for protobuf and compiles `.proto` files itself, so `protoc` isn't needed.
* **Schema-driven.** The UCI XSD decides structure, order and value formats, so a new
  schema version is a file swap.
* **Tolerant names.** `system_id`, `systemId` and `SystemID` all match. Prefixed
  protobuf enum values (`NAVIGATION_SOLUTION_STATE_GPS`) map to UCI values (`GPS`).
* **Envelope aware.** It finds the payload inside your envelope message and picks the
  UCI target from config.

See the **[roadmap](ROADMAP.md)** for the plan, status and architecture.

## Supported messages

| Protobuf payload | UCI message (A-GRA 6.0a) |
| --- | --- |
| `PositionReportDetailed` | `PositionReportDetailed` |
| `LinkMeasurements` | `CommTerminalActivity` (`MessageData/Activity/LinkStatistics`) |

Adding a message is a config entry. See [Mapping config](#mapping-config).

## Install

```bash
git clone https://github.com/jnaujok/pbtrans.git
cd pbtrans
poetry install                     # runtime only; add --extras validate for full XSD checks
```

A runtime install is **14 wheels (about 8 MB)**: pbtrans, its two protobuf libraries,
the Kafka client, Textual and their dependencies. Test and lint tools are in the
optional Poetry groups `test` and `dev`, which `poetry install` skips.

### Offline (air-gapped) install

Build a wheelhouse on a connected machine with the **same OS, CPU architecture and
Python version** as the target. Only `confluent-kafka` is platform-specific; every
other wheel is pure Python.

```bash
# connected machine
poetry build                                   # dist/pbtrans-<version>-py3-none-any.whl
pip wheel dist/pbtrans-*.whl -w wheelhouse     # pbtrans plus its 13 runtime dependencies
# add --extras: pip wheel "dist/pbtrans-<version>-py3-none-any.whl[validate]" -w wheelhouse
tar czf pbtrans-wheelhouse.tgz wheelhouse
```

Building for a different target? Use `pip download` with `--only-binary=:all:
--platform manylinux_2_28_x86_64 --python-version 3.12 -d wheelhouse` and the same
requirement.

```bash
# air-gapped machine
tar xzf pbtrans-wheelhouse.tgz
python3 -m venv /opt/pbtrans && /opt/pbtrans/bin/pip install --no-index --find-links wheelhouse pbtrans
/opt/pbtrans/bin/pbtrans --version
```

`poetry.lock` lists every published wheel for every platform (about 470 file hashes),
so that a locked install is reproducible anywhere. That list isn't what gets installed;
one install needs one wheel per package.

Get the UCI schema (the two XSD files are enough):

```bash
mkdir -p agra && cd agra
curl -fsSLO https://raw.githubusercontent.com/open-arsenal/a-gra/main/Schema/A-GRA_MessageDefinitions_v6_0_a.xsd
curl -fsSLO https://raw.githubusercontent.com/open-arsenal/a-gra/main/Schema/A-GRA_SecurityMarkings_v6_0_a.xsd
cd ..
export PBTRANS_XSD=$PWD/agra/A-GRA_MessageDefinitions_v6_0_a.xsd
```

The upstream schema includes `A-GRA_SecurityMarkings_v6_0.xsd`, but the file is
published as `..._v6_0_a.xsd`. pbtrans notices and uses the right file, so you
don't need to edit it.

## Quick start

```bash
poetry run pbtrans convert \
  -p examples/envelope.proto \
  -c examples/pbtrans.toml \
  examples/position_report.txtpb
```

`examples/feed.proto` is the schema of the live test feed (envelope plus the
PositionReportDetailed, SubsystemStatus and LinkMeasurements payloads). Pass it with
`-p examples/feed.proto -c examples/feed.toml`. That config zero-fills the
PositionReportDetailed KinematicsError covariances the feed never sends (A-GRA 6.0a
requires them), recovers truncated binaries, keeps LinkMeasurements off Kafka and sets up
the live link view.

LinkMeasurements isn't part of A-GRA 6.0a. `examples/UCI_LinkMeasurements_mock.xsd` is
a proposed definition that includes the full 6.0a schema and adds LinkMeasurements.
Copy it into the folder with the A-GRA XSDs and pass the copy with `--xsd`:

```bash
cp examples/UCI_LinkMeasurements_mock.xsd agra/
pbtrans --server /data/incoming -p examples/feed.proto -c examples/feed.toml \
  --xsd agra/UCI_LinkMeasurements_mock.xsd --kafka --tui
```

Output (abridged):

```xml
<?xml version="1.0" encoding="UTF-8"?>
<PositionReportDetailed xmlns="https://www.vdl.afrl.af.mil/programs/oam">
  <SecurityInformation>
    <Classification>U</Classification>
    ...
  </SecurityInformation>
  <MessageHeader>
    <SystemID><UUID>0F8FAD5BD9CB469FA16570867728950E</UUID>...</SystemID>
    <Timestamp>2025-12-09T00:00:00Z</Timestamp>
    <SchemaVersion>006.0.ASK</SchemaVersion>
    <Mode>LIVE</Mode>
  </MessageHeader>
  <MessageData>
    <PositionReportData>
      <PositionSource><SystemID><UUID>0F8FAD5BD9CB469FA16570867728950E</UUID></SystemID></PositionSource>
      <NavigationSolutionState>GPS</NavigationSolutionState>
      <Kinematics>
        <Position><AbsolutePoint><Latitude>0.6283</Latitude>...</AbsolutePoint></Position>
        ...
```

## Command line

```text
pbtrans convert -p SCHEMA [-p SCHEMA...] [-I DIR] [--xsd XSD] [-c CONFIG]
                [-m ENVELOPE] [-f auto|text|binary|delimited] [-o OUT]
                [--strict] [--salvage] [--validate] [--kafka]
                [--bootstrap-servers HOST:PORT] INPUT [INPUT...]
pbtrans convert ... --server DIR [--pattern GLOB] [--poll-interval SEC]
                [--settle SEC] [--keep] [--tui] [-o OUTDIR]
pbtrans list-messages -p SCHEMA [-I DIR]
pbtrans show-uci [--xsd XSD] [--depth N] UCI_MESSAGE
```

* `convert` is the default command, so `pbtrans --server DIR -o OUT ...` is the same as
  `pbtrans convert --server DIR -o OUT ...`. Quote paths that contain spaces, such as
  Windows folders under `/mnt/c` in WSL.
* `-p` takes `.proto` files or descriptor sets (`.binpb`, `.desc`, `.protoset`, `.pb`).
* `-f auto` picks text or binary from the file suffix, then by sniffing the bytes. Use
  `delimited` for a stream of varint-length-prefixed messages.
* `-o` writes a single `.xml` file, or a directory with one file per payload. The
  directory may already exist, and it is created if it doesn't.
* `--salvage` converts what arrived of a truncated binary message (for example one cut off
  by a UDP datagram limit). Complete fields are kept, the cut-off tail is dropped, and the
  result carries a warning naming what was lost.
* `--validate` checks output against the full XSD (needs `--extras validate`; the first
  run takes about 30 s to build the schema model).
* Exit codes: `0` clean, `1` error, `2` written with warnings.

### Server mode

`--server DIR` watches a folder and converts files as they arrive, until stopped with
Ctrl-C or SIGTERM. It needs no extra packages and works on network mounts.

* Only files matching `--pattern` (default `*PROTOBUF*`) are picked up, ignoring case.
  Files already in the folder are picked up too. If nothing matches, a warning names
  one of the files that is there, so a wrong pattern is easy to spot.
* A large backlog takes a while on slow mounts (such as a Windows drive under WSL). The
  `--tui` status bar shows how many matching files are queued, and the log panel at
  the bottom reports progress from the start (reading the folder, files checked so far).
* Each kind of conversion warning (for example a required element the feed never sends)
  is logged once, the first time it happens; repeats are only counted. The counts are
  on the `--tui` Totals tab and in the summary printed when the server stops.
* A file is read once its size and timestamp stop changing for `--settle` seconds, so
  half-written files are never read.
* Files are converted oldest first: by creation time where the filesystem reports it
  (Windows, macOS). Linux and WSL don't report creation time, so there the
  `YYYYmmdd-HHMMss` date and time in the file name is used (it survives `cp` and
  unzipping, which reset file times), then the modification time for names without
  one. Ties go to the modification time, then the name.
  Order is strict: a newer file waits while an older one is still being written, or
  while its output is being retried.
* Converted files move to `DIR/processed/` and files that fail to convert move to
  `DIR/failed/`, so a restart never converts anything twice. Use `--keep` to leave
  them in place.
* Output goes to stdout, or to one file per message in `-o OUTDIR`. If the output
  can't be written, the file stays in the folder and is retried. `OUTDIR` can be the
  watched folder itself; the server never picks up its own output.

### Terminal interface

Add `--tui` to server mode to watch it work on one screen.

```bash
poetry run pbtrans convert -p feed.proto -c pbtrans.toml --server /data/incoming --kafka --tui
```

* **Status bar:** the folder being watched, where output goes, and running totals.
* **Activity tab:** every handled file with the time it was handled, the message's own
  time (`MessageHeader/Timestamp`, UTC, to the millisecond), its messages and where each
  went (a topic, "not published", or the output folder), plus a log panel for progress,
  warnings and errors.
* **Totals tab:** a count per UCI message type.
* **Keys:** `p` pauses and resumes scanning (files wait in the folder), `c` clears the
  log, `q` quits.

The interface owns the terminal, so it needs `-o DIR` and/or `--kafka` as somewhere
to send output.

#### Live link view

With `[[links]]` in the config, a **Links** tab shows one row per communication link,
updated as messages arrive. Each row merges whatever every configured message says
about that link, and shows how many reports it has had and how long ago the last
one came. Ages are measured in message time: the newest message's header timestamp
minus the link's last report, so a backlog replayed at speed shows the ages the feed
really had. When no messages are coming in, ages keep counting on the wall clock.
Ages turn yellow after 10 s and red after 60 s, so a silent link stands out. Link details come from the decoded protobuf, so they don't need a place in the
UCI schema.

```toml
[[links]]
message = "RadioStatus"              # protobuf message carrying link entries
items = "body.peers"                 # repeated field: one entry per link
key = "peer_id.label"                # identifies the link; rows merge on it
[links.columns]                      # label -> field path, relative to an entry
"Quality" = { path = "quality", format = ".1f" }
"Bearing (°)" = { path = "bearing", scale = 57.29577951308232, wrap = "180", format = ".2f" }
"State" = "state"
```

Paths are dotted protobuf field names (`LinkQuality` also finds `link_quality`).
Columns take the same `scale`, `offset` and `wrap` options as transforms, plus a
number `format`. Leave out `items` when the message itself describes a single link.

### Publishing to Kafka

Add `--kafka`, with files or with `--server`, to publish each converted message to
Kafka.

```bash
export KAFKA_HOST=kafka.example KAFKA_PORT=9092
poetry run pbtrans convert -p feed.proto -c pbtrans.toml --kafka --server /data/incoming
```

* **Topics** are named after the UCI message, for example `PositionReportDetailed`.
* **Broker:** `--bootstrap-servers` wins, then `KAFKA_HOST`/`KAFKA_PORT`, then
  `[kafka].bootstrap_servers`. The fallback is `localhost:9092`.
* **Keys:** each record is keyed on the sending system's UUID, so one system's
  messages stay in order.
* **Delivery:** in server mode a file is archived only after the broker confirms its
  messages. A file that can't be delivered stays put and is retried, so delivery is
  at least once.
* **Output:** with `--kafka`, stdout stays quiet. Add `-o` to also keep the XML.

```toml
[kafka]
topic = "{message}"                          # template; {proto} is also available
topics = { PositionReport = "positions" }    # fixed names for some messages
skip = ["LinkMeasurements"]                  # converted but never published
key = "system_id"                            # or "none"
[kafka.client]                               # passed straight to the client
"security.protocol" = "SASL_SSL"
```

`show-uci` prints the element tree of a UCI message. Its paths are the keys used in
the mapping config:

```bash
poetry run pbtrans show-uci CommTerminalActivity --depth 4
```

## Mapping config

The built-in defaults ([`default_config.toml`](src/pbtrans/default_config.toml)) are
always loaded. Your file is merged on top, so it only needs the differences:

```toml
[envelope]
message = "acme.uci.v1.Envelope"   # top-level message in each input file
payload_field = ""                 # optional: the field holding the payload

[messages.LinkMeasurements]        # protobuf payload message (short or full name)
uci = "CommTerminalActivity"       # UCI message to produce

# XSD path (below the message root)  ->  protobuf field (relative to the
# message matched at the parent path; dotted paths reach into sub-messages)
[messages.LinkMeasurements.fields]
"MessageData/Activity/LinkStatistics/TxLatency" = "tx_latency_seconds"

# Numeric transforms: value * scale + offset, then optionally wrap into
# [low, high). wrap takes [low, high] or "pi" (-pi..pi), "2pi", "180", "360".
[messages.PositionReportDetailed.transforms]
"MessageData/PositionReportData/Kinematics/Position/AbsolutePoint/Latitude" = { scale = 0.017453292519943295 }
"MessageData/PositionReportData/Kinematics/Orientation/Yaw" = { wrap = "pi" }

[aliases]           # XSD element name -> protobuf field name, everywhere
[enums]             # protobuf enum value -> XSD value, everywhere

[defaults]          # used when the payload has no value ("@now", "@schema_version")
"SecurityInformation/Classification" = "U"

[conversion]
epoch_unit = "s"    # numeric timestamps: s, ms, us or ns
passthrough = true  # fill wrapper elements (MessageData...) from the payload itself
strict = false
salvage = false     # true: always convert truncated binaries (like --salvage)
```

### How fields are matched

For each element the XSD allows, in schema order, pbtrans looks for a protobuf field:

1. a `fields` override for that exact XSD path,
2. a global `aliases` entry,
3. the same name, ignoring case, underscores and dashes (also the field's JSON name).

When names line up but shapes differ, pbtrans adapts:

* A scalar such as `system_id: "..."` aimed at an ID element fills its single
  required leaf (`SystemID/UUID`).
* A wrapper message (`google.protobuf.DoubleValue` or your own one-field message)
  aimed at a simple element is unwrapped.
* An XSD wrapper with no matching field (`MessageData`, or `Activity` for
  `LinkMeasurements`) is filled from the current message.
* For XSD choices, the first branch backed by data wins.

Anything the sender set that never reaches the XML is listed as
`note: ... unmapped protobuf field ...`, which tells you where a `fields` override is
needed.

## Library use

```python
from pbtrans import Pipeline, SchemaIndex, load_config, load_registry

registry = load_registry(["envelope.proto"], include_paths=["protos"])
index = SchemaIndex.load("agra/A-GRA_MessageDefinitions_v6_0_a.xsd")
pipeline = Pipeline(registry, index, load_config("pbtrans.toml"))

for result in pipeline.convert_file("message.binpb"):
    print(result.warnings, result.unmapped)
    print(result.to_xml())
```

## Development

```bash
poetry install --with dev,test --extras validate
poetry run pytest                  # unit tests, ~99% coverage
poetry run ruff check src tests && poetry run ruff format --check src tests
poetry run mypy                    # strict
```

The unit tests use a small UCI-shaped schema in `tests/data/`, so they run in seconds.
Set `PBTRANS_AGRA_XSD` to the real schema to also run the A-GRA integration tests, and
add `PBTRANS_FULL_VALIDATION=1` to validate their output against the full XSD.
CI does both.

## License

[MIT](LICENSE)
