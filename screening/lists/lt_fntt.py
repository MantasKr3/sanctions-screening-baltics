"""FNTT list of Lithuanian entities owned or controlled by sanctioned subjects (HTML table)."""

import re
from pathlib import Path

from bs4 import BeautifulSoup

from screening.models import ListRecord

VERSION = "1"
PAGE = "https://fntt.lrv.lt/en/international-financial-sanctions/a-list-of-sanctioned-subjects/"


def build(folder: Path) -> int:
    from screening.lists import write_records

    return write_records(folder, parse((folder / "list.html").read_text(encoding="utf-8")))


def _cell_lines(cell) -> list[str]:
    from screening.lists import clean

    return [clean(t) for t in cell.get_text("\n").split("\n") if clean(t)]


def parse(html: str) -> list[ListRecord]:
    from screening.lists import clean, make_text, norm_id

    soup = BeautifulSoup(html, "html.parser")
    records = []
    for row in soup.select("table tr"):
        cells = row.find_all("td")
        if len(cells) < 6:
            continue
        number = clean(cells[0].get_text())
        if not re.match(r"^\d+\.?$", number):
            continue
        raw_name = clean(cells[1].get_text(" "))
        code = norm_id(cells[2].get_text())
        if not code:
            continue
        # "UAB „PureFert Baltic“ (untill 2024-11-08 – UAB „PhosAgro Baltic“)" gives a current and a former name.
        names = [clean(re.sub(r"\(.*?\)", "", raw_name))]
        names += [clean(n) for n in re.findall(r"\s[–—-]\s*([^()]+?)\)", raw_name)]
        assets = _cell_lines(cells[3])
        persons = _cell_lines(cells[4])
        regulation = clean(cells[5].get_text(" "))
        text = make_text(
            [("Name", names[0])]
            + [("Former name", n) for n in names[1:]]
            + [("Company code", code), ("Country", "LT"), ("Frozen assets", ", ".join(assets) or None)]
            + [("Owned or controlled by", p) for p in persons]
            + [("Regulation", regulation)]
        )
        records.append(
            ListRecord(
                record_id=f"lt_fntt:{code}",
                source="lt_fntt",
                entity_type="company",
                names=names,
                countries=["LT"],
                identifiers=[code],
                reference=regulation,
                link=PAGE,
                controlled_by=persons,
                text=text,
            )
        )
    return records
