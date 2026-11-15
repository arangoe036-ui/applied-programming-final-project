# Answer format — DRAFT Week-1 contract

**Status:** drafted by Person B (Ayan); reviewed and accepted by Person A (Esteban) on 2026-11-15.
**Source of truth in code:** `crux/qa/answer.py` (`Answer`, a pydantic model). If this page and the code disagree, the code wins. Update both.

Every question returns one `Answer`, including questions CruX refuses or fails on. Only the
`status` and `answer_text` change. Any part of the system can read it: the CLI, the scoring script, the demo.

| Field | Type | Meaning |
|---|---|---|
| `format_version` | str | `"1.0"`. Bump it when a field changes meaning |
| `question` | str | the question as asked |
| `as_of` | str | snapshot date the answer is valid for (`2025-12-31`) |
| `status` | enum | `answered` · `no_data` (query ran, 0 rows) · `unanswerable` (the data has no such information) · `failed` (CruX could not read the question, or the checker rejected the query) |
| `answer_text` | str | one or two plain-English sentences |
| `answer_type` | enum | `scalar` · `set` · `ranked` · `top1` · `table` · `none`. This is how the scorer compares the answer with the gold answer |
| `sql` | str? | the exact query that produced `rows`. It runs unchanged on `crux.duckdb` and `truth.duckdb` |
| `columns`, `rows` | list | the result (up to 5,000 rows). `row_count`, `rows_truncated` |
| `evidence_sql` | str? | query that returns the source rows behind the answer |
| `citations` | list | up to 50 source rows: `table`, `key`, `source` (`_source`), `source_table` (`_source_table`, a table or a file under `sources/`), `source_row_id`, `supports` (which answer row it backs) |
| `citation_count` | int | total number of source rows behind the answer |
| `definitions_used` | list | `{term, definition}` for every business term the query relies on, taken from the company dictionary |
| `interpretation` | object | `intent`, `planner` (`template` / `llm` / `none`), `filters`, `time_window` (in words), `matched_terms` (which words matched which entity), `confidence` |
| `warnings` | list | assumptions, defaults, thin or missing data, filters on values that do not exist |
| `checks` | list | `{name, passed, detail}` from the query checker (see below) |
| `elapsed_ms` | int | time to answer |

## Checks every query passes before it runs

`select_only` (one SELECT statement) · `contract_tables_only` (only the 8 `main` tables: no `pipeline.*`, no `latent`, no files, no SHOW / DESCRIBE /
SUMMARIZE, no CTE named after a hidden object) ·
`as_of_date` (no `CURRENT_DATE`/`now()`/`current_localtimestamp()` ...) · `binds` (every table and column exists) · then `runs`, `non_empty` and `citations`.
The connection is read-only, with file and network access turned off.

## Example (`crux ask data/bramblecote/seed7 "Who manages Riverbed?" --format json`, abridged)

```json
{
  "format_version": "1.0",
  "question": "Who manages Riverbed?",
  "as_of": "2025-12-31",
  "status": "answered",
  "answer_text": "Data Engineering is managed by David Harris (E0019).",
  "answer_type": "top1",
  "sql": "SELECT tm.team_id, tm.name AS team_name, tm.manager_id, e.full_name AS manager_name, ...",
  "rows": [{"team_id": "DATA", "manager_id": "E0019", "manager_name": "David Harris", "...": "..."}],
  "citations": [{"table": "teams", "key": "DATA", "source": "hr_db", "source_table": "teams", "source_row_id": "DATA"}],
  "definitions_used": [],
  "interpretation": {"intent": "team_manager", "planner": "template", "filters": {"team": ["DATA"]},
                     "matched_terms": ["team=DATA ('Riverbed')"]},
  "warnings": [],
  "checks": [{"name": "select_only", "passed": true, "detail": "one SELECT statement"}, "..."]
}
```

## Agreed
- [x] Field names above
- [x] `answer_type` values, and how the scorer compares each one with the gold answer
- [x] Breakdowns leave out rows whose group value is missing, and add a warning (what the engine does). v1 question
  q043's gold answer was changed to follow this rule
