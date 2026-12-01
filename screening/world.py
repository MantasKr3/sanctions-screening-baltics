"""Everything a decision reads: config, pinned snapshots, list index, registers and rarity.

A decision records the snapshot ids it used. Replay loads the same ids through `pinned`.
"""

import hashlib
import json
import sqlite3
import sys
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from screening import normalise, rarity, snapshots
from screening.config import ListScope, Loaded, data_dir
from screening.lists import load_records
from screening.match import ListIndex
from screening.models import ListRecord
from screening.registers import DB_FILE, Register


class NameLookup:
    """Register entities by normalised name key, kept in a derived SQLite file."""

    def __init__(self, register: Register, norm: normalise.Normaliser, cache_key: str):
        path = data_dir() / "derived" / f"names-{register.country}-{cache_key}.sqlite"
        if not path.exists():
            print(f"Building the {register.country} register name index, once after each download...", file=sys.stderr, flush=True)
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".tmp")
            tmp.unlink(missing_ok=True)
            con = sqlite3.connect(tmp)
            con.execute("CREATE TABLE name_key(key TEXT, code TEXT, status TEXT)")
            rows = ((" ".join(sorted(norm.words(name or "", "company"))), code, status) for code, name, status in register.names())
            con.executemany("INSERT INTO name_key VALUES (?,?,?)", rows)
            con.execute("CREATE INDEX name_key_key ON name_key(key)")
            con.commit()
            con.close()
            tmp.rename(path)
        self.con = sqlite3.connect(f"file:{path}?mode=ro", uri=True, check_same_thread=False)

    def codes(self, key: str) -> list[str]:
        """Codes of active entities with this name key."""
        return [r[0] for r in self.con.execute("SELECT code FROM name_key WHERE key = ? AND status = 'active'", (key,))]


@dataclass
class World:
    loaded: Loaded
    norm: normalise.Normaliser
    snapshots: dict[str, str]
    index: ListIndex
    registers: dict[str, Register]
    lookups: dict[str, NameLookup]
    rarity: rarity.Rarity
    # Sources left out at load, with the reason (a list whose records changed after fetch).
    problems: dict[str, str] = field(default_factory=dict)

    @property
    def cfg(self):
        return self.loaded.cfg

    def stale_sources(self, at: datetime) -> dict[str, str]:
        """Sources that are stale at `at`, with the reason. Lists and registers both."""
        cfg, stale = self.cfg, {}
        for name, src in list(cfg.sources.lists.items()) + list(cfg.sources.registers.items()):
            f = snapshots.freshness(name, src.max_age_hours, at)
            if not f.fresh or name not in self.snapshots:
                stale[name] = f.reason if not f.fresh else self.problems.get(name, "not_loaded")
        return stale


def _key(*parts: str) -> str:
    return hashlib.sha256(json.dumps(parts).encode()).hexdigest()[:12]


def in_scope(rec: ListRecord, scope: ListScope | None) -> bool:
    if scope is None:
        return True
    programmes = {p.strip() for p in (rec.programme or "").split(",")}
    return bool(programmes & set(scope.programmes) or set(rec.address_countries) & set(scope.address_countries))


def load(loaded: Loaded, pinned: dict[str, str] | None = None) -> World:
    cfg = loaded.cfg
    norm = normalise.Normaliser.from_config(cfg.matching)
    ids: dict[str, str] = {}
    records, list_names, problems = [], [], {}
    for name, src in cfg.sources.lists.items():
        snap = (pinned or {}).get(name) or snapshots.latest_ok(name)
        if not snap:
            continue
        if not snapshots.verified(name, snap):
            problems[name] = "records_changed_since_fetch"
            continue
        ids[name] = snap
        for rec in load_records(snapshots.source_dir(name) / snap):
            list_names.append((rec.names, rec.entity_type))
            if in_scope(rec, src.scope):
                records.append((rec, src.tier))

    registers, lookups = {}, {}
    # Derived caches depend on the normaliser's code and settings, so both are in the key.
    source = hashlib.sha256(Path(normalise.__file__).read_bytes()).hexdigest()
    norm_key = _key(normalise.VERSION, source, *sorted(cfg.matching.legal_forms), *sorted(cfg.matching.stopwords),
                    *sorted(f"{k}={v}" for k, v in cfg.matching.aliases.items()))
    for country in cfg.sources.registers:
        snap = (pinned or {}).get(country) or snapshots.latest_ok(country)
        if not snap:
            continue
        ids[country] = snap
        registers[country] = Register(country, snapshots.source_dir(country) / snap / DB_FILE)
        lookups[country] = NameLookup(registers[country], norm, _key(snap, norm_key))

    # Rarity counts every list name, screened or not, so scoping a watch list leaves binding scores unchanged.
    rar = rarity.build(registers, list_names, norm, _key(norm_key, "per-record", *sorted(f"{k}={v}" for k, v in ids.items())))
    index = ListIndex(records, norm, rar, cfg.matching)
    return World(loaded, norm, ids, index, registers, lookups, rar, problems)


def config_store(loaded: Loaded) -> Path:
    """Keep a copy of every config used, by hash, so replay can load it."""
    path = data_dir() / "configs" / f"{loaded.hash.split(':')[1]}.yaml"
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(loaded.text, encoding="utf-8")
    return path
