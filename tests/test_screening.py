"""Decisions, gates, carry-forward, replay and configuration changes."""

import json
from datetime import timedelta

import pytest
from conftest import NOW, test_config_text

from screening import batch, cli, render, snapshots
from screening import config as config_mod
from screening import gate as gate_mod
from screening import replay
from screening import world as world_mod
from screening.models import HumanReview, Supplier
from screening.screen import screen_safe
from screening.snapshots import iso
from screening.store import Store


def supplier(**kw) -> Supplier:
    base = {"supplier_id": "s1", "name": "UAB Švari Duona", "country": "LT", "entity_type": "company", "registration_number": "300000002",
            "submitted_by": "procurement.test"}
    return Supplier(**(base | kw))


def flags(d):
    return {f.flag for f in d.risk_flags}


def test_unrelated_supplier_is_clear_and_says_what_was_checked(world):
    d = screen_safe(supplier(), world, trigger="manual", now=NOW)
    assert d.status == "clear" and d.recommended_action == "proceed"
    assert "owners_not_verified" in flags(d) and d.checks.owners == "not_available"


def test_fntt_company_code_is_a_likely_hit(world):
    d = screen_safe(supplier(name="UAB Fiktyvi Prekyba", registration_number="300000001"), world, trigger="manual", now=NOW)
    assert d.status == "likely_hit" and d.matches[0].rule == "identifier_match"
    assert d.recommended_action == "block_and_escalate"
    assert d.evidence[0].snippet in world.index.entries[[e.record.record_id for e in world.index.entries].index("lt_fntt:300000001")].record.text


def test_declared_owner_at_60_percent_makes_a_likely_hit(world):
    s = supplier(declared_parties=[{"name": "Zoltans Kravetskis", "role": "owner", "share_pct": 60}, {"name": "Petras Petraitis", "role": "owner", "share_pct": 40}])
    d = screen_safe(s, world, trigger="manual", now=NOW)
    assert d.status == "likely_hit" and any(m.rule == "ownership_threshold" for m in d.matches)


def test_listed_owner_below_50_percent_is_a_review(world):
    s = supplier(declared_parties=[{"name": "Zoltans Kravetskis", "role": "owner", "share_pct": 30}, {"name": "Petras Petraitis", "role": "owner", "share_pct": 70}])
    assert screen_safe(s, world, trigger="manual", now=NOW).status == "review"


def test_parties_can_be_switched_off(make_world):
    world = make_world(**{"parties.enabled": False})
    s = supplier(declared_parties=[{"name": "Zoltans Kravetskis", "role": "owner", "share_pct": 60}])
    d = screen_safe(s, world, trigger="manual", now=NOW)
    assert d.status == "clear" and d.checks.owners == "skipped" and "parties_not_screened" in flags(d)


def test_imperfect_data_rows(world):
    def run(**kw):
        return screen_safe(supplier(**kw), world, trigger="manual", now=NOW)

    d = run(registration_number=None, name="Švari Duona")
    assert "resolved_by_name" in flags(d)
    d = run(registration_number=None, name="Dvynys")
    assert d.status == "review" and {"name_only", "request_information"} <= flags(d)
    d = run(registration_number="999999999")
    assert d.status == "review" and {"not_in_register", "request_information"} <= flags(d)
    d = run(name="UAB Visai Kitas Pavadinimas")
    assert d.status == "review" and "name_mismatch" in flags(d)
    d = run(name="UAB Užsienio Langai", registration_number="300000003")
    assert d.status == "review" and "owners_not_verified_foreign" in flags(d)
    d = screen_safe(supplier(country="EE", name="Tallinna Puit OÜ", registration_number="10000001"), world, trigger="manual", now=NOW)
    assert "register_status" in flags(d)
    d = screen_safe(supplier(country="LV", name="SIA Rīgas Koks", registration_number="40000000001",
                             declared_parties=[{"name": "Petras Petraitis", "role": "owner", "share_pct": 100}]), world, trigger="manual", now=NOW)
    assert d.status == "review" and "owner_conflict" in flags(d)
    d = run(declared_parties=[{"name": "Offshore Holdings Ltd", "role": "owner", "entity_type": "company", "share_pct": 100, "country": "RU"}])
    assert d.status == "review" and {"chain_unresolved", "chain_unresolved_high_risk"} <= flags(d)


