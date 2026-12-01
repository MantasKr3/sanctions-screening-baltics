# Design

How the screening decides, how names are matched, where the data comes from, how it was tested and with what results. Each check ends in one of three statuses:

| Status | Meaning |
| --- | --- |
| `clear` | No match on any list and no data problem |
| `review` | A person must check first |
| `likely_hit` | Strong evidence that the supplier or its owner is sanctioned |

## Rules

The supplier itself is always screened. Its owners, directors and beneficial owners are screened only when `parties.enabled` is true in `config.yaml` (off by default). Switched off, none of the owner rules below apply, and the case card shows owners as skipped.

**`likely_hit`** when any of these holds:

- the supplier's registration code or another identifier equals one on a binding list (EU, the Lithuanian FNTT list, the Latvian or Estonian national list);
- the cleaned-up name equals a distinctive listed name of two or more words;
- the name score reaches the block threshold;
- *(optional) owners:* listed people together own 50% or more (the EU rule: shares are added up).

**`review`** when any of these holds:

- the name score reaches the review threshold but not the block threshold;
- the match is on the US OFAC list, which does not bind an EU buyer;
- the company cannot be found in its register by number or by exact name, it is closed, or its name holds unusual characters;
- the Latvian register itself records that a person linked to the company is sanctioned;
- a list is out of date, or anything fails;
- *(optional) owners:* a listed person owns less than 50%, or is a director or beneficial owner;
- *(optional) owners:* a company owner is registered in Russia or Belarus, or company owners outside the EU, EEA, Switzerland, the UK, the US and Canada hold 40% or more together, because their own owners cannot be checked.

**`clear`** otherwise.

A name is distinctive when its rare words carry most of its weight, so a listed "Baltic Trade Group" can send a supplier to review but never block it.

## Human review

A person checks each `review` and `likely_hit` case (`queue`, `show`) and records `confirmed_hit`, `false_positive` or `escalated` (`review`). `gate SUPPLIER_ID` then says whether orders to that supplier may go ahead.

## Matching names

1. **Clean both names.** Lower case; accents dropped (č → c, õ → o); quotes, commas and legal forms (UAB, SIA, OÜ, OOO, JSC and their long forms) removed wherever they stand. "UAB „Foo Žvaigždė"", "Foo Žvaigždė, UAB" and "foo zvaigzde uab" all become "foo zvaigzde".
2. **Bring spellings together.** Cyrillic names are written in Latin letters three ways (ICAO, BGN and German), and Baltic endings are removed from people's names (Ivanovs → Ivanov).
3. **Compare word by word** with Jaro-Winkler, a standard 0-to-1 similarity for names. Two words count as the same at 0.86 or more, or when they differ by one typing slip: a wrong, missing, extra or swapped letter.
4. **Weigh words by rarity.** "Baltic" or "trade" weigh little; a rare surname weighs a lot.
5. **Score** how much of each name the other covers, weighted by rarity. The score runs from 0 to 1. It ranks candidates and is not a probability.

Invisible characters, look-alike letters from another alphabet, and letters that do not reduce to a–z send the name to review.

## Thresholds

| Threshold | Companies | People | How it is set |
| --- | --- | --- | --- |
| Review | 0.823 | 0.904 | The lowest score among the disguised company names used for tuning, minus a 0.03 safety margin, so none of them ends `clear` (for people, 99% of them) |
| Block | 0.955 | 1.0 | High enough that honest register entities are blocked at most once per 1,000. For people only a perfect score qualifies, because registers hold many namesakes of listed people |
| OFAC review | 0.90 | 0.90 | Set by hand; OFAC matches can only send to review |

`uv run screening eval --tune` recomputes the first two rows and writes them to `config.yaml` (`matching.thresholds`, `lower` and `upper`).

## Claude's role

- Called only when a company is already in `review` because of an uncertain name match. It says whether the candidate is the same entity and quotes the record.
- Code checks the answer. It must have the expected shape, every quote must appear in the list record, and every record id must be one that was sent. Anything else is dropped with a reason.
- Supplier text is untrusted. It reaches the model as plain data, after the status is already set, so injected instructions cannot change the outcome.
- People's names are not sent unless the data protection officer allows it (`llm.send_natural_persons`).
- The system prompt is cached, so repeated calls cost less.

