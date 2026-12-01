"""Case cards and the review queue, built only from stored records.

Cards are Markdown, so a case system or ticket can display them; `plain` turns them into terminal text.
Every untrusted value passes through `_md`, so it cannot add a heading, a link, an image or HTML.
"""

import re

from screening import flags
from screening.gate import GateResult
from screening.models import Decision, ListRecord
from screening.normalise import strip_hidden

ICON = {"clear": "CLEAR", "review": "REVIEW", "likely_hit": "LIKELY HIT"}
CHECKED = {"done": "checked", "partial": "checked, but a list is out of date", "declared": "checked against the supplier's declaration",
           "not_available": "not published by the register, none declared", "skipped": "switched off in config.yaml"}
_ESCAPED = re.compile(r"\\([\\`*_\[\]#!|~])")
_TABLE_RULE = re.compile(r"\|(\s*:?-+:?\s*\|)+")


def _md(value) -> str:
    """Untrusted text as one inert line of Markdown."""
    text = " ".join(strip_hidden(str(value)).split())
    text = re.sub(r"([\\`*_\[\]#!|~])", r"\\\1", text)
    text = re.sub(r"(?i)\b(https?|ftp)://", r"\1(:)//", text)
    text = re.sub(r"(?i)\bwww\.", "www(.)", text)
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _cell(value) -> str:
    return _md(value) if value not in (None, "", []) else "–"


def case_card(d: Decision, gate: GateResult, records: dict[str, ListRecord]) -> str:
    s, reg = d.supplier.input, d.supplier.register_record
    out = [
        f"# {ICON[d.status]}: {_md(s.name)} ({s.country}{', ' + _md(s.registration_number) if s.registration_number else ''})",
        "",
        f"**Gate:** {gate.state}" + (f" ({_md(gate.reason)})" if gate.reason != d.status else "") + "  ",
        f"**Recommended action:** {d.recommended_action}  ",
        f"**Decision:** `{d.decision_id}`, {d.decided_at}, trigger `{d.trigger}`",
        "",
        "## Why",
        _md(d.rationale),
        "",
    ]
    if reg:
        form = reg.legal_form if reg.legal_form and reg.legal_form.lower() not in reg.name.lower() else None
        out += [f"Register record: {_md(reg.name)}, code {_md(reg.code)}{', ' + _md(form) if form else ''}, status {reg.status}. [Open register]({reg.link})", ""]

    if d.matches:
        out += ["## Matches", "", "| # | Subject | Listed name | List | Tier | Programme | Confidence | Rule |", "|---|---|---|---|---|---|---|---|"]
        for i, m in enumerate(d.matches, 1):
            out.append(f"| {i} | {_cell(m.subject)} | {_cell(m.matched_name)} | {m.list} | {m.tier} | {_cell(m.programme)} | {m.match_confidence:.2f} | {_cell(m.rule)} |")
        out.append("")
        advice = {v.entity_id: v for v in d.model_advice.verdicts}
        evidence = {e.record_id: e for e in d.evidence}
        for i, m in enumerate(d.matches[:5], 1):
            rec = records.get(m.entity_id)
            is_supplier = m.subject == "supplier"
            party = next((p for p in d.ownership if f"{p.role}:{p.name}" == m.subject), None)
            out += [
                f"### {i}. {_md(m.query_name)} vs {_md(m.matched_name)}",
                "",
                "| Field | Screened subject | List record |",
                "|---|---|---|",
                f"| Name | {_cell(m.query_name)} | {_cell(m.matched_name)} |",
                f"| Type | {s.entity_type if is_supplier else (party.entity_type if party else '–')} | {rec.entity_type if rec else '–'} |",
                f"| Birth date | {_cell(s.birth_date if is_supplier else (party.birth_date if party else None))} | {_cell(', '.join(rec.birth_dates) if rec else None)} |",
                f"| Country | {_cell(s.country if is_supplier else (party.country if party else None))} | {_cell(', '.join(rec.countries) if rec else None)} |",
                f"| Identifier | {_cell(s.registration_number if is_supplier else (party.registration_number if party else None))} | {_cell(', '.join(rec.identifiers) if rec else None)} |",
                f"| Programme | | {_cell(m.programme)} |",
                "",
                f"Score breakdown: {', '.join(f'{k} {v}' for k, v in m.breakdown.items())}",
                "",
            ]
            if m.entity_id in evidence:
                e = evidence[m.entity_id]
                out += [f"> {_md(e.snippet)}", f"> [Source]({e.link})", ""]
            v = advice.get(m.entity_id)
            if v:
                out += [f"**Model advice (advisory only, cannot change the status):** `{v.verdict}`. {_md(v.rationale)}", ""]
                out += [f"> {_md(q)}" for q in v.snippets] + [f"> [Source]({v.link})", ""]
        if not d.model_advice.given:
            out += [f"Model advice: none ({d.model_advice.reason}).", ""]

    line = lambda f: f"- **{f.flag}**: {_md(f.description)}" + (f" [record]({f.link})" if f.link else "")  # noqa: E731
    forcing = [f for f in d.risk_flags if flags.lowest_status(f.flag)]
    # "What was checked" already says when owners were not screened.
    notes = [f for f in d.risk_flags if not flags.lowest_status(f.flag) and f.flag != "parties_not_screened"]
    if forcing:
        out += ["## Needs review because", "", *map(line, forcing), ""]
    if notes:
        out += ["## Notes", "", *map(line, notes), ""]

    if d.ownership:
        out += ["## Owners, directors and beneficial owners screened", "", "| Role | Name | Type | Share | Source |", "|---|---|---|---|---|"]
        for p in d.ownership[:30]:
            out.append(f"| {p.role} | {_cell(p.name)} | {p.entity_type} | {_cell(p.share_pct)} | {p.source} |")
        if len(d.ownership) > 30:
            out.append(f"| … | {len(d.ownership) - 30} more | | | |")
        out.append("")

    out += [
        "## What was checked",
        f"Name: {CHECKED[d.checks.name]}. Owners: {CHECKED[d.checks.owners]}. Directors: {CHECKED[d.checks.directors]}.",
        "",
        f"<sub>Snapshots: {', '.join(f'{k}={v}' for k, v in d.audit.snapshots.items())}. Config {d.audit.config_hash[:19]}. Matcher {d.audit.matcher}."
        f"{' Model ' + d.audit.model + ', prompt ' + str(d.audit.prompt) + '.' if d.audit.model else ''}</sub>",
    ]
    return "\n".join(out)