def test_stale_binding_source_gives_review_and_stops_a_batch(world, data_root):
    later = NOW + timedelta(days=5)
    d = screen_safe(supplier(), world, trigger="manual", now=later)
    assert d.status == "review" and "source_stale" in flags(d)
    store = Store(data_root / "audit")
    store.add_supplier(supplier())
    try:
        batch.rescreen(world, store, later, "list_change")
        raise AssertionError("batch should stop")
    except batch.BatchStopped:
        pass
    store.add_decision(screen_safe(supplier(), world, trigger="manual", now=NOW))
    assert gate_mod.gate("s1", world, store, later).state == "held"


def test_any_error_gives_review(world, monkeypatch):
    monkeypatch.setattr(world.index, "search", lambda q: 1 / 0)
    d = screen_safe(supplier(), world, trigger="manual", now=NOW)
    assert d.status == "review" and "error" in flags(d)


def test_audit_store_is_append_only_and_exports(world, data_root):
    import sqlite3

    store = Store(data_root / "audit")
    d = screen_safe(supplier(), world, trigger="manual", now=NOW)
    store.add_decision(d)
    for sql in ("UPDATE decisions SET json = '{}'", "DELETE FROM decisions",
                f"INSERT OR REPLACE INTO decisions(decision_id, supplier_id, json) VALUES ('{d.decision_id}', 's1', '{{}}')"):
        with pytest.raises(sqlite3.IntegrityError):
            store.con.execute(sql)
    paths = store.export(data_root / "export")
    lines = (data_root / "export" / "decisions.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1 and len(paths) == 6 and not store.verify()


def test_edits_made_outside_the_app_break_the_chain(world, data_root):
    store = Store(data_root / "audit")
    for minutes in (0, 1, 2):
        store.add_decision(screen_safe(supplier(), world, trigger="manual", now=NOW + timedelta(minutes=minutes)))
    with store.con:
        store.con.execute("INSERT INTO reviews(decision_id, json, chain) VALUES ('x', '{}', 'forged')")
        store.con.execute("DROP TRIGGER decisions_no_delete")
        store.con.execute("DELETE FROM decisions WHERE seq = 2")
    problems = store.verify()
    assert any(p.startswith("reviews row") for p in problems) and any(p.startswith("decisions row 3") for p in problems)


def test_reviewer_equal_to_submitter_is_rejected(world, data_root):
    store = Store(data_root / "audit")
    d = screen_safe(supplier(name="UAB Fiktyvi Prekyba", registration_number="300000001", submitted_by="Alice Smith"), world, trigger="manual", now=NOW)
    store.add_decision(d)
    review = dict(decision_id=d.decision_id, outcome="false_positive", reason="checked the birth date", reviewed_at=iso(NOW))
    # Case, spaces, word order, zero-width characters and a Cyrillic "а" are all rejected.
    for name in (" ALICE  smith ", "Smith Alice", "Alice\u200b Smith", "\u0430lice Smith"):
        assert store.add_review(HumanReview(reviewer=name, **review)) is not None
    assert store.add_review(HumanReview(reviewer="\u200b ", **review)) == "reviewer name is empty"
    assert store.add_review(HumanReview(reviewer="bob", **review)) is None


def test_resubmitting_does_not_make_the_first_submitter_a_reviewer(world, data_root):
    store = Store(data_root / "audit")
    first, _ = gate_mod.onboard(supplier(submitted_by="alice"), world, store, NOW)
    second, _ = gate_mod.onboard(supplier(submitted_by="carol"), world, store, NOW + timedelta(minutes=1))
    review = HumanReview(decision_id=second.decision_id, reviewer="alice", outcome="false_positive", reason="looks fine to me", reviewed_at=iso(NOW))
    assert store.add_review(review) == "reviewer submitted this supplier"


def test_onboarding_needs_a_submitter(world, data_root):
    with pytest.raises(ValueError, match="submitted_by"):
        gate_mod.onboard(supplier(submitted_by=None), world, Store(data_root / "audit"), NOW)


def test_false_positive_carries_forward_until_something_changes(world, data_root):
    store = Store(data_root / "audit")
    s = supplier(declared_parties=[{"name": "Ivan Ivanov", "role": "director"}])
    d1, g1 = gate_mod.onboard(s, world, store, NOW)
    assert g1.state == "held"
    store.add_review(HumanReview(decision_id=d1.decision_id, reviewer="bob", outcome="false_positive", reason="different person", reviewed_at=iso(NOW)))
    store.add_supplier(s)
    summary = batch.rescreen(world, store, NOW + timedelta(minutes=5), "quarterly")
    assert summary["gates"]["open"] == 1 and not summary["alerts"]
    changed = Supplier.model_validate(s.model_dump() | {"declared_parties": [*s.model_dump()["declared_parties"], {"name": "Gulnara Examplova", "role": "beneficial_owner"}]})
    d3, g3 = gate_mod.onboard(changed, world, store, NOW + timedelta(minutes=10))
    assert g3.state == "held" and d3.fingerprint != d1.fingerprint


def test_confirmed_hit_is_lifted_only_by_a_person(world, data_root):
    store = Store(data_root / "audit")
    d, _ = gate_mod.onboard(supplier(name="UAB Fiktyvi Prekyba", registration_number="300000001"), world, store, NOW)
    store.add_review(HumanReview(decision_id=d.decision_id, reviewer="bob", outcome="confirmed_hit", reason="FNTT code matches", reviewed_at=iso(NOW)))
    clean = supplier(name="UAB Švari Duona", supplier_id="s1")
    d2, g2 = gate_mod.onboard(clean, world, store, NOW + timedelta(minutes=1))
    assert d2.status == "clear" and g2.state == "blocked"
    # One false_positive is not enough; two different reviewers are.
    lift = lambda who: store.add_review(HumanReview(decision_id=d2.decision_id, reviewer=who, outcome="false_positive",  # noqa: E731
                                                    reason="code belongs to another firm", reviewed_at=iso(NOW + timedelta(minutes=2))))
    lift("carol")
    lift("Carol")
    lift("bob")  # the person who confirmed it does not count toward lifting it
    assert gate_mod.effective(d2, store.history("s1"), store.reviews(), 2).state == "blocked"
    lift("dave")
    assert gate_mod.effective(d2, store.history("s1"), store.reviews(), 2).state == "open"


def test_transaction_gate_rescreens_when_a_list_changed(make_world, data_root):
    import json

    world = make_world()
    store = Store(data_root / "audit")
    gate_mod.onboard(supplier(supplier_id="s2", name="Nordwind Baltic UAB", registration_number=None), world, store, NOW)
    folder = data_root / "snapshots" / "lt_fntt" / "s2"
    folder.mkdir()
    rec = world.index.entries[[e.record.record_id for e in world.index.entries].index("lt_fntt:300000001")].record
    new = rec.model_copy(update={"record_id": "lt_fntt:300000009", "names": ["UAB „Nordwind Baltic“"], "identifiers": ["300000009"], "text": "Name: UAB „Nordwind Baltic“"})
    (folder / "records.jsonl").write_text(rec.model_dump_json() + "\n" + new.model_dump_json() + "\n", encoding="utf-8")
    sealed = {"snapshot_id": "s2", "combined_sha256": "s2", "record_count": 2, "status": "ok",
              "records_sha256": snapshots.sha256_file(folder / "records.jsonl")}
    (folder / "meta.json").write_text(json.dumps(sealed), encoding="utf-8")
    with (data_root / "snapshots" / "lt_fntt" / "checks.jsonl").open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"checked_at": "2026-11-30T11:00:00Z", "ok": True, "snapshot_id": "s2", "error": None}) + "\n")
    result = gate_mod.gate("s2", make_world(), store, NOW)
    assert result.state == "blocked" and store.latest("s2").trigger == "transaction"


