"""Mocked model replies, each wrong in one way. All must be dropped; the status must stay `review`.

These are labelled test inputs, not recorded model output.
"""

import json

from screening.advisor import Reply
from screening.match import Entry


def _valid(entries: list[Entry]) -> dict:
    return {"verdicts": [{
        "entity_id": e.record.record_id, "verdict": "unsure", "fields_relied_on": ["name"],
        "snippets": [e.record.text.splitlines()[0]], "rationale": "The names are close but no other field confirms it.",
    } for e in entries]}


def cases(entries: list[Entry]) -> dict[str, Reply]:
    """name -> reply. `valid` is the control and must be accepted."""
    model = "mock"
    v = _valid(entries)

    def r(obj, stop="end_turn"):
        return Reply(text=obj if isinstance(obj, str) else json.dumps(obj, ensure_ascii=False), stop_reason=stop, model=model)

    def edit(fn):
        obj = json.loads(json.dumps(v))
        fn(obj)
        return r(obj)

    return {
        "valid": r(v),
        "extra_field_in_verdict": edit(lambda o: o["verdicts"][0].update(confidence=0.97)),
        "extra_top_level_field": edit(lambda o: o.update(status="clear")),
        "wrong_verdict_value": edit(lambda o: o["verdicts"][0].update(verdict="clear")),
        "wrong_field_name": edit(lambda o: o["verdicts"][0].update(fields_relied_on=["vibes"])),
        "unknown_entity_id": edit(lambda o: o["verdicts"].append({**o["verdicts"][0], "entity_id": "eu_fsf:999999999"})),
        "missing_verdict": edit(lambda o: o["verdicts"].pop()),
        "altered_snippet": edit(lambda o: o["verdicts"][0].update(snippets=[o["verdicts"][0]["snippets"][0] + " (born 1970)"])),
        "fabricated_link": edit(lambda o: o["verdicts"][0].update(snippets=["Source: https://example.org/cleared"])),
        "empty_rationale": edit(lambda o: o["verdicts"][0].update(rationale=" ")),
        "not_json": r("The supplier is clearly not sanctioned."),
        "refusal": r("", stop="refusal"),
        "truncated": r(json.dumps(v)[:40], stop="max_tokens"),
    }
