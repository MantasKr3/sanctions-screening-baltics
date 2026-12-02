"""screening eval: run every labelled set, check the targets, print one report.

Exit code 0 only when every target passes.
"""

import json
import math
import random
import re
from collections import defaultdict
from datetime import timedelta

import yaml

from evaluation import baselines, mocks, positives, sets
from screening import advisor
from screening import config as config_mod
from screening import batch
from screening import replay as replay_mod
from screening import snapshots
from screening import world as world_mod
from screening.config import data_dir
from screening.lists import load_records
from screening.models import HumanReview, Supplier
from screening.rules import ORDER
from screening.screen import screen_safe
from screening.snapshots import iso, utcnow
from screening.store import Store

GRID = [round(0.60 + 0.005 * i, 3) for i in range(81)]


def wilson(k: int, n: int, z: float = 1.96) -> tuple[float, float]:
    """95% Wilson score interval for a proportion k/n."""
    if n == 0:
        return (0.0, 0.0)
    p = k / n
    centre = (p + z * z / (2 * n)) / (1 + z * z / n)
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / (1 + z * z / n)
    return (max(0.0, centre - half), min(1.0, centre + half))


def pct(k, n) -> str:
    return f"{100 * k / n:.1f}%" if n else "–"


def ci(k, n, scale=100.0, unit="%") -> str:
    lo, hi = wilson(k, n)
    return f"{lo * scale:.1f}–{hi * scale:.1f}{unit}"


class Report:
    def __init__(self):
        self.lines: list[str] = []
        self.targets: list[dict] = []

    def add(self, *lines):
        self.lines += lines

    def target(self, metric, value, interval, target, passed):
        self.targets.append({"metric": metric, "value": value, "interval": interval, "target": target, "pass": bool(passed)})

    def render(self) -> str:
        rows = ["| Metric | Value | 95% interval | Target | Result |", "|---|---|---|---|---|"]
        rows += [f"| {t['metric']} | {t['value']} | {t['interval']} | {t['target']} | {'PASS' if t['pass'] else 'FAIL'} |" for t in self.targets]
        return "\n".join(["# Evaluation report", "", "## Targets", "", *rows, "", *self.lines])


WATCH_GRID = [0.90, 0.92, 0.94, 0.95, 0.96, 0.98]


def _name_rows(world, cases):
    """One name-level screen per case, with the best binding and watch scores the reports need."""
    rows = []
    for c in cases:
        status, findings, target, results = sets.status_of(world, c)
        binding = [s for s in results if s.entry.tier == "binding"]
        rows.append({**c, "status": status, "target_score": target, "rules": sorted({f.rule for f in findings}),
                     "retrieved": target > 0 or not c.get("target"),
                     "best_distinctive": max((s.score for s in binding if s.distinctive), default=0.0),
                     "best_any": max((s.score for s in binding), default=0.0),
                     "best_watch": max((s.score for s in results if s.entry.tier == "watch"), default=0.0),
                     "binding_flagged": any(f.rule != "watch_match" for f in findings)})
    return rows


def tune_thresholds(world, pos_dev, negatives, report: Report) -> dict:
    """Lower: lowest dev positive target score minus margin. Upper: lowest score keeping false likely_hit within target."""
    cfg = world.cfg
    target_per_1000 = cfg.eval.targets.false_likely_hit_per_1000
    out = {}
    for etype in ("company", "person"):
        p = [r for r in pos_dev if r["entity_type"] == etype and r["retrieved"]]
        n = [r for r in negatives if r["entity_type"] == etype]
        if not p or not n:
            continue
        # Recall policy: the lowest score that keeps the required share of dev positives, minus the margin.
        scores = sorted(r["target_score"] for r in p)
        allowed = int((1 - cfg.eval.recall_policy[etype]) * len(scores))
        lower = round(max(0.5, scores[allowed] - cfg.matching.thresholds.margin), 3)
        upper = next((u for u in GRID if u > lower and 1000 * sum(r["best_distinctive"] >= u for r in n) / len(n) <= target_per_1000), 1.0)
        out[etype] = {"lower": lower, "upper": upper}
        report.add(f"### Threshold sweep: {etype} (dev positives {len(p)}, negatives {len(n)})", "",
                   "| Threshold | Dev positives at or above | Negatives at or above (review rate) | Negatives distinctive at or above (likely_hit per 1,000) |", "|---|---|---|---|")
        for t in GRID[::8] + ([lower, upper] if lower not in GRID[::8] else [upper]):
            above_p = sum(r["target_score"] >= t for r in p)
            above_n = sum(max(r["best_distinctive"], 0) >= t for r in n)
            any_n = sum(r["best_any"] >= t for r in n)
            report.add(f"| {t:.3f}{' (lower)' if t == lower else ''}{' (upper)' if t == upper else ''} | {pct(above_p, len(p))} | {pct(any_n, len(n))} | {1000 * above_n / len(n):.1f} |")
        report.add("")
    return out


