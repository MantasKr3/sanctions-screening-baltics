"""Download sources, keep each raw file with its hash, and answer whether a source is fresh.

Layout under data/snapshots/<source>/:
  <snapshot_id>/          raw files, meta.json, and the parsed output
  checks.jsonl            one line per fetch attempt, used for freshness
"""

import hashlib
import hmac
import json
import os
import shutil
import tempfile
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import ModuleType

import httpx

from screening.config import data_dir

# Parsed list records. Their hash is sealed into meta.json at fetch and checked at load.
RECORDS = "records.jsonl"


def utcnow() -> datetime:
    return datetime.now(UTC).replace(microsecond=0)


def iso(ts: datetime) -> str:
    return ts.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(text: str) -> datetime:
    return datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)


def source_dir(source: str) -> Path:
    return data_dir() / "snapshots" / source


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def download(client: httpx.Client, url: str, dest: Path) -> None:
    with client.stream("GET", url) as resp:
        resp.raise_for_status()
        with dest.open("wb") as fh:
            for chunk in resp.iter_bytes(1 << 20):
                fh.write(chunk)


def _record_check(source: str, ok: bool, snapshot_id: str | None, error: str | None, now: datetime) -> None:
    path = source_dir(source) / "checks.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    line = {"checked_at": iso(now), "ok": ok, "snapshot_id": snapshot_id, "error": error}
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(line) + "\n")


def checks(source: str) -> list[dict]:
    path = source_dir(source) / "checks.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


def meta(source: str, snapshot_id: str) -> dict:
    return json.loads((source_dir(source) / snapshot_id / "meta.json").read_text(encoding="utf-8"))


def verified(source: str, snapshot_id: str) -> bool:
    """A list snapshot's parsed records still hash to what was sealed at fetch time.

    Snapshots without parsed records (registers keep a database) have nothing to check here.
    """
    folder = source_dir(source) / snapshot_id
    if not (folder / RECORDS).exists():
        return True
    info = meta(source, snapshot_id)
    digest = sha256_file(folder / RECORDS)
    if key := os.environ.get("SCREENING_AUDIT_KEY"):
        return info.get("records_hmac") == hmac.new(key.encode(), digest.encode(), hashlib.sha256).hexdigest()
    return info.get("records_sha256") == digest


def latest_ok(source: str, at: datetime | None = None) -> str | None:
    """Snapshot id of the newest successful snapshot, as of `at`."""
    for check in reversed(checks(source)):
        if at and parse_iso(check["checked_at"]) > at:
            continue
        if check["ok"]:
            return check["snapshot_id"]
    return None


@dataclass(frozen=True)
class Freshness:
    fresh: bool
    reason: str
    last_ok: str | None


def freshness(source: str, max_age_hours: int, at: datetime) -> Freshness:
    """A source is fresh when its last check as of `at` succeeded within the age limit."""
    past = [c for c in checks(source) if parse_iso(c["checked_at"]) <= at]
    if not past:
        return Freshness(False, "never_fetched", None)
    last = past[-1]
    if not last["ok"]:
        return Freshness(False, f"last_check_failed: {last['error']}", latest_ok(source, at))
    age = at - parse_iso(last["checked_at"])
    if age > timedelta(hours=max_age_hours):
        return Freshness(False, f"older_than_{max_age_hours}h", last["snapshot_id"])
    return Freshness(True, "fresh", last["snapshot_id"])


def fetch(
    source: str,
    files: dict[str, str],
    adapter: ModuleType,
    client: httpx.Client,
    max_count_drop_pct: float,
    now: datetime | None = None,
) -> dict:
    """Fetch one source. Returns the meta of the snapshot in use after this check."""
    now = now or utcnow()
    tmp = Path(tempfile.mkdtemp(prefix=f"fetch-{source}-"))
    try:
        if hasattr(adapter, "fetch"):
            adapter.fetch(files, client, tmp)
        else:
            for name, url in files.items():
                download(client, url, tmp / name)
        hashes = {name: sha256_file(tmp / name) for name in files}
        combined = hashlib.sha256(json.dumps(hashes, sort_keys=True).encode()).hexdigest()

        previous = latest_ok(source)
        if previous and meta(source, previous)["combined_sha256"] == combined:
            _record_check(source, True, previous, None, now)
            return meta(source, previous)

        snapshot_id = f"{now.strftime('%Y%m%dT%H%M%SZ')}-{combined[:8]}"
        folder = source_dir(source) / snapshot_id
        folder.mkdir(parents=True)
        for name in files:
            shutil.move(str(tmp / name), folder / name)

        info = {
            "source": source,
            "snapshot_id": snapshot_id,
            "retrieved_at": iso(now),
            "files": {name: {"url": url, "sha256": hashes[name], "bytes": (folder / name).stat().st_size} for name, url in files.items()},
            "combined_sha256": combined,
            "parser": adapter.__name__.rsplit(".", 1)[-1],
            "parser_version": getattr(adapter, "VERSION", "1"),
        }
        try:
            count = adapter.build(folder)
            info["record_count"] = count
            if (folder / RECORDS).exists():
                info["records_sha256"] = sha256_file(folder / RECORDS)
                if key := os.environ.get("SCREENING_AUDIT_KEY"):
                    info["records_hmac"] = hmac.new(key.encode(), info["records_sha256"].encode(), hashlib.sha256).hexdigest()
            if previous:
                before = meta(source, previous).get("record_count") or 0
                if before and count < before * (1 - max_count_drop_pct / 100):
                    raise ValueError(f"record count dropped from {before} to {count}")
            info["status"] = "ok"
        except Exception as exc:  # a failed parse makes the source stale, never silently empty
            info["status"] = "failed"
            info["error"] = f"{type(exc).__name__}: {exc}"
        (folder / "meta.json").write_text(json.dumps(info, indent=2), encoding="utf-8")
        _record_check(source, info["status"] == "ok", snapshot_id, info.get("error"), now)
        return info
    except Exception as exc:
        _record_check(source, False, None, f"{type(exc).__name__}: {exc}", now)
        raise
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
