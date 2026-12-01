"""EU consolidated financial sanctions list (FSF XML 1.1)."""

import xml.etree.ElementTree as ET
from pathlib import Path

from screening.models import ListRecord

VERSION = "1"
NS = "{http://eu.europa.ec/fpi/fsd/export}"
TYPES = {"person": "person", "enterprise": "company"}


def build(folder: Path) -> int:
    from screening.lists import write_records

    return write_records(folder, list(parse(folder / "list.xml")))


def parse(path: Path):
    from screening.lists import clean, make_text, norm_id

    for _, el in ET.iterparse(path, events=("end",)):
        if el.tag != NS + "sanctionEntity":
            continue
        subject = el.find(NS + "subjectType")
        names = []
        for alias in el.findall(NS + "nameAlias"):
            name = clean(alias.get("wholeName"))
            if name and name not in names:
                names.append(name)
        if not names:
            el.clear()
            continue

        births = sorted({b.get("birthdate") or b.get("year") for b in el.findall(NS + "birthdate") if b.get("birthdate") or b.get("year")})
        countries = set()
        for tag in ("citizenship", "address"):
            for node in el.findall(NS + tag):
                code = node.get("countryIso2Code")
                if code and code != "00":
                    countries.add(code)
        identifiers, id_text = [], []
        for ident in el.findall(NS + "identification"):
            number = norm_id(ident.get("number") or ident.get("latinNumber") or "")
            if len(number) >= 5:
                identifiers.append(number)
                id_text.append(f"{ident.get('identificationTypeDescription')} {clean(ident.get('number'))} ({ident.get('countryIso2Code')})")

        reg = el.find(NS + "regulation")
        url = reg.findtext(NS + "publicationUrl") if reg is not None else None
        programme = reg.get("programme") if reg is not None else None
        reference = reg.get("numberTitle") if reg is not None else None
        remark = clean(el.findtext(NS + "remark"))
        ref_no = el.get("euReferenceNumber")

        text = make_text(
            [("Name", names[0])]
            + [("Alias", n) for n in names[1:]]
            + [("Birth date", b) for b in births]
            + [("Country", ", ".join(sorted(countries)) or None)]
            + [("Identifier", t) for t in id_text]
            + [("Programme", programme), ("EU reference", ref_no), ("Regulation", reference), ("Remark", remark or None)]
        )
        yield ListRecord(
            record_id=f"eu_fsf:{el.get('logicalId')}",
            source="eu_fsf",
            entity_type=TYPES.get(subject.get("code") if subject is not None else "", "other"),
            names=names,
            birth_dates=births,
            countries=sorted(countries),
            identifiers=sorted(set(identifiers)),
            programme=programme,
            reference=reference,
            link=url or "https://webgate.ec.europa.eu/fsd/fsf",
            listed_on=el.get("designationDate") or None,
            text=text,
        )
        el.clear()