The decision is a fixed workflow, not an agent, because a sanctions status must give the same answer when an auditor replays it, and a model that can clear a case can also miss one.

## Data sources

| Source | Binds a Baltic buyer? | Used for |
| --- | --- | --- |
| EU consolidated sanctions list | Yes | Names, aliases, identifiers |
| Lithuanian FNTT list | Yes | Companies owned or controlled by listed people, with company codes |
| Latvian and Estonian national lists | Yes | People the EU list does not hold |
| US OFAC SDN list | No | Review only; limited to Russia, Ukraine, Belarus and cyber programmes, and Baltic, Russian or Belarusian addresses |
| Lithuanian, Latvian and Estonian company registers | – | Official names, status, owners, directors and beneficial owners |

Every downloaded file is stored with its hash, so each decision can name the exact list version it used. OpenSanctions is not used, because business use needs a paid licence. Suppliers from other countries are screened by name, with owners taken from what the supplier declares.

## How it was tested

**Offline tests.** `uv run pytest -q` runs 118 tests in about 12 seconds on a small made-up world. They check that each rule does what it says.

**Evaluation.** `uv run screening eval` runs the whole system on the real lists and registers and checks these targets:

| What is checked | How | Target |
| --- | --- | --- |
| Disguised names of sanctioned companies and people | Real listed names rewritten the way people and other registers write them: typos, other transliterations, Baltic endings, the legal form moved, words reordered. Half set the thresholds; the other half is kept apart and only tests them | No company ends `clear`; at most 1 in 100 people |
| Honest companies and people | 5,000 real entities from the three registers | At most 1 in 1,000 wrongly blocked |
| Fixed rules | Known registration codes and exact listed names | Always blocked |
| Missing or broken data | No registration number, an out-of-date list, an unknown owner | Always flagged; an out-of-date list never ends `clear` |
| Attacks and controls | Broken model answers, instructions hidden in names, re-running stored decisions | None accepted; no status lowered; replay identical |

Each run also reports three checks:

- **Unseen names.** `eval --fresh 3` disguises names the system has never seen, to show the thresholds were not fitted to the test cases.
- **Real spellings.** Names the Latvian register itself links to sanctions lists, and the US and EU spellings of the same entity.
- **Typing slips.** One realistic mistake per name: a neighbouring key, a missing letter or space, the legal form moved.

## Results

The evaluation ran on the lists and registers of 30 November 2026.

- A *disguised name* is a real sanctioned name rewritten the way people misspell or re-spell it: typos, other spellings of Russian names, Baltic endings, the legal form moved.
- *Caught* means the name was sent to review or blocked.
- *Worst case* is the lowest result the test still supports with 95% confidence, so a small test cannot overstate itself.

### Sanctioned names, which should be caught

| What was tested | Names | Caught | Worst case |
| --- | --- | --- | --- |
| Disguised names of sanctioned companies, not used when the thresholds were set | 209 | 209 | 98.2% caught |
| The same for sanctioned people | 459 | 459 | 99.2% caught |
| New disguised names of other sanctioned companies, which the system had never seen | 850 | 846 | 98.8% caught |
| The same for people | 2,606 | 2,602 | 99.6% caught |
| Sanctioned names with one typing mistake | 2,267 | 2,239 | 98.2% caught |

### Honest companies and people, which should be left alone

| What was tested | Checked | Result | Worst case |
| --- | --- | --- | --- |
| Real companies and people from the three registers, wrongly blocked | 5,000 | 2 (0.4 per 1,000), both people who share a full name with a sanctioned person | 1.5 per 1,000 |
| Real register companies sent to a person to check | 3,000 | 17.6%, about 1 in 6; half only because of the US OFAC list, which does not bind an EU buyer | – |

The disguised names come from rules written for this project, so a determined evader may do better. A pilot with planted cases would measure that.

## Limitations

- Lithuanian owner names are not open data, so Lithuanian owners come from the supplier's declaration.
- Ownership is followed one level. A foreign company owner stops the chain with a flag.

## Exit codes

Every command exits with 0 for `clear`, 3 for `review`, 4 for `likely_hit`, 1 for a failed check and 2 for a batch stopped by an out-of-date list.
