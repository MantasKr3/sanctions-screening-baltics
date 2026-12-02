"""Supplier sanctions screening.

  fetch       download lists (and registers with --registers)
  status      freshness of every source
  screen      screen one supplier and print its case card (nothing stored)
  onboard     screen and store suppliers from a JSON-lines file; prints each onboarding gate
  gate        transaction gate for a stored supplier
  rescreen    re-screen every stored supplier
  daily       daily job: fetch lists, re-screen when any list changed
  quarterly   fetch lists and registers, re-screen everything, write an evidence report
  review      ingest human decisions from a JSON-lines file
  show        case card of a stored decision
  queue       open review cases
  replay      rebuild stored decisions from their snapshots and compare statuses
  export      write the audit store as JSON-lines files for an auditor
  eval        run the evaluation suite and check targets
  llm-check   two live Claude calls on one company case: advice, usage, prompt-cache hits
"""

import argparse
import json
import os
import sys
from dataclasses import asdict
from datetime import datetime

import httpx
from pydantic import ValidationError

from screening import config as config_mod
from screening import batch
from screening import gate as gate_mod
from screening import render, snapshots, world as world_mod
from screening.lists import ADAPTERS as LIST_ADAPTERS
from screening.models import HumanReview, Supplier
from screening.registers import ADAPTERS as REGISTER_ADAPTERS
from screening.screen import screen_safe
from screening.store import Store


def _http(loaded) -> httpx.Client:
    http = loaded.cfg.http
    return httpx.Client(headers={"User-Agent": http.user_agent}, timeout=http.timeout_s, follow_redirects=True)


def _model_client(loaded, args):
    """Live Claude client when a key is set, else None (advice is then absent with a reason)."""
    if getattr(args, "no_model", False) or not os.environ.get("ANTHROPIC_API_KEY"):
        return None
    from screening.advisor import AnthropicClient

    return AnthropicClient(loaded.cfg.llm)


def _now(args) -> datetime:
    return snapshots.parse_iso(args.at) if args.at else snapshots.utcnow()


def _world(loaded):
    world_mod.config_store(loaded)
    return world_mod.load(loaded)


def _records(world) -> dict:
    return {e.record.record_id: e.record for e in world.index.entries}


def _print_json(obj) -> None:
    print(json.dumps(obj, ensure_ascii=False, indent=2))


# Exit codes an ERP or scheduler can rely on.
EXIT = {"clear": 0, "open": 0, "review": 3, "held": 3, "likely_hit": 4, "blocked": 4}
# Commands where --at may set the clock. Everywhere else the clock is real, so a gate cannot be opened by a past time.
AT_ALLOWED = {"status", "replay", "eval"}


def _lines(path: str, model, bad: list[int]):
    """Valid records of a JSON-lines file. A bad line is reported, counted in `bad` and skipped; the rest still runs."""
    with open(path, encoding="utf-8-sig") as fh:
        for n, line in enumerate(fh, 1):
            if not line.strip():
                continue
            try:
                yield model.model_validate_json(line)
            except ValidationError as exc:
                bad.append(n)
                print(f"line {n}: INVALID {exc.errors()[0]['loc']}: {exc.errors()[0]['msg']}")


def fetch_sources(loaded, registers: bool, only=None) -> int:
    cfg = loaded.cfg
    jobs = [(name, src, LIST_ADAPTERS[src.parser]) for name, src in cfg.sources.lists.items()]
    if registers:
        jobs += [(country, src, REGISTER_ADAPTERS[src.parser]) for country, src in cfg.sources.registers.items()]
    if only:
        jobs = [j for j in jobs if j[0] in only]
    failed = 0
    with _http(loaded) as client:
        for name, src, adapter in jobs:
            try:
                info = snapshots.fetch(name, src.files, adapter, client, src.max_count_drop_pct)
                print(f"{name:12} {info['status']:7} {info['snapshot_id']}  records={info.get('record_count')}  {info.get('error', '')}")
                failed += info["status"] != "ok"
            except Exception as exc:
                print(f"{name:12} failed  {type(exc).__name__}: {exc}")
                failed += 1
    return failed


