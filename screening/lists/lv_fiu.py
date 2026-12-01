"""Latvian national sanctions list (FIU Latvia XML).

The download is a form POST that needs the CSRF token of a fresh session.
"""

import re
import xml.etree.ElementTree as ET
from pathlib import Path

import httpx

from screening.models import ListRecord

VERSION = "1"
SEARCH_PAGE = "https://sankcijas.fid.gov.lv/en/meklet-sankciju-sarakstos"
TYPES = {"FP": "person", "JP": "company"}


def fetch(files: dict[str, str], client: httpx.Client, dest: Path) -> None:
    page = client.get(SEARCH_PAGE)
    page.raise_for_status()
    form = page.text[page.text.find('id="fullFileDownloadForm"') :]
    token = re.search(r'name="csrf" value="([^"]+)"', form)
    if not token:
        raise ValueError("CSRF token not found on the FIU search page")
    resp = client.post(files["list.xml"], data={"csrf": token.group(1), "fileType": "xml", "downloadLv": "LV list"})
    resp.raise_for_status()
    if not resp.content.lstrip().startswith(b"<?xml"):
        raise ValueError("FIU response is not XML")
    (dest / "list.xml").write_bytes(resp.content)


def build(folder: Path) -> int:
    from screening.lists import write_records

    return write_records(folder, parse(folder / "list.xml"))


def parse(path: Path) -> list[ListRecord]:
    from screening.lists import clean, make_text, norm_id

    root = ET.parse(path).getroot()
    records = []
    for ent in root.findall("Entity"):
        names = [clean(ent.findtext("Name/WholeName"))]
        names += [clean(a.findtext("AliasWholeName")) for a in ent.findall("Alias") if clean(a.findtext("AliasWholeName"))]
        names = [n for i, n in enumerate(names) if n and n not in names[:i]]
        births = sorted({clean(b.findtext("BirthDate")) for b in ent.findall("Birth") if clean(b.findtext("BirthDate"))})
        countries = sorted(
            {clean(c.findtext("CitizenCountryIso2Code")) for c in ent.findall("Citizen") if clean(c.findtext("CitizenCountryIso2Code"))}
            | {clean(a.findtext("AddressCountryIso2Code")) for a in ent.findall("Address") if clean(a.findtext("AddressCountryIso2Code"))}
        )
        docs = [norm_id(d.findtext("DocumentNumber")) for d in ent.findall("Document") if norm_id(d.findtext("DocumentNumber") or "")]
        link = clean(ent.findtext("Link")) or SEARCH_PAGE
        programme = clean(ent.findtext("Program")) or None
        text = make_text(
            [("Name", names[0])]
            + [("Alias", n) for n in names[1:]]
            + [("Birth date", b) for b in births]
            + [("Country", ", ".join(countries) or None)]
            + [("Document", d) for d in docs]
            + [("Programme", programme), ("Listed on", clean(ent.findtext("ListedOn")) or None), ("Legal act", link)]
            + [("Remark", clean(ent.findtext("Remark")) or None)]
        )
        records.append(
            ListRecord(
                record_id=f"lv_fiu:{clean(ent.findtext('Id'))}",
                source="lv_fiu",
                entity_type=TYPES.get(clean(ent.findtext("Type")), "other"),
                names=names,
                birth_dates=births,
                countries=countries,
                identifiers=docs,
                programme=programme,
                reference=link,
                link=link,
                listed_on=clean(ent.findtext("ListedOn")) or None,
                text=text,
            )
        )
    return records
