"""Rebuild stored decisions from their own snapshots, configuration and time, and compare.

The model takes no part in a status, so replay runs without it and must give the same status.
"""

from screening import config as config_mod
from screening import world as world_mod
from screening.screen import screen_safe
from screening.snapshots import parse_iso
from screening.store import Store


def run(store: Store, decision_id: str | None = None) -> dict:
    """Replay decisions and check the store's hash chain. Any mismatch or chain problem fails the run."""
    decisions = [d for d in store.decisions() if decision_id in (None, d.decision_id)]
    worlds, mismatches = {}, []
    for d in decisions:
        key = (d.audit.config_hash, tuple(sorted(d.audit.snapshots.items())))
        if key not in worlds:
            cfg_path = config_mod.data_dir() / "configs" / f"{d.audit.config_hash.split(':')[1]}.yaml"
            if not cfg_path.exists():
                mismatches.append({"decision_id": d.decision_id, "stored": d.status, "replayed": None, "problem": "stored config missing"})
                continue
            loaded = config_mod.from_text(cfg_path.read_text(encoding="utf-8"))
            if loaded.hash != d.audit.config_hash:
                mismatches.append({"decision_id": d.decision_id, "stored": d.status, "replayed": None, "problem": "stored config was edited"})
                continue
            worlds[key] = world_mod.load(loaded, pinned=d.audit.snapshots)
        again = screen_safe(d.supplier.input, worlds[key], trigger=d.trigger, now=parse_iso(d.decided_at), client=None)
        if again.status != d.status or again.fingerprint != d.fingerprint:
            mismatches.append({"decision_id": d.decision_id, "stored": d.status, "replayed": again.status,
                               "fingerprint_equal": again.fingerprint == d.fingerprint})
    return {"replayed": len(decisions), "mismatches": mismatches, "chain_problems": store.verify()}
