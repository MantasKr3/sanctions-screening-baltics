"""Status from scores and rules. The model takes no part here.

Each rule that fires gives a Finding with the status it forces. The decision takes the highest.
Rules cannot be switched off; config.yaml sets the thresholds and tiers they use.
"""

from dataclasses import dataclass

from screening.config import Config
from screening.match import Scored
from screening.models import Party
from screening.normalise import fold

ORDER = {"clear": 0, "review": 1, "likely_hit": 2}


@dataclass
class Finding:
    status: str
    rule: str
    subject: str
    scored: Scored | None = None


def highest(statuses) -> str:
    return max(statuses, key=ORDER.__getitem__, default="clear")


def classify(s: Scored, entity_type: str, cfg: Config) -> tuple[str, str] | None:
    """Status and rule for one candidate, or None when it is below every band."""
    band = getattr(cfg.matching.thresholds, entity_type)
    conflict = "type_mismatch" in s.breakdown or "birth_date_conflict" in s.breakdown
    if s.entry.tier == "binding":
        if s.identifier:
            return "likely_hit", "identifier_match"
        if s.exact and s.distinctive and not conflict:
            return "likely_hit", "exact_name"
        # One-word listed names (Kometa, Aurora) are ordinary business words, so they reach review at most.
        if s.score >= band.upper and s.distinctive and s.listed_words >= 2:
            return "likely_hit", "score_upper"
        if s.score >= band.lower:
            return "review", "score_band"
        # A wrong birth year or entity type lowers a full, distinctive name match by one step at most.
        if conflict and s.distinctive and s.breakdown.get("name", 0) >= band.lower and s.breakdown.get("coverage_supplier", 0) >= 0.99:
            return "review", "name_with_conflict"
        if "inside_listed" in s.breakdown and "type_mismatch" not in s.breakdown:
            return "review", "name_inside_listed"
        return None
    watch_line = getattr(cfg.matching.thresholds.watch_min, entity_type)
    if s.identifier or s.score >= max(band.lower, watch_line):
        return "review", "watch_match"
    return None


def subject_findings(subject: str, entity_type: str, results: list[Scored], cfg: Config) -> list[Finding]:
    findings = []
    for s in results:
        hit = classify(s, entity_type, cfg)
        if hit:
            findings.append(Finding(hit[0], hit[1], subject, s))
    return findings


def ambiguous(findings: list[Finding]) -> bool:
    """Two different records at review level that nothing separates."""
    uncertain = {f.scored.entry.record.record_id for f in findings if f.rule == "score_band"}
    return len(uncertain) >= 2 and not any(f.status == "likely_hit" for f in findings)


@dataclass
class PartyResult:
    party: Party
    findings: list[Finding]

    def listed_finding(self) -> Finding | None:
        """The finding that makes this party count as listed for the ownership sum.

        A likely hit counts. So does, for a person, a review-level match where every word of the
        party's name agrees with a distinctive listed name, because registers drop the patronymic.
        """
        for f in self.findings:
            if f.status == "likely_hit":
                return f
        for f in self.findings:
            if (self.party.entity_type == "person" and f.rule == "score_band" and f.scored.distinctive
                    and f.scored.breakdown.get("coverage_supplier", 0) >= 0.99):
                return f
        return None

    @property
    def listed(self) -> bool:
        return self.listed_finding() is not None


def ownership_findings(results: list[PartyResult], cfg: Config) -> tuple[list[Finding], list[str]]:
    """Listed owners' shares add up. 50% or more makes the supplier a likely hit.

    A person's share is the sum of their owner rows, or their beneficial-owner share when that is
    higher, so the same person listed in both roles is not counted twice.
    """
    findings, flags = [], []
    owned: dict[str, float] = {}
    benefits: dict[str, float] = {}
    unknown_share, first_listed = False, None
    for r in results:
        subject = f"{r.party.role}:{r.party.name}"
        # A listed party's own likely_hit becomes a review of the supplier unless ownership crosses the threshold.
        for f in r.findings:
            if f.status == "review":
                findings.append(Finding("review", f.rule, subject, f.scored))
        if not r.listed:
            continue
        best = r.listed_finding()
        first_listed = first_listed or best
        if r.party.role in ("owner", "beneficial_owner"):
            who = fold(r.party.name)
            if r.party.share_pct is None:
                unknown_share = True
            elif r.party.role == "owner":
                owned[who] = owned.get(who, 0.0) + r.party.share_pct
            else:
                benefits[who] = max(benefits.get(who, 0.0), r.party.share_pct)
        findings.append(Finding("review", "listed_party", subject, best.scored))

    listed_owner_share = sum(max(owned.get(w, 0.0), benefits.get(w, 0.0)) for w in owned.keys() | benefits.keys())
    if listed_owner_share >= cfg.ownership.threshold_pct:
        findings.append(Finding("likely_hit", "ownership_threshold", "owners:combined listed owners", first_listed.scored))
    elif listed_owner_share >= cfg.ownership.near_threshold_pct:
        flags.append("listed_owner_near_threshold")
    if unknown_share:
        flags.append("request_information")
    return findings, flags
