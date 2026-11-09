# CruX

CruX is a context-aware AI engine for unified organizational data. It takes messy company data from different places (a database, spreadsheets, ticket files), cleans it, puts it in one place, and answers plain-English questions. Every answer comes with proof: the query used and the data rows behind it.

Team: Muhammad Ayan Shabbir and Esteban Arango.

## Status

| Part | Owner | State |
|---|---|---|
| Unified schema contract | A + B | Draft: `docs/contracts/unified_schema.md` |
| Synthetic data generator | A | Done: `crux/generator/`, see `docs/data_generator.md` |
| Ingestion, cleaning, entity matching → `crux.duckdb` | A | Done: `crux/pipeline/`, see `docs/pipeline.md` |
| Company dictionary, query planner, checker, answers | B | Weeks 2–3 |
| Scoring script | A builds, B reviews | Week 5 |

## Setup (Python 3.11+)

```
python -m venv .venv
.venv\Scripts\activate          # Windows
source .venv/bin/activate       # macOS / Linux
pip install -e ".[dev]"
```

## Run it

```
crux generate --seed 7                  # 1. fake company: data/bramblecote/seed7/{sources, ground_truth}
crux ingest data/bramblecote/seed7      # 2. pipeline: sources/ -> pipeline/ (one copy per step + crux.duckdb)
crux evaluate data/bramblecote/seed7    # 3. score pipeline/ against ground_truth/ -> evaluation/
pytest                                  # 24 tests
```

- **Step 1** writes the messy inputs (`sources/`) and the answer key (`ground_truth/`), then checks that
  every planted fact can be found.
- **Step 2** never changes `sources/`. Every step writes its own copy in `pipeline/`: `1_raw` → `2_clean`
  → `3_matched` → `4_unified` + `crux.duckdb`. A log records every value it changed and every record it
  merged, and `pipeline/README.md` explains the run.
- **Step 3** is the only part that reads the answer key.

## Layout

```
configs/companies/     company definitions for the generator (all industry-specific content)
configs/pipeline/      how the pipeline reads and cleans one company's sources
crux/schema.py         unified store schema (the contract both sides code against)
crux/generator/        synthetic company generator + verifier
crux/pipeline/         readers, cleaning, matching, unified DB, evaluation
crux/cli.py            the `crux` command
docs/                  contracts, plans, generator and pipeline docs
tests/                 pytest suite
data/                  generated output (git-ignored; rebuild with the commands above)
```

## Rules
- Work on a branch and open a pull request. The other person reviews it before it is merged. GitHub runs
  `pytest` on every pull request.
- Never commit real customer data or secrets. `data/` is git-ignored because it can be rebuilt from the seed.
- The pipeline never reads `ground_truth/`. A test checks that it gives the same output with the answer key moved away.
- The person who made the data does not write its test questions.
