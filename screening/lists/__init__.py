"""List adapters. Each module turns one official file into ListRecords.

An adapter exposes:
  build(folder) -> int     parse the raw files in `folder`, write records.jsonl, return the count
  fetch(files, client, dest)   optional, when a plain GET is not enough
"""

import hashlib
import re
from pathlib import Path

from screening.models import ListRecord
from screening.snapshots import RECORDS

from . import ee_vm, eu_fsf, lt_fntt, lv_fiu, ofac_sdn

ADAPTERS = {m.__name__.rsplit(".", 1)[-1]: m for m in (eu_fsf, lt_fntt, lv_fiu, ee_vm, ofac_sdn)}


def write_records(folder: Path, records: list[ListRecord]) -> int:
    if not records:
        raise ValueError("parser returned no records")
    with (folder / RECORDS).open("w", encoding="utf-8") as fh:
        for rec in records:
            fh.write(rec.model_dump_json() + "\n")
    return len(records)


def load_records(folder: Path) -> list[ListRecord]:
    lines = (folder / RECORDS).read_text(encoding="utf-8").splitlines()
    return [ListRecord.model_validate_json(line) for line in lines if line]


def record_hash(rec: ListRecord) -> str:
    return hashlib.sha256(rec.model_dump_json().encode()).hexdigest()[:16]


def clean(text: str | None) -> str:
    """Collapse whitespace, including non-breaking spaces."""
    return re.sub(r"\s+", " ", (text or "").replace("\xa0", " ")).strip()


def norm_id(value: str) -> str:
    """Identifiers compare on letters and digits only."""
    return re.sub(r"[^0-9A-Za-z]", "", value or "").upper()


def make_text(rows: list[tuple[str, str | None]]) -> str:
    """The stored text of a record. Evidence snippets and model quotes must come from it."""
    return "\n".join(f"{label}: {value}" for label, value in rows if value)
