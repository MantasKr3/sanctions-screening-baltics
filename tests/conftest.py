"""A small fictional world: five lists and three registers written to a temp data directory.

All names here are invented. Tests never touch the network or the real snapshots.
"""

import json
from datetime import UTC, datetime

import pytest
import yaml

from screening import config as config_mod
from screening import registers, snapshots, world as world_mod
from screening.lists import make_text
from screening.models import ListRecord

NOW = datetime(2026, 11, 30, 12, 0, 0, tzinfo=UTC)
CHECKED = "2026-11-30T10:00:00Z"


def _record(source, rid, etype, names, **kw):
    rows = [("Name", names[0])] + [("Alias", n) for n in names[1:]]
    rows += [("Birth date", d) for d in kw.get("birth_dates", [])]
    rows += [("Identifier", i) for i in kw.get("identifiers", [])]
    rows += [("Programme", kw.get("programme"))]
    return ListRecord(record_id=f"{source}:{rid}", source=source, entity_type=etype, names=names, link=f"https://example.org/{source}/{rid}",
                      text=make_text(rows), **kw)


LISTS = {
    "eu_fsf": [
        _record("eu_fsf", "1", "person", ["Zoltan Arkadyevich KRAVETSKY", "Золтан Аркадьевич Кравецкий"], birth_dates=["1970-01-01"], countries=["RU"], programme="UKR"),
        _record("eu_fsf", "2", "company", ["OOO Severnyi Metallurg Kombinat"], identifiers=["1027700000001"], countries=["RU"], programme="UKR"),
        _record("eu_fsf", "3", "person", ["Ivan IVANOV"], birth_dates=["1960-05-05"], programme="UKR"),
    ],
    "lt_fntt": [_record("lt_fntt", "300000001", "company", ["UAB „Fiktyvi Prekyba“"], identifiers=["300000001"], countries=["LT"],
                        controlled_by=["Zoltan Arkadyevich KRAVETSKY"])],
    "lv_fiu": [_record("lv_fiu", "1", "person", ["Zoltans Kravetskis"], birth_dates=["1970-01-01"], programme="KRIEVIJA")],
    "ee_vm": [_record("ee_vm", "1", "person", ["Gulnara Rustamovna EXAMPLOVA"], programme="EE-RUS")],
    "us_ofac_sdn": [_record("us_ofac_sdn", "9", "company", ["NORDWIND TRADING LLC"], programme="RUSSIA-EO14024")],
}

ENTITIES = {
    "LT": [("300000001", 'UAB "Fiktyvi Prekyba"', "UAB", "active", None, "Vilnius", 0, "https://example.org/lt/300000001"),
           ("300000002", 'UAB "Švari Duona"', "UAB", "active", None, "Kaunas", 0, "https://example.org/lt/300000002"),
           ("300000003", 'UAB "Užsienio Langai"', "UAB", "active", None, "Vilnius", 2, "https://example.org/lt/300000003"),
           ("300000004", 'UAB "Dvynys"', "UAB", "active", None, "Vilnius", 0, "https://example.org/lt/300000004"),
           ("300000005", 'MB "Dvynys"', "MB", "active", None, "Kaunas", 0, "https://example.org/lt/300000005")],
    "LV": [("40000000001", 'SIA "Rīgas Koks"', "SIA", "active", None, "Rīga", None, "https://example.org/lv/40000000001"),
           ("40000000002", 'SIA "Vecais Tilts"', "SIA", "deregistered", "2020-01-01", "Rīga", None, "https://example.org/lv/40000000002")],
    "EE": [("10000001", "Tallinna Puit OÜ", "Osaühing", "liquidation", "Likvideerimisel", "Tallinn", None, "https://example.org/ee/10000001")],
}
PARTIES = {
    "LV": [("40000000001", "owner", "person", "Bērziņa Anna", 100.0, None, None, None, "members:1"),
           ("40000000001", "director", "person", "Kalniņš Jānis", None, None, "1980-02-02", None, "officers:1"),
           ("40000000001", "beneficial_owner", "person", "Anna Bērziņa", None, "LV", None, None, "bo:1")],
    "EE": [("10000001", "owner", "person", "Mari Tamm", 100.0, "EE", None, None, "osanikud:1")],
}


def write_world(root):
    """Lists and registers as snapshots with a successful check at CHECKED."""
    for source, recs in LISTS.items():
        _snapshot(root, source, "s1", lambda folder: (folder / "records.jsonl").write_text("\n".join(r.model_dump_json() for r in recs) + "\n", encoding="utf-8"), len(recs))
    for country, rows in ENTITIES.items():
        def build(folder, rows=rows, country=country):
            con = registers.create(folder / registers.DB_FILE)
            con.executemany("INSERT INTO entity VALUES (?,?,?,?,?,?,?,?)", rows)
            con.executemany("INSERT INTO party VALUES (?,?,?,?,?,?,?,?,?)", PARTIES.get(country, []))
            registers.finish(con)
        _snapshot(root, country, "r1", build, len(rows))


def _snapshot(root, source, snap, build, count):
    folder = root / "snapshots" / source / snap
    folder.mkdir(parents=True)
    build(folder)
    info = {"snapshot_id": snap, "combined_sha256": snap, "record_count": count, "status": "ok"}
    if (folder / "records.jsonl").exists():
        info["records_sha256"] = snapshots.sha256_file(folder / "records.jsonl")
    (folder / "meta.json").write_text(json.dumps(info), encoding="utf-8")
    (root / "snapshots" / source / "checks.jsonl").write_text(json.dumps({"checked_at": CHECKED, "ok": True, "snapshot_id": snap, "error": None}) + "\n", encoding="utf-8")


def test_config_text(**overrides) -> str:
    """The repo config with values fit for a five-record world, plus overrides (dotted keys).

    Rarity in a world of five records is not the rarity of 1.4 million register names, so the
    thresholds and common-word shares differ from production. The eval checks production values.
    """
    data = yaml.safe_load(config_mod.DEFAULT_CONFIG.read_text(encoding="utf-8"))
    data["matching"]["thresholds"]["company"] = {"lower": 0.8, "upper": 0.95}
    data["matching"]["thresholds"]["person"] = {"lower": 0.8, "upper": 0.95}
    data["matching"]["common_token_share"] = 0.5
    data["matching"]["common_list_share"] = 0.5
    data["parties"]["enabled"] = True  # the tests cover the owner rules too
    for key, value in overrides.items():
        node = data
        *path, last = key.split(".")
        for p in path:
            node = node[p]
        node[last] = value
    return yaml.safe_dump(data, allow_unicode=True, sort_keys=False)


test_config_text.__test__ = False


@pytest.fixture
def data_root(tmp_path, monkeypatch):
    monkeypatch.setenv("SCREENING_DATA_DIR", str(tmp_path))
    write_world(tmp_path)
    return tmp_path


@pytest.fixture
def make_world(data_root):
    def make(**overrides):
        loaded = config_mod.from_text(test_config_text(**overrides))
        world_mod.config_store(loaded)
        return world_mod.load(loaded)

    return make


@pytest.fixture
def world(make_world):
    return make_world()
