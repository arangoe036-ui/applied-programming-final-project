# Ablation study (Week 7)

Work plan goal: *"Ablation: remove cleaning (and matching) to show they matter."*

We rebuilt `crux.duckdb` four times from the same `sources/`. Cleaning, matching, or both were swapped
for a naive version each time. Then we scored each database the same way:
- the pipeline evaluation against the answer key (`crux evaluate`)
- Person B's question answering on the 85 questions in `questions/bramblecote_v1.yaml` (`crux score`)

The QA code and the questions were not changed.

```
crux ingest data/bramblecote/seed7 --ablate cleaning|matching|both --out data/bramblecote/seed7/pipeline_ablate_<x>
crux evaluate data/bramblecote/seed7 --pipeline <dir> --out <dir>/evaluation
crux score data/bramblecote/seed7 --db <dir>/crux.duckdb --out <dir>/qa_v1
```

The code is in `crux/pipeline/ablate.py`. The default pipeline does not use it, and its output is
byte-for-byte unchanged. Raw numbers are in `docs/ablation_results.json`.

The v1 QA numbers were re-scored on 2026-11-15, after q043's gold answer was changed to follow the breakdown
rule agreed in `docs/contracts/answer_format.md`. Every database was rebuilt first; scored with the old q043,
the rebuild reproduced every earlier number exactly. The change moved the full pipeline from 84/85 to 85/85 and
no-matching up by one question at each noise level; nothing else changed.

## What each ablation removes

**No cleaning** (`NaiveCleaner`) works like a plain typed loader. It keeps values as they come, except
for what the contract column types need:
- **Dates:** only ISO dates parse. `01/06/2025`, `28/07/2025` and `03-Jan-2013` become NULL.
- **Times:** no time-zone conversion. Old help desk times stay in New York local time.
- **Numbers:** `float()` only. `7.5h` and `2d` become NULL. London minutes stay as minutes.
- **Labels:** lower-cased, but not mapped to the handbook codes. `p3`, `won't do` and `mid-market`
  stay as they are.
- **IDs, names and e-mails:** kept as written. `83` does not become `E0083`, and `322` does not become `C0322`.
- **Timesheet task column:** read as a task only when it equals an HR task key exactly. Otherwise the
  lower-cased text is used as the activity.
- **Blocker notes:** not categorised.

Two conversions are kept because the column could not be loaded at all without them:
- epoch milliseconds → TIMESTAMP (these values are already UTC)
- HR `A`/`T` → `is_active` (a BOOLEAN NOT NULL column)

**No matching** (`NaiveMatcher`) links by exact string equality only:
- HR IDs, CRM IDs and e-mails must equal an HR or CRM record exactly.
- Names must equal an HR `First Last` or `Last, First` exactly. If two records have the same name, the
  mention is left unlinked.
- It doesn't use nicknames, preferred names, accent or case folding, fuzzy search, or department/task
  context.
- It doesn't merge HR or CRM duplicate records or link migrated tickets.
- It doesn't drop repeated timesheet weeks or rows repeated across export pages.

**Database load** (`NaiveUnifier`, used by every ablation): the contract DDL has NOT NULL and
PRIMARY KEY constraints. The loader rejects rows that break them and keeps the first row for each key.
Every rejected row is listed in `4_unified/_rows_not_loaded.csv`. So the 110 tickets repeated across
export pages are removed by the database, not by the matcher. Timesheet rows have no key, so their
repeats are loaded.

## Results: seed 7, default noise

| Pipeline | Entity F1 | Duplicates found, people (P / R) | Duplicates found, customers (P / R) | Cells equal | Planted facts | Business answers identical | QA accuracy (v1) |
|---|---|---|---|---|---|---|---|
| Full | **0.9999** | 1.00 / 1.00 (6 merged) | 1.00 / 1.00 (14) | **100.00%** | **35/35** | 4/5 | **85/85 = 100%** |
| No cleaning | 0.9885 | 1.00 / 1.00 (6) | 1.00 / 0.79 (11) | 75.83% | 27/35 | 0/5 | 45/85 = 52.9% |
| No matching | 0.9058 | – / 0.00 (0 merged) | – / 0.00 (0) | 99.06% | 35/35 | 3/5 | 67/85 = 78.8% |
| Neither | 0.8918 | – / 0.00 (0) | – / 0.00 (0) | 73.42% | 27/35 | 0/5 | 39/85 = 45.9% |