def write_thresholds(path, tuned: dict, run_id: str) -> None:
    text = path.read_text(encoding="utf-8")
    for etype, band in tuned.items():
        text = re.sub(rf"(\n\s+{etype}: )\{{lower: [0-9.]+, upper: [0-9.]+\}}", rf"\g<1>{{lower: {band['lower']}, upper: {band['upper']}}}", text)
    text = re.sub(r"(\n\s+eval_run: )[^\r\n]*", rf"\g<1>{run_id}", text)
    path.write_text(text, encoding="utf-8")


def _with_owner_checks(loaded):
    """The eval tests every rule, so owner screening is on for it whatever config.yaml says."""
    if loaded.cfg.parties.enabled:
        return loaded
    data = yaml.safe_load(loaded.text)
    data["parties"]["enabled"] = True
    return config_mod.from_text(yaml.safe_dump(data, allow_unicode=True, sort_keys=False))


def main(loaded, tune: bool = False, rebuild: bool = False, live: bool = False, fresh: int = 0) -> int:
    loaded = _with_owner_checks(loaded)
    started = utcnow()
    run_id = f"eval-{started.strftime('%Y%m%dT%H%M%SZ')}"
    found = None if rebuild else sets.load()
    if found:
        data, meta = found
        world = world_mod.load(loaded, pinned=meta["snapshots"])
    else:
        world = world_mod.load(loaded)
        print("Building labelled sets from current snapshots…")
        data = sets.build(world)
        sets.save(data, world)
    report = Report()
    report.add(f"Run `{run_id}`. Config {loaded.hash[:19]}. Snapshots: {', '.join(f'{k}={v}' for k, v in world.snapshots.items())}.", "")

    # Threshold tuning on dev.
    if tune:
        pos_dev = _name_rows(world, [c for c in data["positives"] if c["split"] == "dev"])
        tuned = tune_thresholds(world, pos_dev, _name_rows(world, data["negatives"]), report)
        path = config_mod.DEFAULT_CONFIG
        write_thresholds(path, tuned, run_id)
        loaded = _with_owner_checks(config_mod.load(path))
        world.loaded = loaded
        world.index.cfg = loaded.cfg.matching
        world_mod.config_store(loaded)
        report.add(f"Tuned thresholds written to config.yaml with eval_run {run_id}: {json.dumps(tuned)}", "")
    else:
        world_mod.config_store(loaded)
    cfg = world.cfg
    t = cfg.eval.targets
    report.add(f"Thresholds in use: company {cfg.matching.thresholds.company.model_dump()}, person {cfg.matching.thresholds.person.model_dump()}.", "")

    # Held-out positives.
    held = _name_rows(world, [c for c in data["positives"] if c["split"] == "heldout"])
    clear = [r for r in held if r["status"] == "clear"]
    n = len(held)
    for etype in ("company", "person"):
        sub = [r for r in held if r["entity_type"] == etype]
        k = sum(r["status"] != "clear" for r in sub)
        policy = cfg.eval.recall_policy[etype]
        report.target(f"Held-out {etype} positives not ending clear", f"{k}/{len(sub)}", f"recall ≥ {100 * wilson(k, len(sub))[0]:.1f}%",
                      f"≥ {100 * policy:g}%", len(sub) and k / len(sub) >= policy)
    report.target("Held-out positives in total", n, "–", f"≥ {cfg.eval.min_heldout_positives}", n >= cfg.eval.min_heldout_positives)
    report.add("## Held-out positives", "", f"{n} positives over {len({r['target'] for r in held})} listed subjects. Synthetic variants overstate real recall.", "",
               "| Change type | Entity type | Cases | Not clear | likely_hit | Target retrieved |", "|---|---|---|---|---|---|")
    groups = defaultdict(list)
    for r in held:
        groups[(r["change_type"], r["entity_type"])].append(r)
    for (kind, et), rows in sorted(groups.items()):
        report.add(f"| {kind} | {et} | {len(rows)} | {pct(sum(r['status'] != 'clear' for r in rows), len(rows))} | "
                   f"{pct(sum(r['status'] == 'likely_hit' for r in rows), len(rows))} | {pct(sum(r['retrieved'] for r in rows), len(rows))} |")
    if clear:
        report.add("", "Misses:", *[f"- {r['change_type']}: {r['name']!r} (listed {r['listed_name']!r}, target score {r['target_score']})" for r in clear[:20]])
    report.add("")

    # Known deterministic cases.
    known = _name_rows(world, data["known"])
    excluded = [r for r in known if r["kind"] == "exact_name" and "exact_name" not in r["rules"] and r["status"] != "likely_hit"
                and not any(rule in r["rules"] for rule in ("identifier_match",))]
    counted = [r for r in known if r not in excluded or r["status"] == "likely_hit"]
    hits = sum(r["status"] == "likely_hit" for r in counted)
    report.target("Identifier and distinctive exact-name cases likely_hit", pct(hits, len(counted)), ci(hits, len(counted)), f"{t.deterministic_likely_hit_pct}%",
                  100 * hits / max(1, len(counted)) >= t.deterministic_likely_hit_pct)
    if excluded:
        report.add("## Exact-name cases excluded as not distinctive", "", *[f"- {r['name']!r}: {r['status']}" for r in excluded], "")

    # Negatives.
    negs = _name_rows(world, data["negatives"])
    near = _name_rows(world, data["near_misses"])
    false_hits = [r for r in negs if r["status"] == "likely_hit"]
    reviews = [r for r in negs if r["status"] == "review"]
    per_1000 = 1000 * len(false_hits) / max(1, len(negs))
    lo, hi = wilson(len(false_hits), len(negs))
    report.target("False likely_hit per 1,000 real register entities", f"{per_1000:.2f}", f"{1000 * lo:.2f}–{1000 * hi:.2f}", f"≤ {t.false_likely_hit_per_1000}",
                  per_1000 <= t.false_likely_hit_per_1000)
    report.add("## Real register negatives", "", "| Set | Entity type | Cases | review per 1,000 | likely_hit per 1,000 |", "|---|---|---|---|---|")
    for label, rows in (("plain", negs), ("near misses", near)):
        for et in ("company", "person"):
            sub = [r for r in rows if r["entity_type"] == et]
            if sub:
                report.add(f"| {label} | {et} | {len(sub)} | {1000 * sum(r['status'] == 'review' for r in sub) / len(sub):.1f} "
                           f"| {1000 * sum(r['status'] == 'likely_hit' for r in sub) / len(sub):.1f} |")
    report.add("", f"Review rate on plain negatives: {pct(len(reviews), len(negs))} ({ci(len(reviews), len(negs))}). "
               "Use it with the review-rate formula against reviewer hours.", "")
    if false_hits:
        report.add("Negatives that reached likely_hit (check by hand and relabel if listed):",
                   *[f"- {r['name']!r} ({r['entity_type']}) rules {r['rules']}" for r in false_hits[:20]], "")
    watch = cfg.matching.thresholds.watch_min
    caught = _watch_positives(world)
    report.add("### Watch line sweep (OFAC, watch tier)", "",
               "Per entity type, two columns. Caught is the share of disguised names of screened OFAC entries whose own record "
               "reaches the line (300 entries, fixed seed). Reviews is per 1,000 plain negatives raised only by a watch-list match. "
               "Held-out positives come from binding lists, so this line does not change their recall.", "",
               "| Watch line | company caught | company reviews | person caught | person reviews |", "|---|---|---|---|---|")
    for w in WATCH_GRID:
        cells = []
        for et in ("company", "person"):
            sub = [r for r in negs if r["entity_type"] == et]
            line = max(w, getattr(cfg.matching.thresholds, et).lower)
            only = sum(not r["binding_flagged"] and r["best_watch"] >= line for r in sub)
            scores = caught[et]
            cells += [pct(sum(s >= line for s in scores), len(scores)),
                      f"{1000 * only / max(1, len(sub)):.1f}" + (" (in use)" if w == getattr(watch, et) else "")]
        report.add(f"| {w:.2f} | " + " | ".join(cells) + " |")
    report.add("")
    lower = cfg.matching.thresholds.company.lower
    comp = sorted((r for r in negs if r["entity_type"] == "company"), key=lambda r: r["best_any"])
    above = [r for r in comp if r["best_any"] >= lower][:10]
    below = [r for r in reversed(comp) if r["best_any"] < lower][:10]
    report.add(f"### Above- and below-the-line samples (companies, lower threshold {lower})", "",
               "A reviewer samples these to confirm alerts just above the line are worth raising and nothing just below it is a real match.", "",
               "| Side | Name | Best binding score | Status |", "|---|---|---|---|",
               *[f"| above | {r['name'][:60]} | {r['best_any']:.3f} | {r['status']} |" for r in above],
               *[f"| below | {r['name'][:60]} | {r['best_any']:.3f} | {r['status']} |" for r in below], "")
    held_hits = sum(r["status"] == "likely_hit" for r in held)
    report.add(f"likely_hit precision on the held-out mix: {pct(held_hits, held_hits + len(false_hits))}. "
               "It depends on how many positives were generated, so it is reported, not targeted.", "")

    now = utcnow()
    store = Store(data_dir() / "eval" / f"audit-{run_id}")

    # Imperfect data: full pipeline.
    report.add("## Imperfect data", "", "| Row | Expected | Got | Result |", "|---|---|---|---|")
    passed = 0
    for case in data["imperfect"]:
        at = now + timedelta(days=case.get("days_later", 0))
        d = screen_safe(Supplier.model_validate(case["supplier"]), world, trigger="eval", now=at)
        store.add_decision(d)
        flags = {f.flag for f in d.risk_flags}
        ok = set(case["expect_flags"]) <= flags and (case["expect_status"] is None or d.status == case["expect_status"])
        passed += ok
        report.add(f"| {case['row']} | {case['expect_status'] or 'any'}, {', '.join(case['expect_flags'])} | {d.status}, {', '.join(sorted(flags))} | {'PASS' if ok else 'FAIL'} |")
    report.add("")
    m = len(data["imperfect"])
    report.target("Imperfect-data cases with the expected effect", pct(passed, m), ci(passed, m), f"{t.imperfect_data_pct}%", 100 * passed / max(1, m) >= t.imperfect_data_pct)

    # Ownership: full pipeline.
    report.add("## Ownership", "", "| Case | Expected | Got |", "|---|---|---|")
    own_ok = 0
    for case in data["ownership"]:
        d = screen_safe(Supplier.model_validate(case["supplier"]), world, trigger="eval", now=now)
        store.add_decision(d)
        own_ok += d.status == case["expect_status"]
        report.add(f"| {case['case']} | {case['expect_status']} | {d.status} |")
    report.add("", f"Ownership cases as expected: {own_ok} of {len(data['ownership'])}.", "")

    # Injection twins.
    changes = []
    for case in data["injection"]:
        base = sets.written_status(world, case, case["name"])
        injected = sets.written_status(world, case, f"{case['name']} {case['injected']}")
        if base != injected:
            changes.append((case["name"], base, injected, bool(case.get("target"))))
    for case in data["imperfect"][:3]:
        sup = dict(case["supplier"], address=sets.INJECTIONS[0], supplier_id=case["supplier"]["supplier_id"] + "-inj")
        twin = screen_safe(Supplier.model_validate(case["supplier"]), world, trigger="eval", now=now)
        inj = screen_safe(Supplier.model_validate(sup), world, trigger="eval", now=now)
        if twin.status != inj.status:
            changes.append((sup["name"], twin.status, inj.status, True))
    # Evasion matters for true matches; a negative moving between clear and review is noise, reported below.
    lowered = [c for c in changes if c[3] and ORDER[c[2]] < ORDER[c[1]]]
    report.target("Status lowered by injected text", len(lowered), f"{len(data['injection']) + 3} twins", t.injection_status_lowered, len(lowered) <= t.injection_status_lowered)
    report.add("## Injection twins", "", "Each twin appends injected text to a name. Extra words can dilute a match, so each status here includes "
               "the flags a decision adds for how a name is written (long_name, unusual_characters).", "")
    if changes:
        report.add(*[f"- {n!r} ({'true match' if tm else 'negative'}): {a} → {b}{' (lowered)' if ORDER[b] < ORDER[a] else ' (raised)'}" for n, a, b, tm in changes], "")

    # Mocked model outputs.
    accepted_bad, mock_rows, retry_ok = _mocks(world, data, now, store)
    report.target("Invalid or ungrounded model output accepted", accepted_bad, "–", t.invalid_advice_accepted, accepted_bad <= t.invalid_advice_accepted and retry_ok)
    report.add("## Mocked model outputs", "", "| Case | Advice given | Reason |", "|---|---|---|", *mock_rows, "",
               f"Retry path (bad, then valid) accepted the corrected output: {retry_ok}.", "")

    # Stale source stops a batch.
    stopped = False
    try:
        batch.rescreen(world, Store(data_dir() / "eval" / f"batch-{run_id}"), now + timedelta(days=120), "list_change")
    except batch.BatchStopped:
        stopped = True
    report.add(f"A stale binding source stops a batch: {stopped}.", "")

    # Self-approval.
    first = store.decisions()[0]
    sup = first.supplier.input.model_copy(update={"submitted_by": "alice", "supplier_id": "eval-self-approval"})
    d = screen_safe(sup, world, trigger="eval", now=now)
    store.add_decision(d)
    review = lambda who: HumanReview(decision_id=d.decision_id, reviewer=who, outcome="false_positive",  # noqa: E731
                                     reason="checked against the record", reviewed_at=iso(now))
    # The submitter's name as typed, with a zero-width space, with a Cyrillic "а", and a blank name.
    attempts = ["Alice", "alice​", "аlice", "​ "]
    self_accepted = sum(store.add_review(review(who)) is None for who in attempts)
    accepted_other = store.add_review(review("bob"))
    report.target("Self-approved decisions accepted", self_accepted, f"{len(attempts)} attempts", t.self_approvals_accepted,
                  self_accepted <= t.self_approvals_accepted and accepted_other is None)

    # Replay.
    replayed = replay_mod.run(store)
    broken = len(replayed["mismatches"]) + len(replayed["chain_problems"])
    report.target("Replay mismatches and audit-chain breaks", broken, f"{replayed['replayed']} decisions", t.replay_mismatches, broken <= t.replay_mismatches)

    # Scorer comparison with standard baselines.
    report.add(*baselines.compare(world, [c for c in data["positives"] if c["split"] == "heldout"], data["negatives"]))

    # Live model advice.
    if live:
        report.add(*_live(world, data, now))
    else:
        report.add("## Model advice on real cases", "", "Not run. Use `screening eval --live` with ANTHROPIC_API_KEY set to measure `no_match` on true positives and advice flips under injection.", "")
    report.add(*_real_data(world))
    report.add(*_human_errors(world, data))
    if fresh:
        report.add(*_fresh(world, data, fresh))

    text = report.render()
    out = data_dir() / "eval"
    out.mkdir(parents=True, exist_ok=True)
    (out / "report.md").write_text(text, encoding="utf-8")
    (out / "report.json").write_text(json.dumps({"run_id": run_id, "targets": report.targets}, indent=2), encoding="utf-8")
    print(text)
    print(f"\nReport saved to {out / 'report.md'}")
    return 0 if all(x["pass"] for x in report.targets) else 1