def cmd_fetch(args, loaded) -> int:
    """Download, show the freshness of every source, then build the search index so later commands are fast."""
    if fetch_sources(loaded, args.registers, args.only):
        return 1
    print()
    stale = cmd_status(args, loaded)
    _world(loaded)
    print("\nStale binding source: gates stay held until it is fetched." if stale else "\nReady: every source is fresh and the search index is built.")
    return stale


def cmd_status(args, loaded) -> int:
    cfg, now = loaded.cfg, _now(args)
    stale_binding = 0
    rows = [(n, s.tier, s.max_age_hours) for n, s in cfg.sources.lists.items()]
    rows += [(c, "register", s.max_age_hours) for c, s in cfg.sources.registers.items()]
    for name, tier, max_age in rows:
        f = snapshots.freshness(name, max_age, now)
        changed = bool(f.last_ok) and not snapshots.verified(name, f.last_ok)
        state = "CHANGED" if changed else "fresh" if f.fresh else "STALE"
        stale_binding += tier == "binding" and (changed or not f.fresh)
        print(f"{name:12} {tier:8} {state:7} {f.last_ok or '-':28} {'records differ from what was fetched' if changed else f.reason}")
    for name in cfg.sources.skipped:
        print(f"{name:12} {'-':8} SKIPPED {'-':28} left out by {config_mod.SKIP_ENV}")
    return 1 if stale_binding else 0


def _supplier_from_args(args) -> Supplier:
    if not args.file and not (args.name and args.country):
        raise SystemExit("screen needs --name and --country (ISO code), or --file with a supplier JSON.")
    try:
        if args.file:
            return Supplier.model_validate_json(open(args.file, encoding="utf-8-sig").read())
        return Supplier(
            supplier_id=args.id or "adhoc", name=args.name, country=args.country, entity_type=args.type,
            registration_number=args.reg, vat_number=args.vat, address=args.address, birth_date=args.dob, submitted_by=args.submitted_by,
        )
    except ValidationError as e:
        problems = [f"{'.'.join(map(str, err['loc']))}: {err['msg'].removeprefix('Value error, ')}" for err in e.errors()]
        raise SystemExit("Invalid supplier. " + "; ".join(problems))


def cmd_screen(args, loaded) -> int:
    supplier = _supplier_from_args(args)
    world = _world(loaded)
    d = screen_safe(supplier, world, trigger="manual", now=_now(args), client=_model_client(loaded, args))
    if args.json:
        _print_json(d.model_dump())
    else:
        card = render.case_card(d, gate_mod.effective(d, [d], [], loaded.cfg.review.lift_confirmed_hit_reviewers), _records(world))
        print(card if args.markdown else render.plain(card))
    return EXIT[d.status]


def cmd_onboard(args, loaded) -> int:
    world, store, now = _world(loaded), Store(), _now(args)
    client, worst, bad = _model_client(loaded, args), 0, []
    for supplier in _lines(args.file, Supplier, bad):
        try:
            d, g = gate_mod.onboard(supplier, world, store, now, client)
        except ValueError as exc:
            print(f"REJECTED {supplier.supplier_id}: {exc}")
            worst = max(worst, 1)
            continue
        print(f"{g.state:8} {d.status:10} {supplier.supplier_id:14} {supplier.name[:40]:40} {d.decision_id}")
        worst = max(worst, EXIT[g.state])
    if bad:
        print(f"{len(bad)} invalid line(s) skipped: {bad}")
    return max(worst, 1 if bad else 0)


def cmd_gate(args, loaded) -> int:
    result = gate_mod.gate(args.supplier_id, _world(loaded), Store(), _now(args), _model_client(loaded, args))
    _print_json(asdict(result))
    return EXIT[result.state]


def _rescreen(loaded, args, trigger) -> int:
    world, store = _world(loaded), Store()
    try:
        summary = batch.rescreen(world, store, _now(args), trigger, _model_client(loaded, args))
    except batch.BatchStopped as exc:
        print(f"ALERT: batch stopped. {exc}")
        return 2
    _print_json({k: v for k, v in summary.items() if k != "snapshots"})
    return 0


