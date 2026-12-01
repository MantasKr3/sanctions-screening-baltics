"""Find and score list candidates for one name.

Candidates: every list record that shares a close token or an identifier with the query.
Score: rarity-weighted share of words matched on both sides (an F1 over words), then adjusted
for entity type, country and birth date. Every score carries its breakdown.
"""

import re
from collections import defaultdict
from dataclasses import dataclass, field, replace
from functools import lru_cache

from rapidfuzz import process
from rapidfuzz.distance import OSA, JaroWinkler

from screening.config import Matching
from screening.lists import norm_id, record_hash
from screening.models import ListRecord
from screening.normalise import Name, Normaliser, Token, joined
from screening.rarity import Rarity

# Patronymics after the skeleton: -ovich, -evich, -ovych, -ovitj, -avitj, -ovna, -ivna.
PATRONYMIC = re.compile(r"(ov|ev|av|iv)(ic|ih|iti|na)$")
# A person's initial (Y. Prigozhin) agrees with a first name that starts with it, just above the word cutoff.
INITIAL_SIM = 0.9
# Words of four or more letters one slip apart (a wrong, missing, extra or swapped letter) count as a match
# at the word cutoff.
SLIP_SIM = 0.86
SLIP_MIN_LETTERS = 4
# Words scored per name. Names over 12 words already go to review (screen.LONG_NAME_WORDS).
MAX_WORDS = 24


@dataclass(frozen=True)
class Query:
    name: Name
    entity_type: str
    country: str | None = None
    birth_date: str | None = None
    identifiers: tuple[str, ...] = ()


@dataclass
class Entry:
    record: ListRecord
    tier: str
    names: list[Name]
    ids: set[str]
    hash: str
    # Position in record.names of each name; joined-hyphen variants point at their original.
    sources: list[int]


@dataclass
class Scored:
    entry: Entry
    score: float
    matched_name: str
    matched_alias: bool
    distinctive: bool
    exact: bool
    identifier: bool
    breakdown: dict[str, float] = field(default_factory=dict)
    fields: list[str] = field(default_factory=list)
    # Words in the matched listed name. One-word names are ordinary business words, so they reach review at most.
    listed_words: int = 0


@lru_cache(maxsize=500_000)
def token_sim(a: frozenset[str], b: frozenset[str], initials: bool = False) -> float:
    """Jaro-Winkler similarity of the closest pair of forms."""
    best = max(JaroWinkler.normalized_similarity(x, y) for x in a for y in b)
    if initials and best < INITIAL_SIM and _initial(a, b):
        return INITIAL_SIM
    # Jaro-Winkler under-scores a slip near the start of a word (tank, bank: 0.83).
    if best < SLIP_SIM and any(_one_slip(x, y) for x in a for y in b):
        return SLIP_SIM
    return best


def _one_slip(x: str, y: str) -> bool:
    return min(len(x), len(y)) >= SLIP_MIN_LETTERS and OSA.distance(x, y, score_cutoff=1) == 1


def _initial(a: frozenset[str], b: frozenset[str]) -> bool:
    """One side is a single letter and the other side's word starts with it."""
    return any(len(x) == 1 and len(y) > 1 and y[0] == x or len(y) == 1 and len(x) > 1 and x[0] == y for x in a for y in b)


def _split_camel(text: str) -> str:
    """AlisherUsmanov -> Alisher Usmanov."""
    return "".join(c + " " if c.islower() and n.isupper() else c for c, n in zip(text, text[1:] + " "))


def _type(entity_type: str) -> str:
    return "person" if entity_type == "person" else "company"


