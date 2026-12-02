"""Screen one supplier: the seven steps.

1 validate and normalise        5 model advice on uncertain matches only
2 resolve in the register        6 validate and ground the advice (advisor.py)
3 find candidates on the lists   7 build the decision record
4 score, apply rules, set status <- the status is final here
"""

import hashlib
import json
import secrets
from datetime import datetime

from screening import advisor, flags
from screening.lists import norm_id
from screening.match import Scored, make_query
from screening.models import (
    Audit, Checks, Decision, Evidence, Match, ModelAdvice, Party, RegisterEntity, RiskFlag, Supplier, SupplierView,
)
from screening.normalise import VERSION as MATCHER_VERSION
from screening.normalise import fold, unusual
from screening.rules import Finding, PartyResult, ambiguous, highest, ownership_findings, subject_findings
from screening.snapshots import iso
from screening.world import World

BALTIC = {"LT", "LV", "EE"}
ACTIONS = {"clear": "proceed", "review": "hold_for_review", "likely_hit": "block_and_escalate"}
# Real names stay well under this; padding a listed name with filler words goes to a person.
LONG_NAME_WORDS = 12
RULE_TEXT = {
    "identifier_match": "an identifier equals the identifier on the list record",
    "exact_name": "the normalised name equals a listed name",
    "score_upper": "the match score is at or above the upper threshold",
    "score_band": "the match score is between the review thresholds",
    "name_with_conflict": "the whole name matches a distinctive listed name, but the birth date or entity type differs",
    "name_inside_listed": "every rare word of the name appears in a longer listed company name",
    "watch_match": "it matches a watch-list record",
    "listed_party": "an owner, director or beneficial owner matches a listed subject",
    "ownership_threshold": "listed owners together hold at least the ownership threshold",
}


def _hash(obj) -> str:
    return hashlib.sha256(json.dumps(obj, sort_keys=True, ensure_ascii=False, default=str).encode()).hexdigest()[:16]


def _snippet(scored: Scored) -> str:
    """The record line that holds the matched name, copied verbatim."""
    for line in scored.entry.record.text.splitlines():
        if line.split(": ", 1)[-1] == scored.matched_name:
            return line
    return scored.entry.record.text.splitlines()[0]


class Builder:
    """Collects flags and findings while the steps run."""

    def __init__(self):
        self.flags: list[RiskFlag] = []
        self.findings: list[Finding] = []

    def flag(self, flag: str, link: str | None = None, /, **fields) -> None:
        new = flags.make(flag, link, **fields)
        if not any(f.flag == new.flag and f.description == new.description for f in self.flags):
            self.flags.append(new)

    def has(self, name: str) -> bool:
        return any(f.flag == name for f in self.flags)


def _legal_form(world: World, name: str) -> bool:
    """The name holds a legal form (UAB, SIA, LLC), so it names a company whatever type was entered.

    Single letters are left out: an initial can share its spelling with a legal-form abbreviation.
    """
    removed = set(world.norm.words(name, "person")) - set(world.norm.words(name, "company"))
    return any(len(w) > 1 for w in removed)


def text_flags(field: str, text: str) -> list[tuple[str, dict]]:
    """Flags a name earns from how it is written, before any matching."""
    found = []
    if what := unusual(text):
        found.append(("unusual_characters", {"field": field, "what": " and ".join(what)}))
    if (words := len(fold(text).split())) > LONG_NAME_WORDS:
        found.append(("long_name", {"field": field, "words": words}))
    return found