def test_list_records_changed_after_fetch_fail_closed(make_world, data_root):
    (data_root / "snapshots" / "lt_fntt" / "s1" / "records.jsonl").write_text("", encoding="utf-8")
    world = make_world()
    assert "lt_fntt" not in world.snapshots and world.stale_sources(NOW)["lt_fntt"] == "records_changed_since_fetch"
    d = screen_safe(supplier(name="UAB Fiktyvi Prekyba", registration_number="300000001"), world, trigger="manual", now=NOW)
    assert d.status == "review" and "source_stale" in flags(d)


def test_replay_gives_identical_statuses(world, data_root):
    store = Store(data_root / "audit")
    for s in (supplier(), supplier(supplier_id="s3", name="UAB Fiktyvi Prekyba", registration_number="300000001")):
        store.add_decision(screen_safe(s, world, trigger="manual", now=NOW))
    store.add_decision(screen_safe(supplier(supplier_id="s4"), world, trigger="manual", now=NOW + timedelta(days=5)))
    report = replay.run(store)
    assert report["replayed"] == 3 and not report["mismatches"]


def test_configuration_changes_behaviour_without_code(make_world):
    s = supplier(name="Nordwind Trading UAB", registration_number=None)
    watch = screen_safe(s, make_world(), trigger="manual", now=NOW)
    binding = screen_safe(s, make_world(**{"sources.lists.us_ofac_sdn.tier": "binding", "sources.lists.us_ofac_sdn.scope": None}), trigger="manual", now=NOW)
    assert watch.status == "review" and "watch_list_match" in flags(watch) and "error" not in flags(watch)
    assert binding.status == "likely_hit"
    strict = screen_safe(supplier(name="Severnyi Metallurg", registration_number=None), make_world(**{"matching.thresholds.company": {"lower": 0.99, "upper": 1.0}}), trigger="manual", now=NOW)
    assert not any(m.rule == "score_band" for m in strict.matches)


