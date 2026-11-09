# Unified store schema — DRAFT Week-1 contract

**Status:** draft by Person A (Esteban), to review and agree with Person B (Ayan) in Week 1.
**Source of truth in code:** `crux/schema.py`. If this page and the code disagree, the code wins. Update both.

Both databases use exactly these tables:

- `ground_truth/truth.duckdb`: the answer key made by the generator
- `crux.duckdb`: what Person A's ingestion pipeline builds from the messy sources (Week 3)

So any SQL written by Person B, gold or generated, runs unchanged on both.

## Conventions

| Topic | Rule |
|---|---|
| Employee IDs | HR system ID `E0001`. If HR has two records for one person, the canonical ID is the **lowest** number. |
| Customer IDs | CRM `AccountId` `C0001`. Duplicate accounts collapse to the **lowest** ID. |
| Task IDs | Project task key `FAL-0001` (project key + 4 digits). |
| Ticket IDs | ID from the tool the ticket was created in: `HD-…` (old help desk) or `SUP-…` (new). A ticket migrated between tools keeps its original `HD-` ID. |
| Time | All `TIMESTAMP` columns are **UTC**. `DATE` columns are calendar dates. |
| As-of date | Every question is answered as of the snapshot date (`2025-12-31` for Bramblecote). |
| Provenance | Every row has `_source` (system), `_source_table` (table, or file path relative to `sources/`), `_source_row_id` (primary key in that system, or the 1-based data row number in a spreadsheet). |
| Categoricals | Lower-case canonical codes (see below). Company-specific lists such as team nicknames, codenames, task types and ticket categories are in `sources/docs/org_handbook.yaml`. |

Source system names used in `_source`: `hr_db`, `timesheets`, `crm`, `helpdesk_v1`, `supporthub_v2`.

## Tables

| Table | Grain | Key columns |
|---|---|---|
| `departments` | one row per department | `department_id`, `name` |
| `teams` | one row per team | `team_id`, `name`, `department_id`, `manager_id` |
| `employees` | one row per **person** (duplicates merged) | `employee_id`, `first_name`, `last_name`, `full_name`, `email`, `department_id`, `team_id`, `title`, `office`, `manager_id`, `hire_date`, `termination_date`, `is_active` |
| `projects` | one row per project | `project_id`, `name`, `codename`, `department_id`, `owner_id`, `start_date`, `target_end_date`, `status` |
| `tasks` | one row per task | `task_id`, `project_id`, `assignee_id`, `title`, `task_type`, `priority`, `status`, `created_at`, `due_date`, `completed_at`, `estimated_hours`, `blocker_category` |
| `time_entries` | one row per employee × week × task/activity | `employee_id`, `week_start` (Monday), `task_id` (NULL for non-task time), `activity`, `hours` |
| `customers` | one row per customer (duplicates merged) | `customer_id`, `name`, `segment`, `region`, `account_manager_id`, `created_date` |
| `tickets` | one row per ticket (migrated copies merged) | `ticket_id`, `customer_id`, `assignee_id`, `created_at`, `resolved_at`, `status`, `priority`, `category`, `component`, `channel`, `subject` |

Notes:
- `tasks.completed_at` is set only for `done` tasks. `cancelled` tasks have no completion time.
- `tasks.blocker_category` is the normalized cause of the delay, taken from HR's free-text blocker note (NULL when nobody wrote one).
- `time_entries.activity` is `task` when `task_id` is set; otherwise one of the handbook's timesheet activities (`meetings`, `admin`, `bau`, `support_queue`, `customer_calls`, `training`).
- `tickets.component` is the product component code (e.g. `conduit`). The handbook maps codes to names and codenames.

## Canonical values

| Column | Values |
|---|---|
| `tasks.status` | `todo`, `in_progress`, `in_review`, `blocked`, `done`, `cancelled` (open = first four) |
| `tasks.priority`, `tickets.priority` | `critical`, `high`, `medium`, `low` |
| `projects.status` | `planned`, `active`, `on_hold`, `completed` |
| `tickets.status` | `new`, `open`, `pending_customer`, `pending_vendor`, `resolved`, `closed` |
| `tickets.channel` | `email`, `web`, `phone`, `chat` |
| `customers.segment` | `smb`, `mid_market`, `enterprise` |
| `customers.region` | `NA`, `EMEA`, `APAC`, `LATAM` |

## Foreign keys

These are documented here and checked by the generator's verifier, not enforced by the database:
- `teams.department_id → departments`, `teams.manager_id → employees`
- `employees.department_id → departments`, `employees.team_id → teams`, `employees.manager_id → employees`
- `projects.department_id → departments`, `projects.owner_id → employees`
- `tasks.project_id → projects`, `tasks.assignee_id → employees`
- `time_entries.employee_id → employees`, `time_entries.task_id → tasks`
- `customers.account_manager_id → employees`
- `tickets.customer_id → customers`, `tickets.assignee_id → employees`

## Pipeline-only tables (Week 3, Person A)

`crux.duckdb` also holds the pipeline's logs, kept in a separate schema called `pipeline` so they never
mix with the 8 contract tables in `main`:
- `pipeline.entity_links`: every source mention → canonical ID, match method, confidence
- `pipeline.merge_log`: every record merged into another, with the evidence
- `pipeline.dq_issues`: problems found and what was done
- `pipeline.changes`: every value cleaning changed (before, after, rule)
- `pipeline.value_map`, `pipeline.decisions`, `pipeline.rows_not_loaded`

Person B's queries should only read the `main` tables above. The logs are for citations ("where did this
value come from?") and for debugging. See `docs/pipeline.md`.

## Business definitions agreed so far

These are used by the generator to plant the hidden answers. Person B owns the final wording in the company dictionary.

| Term | Definition |
|---|---|
| Overloaded employee | open tasks (todo / in_progress / in_review / blocked) at the as-of date **> 1.25 × the median open tasks of active members of the same team** |
| Delayed task | `done` and completed after `due_date`, or still open and `due_date` < as-of date |
| Recurring issue (proposal) | same customer + category + component, ≥ 5 tickets in a row, each within 21 days of the previous |

## To agree in Week 1
- [ ] Table and column names above
- [ ] ID rules (lowest ID wins for duplicates; migrated tickets keep `HD-` IDs)
- [ ] Answer format (Person B drafts: answer text, SQL, rows with provenance, definitions used, warnings)
- [ ] Recurring-issue definition
