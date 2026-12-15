# CruX: answering business questions over messy organizational data, with proof

Muhammad Ayan Shabbir and Esteban Arango. Applied Programming final project.

## 1. Problem

The data a manager needs is spread across systems that don't share IDs, formats or vocabulary.
Questions like "Who is overloaded?", "Why are tasks late?" and "Which customers keep hitting the same
problem?" need four steps:
1. join an HR database, two timesheet tools, a CRM and two help desks;
2. resolve the same person under several names;
3. agree on what "overloaded" means;
4. show evidence.

CruX does those four steps end to end. It takes the raw exports and ends with a plain-English answer
that carries its SQL, the business definitions it used, and citations back to the original rows of the
original files.

## 2. Data

There is no real company data we could use, so we built a generator (`crux/generator/`) for a synthetic
B2B software company, Bramblecote Software:
- 300 employees, 2,000 tasks, 10,000 support tickets and 450 customers over 2025;
- an as-of date of 2025-12-31;
- everything company-specific lives in `configs/companies/bramblecote.yaml`.

It writes two folders:
- **`sources/`** holds the messy inputs as real systems would export them:
  - a SQLite HR/projects database;
  - Excel timesheets (Boston: "Last, First" names, hours);
  - CSV timesheets (London: day-first dates, minutes);
  - an old help desk in New York local time;
  - a new paginated help desk with epoch-millisecond times and component codenames;
  - a CRM;
  - a company handbook of nicknames and codenames.
- **`ground_truth/`** holds the answer key: clean tables, every mention mapped to its real entity, and a
  log of every corruption.

Mess is added on purpose and scales with a `--noise` knob: nicknames, typos, ID formats (`83`,
`EMP-0083`), legacy statuses, duplicate HR and CRM records, overlapping exports, missing keys on migrated
tickets, and 3 pairs of different people who share a name.

Hidden answers are planted so the system has something to find:
- 8 overloaded employees;
- a vendor causing most delays;
- a late project (Falcon);
- an understaffed team (Data Engineering);
- 8 recurring customer issues;
- a ticket spike after an August release.

A verifier checks all 35 planted facts on every generated dataset.

## 3. Pipeline (`crux ingest`)

The pipeline reads only `sources/`. It never reads the answer key, and it never writes to the originals:
their SHA-256 hashes are checked before and after each run. Each of its four steps writes its own copy,
so any value can be followed from the file to the final database.

1. **Read:** every source as text, with provenance (`_source`, `_source_table`, `_source_row_id`).
2. **Clean:**
   - labels are mapped through the handbook;
   - day-first vs month-first dates are decided from the data itself;
   - time zones are converted to UTC;
   - minutes become hours and `2d` becomes 16 h;
   - ID formats are normalised;
   - free-text blocker notes become blocker categories.

   Every changed value is logged: 161,612 changes, each with its rule.
3. **Match:**
   - HR duplicates are merged (same team, title, office and manager; names differ only by a typo or nickname);
   - every name, handle, e-mail and ID mention is linked to one employee: exact name → preferred name →
     merged-duplicate alias → nickname list → fuzzy match with a margin → last name + initial;
   - same-name people are told apart by context (task ownership, department-typical activity, export
     ordering), or left unlinked rather than guessed;
   - CRM duplicates are merged;
   - migrated tickets keep their original ID;
   - repeated timesheet weeks are dropped.
4. **Unify:** the 8 contract tables (`crux/schema.py`) go into `crux.duckdb`. The pipeline's logs go
   into a separate `pipeline` schema.

## 4. Data-quality results (`crux evaluate`, seed 7)

| Measure | Result |
|---|---|
| Entity mentions scored against the answer key | 96,558 |
| Entity-matching F1 | **0.9999**: 3 wrong, 4 left unlinked |
| Duplicate people / accounts found | 6/6 and 14/14, no false merges |
| Final cells equal to the answer key | 100.00% |
| Planted facts recoverable from `crux.duckdb` | **35/35** |

Robustness: F1 is 1.0000 at noise 0, 0.9997 at noise 2, and 1.0000 on a different seed (11).
The remaining errors are the hardest cases, mostly the two "Dom Sousa"s that can't be told apart.

**Ablation** (`docs/ablation.md`). We swapped cleaning and/or matching for naive versions: a plain typed
loader, and exact string matching. Then we scored the same questions:

| Pipeline | Entity F1 | Planted facts | QA accuracy (v1, 85 q) | QA accuracy (v3, 60 q) |
|---|---|---|---|---|
| Full | 0.9999 | 35/35 | 100% | 96.7% |
| No cleaning | 0.9885 | 27/35 | 52.9% | 48.3% |
| No matching | 0.9058 | 35/35 | 78.8% | 71.7% |
| Neither | 0.8918 | 27/35 | 45.9% | 40.0% |

What the ablation shows:
- **Without cleaning, about half the answers are wrong.** Every London timesheet row is lost to
  day-first dates, labels don't map, and 213 tasks can't be loaded.
- **Without matching, about a quarter are wrong.** Hours are double counted and names stay unlinked.
  Planted facts still pass because those checks only look at rankings and thresholds. Question accuracy
  is the more sensitive measure.