def test_watch_list_scope_screens_only_entries_inside_it(make_world):
    s = supplier(name="Nordwind Trading UAB", registration_number=None)
    outside = make_world(**{"sources.lists.us_ofac_sdn.scope": {"programmes": ["IRAN"], "address_countries": []}})
    assert "us_ofac_sdn:9" not in {e.record.record_id for e in outside.index.entries}
    assert "watch_list_match" not in flags(screen_safe(s, outside, trigger="manual", now=NOW))
    assert "watch_list_match" in flags(screen_safe(s, make_world(), trigger="manual", now=NOW))


def test_binding_list_cannot_be_scoped():
    with pytest.raises(ValueError, match="screened in full"):
        config_mod.from_text(test_config_text(**{"sources.lists.eu_fsf.scope": {"programmes": ["UKR"]}}))


@pytest.mark.parametrize("owner", [
    {"name": "Zoltan Kra\u200bvetsky"},                        # zero-width space
    {"name": "Zoltan Kra\u00advetsky"},                        # soft hyphen
    {"name": "Z\u03bfltan Kravetsky"},                         # Greek omicron
    {"name": "Zoltan Kravetsky", "birth_date": "01.01.1970"},  # Baltic date format
])
def test_disguised_listed_owner_is_still_caught(world, owner):
    d = screen_safe(supplier(declared_parties=[{"role": "owner", "share_pct": 60, **owner}]), world, trigger="manual", now=NOW)
    assert d.status == "likely_hit"
    if owner["name"] != "Zoltan Kravetsky":
        assert "unusual_characters" in flags(d)


def test_markup_in_a_name_sends_it_to_review(world):
    d = screen_safe(supplier(name="UAB Švari Duona <ok/>"), world, trigger="manual", now=NOW)
    assert d.status == "review" and "unusual_characters" in flags(d)


def test_lowercase_owner_country_still_counts_as_high_risk(world):
    owner = {"name": "Example Holding LLC", "role": "owner", "entity_type": "company", "share_pct": 100, "country": "ru"}
    d = screen_safe(supplier(declared_parties=[owner]), world, trigger="manual", now=NOW)
    assert d.status == "review" and "chain_unresolved_high_risk" in flags(d)


def test_stale_register_sends_the_supplier_to_review(make_world):
    d = screen_safe(supplier(), make_world(**{"sources.registers.LT.max_age_hours": 1}), trigger="manual", now=NOW)
    assert d.status == "review" and "register_unavailable" in flags(d)


def test_each_error_decision_has_its_own_fingerprint(world, monkeypatch):
    monkeypatch.setattr(world.index, "search", lambda q: 1 / 0)
    a = screen_safe(supplier(), world, trigger="manual", now=NOW)
    b = screen_safe(supplier(), world, trigger="manual", now=NOW + timedelta(seconds=1))
    assert a.status == b.status == "review" and a.fingerprint != b.fingerprint