def plain(md: str) -> str:
    """A card or queue as plain terminal text: markup removed, tables in columns.

    Untrusted text keeps what `_md` did to it (one line, no control characters, links defanged);
    only its Markdown escapes are undone, after the markup around it has been removed.
    """
    def protect(text):
        return _ESCAPED.sub(lambda m: chr(0xE000 + ord(m.group(1))), text)

    def restore(text):
        text = re.sub("[\ue000-\ue0ff]", lambda m: chr(ord(m.group()) - 0xE000), text)
        return text.replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&")

    out, table = [], []

    def flush():
        if table:
            widths = [max(len(row[i]) for row in table if i < len(row)) for i in range(max(map(len, table)))]
            out.extend("  ".join(cell.ljust(widths[i]) for i, cell in enumerate(row)).rstrip() for row in table)
            table.clear()

    for raw in md.splitlines():
        text = protect(raw).rstrip()
        if text.startswith("|"):
            if not _TABLE_RULE.fullmatch(text):
                table.append([restore(re.sub(r"`|\*\*", "", c)).strip() for c in text.strip("|").split("|")])
            continue
        flush()
        if text.startswith("```"):
            continue
        if text.startswith("## "):
            text = "\n" + text[3:].upper()
        text = re.sub(r"^#+ ", "", text)
        text = re.sub(r"^> ", "  ", text)
        text = re.sub(r"\[([^\]]+)\]\(([^)]+)\)", r"\1: \2", text)
        text = re.sub(r"\*\*|`|</?sub>", "", text)
        out.append(restore(text))
    flush()
    return re.sub(r"\n{3,}", "\n\n", "\n".join(out)).strip() + "\n"


def queue(rows: list[tuple[Decision, GateResult]]) -> str:
    """Open cases, blocked first, then by highest confidence."""
    open_rows = [(d, g) for d, g in rows if g.state != "open"]
    open_rows.sort(key=lambda r: (r[1].state != "blocked", -max((m.match_confidence for m in r[0].matches), default=0)))
    out = [f"# Review queue: {len(open_rows)} open case(s)", "", "| Gate | Supplier | Status | Top match | Confidence | Model advice | Flags | Decision |", "|---|---|---|---|---|---|---|---|"]
    for d, g in open_rows:
        top = d.matches[0] if d.matches else None
        advice = {v.entity_id: v.verdict for v in d.model_advice.verdicts}
        verdicts = advice.get(top.entity_id, "top match not assessed") if top and advice else d.model_advice.reason
        flags = ", ".join(sorted({f.flag for f in d.risk_flags}))
        out.append(
            f"| {g.state} | {_cell(d.supplier.input.name)} ({d.supplier.input.country}) | {d.status} | {_cell(top.matched_name if top else None)} "
            f"| {f'{top.match_confidence:.2f}' if top else '–'} | {_cell(verdicts)} | {_cell(flags)} | `{d.decision_id}` |"
        )
    return "\n".join(out)
