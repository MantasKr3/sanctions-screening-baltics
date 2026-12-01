"""Compare the name scorer with standard baselines at equal reviewer load.

Methods:
  jaro_winkler_whole  Jaro-Winkler on the whole folded name (the OFAC Sanctions List Search approach)
  token_set_ratio     rapidfuzz token_set_ratio after legal forms are removed (a common Python default)
  this matcher        this project's name similarity, before entity-type, country and birth-date rules

For each method, the report gives the threshold that sends a given share of real register entities to
review and the share of held-out positives that reach it. All methods score the same candidate pool.
"""

from rapidfuzz import fuzz
from rapidfuzz.distance import JaroWinkler

from evaluation import sets
from screening.match import make_query
from screening.normalise import fold

LOADS = (0.02, 0.05, 0.10)


METHODS = ("jaro_winkler_whole", "token_set_ratio", "this matcher")


def _scores(world, case: dict) -> dict[str, float]:
    """Best score per method for one case: against its target if it has one, else against any binding record."""
    q = make_query(world.norm, case["name"], case["entity_type"])
    plain = fold(case["name"])
    core = " ".join(world.norm.words(case["name"], case["entity_type"]))
    target = case.get("target")
    best = dict.fromkeys(METHODS, 0.0)
    for i in world.index.candidates(q):
        entry = world.index.entries[i]
        if entry.tier != "binding" or (target and entry.record.record_id != target):
            continue
        for raw, name in zip(entry.record.names, entry.names):
            best["jaro_winkler_whole"] = max(best["jaro_winkler_whole"], JaroWinkler.normalized_similarity(plain, fold(raw)))
            best["token_set_ratio"] = max(best["token_set_ratio"], fuzz.token_set_ratio(core, " ".join(sorted(name.words))) / 100)
            best["this matcher"] = max(best["this matcher"], world.index.name_similarity(q.name, name, case["entity_type"])[0])
    return best


def compare(world, positives: list[dict], negatives: list[dict]) -> list[str]:
    lines = ["## Scorer comparison at equal reviewer load", "",
             "Recall of held-out positives when each method sends 2%, 5% or 10% of real register entities to review.",
             "Same candidates for every method; name only, without birth-date or identifier rules.", ""]
    for etype in ("company", "person"):
        pos = [_scores(world, c) for c in positives if c["entity_type"] == etype]
        # Every fifth negative keeps the comparison quick; the full set is scored above.
        neg = [_scores(world, c) for c in negatives[::5] if c["entity_type"] == etype]
        if not pos or not neg:
            continue
        lines += [f"### {etype} ({len(pos)} positives, {len(neg)} negatives)", "",
                  "| Method | " + " | ".join(f"recall at {int(100 * load)}% review" for load in LOADS) + " |",
                  "|---|" + "---|" * len(LOADS)]
        for method in METHODS:
            ranked = sorted((n[method] for n in neg), reverse=True)
            cells = []
            for load in LOADS:
                t = ranked[min(len(ranked) - 1, int(load * len(ranked)))]
                cells.append(f"{100 * sum(p[method] > t for p in pos) / len(pos):.1f}% (t={t:.2f})")
            lines.append(f"| {method} | " + " | ".join(cells) + " |")
        lines.append("")
    return lines