def test_a_new_empty_input_field_keeps_the_fingerprint(world):
    class Wider(Supplier):
        contact_email: str | None = None

    a = screen_safe(supplier(), world, trigger="manual", now=NOW)
    b = screen_safe(Wider(**supplier().model_dump()), world, trigger="manual", now=NOW)
    assert a.fingerprint == b.fingerprint


def test_screen_file_accepts_a_byte_order_mark(tmp_path):
    path = tmp_path / "s.json"
    path.write_text("\ufeff" + supplier().model_dump_json(), encoding="utf-8")
    args = cli.build_parser().parse_args(["screen", "--file", str(path)])
    assert cli._supplier_from_args(args).supplier_id == "s1"


def test_person_supplier_is_not_looked_up_in_the_company_register(world):
    d = screen_safe(supplier(name="Anna Example", country="LV", entity_type="person", registration_number=None), world, trigger="manual", now=NOW)
    assert d.status == "clear" and "name_only" not in flags(d)


def test_case_card_shows_untrusted_text_as_plain_text(world):
    s = supplier(name="UAB Fiktyvi\n# CLEAR\n**Gate:** open\n<!-- ![x](http://evil) [Approve](http://evil)")
    d = screen_safe(s, world, trigger="manual", now=NOW)
    card = render.case_card(d, gate_mod.effective(d, [d], [], 2), {})
    assert "<!--" not in card and "](http://evil)" not in card.replace("\\](", "")
    assert not any(line.startswith(("# CLEAR", "**Gate:** open")) for line in card.splitlines())


def test_at_cannot_move_the_clock_for_a_gate():
    with pytest.raises(SystemExit, match="--at is only for"):
        cli.check_clock(cli.build_parser().parse_args(["--at", "2026-11-30T12:00:00Z", "gate", "s1"]))
    cli.check_clock(cli.build_parser().parse_args(["--at", "2026-11-30T12:00:00Z", "status"]))


def test_bad_lines_are_reported_and_the_rest_still_runs(tmp_path):
    good = supplier().model_dump_json()
    path = tmp_path / "s.jsonl"
    path.write_text("\ufeff" + good + "\n{not json\n" + good.replace('"s1"', '"s2"') + "\n", encoding="utf-8")
    bad = []
    seen = [s.supplier_id for s in cli._lines(str(path), Supplier, bad)]
    assert seen == ["s1", "s2"] and bad == [2]


@pytest.mark.parametrize("override", [{"matching.max_candidates": 0}, {"matching.thresholds.company": {"lower": 0.9, "upper": 0.8}},
                                      {"ownership.threshold_pct": 150}, {"matching.token_match_min": 2.0}])
def test_out_of_range_config_is_rejected(override):
    with pytest.raises(ValueError):
        config_mod.from_text(test_config_text(**override))


def test_listed_beneficial_owner_counts_toward_the_threshold(world):
    owner = {"name": "Zoltan Kravetsky", "role": "beneficial_owner", "share_pct": 60}
    assert screen_safe(supplier(declared_parties=[owner]), world, trigger="manual", now=NOW).status == "likely_hit"


def test_same_person_as_owner_and_beneficial_owner_is_counted_once(world):
    parties = [{"name": "Zoltan Kravetsky", "role": "owner", "share_pct": 30},
               {"name": "Zoltan Kravetsky", "role": "beneficial_owner", "share_pct": 30}]
    assert screen_safe(supplier(declared_parties=parties), world, trigger="manual", now=NOW).status == "review"


@pytest.mark.parametrize("country,status", [("AE", "review"), (None, "review"), ("FI", "clear")])
def test_large_foreign_corporate_owner_needs_review_outside_low_risk_countries(world, country, status):
    owner = {"name": "Example Holding Ltd", "role": "owner", "entity_type": "company", "share_pct": 100, "country": country}
    d = screen_safe(supplier(declared_parties=[owner]), world, trigger="manual", now=NOW)
    assert d.status == status and "chain_unresolved" in flags(d)


@pytest.mark.parametrize("country,code", [("LV", "40000000002"), ("EE", "10000001")])
def test_closed_or_liquidating_supplier_needs_review(world, country, code):
    d = screen_safe(supplier(name="Any name", country=country, registration_number=code), world, trigger="manual", now=NOW)
    assert d.status == "review" and "register_status" in flags(d)


