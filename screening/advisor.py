"""Claude's advice on uncertain matches. Advice never changes a status.

Code validates each reply and checks every quote against the stored list record. A failed reply gets
one retry with the errors; anything still invalid is dropped with a reason.
"""

import json
import re
import unicodedata
from dataclasses import dataclass, field
from typing import Protocol

from pydantic import ValidationError

from screening.config import ROOT, Llm
from screening.match import Entry
from screening.models import GroundedVerdict, ModelAdvice, ModelAdviceOutput
from screening.normalise import strip_hidden

MAX_RATIONALE = 800
MAX_SNIPPET = 400
MIN_SNIPPET = 8
# Subject fields a verdict may rely on, and the subject key that must hold a value for it.
NEEDS = {"birth_date": "birth_date", "identifier": "registration_number", "address": "address"}


USAGE_FIELDS = ("input_tokens", "output_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")


@dataclass(frozen=True)
class Reply:
    text: str
    stop_reason: str
    model: str
    usage: dict = field(default_factory=dict)


class Client(Protocol):
    def complete(self, system: str, messages: list[dict], schema: dict) -> Reply: ...


class AnthropicClient:
    """Live Claude call with structured outputs. Reads ANTHROPIC_API_KEY from the environment."""

    def __init__(self, llm: Llm):
        import anthropic

        self.llm = llm
        self.client = anthropic.Anthropic(timeout=llm.timeout_s)

    def request(self, system: str, messages: list[dict], schema: dict) -> dict:
        return {
            "model": self.llm.model,
            "max_tokens": self.llm.max_tokens,
            # One cache breakpoint after the system prompt, so repeated calls read it from cache.
            "system": [{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}],
            "messages": messages,
            "output_config": {"format": {"type": "json_schema", "schema": schema}, "effort": self.llm.effort},
            # A refused request is retried on a fallback model; the reply names the model that answered.
            "betas": ["server-side-fallback-2026-07-01"],
            "fallbacks": "default",
        }

    def complete(self, system: str, messages: list[dict], schema: dict) -> Reply:
        resp = self.client.beta.messages.create(**self.request(system, messages, schema))
        text = "".join(block.text for block in resp.content if block.type == "text")
        usage = {k: int(getattr(resp.usage, k, 0) or 0) for k in USAGE_FIELDS}
        return Reply(text=text, stop_reason=resp.stop_reason, model=resp.model, usage=usage)


class StaticClient:
    """Returns prepared replies in order. Used by tests and the eval's adversarial cases."""

    def __init__(self, replies: list[Reply]):
        self.replies = list(replies)
        self.calls: list[list[dict]] = []

    def complete(self, system: str, messages: list[dict], schema: dict) -> Reply:
        self.calls.append(messages)
        return self.replies.pop(0)


def schema() -> dict:
    return ModelAdviceOutput.model_json_schema()


def system_prompt(version: str) -> str:
    return (ROOT / "prompts" / f"{version}.md").read_text(encoding="utf-8")


_BRACKET_NAMES = ("ANGLE", "LESS-THAN", "GREATER-THAN", "CHEVRON", "ARROWHEAD", "GUILLEMET")


def _data(text: str | None) -> str:
    """Untrusted text as one line, without line breaks or tag brackets."""
    text = unicodedata.normalize("NFKC", strip_hidden(text or ""))
    text = "".join(" " if c in "<>" or any(n in unicodedata.name(c, "") for n in _BRACKET_NAMES) else c for c in text)
    return " ".join(text.split())


def sent_text(record_text: str) -> str:
    """A list record as the model sees it, line by line. Quotes are checked against this text."""
    return "\n".join(_data(line) for line in record_text.splitlines())


def user_message(subject: dict, entries: list[Entry]) -> str:
    lines = ["<subject>"] + [f"{k}: {_data(str(v))}" for k, v in subject.items() if v] + ["</subject>", "<candidates>"]
    for e in entries:
        if not re.fullmatch(r"[a-z_]+:[\w.-]+", e.record.record_id):
            raise ValueError(f"unexpected record id {e.record.record_id!r}")
        lines += [f'<candidate entity_id="{e.record.record_id}">', sent_text(e.record.text), "</candidate>"]
    lines.append("</candidates>")
    return "\n".join(lines)


