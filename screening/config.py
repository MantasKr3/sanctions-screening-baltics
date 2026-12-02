"""Load and validate config.yaml. Unknown keys and missing values stop the service."""

import hashlib
import os
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG = ROOT / "config.yaml"

# Comma-separated list names to leave out, for running while a list site is down. Never for production.
SKIP_ENV = "SCREENING_SKIP_LISTS"

Country = Literal["LT", "LV", "EE"]
Status = Literal["clear", "review", "likely_hit"]


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Http(Strict):
    user_agent: str
    timeout_s: int


class ListScope(Strict):
    """Entries of a watch list that are screened: any listed programme or address country keeps an entry."""

    programmes: list[str] = []
    address_countries: list[str] = []


class ListSource(Strict):
    publisher: str
    parser: str
    tier: Literal["binding", "watch"]
    max_age_hours: int = Field(gt=0, le=24 * 31)
    max_count_drop_pct: float
    files: dict[str, str]
    scope: ListScope | None = None

    @model_validator(mode="after")
    def _binding_lists_in_full(self):
        if self.scope is not None and self.tier == "binding":
            raise ValueError("a binding list is screened in full; remove its scope")
        return self


class RegisterSource(Strict):
    publisher: str
    parser: str
    max_age_hours: int = Field(gt=0, le=24 * 366)
    max_count_drop_pct: float
    files: dict[str, str]


class Sources(Strict):
    lists: dict[str, ListSource]
    registers: dict[Country, RegisterSource]
    # Lists left out through SKIP_ENV. The stored config keeps them, so every decision records the skip.
    skipped: list[str] = []

    @model_validator(mode="after")
    def _a_binding_list(self):
        if not any(s.tier == "binding" for s in self.lists.values()):
            raise ValueError("at least one list must be binding")
        return self


class Band(Strict):
    lower: float = Field(ge=0, le=1)
    upper: float = Field(ge=0, le=1)

    @model_validator(mode="after")
    def _ordered(self):
        if self.lower > self.upper:
            raise ValueError("the lower threshold is above the upper one")
        return self


class WatchLine(Strict):
    company: float = Field(ge=0, le=1)
    person: float = Field(ge=0, le=1)


class Thresholds(Strict):
    company: Band
    person: Band
    watch_min: WatchLine
    margin: float
    eval_run: str | None


class Weights(Strict):
    patronymic: float = Field(ge=0, le=1)
    middle_name: float = Field(ge=0, le=1)
    containment: float = Field(ge=0, le=1)
    containment_min: float = Field(ge=0, le=1)
    # Penalties subtract and bonuses add; the signs are fixed so a config edit cannot turn one into the other.
    type_mismatch: float = Field(ge=-1, le=0)
    country_conflict: float = Field(ge=-1, le=0)
    birth_date_match: float = Field(ge=0, le=1)
    birth_date_conflict: float = Field(ge=-1, le=0)


class Matching(Strict):
    token_match_min: float = Field(gt=0, le=1)
    max_candidates: int = Field(ge=1, le=200)
    weights: Weights
    thresholds: Thresholds
    distinctive_min: float = Field(ge=0, le=1)
    common_token_share: float = Field(gt=0, le=1)
    common_list_share: float = Field(gt=0, le=1)
    name_mismatch_min: float = Field(ge=0, le=1)
    stopwords: list[str]
    aliases: dict[str, str]
    legal_forms: list[str]


class Parties(Strict):
    enabled: bool
    roles: list[Literal["owner", "beneficial_owner", "director"]] = Field(min_length=1)
    triggers: list[Literal["onboarding", "supplier_change", "list_change", "quarterly", "transaction", "manual", "eval"]]


class Ownership(Strict):
    threshold_pct: float = Field(gt=0, le=100)
    near_threshold_pct: float = Field(ge=0, le=100)
    high_risk_countries: list[str]
    low_risk_owner_countries: list[str]

    @model_validator(mode="after")
    def _ordered(self):
        if self.near_threshold_pct > self.threshold_pct:
            raise ValueError("near_threshold_pct is above threshold_pct")
        return self


class Llm(Strict):
    model: str
    effort: Literal["low", "medium", "high", "xhigh", "max"]
    send_natural_persons: bool
    max_retries: int = Field(ge=0, le=3)
    timeout_s: int
    max_tokens: int
    candidates_per_call: int = Field(ge=1, le=10)
    prompt_version: str


class Review(Strict):
    lift_confirmed_hit_reviewers: int = Field(ge=1, le=5)


class Targets(Strict):
    deterministic_likely_hit_pct: float
    false_likely_hit_per_1000: float
    imperfect_data_pct: float
    invalid_advice_accepted: int
    injection_status_lowered: int
    replay_mismatches: int
    self_approvals_accepted: int


class Eval(Strict):
    seed: int
    heldout_share: float
    min_heldout_positives: int
    positive_entities: int
    recall_policy: dict[Literal["company", "person"], float]
    negatives_per_country: int
    near_misses_per_country: int
    targets: Targets


class Config(Strict):
    http: Http
    sources: Sources
    matching: Matching
    parties: Parties
    ownership: Ownership
    llm: Llm
    review: Review
    eval: Eval


class Loaded(BaseModel):
    """A validated config with the hash of the exact text it came from."""

    model_config = ConfigDict(frozen=True)

    cfg: Config
    text: str
    hash: str


def load(path: Path | None = None) -> Loaded:
    text = (path or DEFAULT_CONFIG).read_text(encoding="utf-8")
    if names := os.environ.get(SKIP_ENV, "").replace(",", " ").split():
        text = skip_lists(text, names)
    return from_text(text)


def skip_lists(text: str, names: list[str]) -> str:
    """Config text without the named lists, which are then neither screened nor checked for freshness."""
    data = yaml.safe_load(text)
    lists = data["sources"]["lists"]
    if unknown := [n for n in names if n not in lists]:
        raise SystemExit(f"{SKIP_ENV} names unknown list(s) {', '.join(unknown)}. The lists are {', '.join(lists)}.")
    for name in names:
        lists.pop(name, None)
    data["sources"]["skipped"] = sorted(set(names))
    return yaml.safe_dump(data, allow_unicode=True, sort_keys=False)


def from_text(text: str) -> Loaded:
    cfg = Config.model_validate(yaml.safe_load(text))
    digest = "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest()
    return Loaded(cfg=cfg, text=text, hash=digest)


def load_env(path: Path = ROOT / ".env") -> None:
    """Read KEY=VALUE lines from .env into the environment, without overriding set values."""
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        if value.strip() and not os.environ.get(key.strip()):
            os.environ[key.strip()] = value.strip().strip('"')


def data_dir() -> Path:
    """SCREENING_DATA_DIR, or ./data; a relative path is taken from the project folder, not the shell's."""
    path = Path(os.environ.get("SCREENING_DATA_DIR") or "data")
    return path if path.is_absolute() else ROOT / path
