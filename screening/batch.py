"""Batch re-screening of every stored supplier: the daily list watch and the quarterly run.

Every supplier gets a decision, as proof the whole base was checked against the current lists;
only decisions whose fingerprint changed raise an alert.
"""

from datetime import datetime

from screening.gate import effective, stale_binding
from screening.screen import screen_safe
from screening.snapshots import iso
from screening.store import Store
from screening.world import World


class BatchStopped(Exception):
    """A binding source is stale, so a batch must not produce decisions."""


def rescreen(world: World, store: Store, now: datetime, trigger: str, client=None) -> dict:
    stale = stale_binding(world, now)
    if stale:
        raise BatchStopped(f"binding source stale: {stale}")
    counts = {"clear": 0, "review": 0, "likely_hit": 0}
    alerts, gates = [], {"open": 0, "held": 0, "blocked": 0}
    reviews = store.reviews()
    for s in store.suppliers():
        previous = store.latest(s.supplier_id)
        decision = screen_safe(s, world, trigger=trigger, now=now, client=client, previous=previous)
        store.add_decision(decision)
        counts[decision.status] += 1
        result = effective(decision, store.history(s.supplier_id), reviews, world.cfg.review.lift_confirmed_hit_reviewers)
        gates[result.state] += 1
        changed = previous is None or previous.fingerprint != decision.fingerprint
        if changed and (decision.status != "clear" or (previous and previous.status != "clear")):
            gone = sorted({m.entity_id for m in previous.matches} - {m.entity_id for m in decision.matches}) if previous else []
            alerts.append({"supplier_id": s.supplier_id, "name": s.name, "from": previous.status if previous else None,
                           "to": decision.status, "gate": result.state, "decision_id": decision.decision_id,
                           "no_longer_matched": gone})
    summary = {"run_at": iso(now), "trigger": trigger, "snapshots": world.snapshots, "config_hash": world.loaded.hash,
               "suppliers": sum(counts.values()), "status": counts, "gates": gates, "alerts": alerts}
    store.add_run(summary)
    return summary
