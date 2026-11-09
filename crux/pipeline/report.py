"""Write pipeline/README.md: what each step did on this run, in numbers."""
from __future__ import annotations

from pathlib import Path

import pandas as pd


def _table(df: pd.DataFrame) -> str:
    if df.empty:
        return "_none_\n"
    cols = list(df.columns)
    lines = ["| " + " | ".join(str(c) for c in cols) + " |", "|" + "---|" * len(cols)]
    for row in df.itertuples(index=False):
        lines.append("| " + " | ".join("" if v is None else str(v).replace("|", "/") for v in row) + " |")
    return "\n".join(lines) + "\n"


def write_report(out: Path, s: dict, *, raw, changes, decisions, links, merges, review, issues, tables, dropped) -> None:
    raw_counts = pd.DataFrame([{"table": k, "rows": len(v), "file": f"1_raw/{k.replace('.', '__')}.csv"}
                               for k, v in raw.items()])
    by_rule = (changes.groupby(["source", "rule"]).size().rename("values changed").reset_index()
               .sort_values(["source", "values changed"], ascending=[True, False]))
    link_sum = (links.assign(linked=links.canonical_id.notna())
                .groupby(["entity_type", "source", "field"])
                .agg(mentions=("linked", "size"), linked=("linked", "sum"), avg_confidence=("confidence", "mean"))
                .reset_index())
    link_sum["avg_confidence"] = link_sum.avg_confidence.round(3)
    methods = (links.groupby(["entity_type", "method"]).size().rename("mentions").reset_index()
               .sort_values(["entity_type", "mentions"], ascending=[True, False]))
    merge_sum = merges.groupby(["entity_type", "rule"]).size().rename("records merged").reset_index()
    people = merges[merges.entity_type.isin(["employee", "customer"])][
        ["entity_type", "canonical_id", "merged_source_row_id", "rule", "evidence"]]
    issue_sum = issues.groupby(["step", "issue"]).size().rename("rows").reset_index().sort_values("rows", ascending=False)
    final = pd.DataFrame([{"table": k, "rows": len(v)} for k, v in tables.items()])
    drop_sum = dropped.groupby(["table", "reason"]).size().rename("rows").reset_index() if len(dropped) else dropped

    text = f"""# Pipeline run: {s['company']}

Built by `crux ingest` on {s['finished_at']} in {s['seconds']} s. The run's numbers are in `run.json`.

- **Originals:** `{s['sources']}`. They are read only and were never written to. All {s['source_files']} files have the
  same SHA-256 after the run as before: **{'unchanged' if s['originals_unchanged'] else 'CHANGED'}** (see `0_inventory.csv`).
- **Rules used:** `{s['config']}`, plus the official vocabulary in `sources/docs/org_handbook.yaml`.
- The pipeline never reads `ground_truth/`. Scores against the answer key come from `crux evaluate`
  and are written to `../evaluation/`.

## What is in this folder

Each step writes a **separate copy** of the data, so any value can be traced from the original file to the database:

| Step | Folder / file | What it holds |
|---|---|---|
| 0 | `0_inventory.csv` | Every original file: size and SHA-256 hash, before and after the run |
| 1 Read | `1_raw/` | Each source table exactly as read: original column names, every value as text, nothing changed |
| | `1_raw/_profile_*.csv` | Columns, empty counts and the most common values (used to write the cleaning rules) |
| 2 Clean | `2_clean/` | Same rows in the same order, with standard column names and clean values |
| | `2_clean/_changes.csv` | **Every value that changed:** row, column, before, after, rule |
| | `2_clean/_value_map.csv` | Same changes grouped: each distinct before → after with a row count |
| | `2_clean/_decisions.csv` | Choices made from the data (e.g. whether 03/04 means March 4 or April 3) |
| 3 Match | `3_matched/` | Clean tables plus resolved IDs (`employee_id`, `customer_id`, ...) and `duplicate_of` |
| | `3_matched/_entity_links.csv` | Every name, ID, handle or e-mail mention → canonical ID, method, confidence |
| | `3_matched/_merge_log.csv` | Every record merged into another (duplicate people/accounts, migrated tickets, repeated rows) |
| | `3_matched/_review_queue.csv` | Links below {s['review_below']} confidence or left unlinked, for a person to check |
| 4 Unify | `4_unified/` | The final tables in the contract schema (`crux/schema.py`), as CSV |
| | `4_unified/_rows_not_loaded.csv` | Rows that did not go into the final tables, and why |
| | `crux.duckdb` | The same final tables in DuckDB (`main` schema), plus all logs in the `pipeline` schema |
| | `dq_issues.csv` | Problems found at any step and what was done about them |

## Step 1: read ({sum(s['raw_rows'].values()):,} rows)

{_table(raw_counts)}
## Step 2: clean ({len(changes):,} values changed)

{_table(by_rule)}
Dates written like `03/04/2025` are read in the order the data proves:

{_table(decisions)}
## Step 3: match ({len(links):,} mentions, {int(links.canonical_id.notna().sum()):,} linked, {s['unlinked_mentions']} left unlinked)

{_table(link_sum)}
How each mention was linked:

{_table(methods)}
Records merged:

{_table(merge_sum)}
Duplicate people and customer accounts found:

{_table(people)}
**Review queue:** {len(review)} mentions are below {s['review_below']} confidence or unlinked (`3_matched/_review_queue.csv`).

## Step 4: unify

{_table(final)}
Rows not loaded:

{_table(drop_sum)}
## Data-quality issues ({len(issues)})

{_table(issue_sum)}"""
    (out / "README.md").write_text(text, encoding="utf-8")
