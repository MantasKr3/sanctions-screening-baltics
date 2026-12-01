"""Read large register exports without loading them whole."""

import csv
import io
import json
import re
import zipfile
from collections.abc import Iterator
from pathlib import Path

csv.field_size_limit(10**7)
_SKIP = re.compile(r"[\s,]*")


def json_array(path: Path, chunk_size: int = 1 << 20) -> Iterator[dict]:
    """Yield the objects of a top-level JSON array inside a one-file zip, one at a time."""
    decoder = json.JSONDecoder()
    with zipfile.ZipFile(path) as zf, zf.open(zf.infolist()[0]) as raw:
        text = io.TextIOWrapper(raw, encoding="utf-8-sig")
        buf, pos, started = "", 0, False
        while True:
            data = text.read(chunk_size)
            buf = buf[pos:] + data
            pos = 0
            while True:
                pos = _SKIP.match(buf, pos).end()
                if not started:
                    if pos < len(buf) and buf[pos] == "[":
                        started, pos = True, pos + 1
                        continue
                    if pos < len(buf):
                        raise ValueError("expected a JSON array")
                    break
                if pos < len(buf) and buf[pos] == "]":
                    return
                try:
                    obj, end = decoder.raw_decode(buf, pos)
                except json.JSONDecodeError:
                    break
                yield obj
                pos = end
            if not data:
                if buf[pos:].strip():
                    raise ValueError("JSON array ended early")
                return


def csv_rows(path: Path, delimiter: str) -> Iterator[dict]:
    """Rows of a CSV file, or of the one CSV inside a zip."""
    if path.suffix == ".zip":
        with zipfile.ZipFile(path) as zf, zf.open(zf.infolist()[0]) as raw:
            yield from csv.DictReader(io.TextIOWrapper(raw, encoding="utf-8-sig", newline=""), delimiter=delimiter)
    else:
        with path.open(encoding="utf-8-sig", newline="") as fh:
            yield from csv.DictReader(fh, delimiter=delimiter)
