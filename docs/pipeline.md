# Ingestion pipeline (Person A, Week 3)

`crux ingest data/bramblecote/seed7` reads the messy source files, cleans them, works out which records
refer to the same person, customer, task or ticket, and builds one clean database, `crux.duckdb`, in the
contract schema (`crux/schema.py`). A run takes about 7 seconds.

`crux evaluate data/bramblecote/seed7` then scores the run against the generator's answer key.

## The rule: originals stay untouched, every step keeps its own copy

```
data/bramblecote/seed7/
  sources/        ORIGINAL files. Read only, never modified (SHA-256 checked before and after every run)
  ground_truth/   answer key. The pipeline never reads it; only `crux evaluate` does
  pipeline/       everything the pipeline makes, one folder per step
    0_inventory.csv      every original file with its hash, before and after the run
    1_raw/               step 1: each source table exactly as read (original columns, values as text)
    2_clean/             step 2: same rows, standard columns and clean values
      _changes.csv       every value that changed: row, column, before, after, rule
      _value_map.csv     the same changes grouped by distinct before -> after
      _decisions.csv     choices made from the data (e.g. 03/04 = March 4 or April 3?)
    3_matched/           step 3: clean tables plus the resolved IDs and duplicate flags
      _entity_links.csv  every name / ID / handle / e-mail mention -> canonical ID, method, confidence
      _merge_log.csv     every record merged into another, with the evidence
      _review_queue.csv  links under 0.85 confidence or left unlinked, for a person to check
    4_unified/           step 4: the final tables (contract schema) as CSV
      _rows_not_loaded.csv  rows that are not in the final tables, and why
    crux.duckdb          the final tables (schema `main`) + every log above (schema `pipeline`)
    dq_issues.csv        problems found at any step and what was done
    README.md            this run's numbers, written automatically
    run.json             the same numbers as JSON
  evaluation/     scores vs the answer key (from `crux evaluate`)
```

Any value can be followed from start to finish. The final row keeps `_source`, `_source_table` and
`_source_row_id`. The same three columns identify that row in `3_matched/`, `2_clean/` and `1_raw/`, and
`_changes.csv` explains each difference.

CSV files are UTF-8 with a BOM, so Excel shows accented names correctly. One run of seed 7 is about 77 MB.
`data/` is git-ignored and can be rebuilt from the seed.

## Step 1: read (`crux/pipeline/readers.py`)

| Source | Reader | Notes |
|---|---|---|
| `hr_projects.db` | SQLAlchemy, SQLite opened **read-only** | All 5 tables. Primary key used as row ID |
| `timesheets/boston/*.xlsx` | pandas + openpyxl | 12 monthly files stacked. Row ID = 1-based data row in that file |
| `timesheets/london/*.csv` | pandas | Same |
| `crm/accounts.json` | json | Nested fields flattened (`attributes.type`) |
| `tickets/helpdesk_v1/*.json` | json | Tickets + agents |
| `tickets/supporthub_v2/page_*.json` | json | 12 pages stacked. Nested `account.*` and `assignee.*` flattened |

Nothing is interpreted. An Excel date cell is written as `2025-01-06 00:00:00` and a date typed as text
stays `01/06/2025`. `_profile_columns.csv` and `_profile_values.csv` list every column's empty count and
most common values. The cleaning rules were written from these files.

## Step 2: clean (`crux/pipeline/clean.py`, rules in `configs/pipeline/bramblecote.yaml`)

| What | Rule |
|---|---|
| Labels (status, priority, category, component, segment, region, channel) | Official labels from `sources/docs/org_handbook.yaml`. Labels the handbook doesn't list (legacy `WIP`, `BLK`, `MM`, `Europe`, `E-mail`, ...) come from `extra_labels` in the config, written from the profile. Case and spacing are ignored. An unknown label becomes NULL and is logged |
| Dates written with slashes | Read in the order the data proves: if any value has a number above 12 in second place it must be month first. Only if nothing proves it is the configured order used. Logged in `_decisions.csv` |
| Legacy formats | `03-Jan-2013`, `02/03/2025 20:47` → ISO |
| Old help desk times | Local America/New_York → UTC. A time that falls in a daylight-saving gap or overlap would be logged, not guessed |
| New help desk times | Unix epoch milliseconds → UTC |
| Hours | London minutes ÷ 60. Legacy estimates `7.5h` → 7.5 and `2d` → 16 (a day = 8 h, set in config) |
| Employee IDs | `83`, `EMP-0083`, `e0083`, `E-0083`, `E83` → `E0083` |
| Task refs in timesheets | `fal 12`, `FAL0012`, `fal-0012` → `FAL-0012`, only when `FAL` is a project key in the handbook |
| Timesheet activity | Non-task codes (`MTG`, `admin/email`, `L&D`, ...) → handbook activities. A task reference means activity `task` |
| Blocker notes | Free text → handbook blocker category, by keyword rules in the config (first match wins). `pending client sign-off` → `waiting_on_customer`; `blocked by Paycrest API` → `vendor_dependency` |
| Org IDs | `322` → `C0322` (the README says org_id is the CRM number without the prefix) |
| Checks | Weeks must start on a Monday. Boston's Project column must agree with the task reference. A completion time on a task that isn't done is flagged |

## Step 3: match (`crux/pipeline/match.py`)

**People.** HR duplicate records are found first. Two records are one person when they agree on team,
title, office and manager, their names differ only by a typo or a nickname, and their e-mails don't
conflict. The lowest ID wins. Then every mention in every source is linked to one canonical employee:

| Mention | How | Confidence |
|---|---|---|
| HR IDs (assignee, manager, owner, team lead) | Normalized ID, then duplicate → canonical | 1.0 / 0.98 |
| New help desk assignee | E-mail = HR work e-mail | 1.0 |
| Old help desk agents | E-mail if present, else handle = first initial + last name, checked against the display name. If two people share that name, the support department wins | 1.0 / 0.95 / 0.8 |
| Names (timesheets, CRM owner, old help desk agent) | Accent, case and order-insensitive key ("Smith, Jon" = "jon smith") looked up among: HR name, HR preferred name, names on merged duplicate records, a generic nickname list (`crux/pipeline/resources/nicknames.csv`) | 1.0 / 0.98 / 0.95 / 0.92 |
| Typos | rapidfuzz ratio ≥ 88 or one keyboard slip, and clearly better than the next person. Timesheets search the same office first | 0.95 × similarity |
| Unknown first-name form | Same last name + same first initial, only person in the office | 0.7 |

**Two different people with exactly the same name** are never merged. Each mention is assigned from
context:
1. The task on the row belongs to one of them in HR (0.9).
2. The activity is typical of only one of their departments, e.g. `customer_calls` means Sales (0.8).
3. Rows are grouped. An export lists one person's rows for a week together, and a person has one row
   per activity per week. A repeated activity therefore starts the other person's block (0.6).

If none of these settles it, the row stays unlinked and is logged. It does not count toward anyone's hours.

**Customers.** Two CRM accounts are one customer when they have the same account manager and the same
name, ignoring:
- case, punctuation and `&` vs `and`
- a legal suffix only one of them has (`Inc.`)
- one typo

The lowest ID wins. "Hill Inc" and "Hill Ltd" both carry a suffix, so they stay different companies.
Old help desk organizations are linked by account number when `org_id` is present, otherwise by name
the same way. If a name fits two customers ("Bennett") it stays unlinked.

**Tickets.**
- A ticket repeated on the next export page is dropped.
- A ticket migrated from the old help desk keeps its original `HD-` ID. It is linked by `legacy_id`, or
  when that is missing, by the same customer, the same subject and a creation time within 2 seconds.
  For migrated tickets, the new help desk's values win (latest state).

**Timesheet rows.** A week that overlaps two months is exported in both monthly files, and some rows are
doubled. After matching, the first copy of each (employee, week, task/activity) is kept. A copy with
different hours is flagged.

## Step 4: unify (`crux/pipeline/unify.py`)

The tables are built in the contract schema and written to `crux.duckdb`:
- Merged records keep the lowest ID's values. Empty fields are filled from the duplicate, and any
  disagreement is logged.
- Foreign keys are checked; dangling references go to `dq_issues.csv`.
- The logs go into a separate `pipeline` schema, so Person B's question-answering only sees the 8
  contract tables.

## Results

`crux evaluate` compares against `ground_truth/`. Seed 7 is the benchmark seed:

| Data | Mentions scored | Entity matching F1 | Wrong | Unlinked | Duplicates (people, accounts) | Final cells equal to truth | Planted-fact checks on crux.duckdb |
|---|---|---|---|---|---|---|---|
| seed 7 (default noise) | 96,558 | **0.9999** | 3 | 4 | 6/6, 14/14, no false merges | 100.00% | **35/35** |
| seed 7, noise 0 | 95,603 | 1.0000 | 0 | 3 | all found | 100.00% | 35/35 |
| seed 7, noise 2 (very messy) | 97,562 | 0.9997 | 19 | 12 | all found | 99.99% | 35/35 |
| seed 11 (different company draw) | 97,967 | 1.0000 | 0 | 4 | all found | 100.00% | 35/35 |

The generator's own business queries were also run on both databases. On seed 7, 4 of 5 give identical
answers. The fifth, recurring issues, finds the same 30 customer/category/component groups in the same
order, but one streak is one ticket shorter. That ticket's organization is "Bennett", which fits two
customers, so it stays unlinked instead of being guessed.

The remaining errors on seed 7 are:
- 3 rows from the two "Dom Sousa"s that can't be told apart
- 3 rows where one "Michael Wells" wrote the other one's nickname
- that one ticket

**Read these numbers carefully.** The same team wrote the generator and the pipeline:
- The label mappings were written from a profile of data whose label variants we designed.
- The nickname list overlaps the generator's.

So these scores are an **upper bound**: they show the pipeline handles the planted mess. They don't show
it handles mess nobody planned. Testing it on data we didn't generate would be the honest next check.

## Commands

```
crux generate --seed 7                          # make the data (same as python -m crux.generator)
crux ingest data/bramblecote/seed7              # sources/ -> pipeline/
crux evaluate data/bramblecote/seed7            # pipeline/ vs ground_truth/ -> evaluation/
crux ingest path/to/sources --out somewhere     # any folder with the same layout
pytest                                          # 24 tests (12 generator, 12 pipeline)
```

## Adding another company

Write `configs/pipeline/<company>.yaml`, which holds the file locations, column names, name order, date
order and units, plus the labels the handbook doesn't list. Run `crux ingest ... --config` and check
`1_raw/_profile_values.csv` and `dq_issues.csv` for unmapped values. The code does not change.

## Known limits

- Two people with the same name and no context to separate them stay unlinked. At seed 7, 3 rows
  (one "Dom Sousa" week, 40 hours) are left out of `time_entries` this way.
- A company name that fits several customers ("Smith", "Bennett") stays unlinked. Its ticket keeps a
  NULL `customer_id`.
- Rows are grouped by assuming an export lists one person's rows for a week together. If an export
  interleaves people, that step will be wrong. Those links have confidence 0.6 and are in the review
  queue.
- The review queue is large (about 1,000 at seed 7) because every row from two people who share a name
  is in it.