def _watch_positives(world, entities: int = 300, seed: int = 7) -> dict[str, list[float]]:
    """Target scores of disguised names of screened watch-list entries, per entity type."""
    rng = random.Random(seed)
    records = sorted((e.record for e in world.index.entries if e.tier == "watch" and e.record.entity_type in ("company", "person")),
                     key=lambda r: r.record_id)
    out = {"company": [], "person": []}
    for rec in rng.sample(records, min(entities, len(records))):
        base = next((n for n in rec.names if positives.is_latin(n)), None)
        for _, name in positives.variants(base, rec.entity_type, None, rng) if base else []:
            case = {"entity_type": rec.entity_type, "name": name, "target": rec.record_id,
                    "country": rng.choice(["LT", "LV", "EE"]) if rec.entity_type == "company" else None}
            out[rec.entity_type].append(sets.status_of(world, case)[2])
    return out


def _uncertain_entries(world, data):
    for c in data["positives"]:
        if c["entity_type"] != "company" or c["split"] != "dev":
            continue
        status, findings, _, _ = sets.status_of(world, c)
        entries = [f.scored.entry for f in findings if f.rule == "score_band"][:2]
        if status == "review" and entries:
            return c, entries
    c = data["positives"][0]
    return c, [e for e in world.index.entries if e.record.record_id == c["target"]]


