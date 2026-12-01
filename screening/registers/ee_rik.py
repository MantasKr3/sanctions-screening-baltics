"""Estonian e-Business Register open data."""

from pathlib import Path

from screening.registers.stream import csv_rows, json_array

VERSION = "1"
STATUS = {"R": "active", "L": "liquidation", "N": "insolvent"}
DIRECTOR_ROLES = {"JUHL", "FIE", "TOSAN", "UOSAN", "PROK", "SJESI", "VALIT"}
OWNER_ROLES = {"OSAN", "O"}


def _date(value: str | None) -> str | None:
    """DD.MM.YYYY to YYYY-MM-DD."""
    if not value or len(value) != 10:
        return None
    day, month, year = value.split(".")
    return f"{year}-{month}-{day}"


def _name(p: dict, last_key: str) -> str:
    return " ".join(x for x in (p.get("eesnimi"), p.get(last_key)) if x).strip()


def _country(p: dict) -> str | None:
    from screening.registers import ISO3

    code = p.get("valis_kood_riik") or p.get("aadress_riik")
    return ISO3.get(code) if code else None


def build(folder: Path) -> int:
    from screening.registers import DB_FILE, create, finish

    con = create(folder / DB_FILE)
    con.executemany(
        "INSERT OR REPLACE INTO entity VALUES (?,?,?,?,?,?,?,?)",
        (
            (r["ariregistri_kood"], r["nimi"], r["ettevotja_oiguslik_vorm"], STATUS.get(r["ettevotja_staatus"], "other"),
             r["ettevotja_staatus_tekstina"], r["ads_normaliseeritud_taisaadress"], None, r["teabesysteemi_link"])
            for r in csv_rows(folder / "basic.csv.zip", ";")
        ),
    )

    def parties():
        for company in json_array(folder / "shareholders.json.zip"):
            for p in company.get("osanikud") or []:
                if p.get("lopp_kpv") or p.get("isiku_roll") not in OWNER_ROLES:
                    continue
                pct = float(p["osaluse_protsent"]) if p.get("osaluse_protsent") else None
                legal = p.get("isiku_tyyp") == "J"
                # An Estonian legal entity has a registry code and no foreign code.
                country = _country(p) or ("EE" if legal and p.get("isikukood_registrikood") else None)
                yield (str(company["ariregistri_kood"]), "owner", "company" if legal else "person",
                       _name(p, "nimi_arinimi"), pct, country, _date(p.get("synniaeg")), p.get("isikukood_registrikood"),
                       f"osanikud:{p['kirje_id']}")
        for company in json_array(folder / "card_persons.json.zip"):
            for p in company.get("kaardile_kantud_isikud") or []:
                if p.get("lopp_kpv") or p.get("isiku_roll") not in DIRECTOR_ROLES:
                    continue
                yield (str(company["ariregistri_kood"]), "director", "company" if p.get("isiku_tyyp") == "J" else "person",
                       _name(p, "nimi_arinimi"), None, _country(p), _date(p.get("synniaeg")), p.get("isikukood_registrikood"),
                       f"kaardile_kantud_isikud:{p['kirje_id']}:{p['isiku_roll']}")
        for company in json_array(folder / "beneficial_owners.json.zip"):
            for p in company.get("kasusaajad") or []:
                if p.get("lopp_kpv"):
                    continue
                yield (str(company["ariregistri_kood"]), "beneficial_owner", "person", _name(p, "nimi"), None, _country(p),
                       _date(p.get("synniaeg")), None, f"kasusaajad:{p['kirje_id']}")

    con.executemany("INSERT INTO party VALUES (?,?,?,?,?,?,?,?,?)", parties())
    return finish(con)
