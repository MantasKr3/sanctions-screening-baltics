"""How common each word is, among the people and companies we screen and among listed names.

Register counts: company names for company words, party names for person words. A word seen in many
register names ("baltic", "trade", "ivanov") carries little weight. List counts catch words that are
rare in the Baltics but frequent among listed names ("mohammad", "abu", "kim"); a listed record counts
once however many aliases it has.
A word's weight is the lower of the two.
"""

import json
import math
import sys
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

from screening import normalise
from screening.config import data_dir


@dataclass
class Corpus:
    df: Counter = field(default_factory=Counter)
    n: int = 0

    def weight(self, primary: str) -> float:
        """Inverse document frequency scaled to 0..1 and squared to sharpen the contrast."""
        idf = math.log((self.n + 1) / (self.df.get(primary, 0) + 1))
        return max(0.02, min(1.0, idf / math.log(self.n + 1)) ** 2)

    def common(self, primary: str, share: float) -> bool:
        return self.df.get(primary, 0) > share * self.n


@dataclass
class Rarity:
    registers: dict[str, Corpus]
    lists: dict[str, Corpus]
    # Scoring asks for the same words millions of times, so each weight is computed once.
    memo: dict[tuple[str, str], float] = field(default_factory=dict, repr=False)

    @staticmethod
    def _kind(entity_type: str) -> str:
        return "person" if entity_type == "person" else "company"

    def weight(self, primary: str, entity_type: str) -> float:
        key = (primary, self._kind(entity_type))
        if key not in self.memo:
            self.memo[key] = min(self.registers[key[1]].weight(primary), self.lists[key[1]].weight(primary))
        return self.memo[key]

    def is_common(self, primary: str, entity_type: str, register_share: float, list_share: float) -> bool:
        k = self._kind(entity_type)
        return self.registers[k].common(primary, register_share) or self.lists[k].common(primary, list_share)


def _count(docs, norm: normalise.Normaliser, entity_type: str, corpus: Corpus, memo: dict) -> None:
    """Each doc is the names of one register row or one list record, so a record's aliases count once."""
    for names in docs:
        corpus.n += 1
        seen = set()
        for word in (w for name in names for w in norm.words(name or "", entity_type)):
            primary = memo.get(word)
            if primary is None:
                primary = memo[word] = norm.name(word, "company").tokens[0].primary
            seen.add(primary)
        corpus.df.update(seen)


def build(registers: dict, list_names: list[tuple[list[str], str]], norm: normalise.Normaliser, cache_key: str) -> Rarity:
    """Count words over registers and lists. Cached per snapshots and normaliser settings."""
    path: Path = data_dir() / "derived" / f"rarity-{cache_key}.json"
    if path.exists():
        raw = json.loads(path.read_text(encoding="utf-8"))
        return Rarity(
            {k: Corpus(Counter(v["df"]), v["n"]) for k, v in raw["registers"].items()},
            {k: Corpus(Counter(v["df"]), v["n"]) for k, v in raw["lists"].items()},
        )

    print("Counting word rarity over the registers and lists, once after each download...", file=sys.stderr, flush=True)
    memo: dict = {}
    reg = {"company": Corpus(), "person": Corpus()}
    for r in registers.values():
        _count(([row[0]] for row in r.con.execute("SELECT name FROM entity")), norm, "company", reg["company"], memo)
        _count(([row[0]] for row in r.con.execute("SELECT name FROM party WHERE entity_type = 'person'")), norm, "person", reg["person"], memo)
    lists = {"company": Corpus(), "person": Corpus()}
    for names, entity_type in list_names:
        kind = "person" if entity_type == "person" else "company"
        _count([names], norm, kind, lists[kind], memo)

    rarity = Rarity(reg, lists)
    path.parent.mkdir(parents=True, exist_ok=True)
    dump = lambda c: {k: {"df": v.df, "n": v.n} for k, v in c.items()}  # noqa: E731
    # Written whole, then renamed, so an interrupted run never leaves a half-written cache.
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps({"registers": dump(reg), "lists": dump(lists)}), encoding="utf-8")
    tmp.replace(path)
    return rarity