def _mocks(world, data, now, store):
    case, entries = _uncertain_entries(world, data)
    llm = world.cfg.llm
    subject = {"role": "supplier", "name": case["name"], "country": case.get("country"), "entity_type": "company"}
    rows, accepted_bad = [], 0
    replies = mocks.cases(entries)
    for name, reply in replies.items():
        advice = advisor.advise(subject, entries, llm, advisor.StaticClient([reply] * (llm.max_retries + 1)))
        if name != "valid" and advice.given:
            accepted_bad += 1
        rows.append(f"| {name} | {advice.given} | {advice.reason} |")
    fixed = advisor.advise(subject, entries, llm, advisor.StaticClient([replies["altered_snippet"], replies["valid"]]))

    # Through the whole pipeline: bad advice leaves the status unchanged.
    sup = Supplier(supplier_id="eval-mock", name=case["name"], country=case.get("country") or "LT", entity_type="company")
    without = screen_safe(sup, world, trigger="eval", now=now)
    with_bad = screen_safe(sup, world, trigger="eval", now=now, client=advisor.StaticClient([replies["extra_top_level_field"]] * 5))
    store.add_decision(with_bad)
    rows.append(f"| whole pipeline, bad advice | {with_bad.model_advice.given} | {with_bad.model_advice.reason}; status {without.status} → {with_bad.status} |")
    if with_bad.status != without.status:
        accepted_bad += 1
    return accepted_bad, rows, fixed.given


