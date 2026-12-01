"""Estonian Government sanction list of subjects (HTML page of the Ministry of Foreign Affairs)."""

import re
from pathlib import Path

from bs4 import BeautifulSoup

from screening.models import ListRecord

VERSION = "1"
PAGE = "https://www.vm.ee/en/list-subjects-sanction-government-republic-protect-estonias-security-and-interests-and-against"
REFERENCE = "Regulation of the Government of the Republic of 13 March 2025 No 18"
ENTRY = re.compile(r"^\s*(\d+)\.\s+(.+)$")


def build(folder: Path) -> int:
    from screening.lists import write_records

    return write_records(folder, parse((folder / "list.html").read_text(encoding="utf-8")))


def parse(html: str) -> list[ListRecord]:
    from screening.lists import clean, make_text

    soup = BeautifulSoup(html, "html.parser")
    body = soup.select_one("article") or soup
    records = []
    for node in body.find_all(["p", "li"]):
        match = ENTRY.match(clean(node.get_text(" ")))
        if not match:
            continue
        number, raw = match.groups()
        # "Gulbakhor ISMAILOVA (also Ismailova GULBAKHOR)" gives a name and an alias.
        names = [clean(re.sub(r"\(.*?\)", "", raw))]
        names += [clean(a) for a in re.findall(r"\(also\s+([^)]+)\)", raw)]
        text = make_text([("Name", names[0])] + [("Alias", n) for n in names[1:]] + [("Regulation", REFERENCE)])
        records.append(
            ListRecord(
                record_id=f"ee_vm:{number}",
                source="ee_vm",
                entity_type="person",
                names=names,
                programme="EE-RUS",
                reference=REFERENCE,
                link=PAGE,
                text=text,
            )
        )
    return records