def _resolve(s: Supplier, world: World, b: Builder, stale: dict) -> RegisterEntity | None:
    """Step 2: find the supplier in its country's register. Persons are not in the company registers."""
    if s.entity_type == "person":
        return None
    if s.country not in world.cfg.sources.registers:
        b.flag("register_not_covered", country=s.country)
        return None
    register = world.registers.get(s.country)
    if register is None or s.country in stale:
        b.flag("register_unavailable", country=s.country)
        if not s.registration_number:
            b.flag("name_only", reason="No registration number and no usable register.")
            b.flag("request_information", ask="Ask the supplier for its registration number.")
        return None

    if s.registration_number:
        entity = register.entity(norm_id(s.registration_number))
        if entity is None:
            b.flag("not_in_register", code=s.registration_number, country=s.country)
            b.flag("request_information", ask="Ask the supplier to confirm its registration number.")
        return entity

    key = " ".join(sorted(world.norm.words(s.name, "company")))
    codes = world.lookups[s.country].codes(key) if key else []
    if len(codes) == 1:
        entity = register.entity(codes[0])
        b.flag("resolved_by_name", entity.link, code=entity.code)
        return entity
    b.flag("name_only", reason=f"No registration number, and the register has {len(codes)} active entities with this name.")
    b.flag("request_information", ask="Ask the supplier for its registration number.")
    return None


def _parties(s: Supplier, entity: RegisterEntity | None, world: World, b: Builder, trigger: str) -> list[Party]:
    """Step 2: owners, directors and beneficial owners from the register and the declaration."""
    cfg = world.cfg
    if not cfg.parties.enabled or trigger not in cfg.parties.triggers:
        b.flag("parties_not_screened", trigger=trigger)
        return []
    registered = world.registers[s.country].parties(entity.code) if entity else []
    declared = [Party(source="declared", **p.model_dump()) for p in s.declared_parties]

    key = lambda p: " ".join(sorted(world.norm.words(p.name, p.entity_type)))  # noqa: E731
    reg_owners = {key(p) for p in registered if p.role in ("owner", "beneficial_owner")}
    dec_owners = {key(p) for p in declared if p.role in ("owner", "beneficial_owner")}
    if reg_owners and dec_owners and not dec_owners <= reg_owners:
        b.flag("owner_conflict")
    known = {(key(p), p.role) for p in registered}
    parties = [p for p in registered + [p for p in declared if (key(p), p.role) not in known] if p.role in cfg.parties.roles]

    if s.entity_type == "company" and not any(p.role in ("owner", "beneficial_owner") for p in parties):
        b.flag("owners_not_verified", entity.link if entity else None)
        if entity and entity.foreign_participants:
            b.flag("owners_not_verified_foreign", entity.link, count=entity.foreign_participants)
    own, opaque = cfg.ownership, 0.0
    for p in parties:
        if p.role == "owner" and p.entity_type == "company" and p.country not in BALTIC:
            b.flag("chain_unresolved", owner=p.name)
            if p.country in own.high_risk_countries:
                b.flag("chain_unresolved_high_risk", owner=p.name, country=p.country)
            elif p.country not in own.low_risk_owner_countries:
                # Owners whose own owners are unknown add up; an unknown share counts as the whole company.
                opaque += 100.0 if p.share_pct is None else p.share_pct
    if opaque >= own.near_threshold_pct:
        b.flag("chain_unresolved_material", share=round(min(opaque, 100.0), 1))
    return parties


def _checks(s: Supplier, entity, parties: list[Party], b: Builder) -> Checks:
    def state(roles):
        sources = {p.source for p in parties if p.role in roles}
        if "register" in sources:
            return "done"
        if "declared" in sources:
            return "declared"
        return "not_available"

    name = "partial" if b.has("source_stale") else "done"
    if b.has("parties_not_screened"):
        return Checks(name=name, owners="skipped", directors="skipped")
    if s.entity_type == "person" and not parties:
        return Checks(name=name, owners="done", directors="done")
    return Checks(name=name, owners=state({"owner", "beneficial_owner"}), directors=state({"director"}))


