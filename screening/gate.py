"""Gate state, the transaction gate and onboarding.

Gate states:
  open     clear, or a person's false_positive on a decision with the same fingerprint
  held     review without a person's decision, escalated, stale binding source, any error
  blocked  likely_hit without a person's decision, or a person's confirmed_hit
"""

from dataclasses import dataclass
from datetime import datetime

from screening.models import Decision, HumanReview, Supplier
from screening.screen import screen_safe
from screening.store import Store, identity
from screening.world import World


@dataclass(frozen=True)
class GateResult:
    state: str
    reason: str
    decision_id: str | None


def effective(decision: Decision, history: list[Decision], reviews: list[HumanReview], lift_reviewers: int) -> GateResult:
    """Gate state of one decision, given the supplier's earlier decisions and all reviews."""
    by_id = {d.decision_id: d for d in history}
    mine = [r for r in reviews if r.decision_id in by_id]
    # A confirmed hit blocks and an escalation holds until enough other people record false_positive after it.
    for outcome, state in (("confirmed_hit", "blocked"), ("escalated", "held")):
        marks = [i for i, r in enumerate(mine) if r.outcome == outcome]
        if marks:
            last = mine[marks[-1]]
            lifted_by = {identity(r.reviewer) for r in mine[marks[-1] + 1:] if r.outcome == "false_positive"} - {identity(last.reviewer)}
            if len(lifted_by) < lift_reviewers:
                return GateResult(state, f"{outcome} by {last.reviewer}: {last.reason}", decision.decision_id)
    if decision.status == "clear":
        # The submitter cannot release a held or blocked supplier by changing its data: a person looks first.
        earlier = [d for d in history if d.decision_id != decision.decision_id]
        reviewed = {r.decision_id for r in mine}
        if (decision.trigger == "supplier_change" and earlier and earlier[-1].status != "clear"
                and earlier[-1].decision_id not in reviewed and decision.decision_id not in reviewed):
            return GateResult("held", f"supplier data changed after an unreviewed {earlier[-1].status}", decision.decision_id)
        return GateResult("open", "clear", decision.decision_id)
    cleared = [r for r in mine if r.outcome == "false_positive" and by_id[r.decision_id].fingerprint == decision.fingerprint]
    if cleared:
        r = cleared[-1]
        carried = "" if r.decision_id == decision.decision_id else f" (carried from {r.decision_id}, nothing has changed)"
        return GateResult("open", f"false_positive by {r.reviewer}: {r.reason}{carried}", decision.decision_id)
    state = "blocked" if decision.status == "likely_hit" else "held"
    return GateResult(state, f"{decision.status} awaiting a person's decision", decision.decision_id)


def _binding(world: World, snapshots: dict[str, str]) -> dict[str, str]:
    return {k: v for k, v in snapshots.items() if world.cfg.sources.lists.get(k) and world.cfg.sources.lists[k].tier == "binding"}


def stale_binding(world: World, now: datetime) -> dict[str, str]:
    return _binding(world, world.stale_sources(now))


def gate(supplier_id: str, world: World, store: Store, now: datetime, client=None) -> GateResult:
    """Transaction gate. Re-screens inline when a binding list changed since the last decision."""
    try:
        latest = store.latest(supplier_id)
        if latest is None:
            return GateResult("held", "not_screened", None)
        stale = stale_binding(world, now)
        if stale:
            return GateResult("held", f"binding source stale: {', '.join(sorted(stale))}", latest.decision_id)
        if _binding(world, latest.audit.snapshots) != _binding(world, world.snapshots):
            supplier = store.supplier(supplier_id) or latest.supplier.input
            latest = screen_safe(supplier, world, trigger="transaction", now=now, client=client, previous=latest)
            store.add_decision(latest)
        return _with_company_hits(latest, store, world)
    except Exception as exc:
        return GateResult("held", f"error: {type(exc).__name__}: {exc}", None)


def onboard(s: Supplier, world: World, store: Store, now: datetime, client=None) -> tuple[Decision, GateResult]:
    if not identity(s.submitted_by):
        raise ValueError("submitted_by is required to onboard a supplier, so its reviewer can be someone else")
    store.add_supplier(s)
    previous = store.latest(s.supplier_id)
    trigger = "supplier_change" if previous else "onboarding"
    decision = screen_safe(s, world, trigger=trigger, now=now, client=client, previous=previous)
    store.add_decision(decision)
    return decision, _with_company_hits(decision, store, world)


def _with_company_hits(decision: Decision, store: Store, world: World) -> GateResult:
    """The gate of a decision, blocked as well when the same registered company has a confirmed hit under another supplier id."""
    lift, reviews = world.cfg.review.lift_confirmed_hit_reviewers, store.reviews()
    own = effective(decision, store.history(decision.supplier.input.supplier_id), reviews, lift)
    reg = decision.supplier.register_record
    if own.state == "blocked" or reg is None:
        return own
    for other in store.suppliers_with_code(reg.country, reg.code) - {decision.supplier.input.supplier_id}:
        history = store.history(other)
        if effective(history[-1], history, reviews, lift).reason.startswith("confirmed_hit"):
            return GateResult("blocked", f"confirmed_hit on the same company under supplier {other}", decision.decision_id)
    return own
