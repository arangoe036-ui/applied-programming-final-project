# Synthetic data generator

`python -m crux.generator --seed 7` builds one fake company in about 5 seconds and checks that every hidden answer can be found.

## How it works

```
company.yaml + seed
      │
      ▼
1. Hidden world        who is really overloaded, the true cause of every delay, issue clusters
      │  drop what was never written down (missing due dates, blocker notes, ...)
      ▼
2. truth.duckdb        clean data in the contract schema = what perfect cleaning would produce
      │  add recoverable mess (names, IDs, formats, duplicates)
      ▼
3. sources/            what CruX actually receives
```

- **Gold answers** = gold SQL run on `truth.duckdb`.
- **CruX's answers** = generated SQL run on the pipeline's `crux.duckdb`.

Both use the same schema, so they compare directly.

Everything company-specific lives in `configs/companies/bramblecote.yaml`. A second company (e.g. logistics) is a new YAML file, not new code.

## The company: Bramblecote Software (fictional)

A mid-size B2B software company covering calendar 2025, with an as-of date of 2025-12-31:
- 300 employees in 9 departments and 17 teams, across the Boston and London offices
- 12 projects with codenames (Falcon, Osprey, …) and 2,000 tasks
- about 48,500 weekly time entries
- 450 customers and 10,000 support tickets

## Output folder (`data/bramblecote/seed7/`)

### `sources/`: give this to the pipeline

| Path | System | Shape |
|---|---|---|
| `hr_projects.db` | HR & projects (SQLite, read with SQLAlchemy) | Own column names (`emp_no`, `task_key`); dates stored as text; free-text `blocker_note`; legacy rows from an older system |
| `timesheets/boston/*.xlsx` | TimeTrack Pro, monthly | `Employee Name` = "Last, First"; Excel date cells (some typed as text); hours |
| `timesheets/london/*.csv` | Clockwise, monthly | `name` = "First Last"; DD/MM/YYYY; **minutes** |
| `tickets/helpdesk_v1/` | Old help desk (Jan–Jun), exported at the July 1 cutover | Flat JSON; Boston local time; customer by name plus an optional `org_id`; agent by handle or name; `agents.json` |
| `tickets/supporthub_v2/page_*.json` | New help desk, paginated API export | Nested JSON; epoch ms (UTC); component codenames; migrated tickets carry `legacy_id` (sometimes missing) |
| `crm/accounts.json` | CRM (Salesforce-like) | `AccountId`, `AccountName`, segment and region labels, `Owner` by name |
| `docs/org_handbook.yaml` | Company wiki | Team nicknames, codenames, components, official status labels. **Ayan uses this for the dictionary** |
| `README.md` | What IT told us | Time zones, cutover date, units |

**Neither timesheet system has employee IDs**: people can only be matched by name. The help desks use handles and emails, and the CRM uses display names.

### `ground_truth/`: the answer key (never give it to the pipeline)

| File | Use |
|---|---|
| `truth.duckdb` | Schema `main` = the clean tables (contract schema, with provenance). Schema `latent` = hidden variables, for analysis only |
| `planted_facts.json` | The hidden answers below |
| `entity_truth.csv` | ~97k rows: every name or ID mention in every source → the real employee, customer, task or ticket. Used to score entity matching (F1) |
| `corruption_log.csv` | Every random corruption, with the clean and dirty values. Used to score cleaning |

`manifest.json` records the seed, noise level, row counts, file list and corruption counts.

## Hidden answers (planted facts)

| Fact | How it's planted | Check (seed 7) |
|---|---|---|
| 8 overloaded employees | In the last 90 days each takes 20% of their team's new tasks, finishes 2.5× slower and logs ~56 h/week | All 8 flagged by the 1.25× rule and they are the top 8 |
| Top delay cause = `vendor_dependency` | Project Falcon depends on vendor "Paycrest": 3.5× more blockers, 70% of them vendor, and they last longer | vendor 76 vs next 28 |
| Late project = FAL (Falcon) | Past its Oct 31 target, still active | delay rate 0.62 vs next 0.58 |
| Understaffed team = DATA (Riverbed) | Small team on two projects; 1.5× slower; blocker cause = resourcing | 0.61 vs next 0.43 |
| 8 recurring-issue clusters | One customer reports the same problem every 4–10 days, 12–18 times | All 8 meet the definition and are the top 8 streaks |
| Incident spike | The Aug 11 release breaks the integrations component (`conduit`): +420 tickets in 3 weeks, at most 2 per customer | peak week 172 vs median 28 |
| 3 name collisions | Two different people share an exact name | Matching must **not** merge them |

**Note for Ayan:** the 1.25× team-median rule flags **19 people** at seed 7, not only the 8 planted. The extra 11 sit one task above a small team median. That's what the definition says, so the gold answer to "who is overloaded?" has 19 names. The planted 8 are the clear top for "who is the *most* overloaded?".

## The mess (`--noise`, default 1.0)

All random corruption is multiplied by the noise level: 0 means none (the sources differ only in format), 2 means very messy. Rates at level 1:

| Kind | Where | Rate |
|---|---|---|
| Nicknames ("Bob" for Robert), case, typos, dropped accents | timesheets, CRM owner, help-desk agent | person-level nickname habit; typos 4%, case 5% |
| ID formats (`42`, `EMP-0042`, `e0042`; `fal 123`) | HR task assignee, timesheet task refs | 15%, 20% |
| Legacy rows (US dates, `WIP`/`BLK` statuses, `7h`/`2d` estimates) | HR | 10% |
| Duplicate person records (typo or nickname, sometimes no email) | HR | 2% of employees |
| Duplicate customer accounts ("ACME" vs "Acme Corp") | CRM | 3% of customers |
| Week rows repeated across monthly files, plus random duplicate rows | timesheets | structural + 1% |
| Overlapping export pages | new help desk | 2% |
| Customer name variants, missing `org_id` | old help desk | 20%, 30% |
| Missing `legacy_id` on migrated tickets | new help desk | 25% |

**Never recorded** (NULL in the truth too): due dates 4% (most backlog items have none), estimates 12%, blocker notes 30%, customer region 5%, ticket component 6%, ticket assignee 2%, resolved time 1.5%.

## Commands

`crux generate ...` is the same command (`crux` is installed by `pip install -e .`).

```
python -m crux.generator --seed 7                 # default company, default noise
python -m crux.generator --seed 7 --noise 0       # clean baseline (format differences only)
python -m crux.generator --seed 7 --noise 2       # very messy (robustness curve)
python -m crux.generator --scale 0.2              # small quick run (checks skipped)
python -m crux.generator.verify data/bramblecote/seed7
pytest
```

## Known limits

- In a 30-seed sweep, 27 seeds passed every check and the other 3 each missed one. **Use seed 7** as the benchmark seed; the CLI re-runs all checks every time.
- The data is synthetic. Results on it are not real-world validation, and the generator and the question writer can share biases (see the proposal's Challenges section).
- The recurring-issue definition was agreed with Ayan and is the one in `configs/dictionary/bramblecote.yaml`.
