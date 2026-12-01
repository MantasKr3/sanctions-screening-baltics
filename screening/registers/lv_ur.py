"""Latvian Register of Enterprises open data (data.gov.lv, CC0)."""

import re
from collections import defaultdict
from pathlib import Path

from screening.registers.stream import csv_rows

VERSION = "1"
LINK = "https://info.ur.gov.lv/#/data-search"
PARTY_TYPES = {"NATURAL_PERSON": "person", "LEGAL_ENTITY": "company", "FOREIGN_ENTITY": "company", "JOINT_OWNERS": "person"}
SKIP_OFFICERS = {"LIQUIDATOR"}


def _birth_date(masked: str | None) -> str | None:
    """Old Latvian personal codes start with DDMMYY. Years before 1927 or after 2000 are ambiguous, so skipped."""
    m = re.match(r"^(\d{2})(\d{2})(\d{2})-", masked or "")
    if not m or masked.startswith("32"):
        return None
    day, month, year = m.groups()
    if int(year) < 27 or not (1 <= int(month) <= 12 and 1 <= int(day) <= 31):
        return None
    return f"19{year}-{month}-{day}"


def build(folder: Path) -> int:
    from screening.registers import DB_FILE, create, finish

    con = create(folder / DB_FILE)

    def entities():
        for r in csv_rows(folder / "register.csv", ";"):
            closed = (r["closed"] or "").strip()
            status = "deregistered" if r["terminated"] or closed in {"L", "R"} else "active"
            yield (r["regcode"], r["name"], r["type_text"], status, r["terminated"] or None, r["address"], None, LINK)

    con.executemany("INSERT OR REPLACE INTO entity VALUES (?,?,?,?,?,?,?,?)", entities())

    members = list(csv_rows(folder / "members.csv", ";"))
    totals = defaultdict(float)
    for r in members:
        totals[r["at_legal_entity_registration_number"]] += float(r["number_of_shares"] or 0)

    def parties():
        for r in members:
            code, shares = r["at_legal_entity_registration_number"], float(r["number_of_shares"] or 0)
            pct = round(100 * shares / totals[code], 2) if totals[code] else None
            # Only a Latvian legal entity has a known country here; a person's nationality is not in this file.
            country = "LV" if r["entity_type"] == "LEGAL_ENTITY" else None
            yield (code, "owner", PARTY_TYPES.get(r["entity_type"], "person"), r["name"], pct, country,
                   _birth_date(r["latvian_identity_number_masked"]), r["legal_entity_registration_number"] or None, f"members:{r['id']}:{r['entity_type']}")
        for r in csv_rows(folder / "officers.csv", ";"):
            if r["position"] in SKIP_OFFICERS:
                continue
            yield (r["at_legal_entity_registration_number"], "director", PARTY_TYPES.get(r["entity_type"], "person"), r["name"], None, None,
                   _birth_date(r["latvian_identity_number_masked"]), r["legal_entity_registration_number"] or None, f"officers:{r['id']}:{r['position']}")
        for r in csv_rows(folder / "beneficial_owners.csv", ";"):
            yield (r["legal_entity_registration_number"], "beneficial_owner", "person", f"{r['forename']} {r['surname']}".strip(), None,
                   r["nationality"] or None, _birth_date(r["latvian_identity_number_masked"]), None, f"beneficial_owners:{r['id']}")

    con.executemany("INSERT INTO party VALUES (?,?,?,?,?,?,?,?,?)", parties())
    con.executemany(
        "INSERT INTO sanction_link VALUES (?,?,?,?,?,?,?)",
        (
            (r["sanctions_subject_registration_number"], r["name"], r["position_text_en"] or r["position"], r["list_text"] or r["list"],
             r["program"] or None, r["legal_base"] or None, r["legal_base_url"] or LINK)
            for r in csv_rows(folder / "sanctions.csv", ";")
        ),
    )
    return finish(con)
