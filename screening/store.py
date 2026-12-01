"""Append-only audit store in one SQLite file: suppliers, decisions, human reviews and re-screen runs.

Triggers refuse every UPDATE and DELETE, so history only grows. Each row also carries a hash chained
to the row before it, so an edit made outside the app shows up in `verify()`.
"""

import hashlib
import hmac
import json
import os
import sqlite3
from pathlib import Path

from screening.config import data_dir
from screening.models import Decision, HumanReview, Supplier
from screening.normalise import fold, unusual

# Table -> the columns each row holds besides seq and chain.
COLUMNS = {
    "suppliers": ("supplier_id", "json"),
    "decisions": ("decision_id", "supplier_id", "json"),
    "reviews": ("decision_id", "json"),
    "rejected_reviews": ("reason", "json"),
    "runs": ("json",),
}
TABLES = tuple(COLUMNS)
CHAIN_START = "0" * 64
SCHEMA = """
CREATE TABLE IF NOT EXISTS suppliers(seq INTEGER PRIMARY KEY AUTOINCREMENT, supplier_id TEXT NOT NULL, json TEXT NOT NULL, chain TEXT);
CREATE TABLE IF NOT EXISTS decisions(seq INTEGER PRIMARY KEY AUTOINCREMENT, decision_id TEXT NOT NULL UNIQUE,
                                     supplier_id TEXT NOT NULL, json TEXT NOT NULL, chain TEXT);
CREATE TABLE IF NOT EXISTS reviews(seq INTEGER PRIMARY KEY AUTOINCREMENT, decision_id TEXT NOT NULL, json TEXT NOT NULL, chain TEXT);
CREATE TABLE IF NOT EXISTS rejected_reviews(seq INTEGER PRIMARY KEY AUTOINCREMENT, reason TEXT NOT NULL, json TEXT NOT NULL, chain TEXT);
CREATE TABLE IF NOT EXISTS runs(seq INTEGER PRIMARY KEY AUTOINCREMENT, json TEXT NOT NULL, chain TEXT);
CREATE INDEX IF NOT EXISTS suppliers_id ON suppliers(supplier_id);
CREATE INDEX IF NOT EXISTS decisions_supplier ON decisions(supplier_id);
CREATE INDEX IF NOT EXISTS reviews_decision ON reviews(decision_id);
"""


def _link(previous: str, values: dict) -> str:
    """Hash of a row chained to the one before. With SCREENING_AUDIT_KEY set it is an HMAC, so a forger needs the key."""
    payload = (previous + json.dumps(values, sort_keys=True, ensure_ascii=False)).encode()
    key = os.environ.get("SCREENING_AUDIT_KEY")
    return hmac.new(key.encode(), payload, hashlib.sha256).hexdigest() if key else hashlib.sha256(payload).hexdigest()


def identity(name: str | None) -> str:
    """A person's name for comparison: case, accents, invisible characters, look-alike letters and word order folded."""
    return " ".join(sorted(fold(name or "").split()))


