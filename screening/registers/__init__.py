"""Register adapters. Each module turns one country's open data into a SQLite file.

An adapter exposes build(folder) -> int, which writes register.sqlite and returns the entity count.
"""

import sqlite3
from pathlib import Path

from screening.models import Party, RegisterEntity, SanctionLink

from . import ee_rik, lt_jar, lv_ur

ADAPTERS = {m.__name__.rsplit(".", 1)[-1]: m for m in (lt_jar, lv_ur, ee_rik)}
DB_FILE = "register.sqlite"

SCHEMA = """
CREATE TABLE entity(code TEXT PRIMARY KEY, name TEXT, legal_form TEXT, status TEXT, status_text TEXT,
                    address TEXT, foreign_participants INTEGER, link TEXT);
CREATE TABLE party(entity_code TEXT, role TEXT, entity_type TEXT, name TEXT, share_pct REAL,
                   country TEXT, birth_date TEXT, registration_number TEXT, source_ref TEXT);
CREATE TABLE sanction_link(entity_code TEXT, party_name TEXT, role TEXT, list_name TEXT,
                           programme TEXT, legal_base TEXT, link TEXT);
"""
INDEXES = """
CREATE INDEX party_entity ON party(entity_code);
CREATE INDEX link_entity ON sanction_link(entity_code);
"""

# Countries in the Estonian export use ISO 3166 alpha-3. Unknown codes stay unknown.
ISO3 = {
    "EST": "EE", "LVA": "LV", "LAT": "LV", "LTU": "LT", "FIN": "FI", "SWE": "SE", "NOR": "NO", "DNK": "DK",
    "DEU": "DE", "GER": "DE", "POL": "PL", "UKR": "UA", "BLR": "BY", "RUS": "RU", "GBR": "GB", "USA": "US",
    "NLD": "NL", "CYP": "CY", "CHE": "CH", "FRA": "FR", "ITA": "IT", "ESP": "ES", "TUR": "TR", "CHN": "CN",
    "GEO": "GE", "ARM": "AM", "AZE": "AZ", "KAZ": "KZ", "UZB": "UZ", "ISR": "IL", "ARE": "AE", "IRN": "IR",
    "PRK": "KP", "SYR": "SY", "AUT": "AT", "BEL": "BE", "CZE": "CZ", "IRL": "IE", "LUX": "LU", "MLT": "MT",
    "HUN": "HU", "SVK": "SK", "ROU": "RO", "BGR": "BG", "GRC": "GR", "PRT": "PT", "VGB": "VG", "SEY": "SC",
    "SYC": "SC", "IND": "IN", "MDA": "MD", "SRB": "RS", "KGZ": "KG", "TJK": "TJ", "TKM": "TM", "HKG": "HK",
}


def create(path: Path) -> sqlite3.Connection:
    path.unlink(missing_ok=True)
    con = sqlite3.connect(path)
    con.executescript(SCHEMA)
    return con


def finish(con: sqlite3.Connection) -> int:
    con.executescript(INDEXES)
    con.commit()
    count = con.execute("SELECT COUNT(*) FROM entity").fetchone()[0]
    con.close()
    if not count:
        raise ValueError("register has no entities")
    return count


class Register:
    """Read access to one country's register snapshot."""

    def __init__(self, country: str, path: Path):
        self.country = country
        self.con = sqlite3.connect(f"file:{path}?mode=ro", uri=True, check_same_thread=False)
        self.con.row_factory = sqlite3.Row

    def entity(self, code: str) -> RegisterEntity | None:
        row = self.con.execute("SELECT * FROM entity WHERE code = ?", (code,)).fetchone()
        return RegisterEntity(country=self.country, **dict(row)) if row else None

    def parties(self, code: str) -> list[Party]:
        rows = self.con.execute("SELECT * FROM party WHERE entity_code = ?", (code,)).fetchall()
        return [Party(source="register", **{k: r[k] for k in r.keys() if k != "entity_code"}) for r in rows]

    def sanction_links(self, code: str) -> list[SanctionLink]:
        rows = self.con.execute("SELECT * FROM sanction_link WHERE entity_code = ?", (code,)).fetchall()
        return [SanctionLink(**dict(r)) for r in rows]

    def names(self):
        """(code, name, status) for every entity. Used for name lookup and rarity."""
        return self.con.execute("SELECT code, name, status FROM entity")

    def has_party_data(self) -> bool:
        return self.con.execute("SELECT 1 FROM party LIMIT 1").fetchone() is not None
