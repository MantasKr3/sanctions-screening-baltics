"""Data shapes: supplier input, list and register records, the decision record, model advice."""

import re
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from screening.config import Country, Status

EntityType = Literal["company", "person"]
Role = Literal["owner", "director", "beneficial_owner"]
Tier = Literal["binding", "watch"]
CheckState = Literal["done", "declared", "partial", "not_available", "skipped"]
Action = Literal["proceed", "hold_for_review", "block_and_escalate", "request_information"]
Trigger = Literal["onboarding", "list_change", "quarterly", "supplier_change", "transaction", "manual", "eval"]
Field_ = Literal["name", "alias", "birth_date", "country", "identifier", "address", "entity_type", "programme"]


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


# Supplier input. Every text field is untrusted, so lengths are bounded.

DATE_FORMATS = ("%Y-%m-%d", "%d.%m.%Y", "%d/%m/%Y", "%d-%m-%Y", "%Y.%m.%d", "%Y/%m/%d")


def iso_date(value) -> str | None:
    """A birth date as YYYY-MM-DD or YYYY. Baltic DD.MM.YYYY is read, not mistaken for a conflict."""
    if value is None or not str(value).strip():
        return None
    text = str(value).strip()
    if re.fullmatch(r"\d{4}", text):
        return text
    for fmt in DATE_FORMATS:
        try:
            return datetime.strptime(text, fmt).date().isoformat()
        except ValueError:
            pass
    raise ValueError(f"birth date {text!r} is not a date; use YYYY-MM-DD, DD.MM.YYYY or YYYY")


def country_code(value) -> str | None:
    if value is None or not str(value).strip():
        return None
    code = str(value).strip().upper()
    if not re.fullmatch(r"[A-Z]{2}", code):
        raise ValueError(f"country {value!r} is not a two-letter ISO code")
    return code


class DeclaredParty(Strict):
    name: str = Field(min_length=1, max_length=300)
    role: Role
    entity_type: EntityType = "person"
    share_pct: float | None = Field(default=None, ge=0, le=100)
    country: str | None = Field(default=None, max_length=2)
    birth_date: str | None = Field(default=None, max_length=10)
    registration_number: str | None = Field(default=None, max_length=40)

    _dates = field_validator("birth_date", mode="before")(iso_date)
    _countries = field_validator("country", mode="before")(country_code)


class Supplier(Strict):
    # Plain ids only, so "L-1", "L-1 " and "L-1\u200b" cannot be three suppliers.
    supplier_id: str = Field(min_length=1, max_length=80, pattern=r"^[A-Za-z0-9][A-Za-z0-9._:-]*$")
    name: str = Field(min_length=1, max_length=300)
    # Any ISO country. Registers cover LT, LV and EE; elsewhere only names are screened.
    country: str = Field(min_length=2, max_length=2)
    entity_type: EntityType
    registration_number: str | None = Field(default=None, max_length=40)
    vat_number: str | None = Field(default=None, max_length=40)
    address: str | None = Field(default=None, max_length=500)
    birth_date: str | None = Field(default=None, max_length=10)
    declared_parties: list[DeclaredParty] = Field(default_factory=list, max_length=50)
    # Required when a supplier is onboarded (gate.onboard); optional for an ad hoc screen.
    submitted_by: str | None = Field(default=None, max_length=120)

    _dates = field_validator("birth_date", mode="before")(iso_date)
    _countries = field_validator("country", mode="before")(country_code)


# Records held in-house.


class ListRecord(Strict):
    record_id: str
    source: str
    entity_type: Literal["person", "company", "other"]
    names: list[str]
    birth_dates: list[str] = []
    countries: list[str] = []
    # Address countries as the source writes them. Used to scope a watch list.
    address_countries: list[str] = []
    identifiers: list[str] = []
    programme: str | None = None
    reference: str | None = None
    link: str
    listed_on: str | None = None
    controlled_by: list[str] = []
    text: str


class RegisterEntity(Strict):
    country: Country
    code: str
    name: str
    legal_form: str | None = None
    status: Literal["active", "deregistered", "liquidation", "insolvent", "other"]
    status_text: str | None = None
    address: str | None = None
    foreign_participants: int | None = None
    link: str


class Party(Strict):
    name: str
    role: Role
    entity_type: EntityType
    share_pct: float | None = None
    country: str | None = None
    birth_date: str | None = None
    registration_number: str | None = None
    source: Literal["register", "declared"]
    source_ref: str | None = None


class SanctionLink(Strict):
    """A register's own note that a company's member, officer or owner is on a list."""

    entity_code: str
    party_name: str
    role: str
    list_name: str
    programme: str | None = None
    legal_base: str | None = None
    link: str


# Decision record.


class Match(Strict):
    entity_id: str
    matched_name: str
    list: str
    programme: str | None
    tier: Tier
    matched_fields: list[Field_]
    match_confidence: float
    breakdown: dict[str, float]
    rule: str | None
    subject: str
    query_name: str


class Evidence(Strict):
    record_id: str
    link: str
    snippet: str


class RiskFlag(Strict):
    flag: str
    description: str
    link: str | None = None


class Checks(Strict):
    name: CheckState
    owners: CheckState
    directors: CheckState


class AdviceVerdict(Strict):
    entity_id: str
    verdict: Literal["match", "no_match", "unsure"]
    fields_relied_on: list[Field_]
    snippets: list[str]
    rationale: str


class ModelAdviceOutput(Strict):
    """The only shape the model may return."""

    verdicts: list[AdviceVerdict]


class GroundedVerdict(AdviceVerdict):
    """A verdict that passed grounding, with the source link of its record. Code adds the link; the model never writes one."""

    link: str


class ModelAdvice(Strict):
    given: bool
    reason: str
    verdicts: list[GroundedVerdict] = []
    attempts: list[str] = []
    usage: dict[str, int] = {}
    model: str | None = None
    prompt_version: str | None = None


class SupplierView(Strict):
    input: Supplier
    normalised_names: list[str]
    register_record: RegisterEntity | None
    record_hash: str


class Audit(Strict):
    snapshots: dict[str, str]
    config_hash: str
    matcher: str
    model: str | None
    prompt: str | None


class Decision(Strict):
    schema_version: Literal["decision.v1"] = "decision.v1"
    decision_id: str
    decided_at: str
    trigger: Trigger
    supplier: SupplierView
    status: Status
    matches: list[Match]
    evidence: list[Evidence]
    ownership: list[Party]
    risk_flags: list[RiskFlag]
    checks: Checks
    recommended_action: Action
    rationale: str
    model_advice: ModelAdvice
    fingerprint: str
    audit: Audit


class HumanReview(Strict):
    decision_id: str
    reviewer: str = Field(min_length=1, max_length=120)
    outcome: Literal["confirmed_hit", "false_positive", "escalated"]
    reason: str = Field(min_length=10, max_length=2000)
    reviewed_at: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")

    @field_validator("reviewed_at")
    @classmethod
    def _timestamp(cls, value: str) -> str:
        datetime.fromisoformat(value.replace("Z", "+00:00"))
        return value

    @field_validator("reason")
    @classmethod
    def _visible(cls, value: str) -> str:
        if len("".join(value.split())) < 10:
            raise ValueError("reason needs at least 10 visible characters")
        return value
