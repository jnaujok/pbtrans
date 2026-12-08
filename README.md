# pbtrans

Reads a protobuf description (using a pure-Python protobuf implementation), decodes protobuf files in text or binary form, and converts them into UCI messages in XML following the [OpenArsenal](https://github.com/open-arsenal/a-gra) schema.

Initially supported messages: `LinkMeasurements` and `PositionReportDetailed`.

## Setup

This project uses [Poetry](https://python-poetry.org/).

```bash
poetry install
```
