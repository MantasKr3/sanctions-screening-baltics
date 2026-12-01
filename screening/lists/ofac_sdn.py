"""OFAC Specially Designated Nationals list (SDN, ALT and ADD CSV files)."""

import csv
import re
from collections import defaultdict
from pathlib import Path

from screening.models import ListRecord

VERSION = "2"
NULL = "-0-"
TYPES = {"individual": "person", "": "company", "vessel": "other", "aircraft": "other"}
DOB = re.compile(r"DOB (?:circa )?((?:\d{1,2} )?(?:[A-Z][a-z]{2} )?\d{4})")
IDS = re.compile(r"(?:Registration Number|Registration ID|Tax ID No\.|Company Number|National ID No\.|Business Registration Number)\s+([A-Za-z0-9-]{5,})")
MONTHS = {m: i for i, m in enumerate(["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"], 1)}


def _rows(path: Path) -> list[list[str]]:
    with path.open(encoding="utf-8", errors="replace", newline="") as fh:
        return [[c.strip() for c in row] for row in csv.reader(fh) if row and row[0].strip().isdigit()]


def _value(cell: str) -> str:
    return "" if cell == NULL else cell


def _dob(text: str) -> str:
    parts = text.split()
    if len(parts) == 3:
        return f"{parts[2]}-{MONTHS.get(parts[1], 0):02d}-{int(parts[0]):02d}"
    return parts[-1]


def _person_variants(name: str) -> list[str]:
    """'IVANOV, Ivan Ivanovich' also yields 'Ivan Ivanovich IVANOV'."""
    if "," in name:
        last, first = (p.strip() for p in name.split(",", 1))
        return [name, f"{first} {last}"]
    return [name]


def build(folder: Path) -> int:
    from screening.lists import write_records

    return write_records(folder, parse(folder))


def parse(folder: Path) -> list[ListRecord]:
    from screening.lists import clean, make_text, norm_id

    alts, addresses = defaultdict(list), defaultdict(list)
    for row in _rows(folder / "alt.csv"):
        alts[row[0]].append(clean(_value(row[3])))
    for row in _rows(folder / "add.csv"):
        addresses[row[0]].append(clean(_value(row[4])))

    records = []
    for row in _rows(folder / "sdn.csv"):
        ent_num, name, sdn_type, programme, remarks = row[0], clean(row[1]), _value(row[2]), _value(row[3]), clean(_value(row[11]))
        etype = TYPES.get(sdn_type.lower(), "other")
        programme = ", ".join(p.strip() for p in programme.strip("[] ").split("] [") if p.strip())
        names = []
        for n in [name] + alts[ent_num]:
            for v in _person_variants(n) if etype == "person" else [n]:
                if v and v not in names:
                    names.append(v)
        births = sorted({_dob(m) for m in DOB.findall(remarks)})
        ids = sorted({norm_id(m) for m in IDS.findall(remarks)})
        countries = sorted({c for c in addresses[ent_num] if c})
        text = make_text(
            [("Name", name)]
            + [("Alias", a) for a in alts[ent_num] if a]
            + [("Programme", programme), ("Address country", ", ".join(countries) or None), ("Remarks", remarks or None)]
        )
        records.append(
            ListRecord(
                record_id=f"us_ofac_sdn:{ent_num}",
                source="us_ofac_sdn",
                entity_type=etype,
                names=names,
                birth_dates=births,
                countries=[],
                address_countries=countries,
                identifiers=ids,
                programme=programme or None,
                reference=programme or None,
                link=f"https://sanctionssearch.ofac.treas.gov/Details.aspx?id={ent_num}",
                text=text,
            )
        )
    return records