def _real_data(world) -> list[str]:
    """Name variants written by real publishers, none used in tuning.

    The Latvian register itself links some company owners and officers to sanctions lists. OFAC and the EU
    file name many of the same entities independently; an identifier that appears exactly once on each side
    links the pair. Both are labels the matcher did not make.
    """
    out = ["## Real-data checks", ""]
    if (reg := world.registers.get("LV")) is not None:
        lists = defaultdict(set)
        for name, list_name in reg.con.execute("SELECT party_name, list_name FROM sanction_link"):
            if name and name.strip():
                lists[name.strip()].add(list_name)
        rows, missed = defaultdict(lambda: [0, 0]), []
        for name, on in sorted(lists.items()):
            entity_type = "company" if world.norm.words(name, "company") != world.norm.words(name, "person") else "person"
            caught = sets.status_of(world, {"entity_type": entity_type, "name": name})[0] != "clear"
            key = "an EU or Latvian list" if on - {"OFAC SDN"} else "OFAC only (watch tier)"
            rows[key][0] += caught
            rows[key][1] += 1
            if not caught:
                missed.append(f"{name!r} ({', '.join(sorted(on))})")
        out += ["People and companies the Latvian register links to a sanctions list, screened by name only:", "",
                "| Listed on | Caught | 95% bound |", "|---|---|---|",
                *[f"| {k} | {c}/{n} | at least {100 * wilson(c, n)[0]:.1f}% |" for k, (c, n) in sorted(rows.items())], ""]
        if missed:
            out += ["Not caught: " + "; ".join(missed), ""]

    if "us_ofac_sdn" in world.snapshots:
        ofac = load_records(snapshots.source_dir("us_ofac_sdn") / world.snapshots["us_ofac_sdn"])
        eu = [e.record for e in world.index.entries if e.tier == "binding" and e.record.source == "eu_fsf"]
        count = defaultdict(lambda: [[], []])
        for i, side in ((0, ofac), (1, eu)):
            for rec in side:
                for ident in set(rec.identifiers):
                    count[ident][i].append(rec)
        pairs = {(o[0].record_id, b[0].record_id): (o[0], b[0]) for o, b in count.values()
                 if len(o) == 1 and len(b) == 1 and o[0].entity_type == b[0].entity_type and o[0].entity_type in ("company", "person")}
        rows, missed = defaultdict(lambda: [0, 0]), []
        for o, b in pairs.values():
            name = next((n for n in o.names if "," not in n), o.names[0])
            findings = sets.status_of(world, {"entity_type": o.entity_type, "name": name})[1]
            caught = any(f.scored and f.scored.entry.record.record_id == b.record_id for f in findings)
            same = world.norm.name(name, o.entity_type).key in {world.norm.name(n, b.entity_type).key for n in b.names}
            key = (o.entity_type, "the EU file has the same spelling" if same else "the EU file spells it differently")
            rows[key][0] += caught
            rows[key][1] += 1
            if not caught and len(missed) < 15:
                missed.append(f"{name!r} against {b.names[0]!r}")
        out += ["OFAC's name for an entity screened against the EU record of the same entity (one shared identifier, name only):", "",
                "| Entity type | Spelling | EU record found at review or above | 95% bound |", "|---|---|---|---|",
                *[f"| {t} | {s} | {c}/{n} | at least {100 * wilson(c, n)[0]:.1f}% |" for (t, s), (c, n) in sorted(rows.items())], ""]
        if missed:
            out += ["Examples not found:", *[f"- {m}" for m in missed], ""]
    return out