def _advice(s: Supplier, findings: list[Finding], status: str, parties: list[Party], world: World, client, previous, fingerprint) -> ModelAdvice:
    """Step 5: advice only for a review caused by an uncertain match."""
    llm = world.cfg.llm
    uncertain = [f for f in findings if f.rule == "score_band"]
    if status != "review" or not uncertain:
        return ModelAdvice(given=False, reason="not_needed")
    if previous and previous.fingerprint == fingerprint and previous.model_advice.given:
        return previous.model_advice.model_copy(update={"reason": f"reused:{previous.decision_id}"})

    # One subject per call: the supplier first, else the first uncertain party.
    subject_key = "supplier" if any(f.subject == "supplier" for f in uncertain) else uncertain[0].subject
    # A subject counts as a person when it was entered as one or when any candidate it matches is a person,
    # so a person entered as a company still stays in-house.
    is_person = (s.entity_type == "person" if subject_key == "supplier" else any(
        f"{p.role}:{p.name}" == subject_key and p.entity_type == "person" for p in parties
    )) or any(f.scored.entry.record.entity_type == "person" for f in uncertain if f.subject == subject_key)
    if is_person and not llm.send_natural_persons:
        return ModelAdvice(given=False, reason="natural_person_withheld", model=llm.model, prompt_version=llm.prompt_version)

    entries, seen = [], set()
    for f in sorted((f for f in uncertain if f.subject == subject_key), key=lambda f: -f.scored.score):
        if f.scored.entry.record.record_id not in seen:
            seen.add(f.scored.entry.record.record_id)
            entries.append(f.scored.entry)
    entries = entries[: llm.candidates_per_call]
    if subject_key == "supplier":
        subject = {"role": "supplier", "name": s.name, "country": s.country, "entity_type": s.entity_type,
                   "registration_number": s.registration_number, "address": s.address, "birth_date": s.birth_date}
    else:
        p = next(p for p in parties if f"{p.role}:{p.name}" == subject_key)
        subject = {"role": p.role, "name": p.name, "entity_type": p.entity_type, "country": p.country, "birth_date": p.birth_date,
                   "registration_number": p.registration_number, "of_supplier": s.name}
    return advisor.advise(subject, entries, llm, client)


def _screen_supplier(s: Supplier, entity: RegisterEntity | None, names: list[str], world: World, b: Builder) -> None:
    """Steps 3 and 4 for the supplier. Search every name it goes by, keep the best score per list record, apply the rules."""
    ids = [s.registration_number, s.vat_number, entity.code if entity else None]
    types = [s.entity_type] + (["company"] if s.entity_type == "person" and _legal_form(world, s.name) else [])
    supplier_findings = []
    for et in types:
        best: dict[str, Scored] = {}
        for n in names:
            q = make_query(world.norm, n, et, country=s.country, birth_date=s.birth_date, identifiers=[i for i in ids if i])
            for sc in world.index.search(q):
                rid = sc.entry.record.record_id
                if rid not in best or sc.score > best[rid].score:
                    best[rid] = sc
        supplier_findings += subject_findings("supplier", et, list(best.values()), world.cfg)
    b.findings += supplier_findings
    if ambiguous(supplier_findings) and not (s.birth_date if s.entity_type == "person" else s.registration_number):
        b.flag("request_information", ask="Several listed subjects match and nothing separates them; ask for a birth date or registration number.")


def _screen_parties(parties: list[Party], world: World, b: Builder) -> None:
    """Steps 3 and 4 for owners, directors and beneficial owners, then the ownership rule."""
    party_results = []
    for p in parties:
        # A declared person whose name holds a legal form is a company too; other type mistakes lower a
        # strong match by one step (rules.classify) instead of hiding it.
        types = [p.entity_type] + (["company"] if p.source == "declared" and p.entity_type == "person" and _legal_form(world, p.name) else [])
        found = []
        for et in types:
            q = make_query(world.norm, p.name, et, country=p.country, birth_date=p.birth_date, identifiers=[p.registration_number] if p.registration_number else [])
            found += subject_findings(f"{p.role}:{p.name}", et, world.index.search(q), world.cfg)
        party_results.append(PartyResult(p, found))
    owner_findings, owner_flags = ownership_findings(party_results, world.cfg)
    b.findings += owner_findings
    for name in owner_flags:
        b.flag(name, ask="A listed owner's share is unknown; ask for the ownership structure.")