class ListIndex:
    def __init__(self, records: list[tuple[ListRecord, str]], norm: Normaliser, rarity: Rarity, cfg: Matching):
        self.norm, self.rarity, self.cfg = norm, rarity, cfg
        self.entries: list[Entry] = []
        self.by_form: dict[str, set[tuple[int, int, int]]] = defaultdict(set)
        self.by_id: dict[str, set[int]] = defaultdict(set)
        self.by_key: dict[str, set[int]] = defaultdict(set)
        for i, (rec, tier) in enumerate(records):
            names = [norm.name(n, _type(rec.entity_type)) for n in rec.names]
            sources = list(range(len(names)))
            # Hyphenated names are also written joined (Al-Zahrani, Alzahrani), so both are indexed.
            for k, n in enumerate(rec.names):
                if (j := joined(n)) is not None:
                    names.append(norm.name(j, _type(rec.entity_type)))
                    sources.append(k)
            self.entries.append(Entry(rec, tier, names, set(rec.identifiers), record_hash(rec), sources))
            for n, name in enumerate(names):
                self.by_key[name.key].add(i)
                for t, tok in enumerate(name.tokens):
                    for form in tok.forms:
                        self.by_form[form].add((i, n, t))
            for ident in rec.identifiers:
                self.by_id[ident].add(i)
        self.vocab = list(self.by_form)

    @lru_cache(maxsize=300_000)
    def _near(self, form: str) -> frozenset[str]:
        """Vocabulary forms close enough to `form` to score as a match.

        Retrieval uses the scoring cutoff, so a word that can score as a match is always fetched.
        """
        found = process.extract(form, self.vocab, scorer=JaroWinkler.normalized_similarity, score_cutoff=self.cfg.token_match_min, limit=None)
        if len(form) >= SLIP_MIN_LETTERS:
            found += [hit for hit in process.extract(form, self.vocab, scorer=OSA.distance, score_cutoff=1, limit=None)
                      if len(hit[0]) >= SLIP_MIN_LETTERS]
        return frozenset(other for other, _, _ in found)

    def candidates(self, q: Query) -> list[int]:
        """Records ranked by how much of their shortest name the query covers, then by matched rarity.

        Ranking by the query's own words would let padding (many rare extra words) push the real record out.
        """
        hits: dict[int, float] = defaultdict(float)
        covered: dict[tuple[int, int], set[int]] = defaultdict(set)
        for tok in q.name.tokens:
            weight = self.rarity.weight(tok.primary, q.entity_type)
            found: set[tuple[int, int, int]] = set()
            for form in tok.forms:
                if len(form) <= 2:
                    found |= self.by_form.get(form, set())
                    continue
                for other in self._near(form):
                    found |= self.by_form[other]
            for i in {f[0] for f in found}:
                hits[i] += weight
            for i, n, t in found:
                covered[(i, n)].add(t)
        coverage: dict[int, float] = defaultdict(float)
        for (i, n), toks in covered.items():
            coverage[i] = max(coverage[i], len(toks) / len(self.entries[i].names[n].tokens))
        for ident in q.identifiers:
            for i in self.by_id.get(ident, ()):
                hits[i] += 10.0
                coverage[i] = 1.0
        ranked = sorted(hits, key=lambda i: coverage[i] * hits[i], reverse=True)
        return _per_tier(ranked, lambda i: self.entries[i].tier, self.cfg.max_candidates * 6)

    def _weights(self, tokens: tuple[Token, ...], entity_type: str) -> list[float]:
        out = []
        for i, tok in enumerate(tokens):
            w = self.rarity.weight(tok.primary, entity_type)
            # Middle words of a person's name are often left out: a patronymic (Maratovich) almost always,
            # a second given name (Moshe) often. A surname like Miklashevich keeps its weight.
            if entity_type == "person" and 0 < i < len(tokens) - 1:
                w *= self.cfg.weights.patronymic if PATRONYMIC.search(tok.primary) else self.cfg.weights.middle_name
            out.append(w)
        return out

    def name_similarity(self, q: Name, r: Name, entity_type: str, initials: bool = True) -> tuple[float, dict[str, float], bool]:
        """Rarity-weighted F1 over words. Returns (similarity, breakdown, distinctive)."""
        initials = initials and entity_type == "person"
        pairs = sorted(
            ((token_sim(qt.forms, rt.forms, initials), i, j) for i, qt in enumerate(q.tokens) for j, rt in enumerate(r.tokens)),
            reverse=True,
        )
        q_sim, r_sim = [0.0] * len(q.tokens), [0.0] * len(r.tokens)
        for sim, i, j in pairs:
            if sim < self.cfg.token_match_min:
                break
            if not q_sim[i] and not r_sim[j]:
                q_sim[i] = r_sim[j] = sim
        wq, wr = self._weights(q.tokens, entity_type), self._weights(r.tokens, entity_type)
        cov_q = sum(w * s for w, s in zip(wq, q_sim)) / (sum(wq) or 1)
        cov_r = sum(w * s for w, s in zip(wr, r_sim)) / (sum(wr) or 1)
        f1 = 2 * cov_q * cov_r / (cov_q + cov_r) if cov_q + cov_r else 0.0

        matched = [(w, tok) for w, tok, s in zip(wq, q.tokens, q_sim) if s and len(tok.primary) > 1]
        rare = sum(w for w, tok in matched if not self.rarity.is_common(tok.primary, entity_type, self.cfg.common_token_share, self.cfg.common_list_share))
        share = rare / (sum(w for w, _ in matched) or 1)
        distinctive = rare > 0 and share >= self.cfg.distinctive_min
        # An initial (J. Berzins) agrees with many first names, so it counts only beside a rare surname.
        if initials and not distinctive and any(s == INITIAL_SIM for s in q_sim):
            return self.name_similarity(q, r, entity_type, initials=False)
        # Extra words in the supplier name must not hide a distinctive listed name inside it.
        # Single-word listed names qualify only for companies and only when long (Igantik, Rosneft); short
        # single-word person aliases would otherwise sit inside many ordinary names.
        single_ok = entity_type == "company" and len(r.tokens) == 1 and len(r.tokens[0].primary) >= 6
        full = cov_r >= self.cfg.weights.containment_min
        contained = cov_r * self.cfg.weights.containment if full and distinctive and (len(r.tokens) >= 2 or single_ok) else 0.0
        parts = {"coverage_supplier": round(cov_q, 4), "coverage_list": round(cov_r, 4), "distinctive_share": round(share, 4)}
        if contained > f1:
            parts["containment"] = round(contained, 4)
        # The reverse: every rare word of a company's name inside a longer listed name, as with a trade name
        # (Rusbitech GmbH in "JSC RPA RusBITech"). It sends the case to review; it never makes a likely hit.
        # The brand word must agree exactly and be at least five letters.
        rare_q = [(tok, s) for tok, s in zip(q.tokens, q_sim) if len(tok.primary) > 1
                  and not self.rarity.is_common(tok.primary, entity_type, self.cfg.common_token_share, self.cfg.common_list_share)]
        if entity_type != "person" and distinctive and rare_q and not full and all(s >= 0.999 and len(tok.primary) >= 5 for tok, s in rare_q):
            parts["inside_listed"] = round(cov_q, 4)
        return max(f1, contained), parts, distinctive

    def score(self, q: Query, entry: Entry) -> Scored:
        w = self.cfg.weights
        best = None
        for k, rname in enumerate(entry.names):
            # One-word person aliases (OFAC's "weak AKAs") only match one-word queries.
            if q.entity_type == "person" and len(rname.tokens) == 1 and len(q.name.tokens) > 1:
                continue
            sim, parts, distinctive = self.name_similarity(q.name, rname, q.entity_type)
            if best is None or sim > best[0]:
                best = (sim, parts, distinctive, k)
        if best is None:
            best = (0.0, {}, False, 0)
        sim, parts, distinctive, k = best
        rec = entry.record
        breakdown = {"name": round(sim, 4), **parts}
        listed_words = len(entry.names[k].words) if entry.names else 0
        k = entry.sources[k]
        fields = ["name" if k == 0 else "alias"]
        adjust = 0.0

        if _type(rec.entity_type) != q.entity_type or rec.entity_type == "other":
            adjust += w.type_mismatch
            breakdown["type_mismatch"] = w.type_mismatch
        else:
            fields.append("entity_type")
        if q.country and rec.countries:
            if q.country in rec.countries:
                fields.append("country")
            else:
                adjust += w.country_conflict
                breakdown["country_conflict"] = w.country_conflict
        if q.birth_date and rec.birth_dates and re.fullmatch(r"\d{4}(-\d{2}-\d{2})?", q.birth_date):
            years = {d[:4] for d in rec.birth_dates}
            if q.birth_date in rec.birth_dates or (len(q.birth_date) == 4 and q.birth_date in years):
                adjust += w.birth_date_match
                breakdown["birth_date_match"] = w.birth_date_match
                fields.append("birth_date")
            elif q.birth_date[:4] not in years:
                adjust += w.birth_date_conflict
                breakdown["birth_date_conflict"] = w.birth_date_conflict

        identifier = bool(set(q.identifiers) & entry.ids)
        if identifier:
            fields.append("identifier")
        final = 1.0 if identifier else max(0.0, min(1.0, sim + adjust))
        breakdown["final"] = round(final, 4)
        # Exact: a listed name of two or more words equals the query or appears whole in it. One-word names
        # (Aurora, Orbita) are common business words, so they go through the score rules instead.
        exact = any(len(n.words) >= 2 and (q.name.key == n.key or n.words <= q.name.words) for n in entry.names)
        return Scored(entry, round(final, 4), rec.names[k], k > 0, distinctive, exact, identifier, breakdown, fields, listed_words)

    def search(self, q: Query) -> list[Scored]:
        """Best score per record over the query and its variants.

        Joining two words is a guess that often lands on some other listed word, so a joined variant
        counts only when it then reaches the upper line. CamelCase and spaced-out letters are rare in
        honest names, so their variants count like the original.
        """
        floor = getattr(self.cfg.thresholds, _type(q.entity_type)).upper
        best: dict[int, Scored] = {}
        for v, strict in [(q, False), *self._variants(q)]:
            for i in self.candidates(v):
                s = self.score(v, self.entries[i])
                if strict and s.score < floor:
                    continue
                if i not in best or s.score > best[i].score:
                    best[i] = s
        scored = sorted(best.values(), key=lambda s: s.score, reverse=True)
        kept = _per_tier(scored, lambda s: s.entry.tier, self.cfg.max_candidates)
        return sorted(kept, key=lambda s: s.score, reverse=True)

    def _variants(self, q: Query) -> list[tuple[Query, bool]]:
        """The same letters split another way, each with whether it must reach the upper line to count."""
        original, texts = q.name.original, []
        if (camel := _split_camel(original)) != original:
            texts.append((camel, False))
        if (spaced := re.sub(r"(?<!\w)\w(?:\s\w(?!\w)){2,}", lambda m: "".join(m.group().split()), original)) != original:
            texts.append((spaced, False))
        words = [t.text for t in q.name.tokens]
        if 2 <= len(words) <= 4:
            texts += [(" ".join(words[:i] + [words[i] + words[i + 1]] + words[i + 2:]), True) for i in range(len(words) - 1)]
        return [(replace(q, name=self.norm.name(t, q.entity_type)), strict) for t, strict in texts]


def _per_tier(ranked: list, tier_of, limit: int) -> list:
    """The best `limit` items of each tier, so a large watch list cannot push binding records out."""
    counts: dict[str, int] = defaultdict(int)
    kept = []
    for item in ranked:
        tier = tier_of(item)
        if counts[tier] < limit:
            counts[tier] += 1
            kept.append(item)
    return kept


def make_query(norm: Normaliser, name: str, entity_type: str, country=None, birth_date=None, identifiers=()) -> Query:
    parsed = norm.name(name, entity_type)
    return Query(
        name=replace(parsed, tokens=parsed.tokens[:MAX_WORDS]),
        entity_type=entity_type,
        country=country,
        birth_date=birth_date,
        identifiers=tuple(sorted({norm_id(i) for i in identifiers if i and len(norm_id(i)) >= 5})),
    )