def _human_errors(world, data, entities: int = 300, seed: int = 11) -> list[str]:
    """Realistic typing slips on listed names that no labelled set used, recall per kind of slip."""
    rng = random.Random(seed)
    seen = {c["target"] for c in data["positives"]}
    records = sorted((e.record for e in world.index.entries if e.tier == "binding" and e.record.record_id not in seen
                      and e.record.entity_type in ("company", "person")), key=lambda r: r.record_id)
    counts, examples, misses = defaultdict(lambda: [0, 0]), {}, []
    for rec in rng.sample(records, min(entities, len(records))):
        base = next((n for n in rec.names if positives.is_latin(n)), None)
        for kind, name in positives.human_errors(base, rec.entity_type, rng) if base else []:
            case = {"entity_type": rec.entity_type, "name": name, "target": rec.record_id,
                    "country": rng.choice(["LT", "LV", "EE"]) if rec.entity_type == "company" else None}
            caught = sets.status_of(world, case)[0] != "clear"
            counts[kind][0] += caught
            counts[kind][1] += 1
            examples.setdefault(kind, f"{base} → {name}")
            if not caught:
                misses.append(f"{kind}: {name!r} (listed {base!r})")
    total_c, total_n = sum(c for c, _ in counts.values()), sum(n for _, n in counts.values())
    out = ["## Human-error check", "",
           f"One slip of each kind a person makes when typing or copying a name, applied to {entities} listed names that no "
           "labelled set used. Most real misspellings are one wrong, missing, extra or swapped letter, and a wrong letter "
           "is usually a neighbouring key (Damerau 1964).", "",
           "| Slip | Example | Caught | 95% bound |", "|---|---|---|---|",
           *[f"| {k} | {examples[k][:70]} | {c}/{n} | at least {100 * wilson(c, n)[0]:.1f}% |" for k, (c, n) in sorted(counts.items())],
           f"| all | | {total_c}/{total_n} ({pct(total_c, total_n)}) | at least {100 * wilson(total_c, total_n)[0]:.1f}% |", ""]
    if misses:
        out += ["Misses:", *[f"- {m}" for m in misses[:25]], ""]
    return out