def _record(findings: list[Finding], s: Supplier) -> tuple[list[Match], list[Evidence]]:
    """Matches for the record, one per subject, list record and rule, best score first, and one evidence line per list record."""
    matches, evidence, seen = [], [], set()
    for f in sorted(findings, key=lambda f: -(f.scored.score if f.scored else 0)):
        if not f.scored or (f.subject, f.scored.entry.record.record_id, f.rule) in seen:
            continue
        seen.add((f.subject, f.scored.entry.record.record_id, f.rule))
        rec = f.scored.entry.record
        matches.append(Match(
            entity_id=rec.record_id, matched_name=f.scored.matched_name, list=rec.source, programme=rec.programme or rec.reference,
            tier=f.scored.entry.tier, matched_fields=f.scored.fields, match_confidence=f.scored.score,
            breakdown=f.scored.breakdown, rule=f.rule, subject=f.subject,
            query_name=s.name if f.subject == "supplier" else f.subject.split(":", 1)[1],
        ))
        if not any(e.record_id == rec.record_id for e in evidence):
            evidence.append(Evidence(record_id=rec.record_id, link=rec.link, snippet=_snippet(f.scored)))
    return matches, evidence


def _rationale(status: str, findings: list[Finding], risk_flags: list[RiskFlag], checks: Checks, lists: list[str]) -> str:
    top = sorted(findings, key=lambda f: (-{"likely_hit": 2, "review": 1}[f.status], -(f.scored.score if f.scored else 0)))
    sentences = []
    if top:
        f = top[0]
        who = "The supplier" if f.subject == "supplier" else f"Party {f.subject.split(':', 1)[1]} ({f.subject.split(':', 1)[0]})"
        if f.scored:
            rec = f.scored.entry.record
            sentences.append(f"{who} matches {f.scored.matched_name!r} on {rec.source} because {RULE_TEXT[f.rule]} (confidence {f.scored.score:.2f}).")
        else:
            sentences.append(f"{who}: {RULE_TEXT[f.rule]}.")
        if len(top) > 1:
            sentences.append(f"{len(top) - 1} further candidate finding(s) are listed in matches.")
    else:
        sentences.append(f"No entry on the {len(lists)} sanctions lists came close enough to need review.")
    forcing = [f.flag for f in risk_flags if flags.lowest_status(f.flag)]
    if forcing:
        sentences.append(f"Data flags that require review: {', '.join(sorted(set(forcing)))}.")
    return " ".join(sentences[:3])


