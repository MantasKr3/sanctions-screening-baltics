"""Lithuanian Register of Legal Entities (Registrų centras open data).

Owner names are not open data in Lithuania. The participants file gives counts by type only.
"""

from pathlib import Path

from screening.registers.stream import csv_rows

VERSION = "1"
LINK = "https://www.registrucentras.lt/jar/p/index.php?kod={code}"


def _status(text: str) -> str:
    low = text.lower()
    if "neįregistruotas" in low:
        return "active"
    if "bankrut" in low:
        return "insolvent"
    if "likvid" in low:
        return "liquidation"
    return "other"


def _int(value: str | None) -> int:
    return int(value) if value and value.strip().isdigit() else 0


def build(folder: Path) -> int:
    from screening.registers import DB_FILE, create, finish

    con = create(folder / DB_FILE)
    foreign = {
        row["obj_kodas"]: _int(row["uzsienio_fiziniai"]) + _int(row["uzsienio_juridiniai"])
        for row in csv_rows(folder / "participants.csv", "|")
    }
    con.executemany(
        "INSERT OR REPLACE INTO entity VALUES (?,?,?,?,?,?,?,?)",
        (
            (r["ja_kodas"], r["ja_pavadinimas"], r["form_pavadinimas"], _status(r["stat_pavadinimas"]), r["stat_pavadinimas"],
             r["adresas"], foreign.get(r["ja_kodas"]), LINK.format(code=r["ja_kodas"]))
            for r in csv_rows(folder / "entities.csv", "|")
        ),
    )
    con.executemany(
        "INSERT OR IGNORE INTO entity VALUES (?,?,?,?,?,?,?,?)",
        (
            (r["ja_kodas"], r["ja_pavadinimas"], r["form_pavadinimas"], "deregistered", f"Išregistruotas {r['isreg_data']}",
             r["adresas"], None, LINK.format(code=r["ja_kodas"]))
            for r in csv_rows(folder / "deregistered.csv", "|")
        ),
    )
    return finish(con)