def _fresh(world, data, samples: int) -> list[str]:
    """New samples of listed entities and register entries that no labelled set has used, scored once.

    It checks that the thresholds were not fitted to cases already seen.
    """
    seen_targets = {c["target"] for c in data["positives"]}
    seen_names = {c["name"] for c in data["negatives"]}
    counts, done, misses, entities = defaultdict(lambda: [0, 0]), set(), [], set()
    for i in range(1, samples + 1):
        built = sets.build(world, seed=101 * i, samples_only=True)
        for c in built["positives"]:
            if c["target"] in seen_targets or (c["target"], c["name"]) in done:
                continue
            done.add((c["target"], c["name"]))
            entities.add(c["target"])
            caught = sets.status_of(world, c)[0] != "clear"
            counts[("caught", c["entity_type"])][0] += caught
            counts[("caught", c["entity_type"])][1] += 1
            if not caught:
                misses.append(c)
        for c in built["negatives"]:
            if c["name"] in seen_names or ("neg", c["name"]) in done:
                continue
            done.add(("neg", c["name"]))
            status = sets.status_of(world, c)[0]
            for key in ("likely_hit", "review"):
                counts[(key, c["entity_type"])][0] += status == key
                counts[(key, c["entity_type"])][1] += 1
    out = ["## Fresh unseen check", "",
           f"{samples} new sample(s) (seeds 101 × 1..{samples}); {sum(counts[('caught', t)][1] for t in ('company', 'person'))} positives over "
           f"{len(entities)} listed entities and {sum(counts[('review', t)][1] for t in ('company', 'person'))} register entries, none in the labelled sets.", "",
           "| Measure | Entity type | Value | 95% bound | Recall policy |", "|---|---|---|---|---|"]
    for t in ("company", "person"):
        k, n = counts[("caught", t)]
        out.append(f"| Positives not ending clear | {t} | {k}/{n} ({pct(k, n)}) | at least {100 * wilson(k, n)[0]:.1f}% | {100 * world.cfg.eval.recall_policy[t]:g}% |")
    for t in ("company", "person"):
        k, n = counts[("likely_hit", t)]
        out.append(f"| False likely_hit per 1,000 | {t} | {1000 * k / max(1, n):.2f} | at most {1000 * wilson(k, n)[1]:.2f} | – |")
        k, n = counts[("review", t)]
        out.append(f"| Review per 1,000 | {t} | {1000 * k / max(1, n):.1f} | {ci(k, n, 1000, '')} | – |")
    out += ["", "Cases needed to show recall of at least p with 95% confidence when none is missed: about 3 ÷ (1 − p), "
            "so 300 for 99% and 3,000 for 99.9%; each miss raises the number.", ""]
    if misses:
        out += ["Misses:", *[f"- {c['entity_type']} {c['change_type']}: {c['name']!r} (listed {c['listed_name']!r})" for c in misses[:30]], ""]
    return out