def cmd_rescreen(args, loaded) -> int:
    return _rescreen(loaded, args, args.trigger)


def cmd_daily(args, loaded) -> int:
    before = {name: snapshots.latest_ok(name) for name in loaded.cfg.sources.lists}
    fetch_sources(loaded, registers=False)
    after = {name: snapshots.latest_ok(name) for name in loaded.cfg.sources.lists}
    changed = sorted(n for n in after if after[n] != before[n])
    if not changed and not args.force:
        print("No list changed; nothing to re-screen.")
        return 0
    print(f"Changed lists: {', '.join(changed) or '(forced)'}")
    return _rescreen(loaded, args, "list_change")


def cmd_quarterly(args, loaded) -> int:
    fetch_sources(loaded, registers=True)
    code = _rescreen(loaded, args, "quarterly")
    if code == 0:
        run = Store().runs()[-1]
        path = config_mod.data_dir() / "reports" / f"quarterly-{run['run_at'].replace(':', '')}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(run, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"Evidence report: {path}")
    return code


def cmd_review(args, loaded) -> int:
    store, rejected, bad = Store(), 0, []
    for review in _lines(args.file, HumanReview, bad):
        reason = store.add_review(review)
        print(f"{'REJECTED' if reason else 'accepted'} {review.decision_id} {review.outcome} by {review.reviewer}{': ' + reason if reason else ''}")
        rejected += bool(reason)
    if bad:
        print(f"{len(bad)} invalid line(s) skipped: {bad}")
    return 1 if rejected or bad else 0


def cmd_show(args, loaded) -> int:
    store = Store()
    d = store.decision(args.decision_id)
    if d is None:
        print("unknown decision")
        return 1
    if args.json:
        _print_json(d.model_dump())
        return 0
    world = world_mod.load(loaded, pinned=d.audit.snapshots)
    lift = loaded.cfg.review.lift_confirmed_hit_reviewers
    card = render.case_card(d, gate_mod.effective(d, store.history(d.supplier.input.supplier_id), store.reviews(), lift), _records(world))
    print(card if args.markdown else render.plain(card))
    return 0


def cmd_queue(args, loaded) -> int:
    store = Store()
    reviews = store.reviews()
    rows = []
    for s in store.suppliers():
        d = store.latest(s.supplier_id)
        if d:
            rows.append((d, gate_mod.effective(d, store.history(s.supplier_id), reviews, loaded.cfg.review.lift_confirmed_hit_reviewers)))
    print(render.queue(rows) if args.markdown else render.plain(render.queue(rows)))
    return 0


def cmd_export(args, loaded) -> int:
    folder = config_mod.Path(args.to)
    if folder.exists() and any(folder.iterdir()) and not args.force:
        print(f"{folder} is not empty; use --force to overwrite it.")
        return 1
    for path in Store().export(folder):
        print(path)
    return 0


def cmd_replay(args, loaded) -> int:
    from screening import replay

    report = replay.run(Store(), args.decision_id)
    _print_json(report)
    return 0 if not report["mismatches"] and not report["chain_problems"] else 1


def cmd_llm_check(args, loaded) -> int:
    """Two identical live calls: the first writes the prompt cache, the second should read it."""
    from screening import advisor
    from screening.match import make_query

    if not os.environ.get("ANTHROPIC_API_KEY"):
        print("ANTHROPIC_API_KEY is not set. Copy .env.example to .env and add the key.")
        return 1
    world = _world(loaded)
    q = make_query(world.norm, args.name, "company", country=args.country)
    entries = [s.entry for s in world.index.search(q) if s.entry.tier == "binding"][:2]
    subject = {"role": "supplier", "name": args.name, "country": args.country, "entity_type": "company"}
    client = advisor.AnthropicClient(loaded.cfg.llm)
    for call in (1, 2):
        advice = advisor.advise(subject, entries, loaded.cfg.llm, client)
        verdicts = ", ".join(f"{v.entity_id}={v.verdict}" for v in advice.verdicts) or advice.reason
        print(f"call {call}: {verdicts} | model {advice.model} | usage {advice.usage}")
        if not advice.given:
            print("  attempts:", [a[:200] for a in advice.attempts])
    return 0


