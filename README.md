# Baltic supplier sanctions screening

Checks a supplier against official sanctions lists before a company trades with it. Its owners, directors and beneficial owners can be checked too (optional, off by default; `parties.enabled` in `config.yaml`). Each check ends in one of three statuses:

| Status | Meaning |
| --- | --- |
| `clear` | No match on any list and no data problem |
| `review` | A person must check first |
| `likely_hit` | Strong evidence that the supplier or its owner is sanctioned |

Code decides every status. Claude only advises a person on uncertain company matches and cannot change a status. Every decision records the list versions and settings it used, so it gives the same answer when replayed later. Suppliers from Lithuania, Latvia and Estonia are also looked up in their company register.

```
supplier input
1  validate and normalise ................ code
2  resolve in the register, load parties . code
3  find candidates on the lists .......... code
4  score, apply rules, set status ........ code   <- the status is final here
5  uncertain matches only ................ Claude <- advice, no status change
6  validate and ground the advice ........ code
7  build the decision record, write audit  code
```

[docs/design.md](docs/design.md) explains the rules, the name matching, the data sources, the testing and the results.

## Setup

Needs [uv](https://docs.astral.sh/uv/) or [Docker](https://docs.docker.com/get-docker/).

```bash
git clone https://github.com/MantasKr3/sanctions-screening-baltics.git
cd sanctions-screening-baltics
cp .env.example .env      # optional: ANTHROPIC_API_KEY for model advice
uv sync --extra dev       # or: docker compose build, then docker compose run --rm screening <command>
```

## Run it

1. **Download the lists and registers.** This takes about four minutes, most of it building the search index. Lists count as out of date after 48 hours, and then no supplier can come out `clear` until you fetch again.

   ```bash
   uv run screening fetch --registers
   ```

2. **Screen a supplier.** `--reg` is optional. Add `--json` for the full decision record.

   ```bash
   uv run screening screen --name "Foo UAB" --country LT --reg 123456789
   uv run screening screen --name "Foo SIA" --country LV
   uv run screening screen --name "Foo Bar" --country EE --type person
   ```

3. **Screen a file of suppliers** and list the cases waiting for a person.

   ```bash
   uv run screening onboard examples/suppliers.jsonl
   uv run screening queue
   ```

4. **Run the tests and the evaluation.** The tests take about 15 seconds. The evaluation takes about 15 minutes and writes `data/eval/report.md`.

   ```bash
   uv run pytest -q
   uv run screening eval
   ```

`uv run screening --help` lists the other commands.

## Running without one list

A binding list whose last download failed is stale. No supplier can then come out `clear`, and every gate holds until a download succeeds. To test the rest of the system while a list site is down, leave that list out for the current shell:

```bash
export SCREENING_SKIP_LISTS=lv_fiu        # PowerShell: $env:SCREENING_SKIP_LISTS = "lv_fiu"
```

- The list is neither screened nor checked for freshness. `status` shows it as `SKIPPED`, and every command prints a warning.
- Every decision carries the `list_skipped` note and stores the config it used, so replay gives the same answer.
- With Docker, pass it per command: `docker compose run --rm -e SCREENING_SKIP_LISTS=lv_fiu screening status`.
- Unset it to screen the list again. It is for testing only, never for production.