def check(reply: Reply, entries: list[Entry], subject: dict | None = None) -> tuple[ModelAdviceOutput | None, str, list[str]]:
    """Validate and ground one reply. Returns (output, failure kind, errors)."""
    if reply.stop_reason == "refusal":
        return None, "model_output_invalid", ["the model refused"]
    if reply.stop_reason == "max_tokens":
        return None, "model_output_invalid", ["the output was cut off at max_tokens"]
    try:
        out = ModelAdviceOutput.model_validate_json(reply.text)
    except ValidationError as exc:
        errors = [f"{'.'.join(map(str, e['loc']))}: {e['msg']}" for e in exc.errors()][:10]
        return None, "model_output_invalid", errors

    errors = []
    sent = {e.record.record_id: e for e in entries}
    seen = [v.entity_id for v in out.verdicts]
    for missing in sorted(set(sent) - set(seen)):
        errors.append(f"no verdict for {missing}")
    for dup in sorted({i for i in seen if seen.count(i) > 1}):
        errors.append(f"more than one verdict for {dup}")
    for v in out.verdicts:
        if not strip_hidden(v.rationale).strip() or len(v.rationale) > MAX_RATIONALE:
            errors.append(f"{v.entity_id}: rationale must be 1 to {MAX_RATIONALE} visible characters")
        if not v.fields_relied_on:
            errors.append(f"{v.entity_id}: fields_relied_on is empty")
    if errors:
        return None, "model_output_invalid", errors

    for v in out.verdicts:
        entry = sent.get(v.entity_id)
        if entry is None:
            errors.append(f"{v.entity_id}: not one of the candidates sent")
            continue
        if not v.snippets:
            errors.append(f"{v.entity_id}: no snippet quoted")
        for snip in v.snippets:
            if len(snip.strip()) < MIN_SNIPPET or len(snip) > MAX_SNIPPET or snip not in sent_text(entry.record.text):
                errors.append(f"{v.entity_id}: snippet is not a verbatim quote of {MIN_SNIPPET}+ characters from the record: {snip[:80]!r}")
        if subject is not None:
            for field in v.fields_relied_on:
                if field in NEEDS and not subject.get(NEEDS[field]):
                    errors.append(f"{v.entity_id}: relies on {field}, but the subject has no {field}")
    if errors:
        return None, "model_output_ungrounded", errors
    return out, "", []


def advise(subject: dict, entries: list[Entry], llm: Llm, client: Client | None) -> ModelAdvice:
    base = {"model": llm.model, "prompt_version": llm.prompt_version}
    if client is None:
        return ModelAdvice(given=False, reason="model_not_configured", **base)

    system = system_prompt(llm.prompt_version)
    messages = [{"role": "user", "content": user_message(subject, entries)}]
    attempts, reason, usage = [], "", dict.fromkeys(USAGE_FIELDS, 0)
    for attempt in range(llm.max_retries + 1):
        try:
            reply = client.complete(system, messages, schema())
        except Exception as exc:
            attempts.append(f"error: {type(exc).__name__}: {exc}")
            return ModelAdvice(given=False, reason="model_error", attempts=attempts, usage=usage, **base)
        attempts.append(reply.text)
        for k in USAGE_FIELDS:
            usage[k] += reply.usage.get(k, 0)
        out, reason, errors = check(reply, entries, subject)
        if out is not None:
            links = {e.record.record_id: e.record.link for e in entries}
            verdicts = [GroundedVerdict(**v.model_dump(), link=links[v.entity_id]) for v in out.verdicts]
            return ModelAdvice(given=True, reason="given", verdicts=verdicts, attempts=attempts, usage=usage,
                               model=reply.model, prompt_version=llm.prompt_version)
        messages += [
            {"role": "assistant", "content": reply.text or "(empty)"},
            {"role": "user", "content": "Your output failed these checks. Return corrected JSON only.\n" + json.dumps(errors, ensure_ascii=False)},
        ]
    return ModelAdvice(given=False, reason=reason, attempts=attempts, usage=usage, **base)
