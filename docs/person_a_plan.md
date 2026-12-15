# Person A plan — data side (Esteban Arango)

This follows the **CruX Team Work Plan** exactly. Person A owns everything that happens before a question is asked.

## My five jobs (from the work plan)
1. Create the fake company data (employees, tasks, tickets) and hide the correct answers inside it.
2. Make the data messy on purpose (typos, duplicates, missing values).
3. Write code that reads the database, spreadsheets, and ticket files.
4. Clean the data and match people across sources ("Jon Smith" = "Smith, Jonathan").
5. Put everything into one clean database.

## My shared jobs
- **Week 1:** agree with B on the clean database (`docs/contracts/unified_schema.md`) and the answer format.
- **Week 4:** connect both sides and get the first full answer working, together.
- **Scoring script:** I build it, B reviews it.
- **Report:** I write the first half (problem, data, pipeline, matching, data-quality results).
- **Demo:** I prepare it; B makes the slides; we rehearse together.
- **Swap (weeks 5–6):** I write tests for B's query checker.

## Fairness rules I follow
- **B writes the test questions for my data; I only review them.** I do not write tests for data I made.
- Boring jobs (tests, README, report, scoring) are split evenly.
- I can explain the whole system, not just my half.
- Everything goes in one shared GitHub repo, and we review each other's changes.
- If I have a busy week, we swap tasks of similar size and note it in the log.

## Week by week

| Week | What I do | Done when | Status |
|---|---|---|---|
| 1 | With B: repo and task board; agree on the clean DB schema and the answer format; decide the company and hidden answers | Schema contract signed off; answer format agreed | Schema draft ready → `docs/contracts/unified_schema.md`. Company = Bramblecote Software. Overloaded = 1.25× team median |
| 2 | Create the fake data and the mess | One command builds sources + answer key; every planted fact passes its check | **Done** → `python -m crux.generator --seed 7` (35/35 checks, 12 tests) |
| 3 | Read the DB, spreadsheets and ticket files; clean; match people (and customers); load one clean DB | `crux ingest` builds `crux.duckdb` in the contract schema; entity-matching F1 measured against `entity_truth.csv` | **Done** → `crux ingest` + `crux evaluate` (F1 0.9999 at seed 7, 35/35 planted facts still recoverable from crux.duckdb, 24 tests). See `docs/pipeline.md` |
| 4 | **With B:** first full answer working end to end (most important checkpoint). 15-min "is the workload fair?" check | 5 questions answered with SQL + source rows | Done: `crux ask` answers end to end on `crux.duckdb` with SQL + source rows (B, PR #1). Fairness check: still to do together |
| 5 | Build the scoring script (B reviews). Review B's first 50 test questions. Swap: start tests for B's query checker. First scores | One command prints scores + per-question CSV | Done: `crux score` (per-question CSV + summary; first version by B in PR #1, reviewed by A). All 185 questions of v1/v2/v3 reviewed by A: `docs/question_review.md` (0 wrong gold answers). Swap: A's attack tests for B's checker, `tests/test_checker_adversarial.py` (151 tests; found 9 gaps, fixed) |
| 6 | Proof in answers: every row traces back to its source file and row. Improve from mistakes. Finish the swap | Citations checkable for every answer | Done: every citation found in the original files (2,045/2,045 on v3); `crux ask --verify`, `crux trace` (first version by B in PR #1, reviewed by A) |
| 7 | Find and fix common mistakes. Ablation: remove cleaning (and matching) to show they matter | Ablation table | Done: `docs/ablation.md` (QA 100% full → 52.9% no cleaning → 78.8% no matching → 45.9% neither, on v1; noise 0/1/2; first version by B in PR #1, re-scored and reviewed by A) |
| 8 | Write the report's first half, prepare the demo, rehearse together | Demo rehearsed | Drafts by B in PR #1: `docs/report.md`, `docs/demo.md`. A to edit and own the report's first half; rehearsal still to do |

**If we fall behind** (no full answer by week 4): drop the extras (second industry, embedding-based matching, public benchmark) and cut the test set to about 60 questions.

## Weekly routine
- Monday (20 min): pick this week's tasks and agree on what "done" means.
- Midweek (10 min): say what is stuck.
- Friday (30 min): show each other what we built and adjust next week.

## Contribution log (one line per week)
- Week 1: A: drafted unified schema contract; picked company + planted facts with B / B: ____
- Week 2: A: synthetic data generator (3 source systems, noise, answer key, verifier, tests) / B: ____
- Week 3: A: ingestion pipeline (readers for SQLite/XLSX/CSV/JSON, cleaning with a full change log, people/customer/ticket matching, crux.duckdb, evaluation vs answer key, tests) / B: ____
- Week 4: A: ____ / B: ____
- Week 5: A: ____ / B: ____
- Week 6: A: ____ / B: ____
- Week 7: A: ____ / B: ____
- Week 8: A: ____ / B: ____

Work done outside the week-by-week order:
- 2026-11-13, B (PR #1): question answering (company dictionary, time parser, rule-based and Claude planners, query
  checker, answer format, `crux ask`, web UI), three question sets with gold SQL, and first versions of A's
  week 5-8 items (scoring script, citation tracing, ablation study, report and demo drafts).
- 2026-11-15, A (review of PR #1): reviewed all 185 questions (`docs/question_review.md`); swap task: attack tests
  for the query checker (found and fixed 9 gaps); CI builds the data and runs every test; agreed the answer format;
  re-scored the ablation study after the q043 rule change; corrected numbers in the report and docs.