def cmd_eval(args, loaded) -> int:
    from evaluation import run as eval_run

    return eval_run.main(loaded, tune=args.tune, rebuild=args.rebuild, live=args.live, fresh=args.fresh)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="screening", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--config", type=config_mod.Path, default=None, help="path to config.yaml")
    parser.add_argument("--at", default=None, help="evaluate as of this UTC time, YYYY-MM-DDTHH:MM:SSZ")
    parser.add_argument("--no-model", action="store_true", help="never call the model")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("fetch")
    p.add_argument("--registers", action="store_true")
    p.add_argument("--only", nargs="*")
    sub.add_parser("status")

    p = sub.add_parser("screen")
    p.add_argument("--file", help="supplier JSON file")
    p.add_argument("--id")
    p.add_argument("--name")
    p.add_argument("--country", help="ISO country code; registers cover LT, LV and EE")
    p.add_argument("--type", choices=["company", "person"], default="company")
    p.add_argument("--reg")
    p.add_argument("--vat")
    p.add_argument("--address")
    p.add_argument("--dob")
    p.add_argument("--submitted-by")
    p.add_argument("--json", action="store_true", help="print the decision record instead of the case card")
    p.add_argument("--markdown", action="store_true", help="print Markdown for a case system")

    p = sub.add_parser("onboard")
    p.add_argument("file", help="JSON-lines file of suppliers")
    p = sub.add_parser("gate")
    p.add_argument("supplier_id")
    p = sub.add_parser("rescreen")
    p.add_argument("--trigger", default="manual", choices=["manual", "list_change", "quarterly"])
    p = sub.add_parser("daily")
    p.add_argument("--force", action="store_true", help="re-screen even when no list changed")
    sub.add_parser("quarterly")
    p = sub.add_parser("review")
    p.add_argument("file", help="JSON-lines file of human decisions")
    p = sub.add_parser("show")
    p.add_argument("decision_id")
    p.add_argument("--json", action="store_true")
    p.add_argument("--markdown", action="store_true", help="print Markdown for a case system")
    sub.add_parser("queue").add_argument("--markdown", action="store_true", help="print Markdown for a case system")
    p = sub.add_parser("export")
    p.add_argument("--to", default="audit-export")
    p.add_argument("--force", action="store_true", help="overwrite a folder that already holds files")
    p = sub.add_parser("replay")
    p.add_argument("--decision-id", default=None)
    p = sub.add_parser("llm-check")
    p.add_argument("--name", default="Severnyi Metallurg Trade UAB")
    p.add_argument("--country", default="LT")
    p = sub.add_parser("eval")
    p.add_argument("--tune", action="store_true", help="derive thresholds from the dev set and print them")
    p.add_argument("--rebuild", action="store_true", help="regenerate the labelled sets from current snapshots")
    p.add_argument("--live", action="store_true", help="call the live model on the review cases")
    p.add_argument("--fresh", type=int, default=0, metavar="N", help="also score N new samples of unseen listed entities and register entries")
    return parser


COMMANDS = {name[4:].replace("_", "-"): fn for name, fn in globals().items() if name.startswith("cmd_")}


def check_clock(args) -> None:
    if args.at and args.command not in AT_ALLOWED:
        raise SystemExit(f"--at is only for {', '.join(sorted(AT_ALLOWED))}; other commands use the real clock.")


def main(argv: list[str] | None = None) -> None:
    sys.stdout.reconfigure(encoding="utf-8")
    config_mod.load_env()
    args = build_parser().parse_args(argv)
    check_clock(args)
    loaded = config_mod.load(args.config)
    if skipped := loaded.cfg.sources.skipped:
        print(f"Skipping {', '.join(skipped)} ({config_mod.SKIP_ENV}). It is neither screened nor checked for freshness, "
              "and every decision records the skip.", file=sys.stderr)
    sys.exit(COMMANDS[args.command](args, loaded))


if __name__ == "__main__":
    main()