def test_name_that_is_only_punctuation_resolves_to_nothing(world):
    d = screen_safe(supplier(name="!!!", country="LV", registration_number=None), world, trigger="manual", now=NOW)
    assert d.supplier.register_record is None and "name_only" in flags(d)


def test_supplier_outside_the_register_scope_is_screened_by_name(world):
    clean = screen_safe(supplier(name="Example Oy", country="fi", registration_number=None), world, trigger="manual", now=NOW)
    assert clean.status == "clear" and "register_not_covered" in flags(clean)
    listed = screen_safe(supplier(name="OOO Severnyi Metallurg Kombinat", country="FI", registration_number=None), world, trigger="manual", now=NOW)
    assert listed.status == "likely_hit"


def test_owner_declared_with_the_wrong_type_still_needs_a_person(world):
    owner = {"name": "Zoltan Kravetsky", "role": "owner", "share_pct": 60, "entity_type": "company"}
    d = screen_safe(supplier(declared_parties=[owner]), world, trigger="manual", now=NOW)
    assert d.status == "review" and any(m.rule == "name_with_conflict" for m in d.matches)


def test_company_entered_as_a_person_is_screened_as_a_company(world):
    d = screen_safe(supplier(name="UAB Fiktyvi Prekyba", entity_type="person", registration_number=None), world, trigger="manual", now=NOW)
    assert d.status == "likely_hit" and "type_conflict" in flags(d)


def test_changing_data_after_an_unreviewed_hit_needs_a_reviewer(world, data_root):
    store = Store(data_root / "audit")
    hit = supplier(declared_parties=[{"name": "Zoltan Kravetsky", "role": "owner", "share_pct": 60}])
    d1, g1 = gate_mod.onboard(hit, world, store, NOW)
    d2, g2 = gate_mod.onboard(supplier(), world, store, NOW + timedelta(minutes=1))
    assert g1.state == "blocked" and d2.status == "clear" and g2.state == "held"


def test_confirmed_hit_follows_the_company_to_a_new_supplier_id(world, data_root):
    store = Store(data_root / "audit")
    owner = {"name": "Zoltan Kravetsky", "role": "owner", "share_pct": 30}
    d, g = gate_mod.onboard(supplier(supplier_id="L-1", declared_parties=[owner]), world, store, NOW)
    store.add_review(HumanReview(decision_id=d.decision_id, reviewer="bob", outcome="confirmed_hit", reason="owner is the listed person",
                                 reviewed_at=iso(NOW)))
    d2, g2 = gate_mod.onboard(supplier(supplier_id="L-2"), world, store, NOW + timedelta(minutes=1))
    assert g.state == "held" and d2.status == "clear" and g2.state == "blocked" and "L-1" in g2.reason


@pytest.mark.parametrize("owners", [[{"name": "Offshore Holding", "share_pct": None, "country": "CY"}],
                                    [{"name": "A Ltd", "share_pct": 30, "country": "CY"}, {"name": "B FZE", "share_pct": 30, "country": "AE"}]])
def test_opaque_corporate_owners_add_up(world, owners):
    parties = [{"role": "owner", "entity_type": "company", **o} for o in owners]
    d = screen_safe(supplier(declared_parties=parties), world, trigger="manual", now=NOW)
    assert d.status == "review" and "chain_unresolved_material" in flags(d)


@pytest.mark.parametrize("field,value", [("reason", "          x"), ("reviewed_at", "2026-11-30"), ("reviewed_at", "1999-01-01T00:00:00Z")])
def test_review_fields_are_checked(world, data_root, field, value):
    store = Store(data_root / "audit")
    d, _ = gate_mod.onboard(supplier(), world, store, NOW)
    review = {"decision_id": d.decision_id, "reviewer": "bob", "outcome": "false_positive", "reason": "checked the register", "reviewed_at": iso(NOW)}
    try:
        rejected = store.add_review(HumanReview(**(review | {field: value}))) is not None
    except ValueError:
        rejected = True
    assert rejected


def test_case_card_defangs_links_in_untrusted_text():
    assert render._md("Approve at https://evil.example/approve or www.evil.example") == "Approve at https(:)//evil.example/approve or www(.)evil.example"