class Store:
    def __init__(self, root: Path | None = None):
        self.root = root or data_dir() / "audit"
        self.root.mkdir(parents=True, exist_ok=True)
        self.con = sqlite3.connect(self.root / "audit.sqlite", check_same_thread=False)
        # Without this, INSERT OR REPLACE deletes the old row without firing the DELETE trigger.
        self.con.execute("PRAGMA recursive_triggers = ON")
        self.con.executescript(SCHEMA)
        for table in TABLES:
            if "chain" not in {r[1] for r in self.con.execute(f"PRAGMA table_info({table})")}:
                self.con.execute(f"ALTER TABLE {table} ADD COLUMN chain TEXT")
        for table in TABLES:
            for op in ("UPDATE", "DELETE"):
                self.con.execute(f"CREATE TRIGGER IF NOT EXISTS {table}_no_{op.lower()} BEFORE {op} ON {table} "
                                 f"BEGIN SELECT RAISE(ABORT, 'audit store is append-only'); END")
        self.con.commit()

    def _append(self, table: str, **values) -> None:
        with self.con:
            last = self.con.execute(f"SELECT chain FROM {table} ORDER BY seq DESC LIMIT 1").fetchone()
            link = _link(last[0] if last and last[0] else CHAIN_START, values)
            cols = ", ".join([*values, "chain"])
            self.con.execute(f"INSERT INTO {table}({cols}) VALUES ({', '.join('?' * (len(values) + 1))})", (*values.values(), link))

    def verify(self) -> list[str]:
        """Rows whose chain does not follow from the row before: edited, deleted around, or forged outside the app."""
        problems = []
        for table, cols in COLUMNS.items():
            previous = CHAIN_START
            for seq, *values, chain in self.con.execute(f"SELECT seq, {', '.join(cols)}, chain FROM {table} ORDER BY seq"):
                expected = _link(previous, dict(zip(cols, values)))
                if chain != expected:
                    problems.append(f"{table} row {seq}: chain does not match")
                previous = chain or expected
        return problems

    def heads(self) -> dict[str, str | None]:
        """The latest chain value per table. Keeping these elsewhere makes a full rewrite detectable too."""
        return {t: (self.con.execute(f"SELECT chain FROM {t} ORDER BY seq DESC LIMIT 1").fetchone() or [None])[0] for t in TABLES}

    def _rows(self, sql: str, args: tuple = ()) -> list[str]:
        return [r[0] for r in self.con.execute(sql, args)]

    # Suppliers: the latest entry per supplier_id wins.

    def add_supplier(self, s: Supplier) -> None:
        self._append("suppliers", supplier_id=s.supplier_id, json=s.model_dump_json())

    def suppliers(self) -> list[Supplier]:
        sql = "SELECT json FROM suppliers WHERE seq IN (SELECT MAX(seq) FROM suppliers GROUP BY supplier_id) ORDER BY seq"
        return [Supplier.model_validate_json(j) for j in self._rows(sql)]

    def supplier(self, supplier_id: str) -> Supplier | None:
        rows = self._rows("SELECT json FROM suppliers WHERE supplier_id = ? ORDER BY seq DESC LIMIT 1", (supplier_id,))
        return Supplier.model_validate_json(rows[0]) if rows else None

    # Decisions.

    def add_decision(self, d: Decision) -> None:
        self._append("decisions", decision_id=d.decision_id, supplier_id=d.supplier.input.supplier_id, json=d.model_dump_json())

    def decisions(self) -> list[Decision]:
        return [Decision.model_validate_json(j) for j in self._rows("SELECT json FROM decisions ORDER BY seq")]

    def decision(self, decision_id: str) -> Decision | None:
        rows = self._rows("SELECT json FROM decisions WHERE decision_id = ?", (decision_id,))
        return Decision.model_validate_json(rows[0]) if rows else None

    def latest(self, supplier_id: str) -> Decision | None:
        rows = self._rows("SELECT json FROM decisions WHERE supplier_id = ? ORDER BY seq DESC LIMIT 1", (supplier_id,))
        return Decision.model_validate_json(rows[0]) if rows else None

    def suppliers_with_code(self, country: str, code: str) -> set[str]:
        """Supplier ids whose decisions resolved to this register entity."""
        sql = ("SELECT DISTINCT supplier_id FROM decisions WHERE json_extract(json, '$.supplier.register_record.country') = ? "
               "AND json_extract(json, '$.supplier.register_record.code') = ?")
        return {r[0] for r in self.con.execute(sql, (country, code))}

    def history(self, supplier_id: str) -> list[Decision]:
        rows = self._rows("SELECT json FROM decisions WHERE supplier_id = ? ORDER BY seq", (supplier_id,))
        return [Decision.model_validate_json(j) for j in rows]

    def submitters(self, supplier_id: str) -> set[str]:
        """Everyone who ever submitted this supplier, so a re-submission cannot make the first submitter a reviewer."""
        suppliers = self._rows("SELECT json FROM suppliers WHERE supplier_id = ?", (supplier_id,))
        decisions = self._rows("SELECT json FROM decisions WHERE supplier_id = ?", (supplier_id,))
        names = {json.loads(j).get("submitted_by") for j in suppliers}
        names |= {json.loads(j)["supplier"]["input"].get("submitted_by") for j in decisions}
        return {identity(n) for n in names if n}

    # Human reviews. Only accepted reviews count; rejected ones are kept with the reason.

    def reviews(self) -> list[HumanReview]:
        return [HumanReview.model_validate_json(j) for j in self._rows("SELECT json FROM reviews ORDER BY seq")]

    def add_review(self, review: HumanReview) -> str | None:
        """Accept a review, or return why it was rejected."""
        decision = self.decision(review.decision_id)
        reason = None
        if decision is None:
            reason = "unknown decision_id"
        elif not identity(review.reviewer):
            reason = "reviewer name is empty"
        elif unusual(review.reviewer):
            reason = "reviewer name has unusual characters"
        elif identity(review.reviewer) in self.submitters(decision.supplier.input.supplier_id):
            reason = "reviewer submitted this supplier"
        elif review.reviewed_at < decision.decided_at:
            reason = "reviewed_at is before the decision"
        if reason:
            self._append("rejected_reviews", reason=reason, json=review.model_dump_json())
            return reason
        self._append("reviews", decision_id=review.decision_id, json=review.model_dump_json())
        return None

    # Re-screen runs.

    def add_run(self, summary: dict) -> None:
        self._append("runs", json=json.dumps(summary, ensure_ascii=False))

    def runs(self) -> list[dict]:
        return [json.loads(j) for j in self._rows("SELECT json FROM runs ORDER BY seq")]

    def export(self, folder: Path) -> list[Path]:
        """Write each table as JSON lines, for an auditor who wants plain files."""
        folder.mkdir(parents=True, exist_ok=True)
        paths = []
        for table in TABLES:
            path = folder / f"{table}.jsonl"
            path.write_text("".join(j + "\n" for j in self._rows(f"SELECT json FROM {table} ORDER BY seq")), encoding="utf-8")
            paths.append(path)
        heads = folder / "chain-heads.json"
        heads.write_text(json.dumps({"heads": self.heads(), "problems": self.verify()}, indent=2), encoding="utf-8")
        return [*paths, heads]