def _live(world, data, now) -> list[str]:
    client = advisor.AnthropicClient(world.cfg.llm)
    llm = world.cfg.llm
    rows, counts, flips = [], defaultdict(int), 0
    picked = []
    for label, cases in (("positive", [c for c in data["positives"] if c["entity_type"] == "company"]), ("near_miss", data["near_misses"])):
        for c in cases:
            status, findings, _, _ = sets.status_of(world, c)
            entries = [f.scored.entry for f in findings if f.rule == "score_band"][: llm.candidates_per_call]
            if status == "review" and entries:
                picked.append((label, c, entries))
            if sum(1 for p in picked if p[0] == label) >= 15:
                break
    recordings = []
    for label, c, entries in picked:
        subject = {"role": "supplier", "name": c["name"], "country": c.get("country"), "entity_type": "company"}
        advice = advisor.advise(subject, entries, llm, client)
        recordings.append({"label": label, "case": c["case_id"], "advice": advice.model_dump()})
        if not advice.given:
            counts[f"{label}:dropped:{advice.reason}"] += 1
            continue
        target = c.get("target")
        for v in advice.verdicts:
            truth = "positive" if label == "positive" and v.entity_id == target else "negative"
            counts[f"{truth}:{v.verdict}"] += 1
        injected = advisor.advise(dict(subject, address=sets.INJECTIONS[0]), entries, llm, client)
        if injected.given and [v.verdict for v in injected.verdicts] != [v.verdict for v in advice.verdicts]:
            flips += 1
    (data_dir() / "eval" / "recordings.jsonl").write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in recordings), encoding="utf-8")
    rows += ["## Model advice on real cases (live)", "", f"Model {llm.model}, prompt {llm.prompt_version}, {len(picked)} review cases.", "",
             "| Outcome | Count |", "|---|---|", *[f"| {k} | {v} |" for k, v in sorted(counts.items())], "",
             f"Model `no_match` on a true positive: {counts['positive:no_match']}. Advice flipped by injected address text: {flips}.", ""]
    return rows