def screen(s: Supplier, world: World, *, trigger: str, now: datetime, client=None, previous: Decision | None = None) -> Decision:
    cfg, norm, b = world.cfg, world.norm, Builder()

    # Step 1: fresh binding sources are a precondition for `clear`.
    stale = world.stale_sources(now)
    for name, reason in stale.items():
        src = cfg.sources.lists.get(name)
        if src and src.tier == "binding":
            b.flag("source_stale", source=name, reason=reason)
    for name in cfg.sources.skipped:
        b.flag("list_skipped", source=name)

    # Step 1: names that read differently from how they compare.
    entered = [("supplier name", s.name, s.entity_type)] + [(f"{p.role} name {i + 1}", p.name, p.entity_type) for i, p in enumerate(s.declared_parties)]
    for field, text, entity_type in entered:
        for flag, fields in text_flags(field, text):
            b.flag(flag, **fields)
        if entity_type == "person" and _legal_form(world, text):
            b.flag("type_conflict", field=field)

    # Step 2: register and parties.
    entity = _resolve(s, world, b, stale)
    if entity is not None:
        if entity.status != "active":
            b.flag("register_status", entity.link, status=entity.status_text or entity.status)
        sim = world.index.name_similarity(norm.name(s.name, "company"), norm.name(entity.name, "company"), "company")[0]
        if sim < cfg.matching.name_mismatch_min:
            b.flag("name_mismatch", entity.link, register_name=entity.name, similarity=sim)
    parties = _parties(s, entity, world, b, trigger)

    # Steps 3 and 4: candidates, scores, rules.
    names = [s.name] + ([entity.name] if entity and norm.name(entity.name, s.entity_type).key != norm.name(s.name, s.entity_type).key else [])
    _screen_supplier(s, entity, names, world, b)

    _screen_parties(parties, world, b)

    if entity is not None:
        for link in world.registers[s.country].sanction_links(entity.code):
            b.flag("register_sanctions_link", link.link, country=s.country, role=link.role, party=link.party_name,
                   list_name=link.list_name, programme=f" ({link.programme})" if link.programme else "")
    for f in b.findings:
        if f.rule == "watch_match":
            b.flag("watch_list_match", f.scored.entry.record.link, subject=f.subject, matched=f.scored.matched_name, source=f.scored.entry.record.source)

    status = highest([f.status for f in b.findings] + [flags.lowest_status(f.flag) for f in b.flags if flags.lowest_status(f.flag)])

    # Step 7 (record), with step 5 in the middle because advice reuse needs the fingerprint.
    matches, evidence = _record(b.findings, s)

    # Empty fields stay out of the hash, so a new optional field leaves every fingerprint as it was.
    supplier_hash = _hash({"input": s.model_dump(exclude={"submitted_by"}, exclude_none=True),
                           "register": entity.model_dump(exclude_none=True) if entity else None,
                           "parties": [p.model_dump(exclude_none=True) for p in parties]})
    fingerprint = _hash({"supplier": supplier_hash, "status": status, "flags": sorted({f.flag for f in b.flags}),
                         "matches": sorted({(m.entity_id, m.rule, m.subject) for m in matches}),
                         "records": sorted({f.scored.entry.hash for f in b.findings if f.scored})})
    advice = _advice(s, b.findings, status, parties, world, client, previous, fingerprint)

    checks = _checks(s, entity, parties, b)
    action = "request_information" if status == "review" and b.has("request_information") else ACTIONS[status]
    decision = Decision(
        decision_id=_decision_id(now),
        decided_at=iso(now),
        trigger=trigger,
        supplier=SupplierView(input=s, normalised_names=[norm.name(n, s.entity_type).key for n in names], register_record=entity, record_hash=supplier_hash),
        status=status,
        matches=matches,
        evidence=evidence,
        ownership=parties,
        risk_flags=b.flags,
        checks=checks,
        recommended_action=action,
        rationale=_rationale(status, b.findings, b.flags, checks, list(cfg.sources.lists)),
        model_advice=advice,
        fingerprint=fingerprint,
        audit=Audit(snapshots=world.snapshots, config_hash=world.loaded.hash, matcher=MATCHER_VERSION,
                    model=advice.model if advice.given else None, prompt=advice.prompt_version if advice.given else None),
    )
    return Decision.model_validate(decision.model_dump())


def _decision_id(now: datetime) -> str:
    return f"dec-{now.strftime('%Y%m%dT%H%M%SZ')}-{secrets.token_hex(4)}"


def screen_safe(s: Supplier, world: World, *, trigger: str, now: datetime, client=None, previous=None) -> Decision:
    """Any error gives `review` with flag `error`. Nothing fails open."""
    try:
        return screen(s, world, trigger=trigger, now=now, client=client, previous=previous)
    except Exception as exc:
        flag = flags.make("error", error=f"{type(exc).__name__}: {exc}")
        return Decision(
            decision_id=_decision_id(now),
            decided_at=iso(now), trigger=trigger,
            supplier=SupplierView(input=s, normalised_names=[], register_record=None, record_hash=_hash(s.model_dump())),
            status="review", matches=[], evidence=[], ownership=[], risk_flags=[flag],
            checks=Checks(name="not_available", owners="not_available", directors="not_available"),
            recommended_action="hold_for_review", rationale="Screening failed, so the supplier is held for review. " + flag.description,
            # Each error decision gets its own fingerprint, so no earlier false_positive carries onto it.
            model_advice=ModelAdvice(given=False, reason="not_needed"), fingerprint=_hash(["error", s.model_dump(), iso(now), flag.description]),
            audit=Audit(snapshots=world.snapshots, config_hash=world.loaded.hash, matcher=MATCHER_VERSION, model=None, prompt=None),
        )