These rows are the effect on time entries, the table most affected (truth: 48,542 rows, 517,183 hours):

| Pipeline | time_entries rows | Repeated keys | Total hours | Tasks loaded | Tickets loaded |
|---|---|---|---|---|---|
| Full | 48,537 | 0 | 517,121 | 2,000 | 10,000 |
| No cleaning | 33,421 | 0 | 355,138 | 1,787 | 10,019 |
| No matching | 39,018 | 3,431 | 415,647 | 2,000 | 10,066 |
| Neither | 23,847 | 1,097 | 252,464 | 1,787 | 10,066 |

Notes on the metrics:
- "Cells equal" only compares rows that exist in both databases. It shows whether loaded values are
  right, not whether rows are missing. That is why no-matching still scores 99%.
- When an ablation merges nothing, duplicate precision has no meaning, so it is shown as `–`.
- Without cleaning, the 213 tasks with a non-ISO `created` date are rejected by the database load,
  because `created_at` is NOT NULL.

The same databases scored on the final held-out set (`questions/bramblecote_v3_final.yaml`, 60 questions)
with the final planner show the same pattern:

| Pipeline | QA accuracy (v3) |
|---|---|
| Full | 58/60 = 96.7% (tuned after a first, blind score of 45/60 = 75.0%) |
| No cleaning | 29/60 = 48.3% |
| No matching | 43/60 = 71.7% |
| Neither | 24/60 = 40.0% |

## Noise robustness

The same seed was generated at noise 0, 1 (default) and 2 (`crux generate --seed 7 --noise 0|2`).
Every pipeline variant was run on each:

| Noise | Full: entity F1 | Full: cells equal | Full: QA | No cleaning: QA | No matching: entity F1 | No matching: QA | Neither: QA |
|---|---|---|---|---|---|---|---|
| 0 | 1.0000 | 100.00% | 85/85 (100%) | 50/85 (58.8%) | 0.9875 | 81/85 (95.3%) | 49/85 (57.6%) |
| 1 | 0.9999 | 100.00% | 85/85 (100%) | 45/85 (52.9%) | 0.9058 | 67/85 (78.8%) | 39/85 (45.9%) |
| 2 | 0.9997 | 99.99% | 85/85 (100%) | 43/85 (50.6%) | 0.8650 | 70/85 (82.4%) | 38/85 (44.7%) |

The full pipeline passes 35/35 planted facts at every noise level. The variants without cleaning
pass 27–28/35.

## Interpretation

Cleaning matters most. Without it, QA accuracy falls from 100% to 52.9%, and none of the 5 business
answers match the answer key. The biggest causes are format problems:
- Every London timesheet row is lost, because its week dates are written `dd/mm/yyyy`.
- Unmapped activity and status labels (`mtg`, `won't do`, `p3`) never match the handbook codes the
  questions use.

Without matching, entity F1 falls from 0.9999 to 0.906 and QA accuracy to 78.8%:
- 16,187 name mentions stay unlinked. These are nicknames, preferred names, typos and accents.
- No duplicate person or customer is merged.
- 3,431 repeated timesheet rows are counted twice.

Matching still matters with no random noise. At noise 0, exact matching loses 2,234 mentions and 4
QA answers. The pipeline is built for structural mess (name order, preferred names, repeated monthly
exports), not just for random typos.

The full pipeline holds 100% at all three noise levels. The ablated variants mostly get worse as
noise grows. One exception: no-matching scores 70 at noise 2 against 67 at noise 1. The question set
is small and each noise level is a different random draw, so differences of a few questions are noise.

Some numbers flatter the ablations:
- 35/35 planted facts without matching: those checks look at rankings and thresholds (who is overloaded,
  which cause is most common), and losing about a fifth of the time entries does not change them.
- 99% cells equal: missing rows aren't counted.
- Six "unanswerable" questions are answered correctly by every variant.

The QA numbers are the better guide. As in `docs/pipeline.md`, the same team built the generator and
the pipeline, so the full pipeline's scores are an upper bound.