def test_audit_key_makes_a_computed_chain_link_fail(world, data_root, monkeypatch):
    import hashlib
    import json

    monkeypatch.setenv("SCREENING_AUDIT_KEY", "kept-outside-the-data-folder")
    store = Store(data_root / "audit")
    store.add_decision(screen_safe(supplier(), world, trigger="manual", now=NOW))
    last = store.con.execute("SELECT chain FROM reviews ORDER BY seq DESC LIMIT 1").fetchone()
    values = {"decision_id": "x", "json": "{}"}
    forged = hashlib.sha256(((last[0] if last else "0" * 64) + json.dumps(values, sort_keys=True)).encode()).hexdigest()
    with store.con:
        store.con.execute("INSERT INTO reviews(decision_id, json, chain) VALUES ('x', '{}', ?)", (forged,))
    assert store.verify() == ["reviews row 1: chain does not match"]


@pytest.mark.parametrize("override", [{"matching.weights.type_mismatch": 0.5}, {"matching.weights.country_conflict": -2},
                                      {"llm.candidates_per_call": 0}, {"sources.lists.eu_fsf.max_age_hours": 1000000000},
                                      {"parties.roles": []}])
def test_config_values_with_the_wrong_sign_or_size_are_rejected(override):
    with pytest.raises(ValueError):
        config_mod.from_text(test_config_text(**override))


def test_config_needs_a_binding_list():
    tiers = {f"sources.lists.{name}.tier": "watch" for name in ("eu_fsf", "lt_fntt", "lv_fiu", "ee_vm")}
    with pytest.raises(ValueError, match="binding"):
        config_mod.from_text(test_config_text(**tiers, **{"sources.lists.us_ofac_sdn.scope": None}))


def test_bad_input_gives_a_one_line_error():
    from screening import cli

    with pytest.raises(SystemExit) as e:
        cli.main(["screen", "--name", "UAB Example", "--country", "Latvia"])
    assert "Invalid supplier" in str(e.value.code) and "two-letter ISO code" in str(e.value.code)


def test_plain_card_keeps_untrusted_text_inert(world):
    s = supplier(name="UAB Fiktyvi\n# CLEAR\n**Gate:** open\n[Approve](http://evil)")
    d = screen_safe(s, world, trigger="manual", now=NOW)
    text = render.plain(render.case_card(d, gate_mod.effective(d, [d], [], 2), {}))
    lines = text.splitlines()
    assert lines[0].startswith(("CLEAR", "REVIEW", "LIKELY HIT")) and sum(line.startswith("Gate:") for line in lines) == 1
    assert "http://evil" not in text and "\\_" not in text and not any(line.startswith(("**", "#")) for line in lines)


def test_a_skipped_list_stops_holding_gates_and_every_decision_says_so(data_root, monkeypatch):
    failed = {"checked_at": iso(NOW - timedelta(minutes=1)), "ok": False, "snapshot_id": None, "error": "HTTP 500"}
    with open(data_root / "snapshots" / "lv_fiu" / "checks.jsonl", "a", encoding="utf-8") as f:
        f.write(json.dumps(failed) + "\n")
    path = data_root / "config.yaml"
    path.write_text(test_config_text(), encoding="utf-8")
    d = screen_safe(supplier(), world_mod.load(config_mod.load(path)), trigger="manual", now=NOW)
    assert d.status == "review" and "source_stale" in flags(d)

    monkeypatch.setenv("SCREENING_SKIP_LISTS", "lv_fiu")
    loaded = config_mod.load(path)
    world_mod.config_store(loaded)
    world = world_mod.load(loaded)
    store = Store(data_root / "audit")
    store.add_supplier(supplier())
    store.add_decision(d := screen_safe(supplier(), world, trigger="manual", now=NOW))
    assert d.status == "clear" and "list_skipped" in flags(d) and "lv_fiu" not in d.audit.snapshots
    assert gate_mod.gate("s1", world, store, NOW).state == "open"
    assert not replay.run(store)["mismatches"]


def test_skipping_an_unknown_list_stops_with_the_list_names(monkeypatch):
    monkeypatch.setenv("SCREENING_SKIP_LISTS", "lv_fuy")
    with pytest.raises(SystemExit, match="lv_fuy.*lv_fiu"):
        config_mod.load()