## 5. Question answering (`crux ask`)

```
question → company dictionary + time parser → planner → query checker → DuckDB (read-only) → answer + citations
```

- **Company dictionary** (`configs/dictionary/bramblecote.yaml`):
  - business terms with their definition and SQL, copied from the generator's verifier so the gold
    answers and CruX use one definition;
  - value words ("P1", "Won't Do", "Solved");
  - words for data that doesn't exist (salary, revenue, CSAT, rent, story points).

  Team nicknames and project and component codenames are read at run time from the handbook and the
  database.
- **Time parser:** calendar meaning relative to the as-of date ("last quarter" = Q3 2025, "last 90 days",
  "since the cutover", "between Aug 11 and Sep 1").
- **Planner:** a rule-based planner, so the same question always gives the same SQL and every filter is
  explained. It covers:
  - overload, recurring issues, ticket spikes, understaffed team, delay causes;
  - project and team delay rates;
  - lookups;
  - resolution time, hours, logged vs estimated hours;
  - period comparisons, shares;
  - general count / list / top-N / breakdown / threshold questions.

  If it can't read a question, an optional Claude planner (`claude-opus-5-5`, structured output) gets the
  schema and dictionary and returns SQL. That SQL goes through the same checker, with one repair round.
- **Query checker:** the query must be one SELECT over the 8 contract tables. No logs, no hidden
  schema, no files, no `CURRENT_DATE`, and every column must exist. The connection is read-only, with
  external access off. It warns on empty results, all-NULL columns, and filters on values that never
  occur. Person A's attack tests (`tests/test_checker_adversarial.py`) try 75 queries on both
  databases: ways around each rule, plus normal queries that must still run.
- **Answer** (`docs/contracts/answer_format.md`): the text, SQL, rows, the definitions used, how the
  question was read, warnings, the checks, and citations.
- **Citations:** `crux ask --verify` re-reads the **original** files and finds each cited record exactly
  as it was, with the cleaning and matching applied to it. For example, a London row's `900` minutes
  became 15 hours, and "Trude Schottin" was matched to E0001.
- **Web UI** (`crux serve`): a local page that shows the answer, the result table, SQL, definitions, checks and sources; clicking a source opens the original record.
- **Refusals:** questions about data that doesn't exist get "CruX can't answer this: no data about X"
  instead of a guess.

## 6. Evaluation (`crux score`)

**Who wrote the questions.** Data and questions were written by different hands, as the work plan
requires. Three question sets were written with gold SQL, each by a separate agent that never saw the
question-answering code:
- v1 had 85 questions;
- v2 had 40, written without seeing v1;
- v3 had 60, written without seeing v1 or v2.

**Gold and grading.** Gold answers are computed on the answer key. CruX answers from the pipeline's
database, so the score is end to end. Each answer is graded by its type: a number within tolerance, the
set of keys, the top row, or a refusal.

**Protocol.** Each set was scored blind once. Then it was used to fix general gaps, and the next set
measured the result.

| Set | Blind score | After fixing gaps |
|---|---|---|
| v1, held-out half | 30/42 (71%) | 85/85 |
| v2 | 29/40 (72.5%) | 39/40 |
| v3 (final) | **45/60 (75.0%)** | 58/60 |

**Headline: about 75% of unseen questions are answered correctly** by the offline planner alone. Two
more results on v3:
- every answered question had citations, and all 2,045 cited rows were found in the original files;
- no wrong answer was caused by the pipeline's data. Running each gold query on `crux.duckdb` gives the
  same answer as on the answer key.

The blind misses were mostly:
- wordings no rule covered yet ("biggest ticket filers", "rank the teams by…");
- compound questions;
- a few refusals that should have been answers, and the reverse.

## 7. Limits and honest caveats

- **Synthetic data, one team.** The same team wrote the generator and the pipeline, so their assumptions
  can match. Matching scores near 1.0 say the pipeline handles *this* mess, not real-world mess.
- **Agent-written questions.** Being blind to the code removes overfitting, but not shared assumptions
  about phrasing. A set written by people outside the project would be a stronger test.
- **Repeated questions.** 7 of v3's 60 questions repeat the wording of an earlier set, so the blind 75%
  slightly overstates performance on new questions. Person A's review of all 185 questions
  (`docs/question_review.md`) found no wrong gold answers and 10 questions that can be read two ways.
- **The "after fixing" numbers are not estimates.** Only the blind column is.
- **One intent per question.** The rule-based planner handles one intent per question. Compound
  questions need the Claude fallback, which is implemented and unit-tested with a fake client but **was
  not measured against the real API**.
- **One company.** Only Bramblecote was tested. A second industry needs a new company config, pipeline
  config and dictionary, but no new code.

## Reproduce

```
pip install -e ".[dev]"
crux generate --seed 7 && crux ingest data/bramblecote/seed7 && crux evaluate data/bramblecote/seed7
crux score data/bramblecote/seed7 --questions questions/bramblecote_v3_final.yaml
crux ask data/bramblecote/seed7 "Which team is understaffed?" --verify
pytest        # 482 tests
```
