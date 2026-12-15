"""The answer format: what CruX returns for every question (see docs/contracts/answer_format.md).

An answer is never just text. It always carries:
- the SQL that produced it and the result rows,
- citations: the source rows behind the result (system, table or file, row ID),
- the business definitions it relied on,
- how the question was read (intent, filters, time window),
- warnings (assumptions, missing data, thin results) and the checker's results.
"""
from __future__ import annotations

import json
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Literal

from pydantic import BaseModel, Field

FORMAT_VERSION = "1.0"
Status = Literal["answered", "no_data", "unanswerable", "failed"]


class Citation(BaseModel):
    """One source row behind the answer. `_source_table` is a table name, or a file path relative to sources/."""
    table: str                     # contract table the row lives in (tasks, tickets, ...)
    key: str                       # its ID in that table (task_id, ticket_id, ...)
    source: str                    # _source: hr_db | timesheets | crm | helpdesk_v1 | supporthub_v2
    source_table: str              # _source_table
    source_row_id: str             # _source_row_id
    supports: str | None = None    # which answer row it backs (e.g. the employee_id)


class Definition(BaseModel):
    term: str
    definition: str


class Check(BaseModel):
    name: str
    passed: bool
    detail: str = ""


class Interpretation(BaseModel):
    intent: str
    planner: Literal["template", "llm", "none"]
    filters: dict[str, Any] = Field(default_factory=dict)
    time_window: str | None = None
    matched_terms: list[str] = Field(default_factory=list)
    confidence: float = 1.0


class Answer(BaseModel):
    format_version: str = FORMAT_VERSION
    question: str
    as_of: str
    status: Status
    answer_text: str
    answer_type: Literal["scalar", "set", "ranked", "top1", "table", "none"] = "table"
    sql: str | None = None
    columns: list[str] = Field(default_factory=list)
    rows: list[dict[str, Any]] = Field(default_factory=list)
    row_count: int = 0
    rows_truncated: bool = False
    evidence_sql: str | None = None
    citations: list[Citation] = Field(default_factory=list)
    citation_count: int = 0        # total source rows behind the answer (citations may be a sample)
    definitions_used: list[Definition] = Field(default_factory=list)
    interpretation: Interpretation
    warnings: list[str] = Field(default_factory=list)
    checks: list[Check] = Field(default_factory=list)
    elapsed_ms: int = 0

    # --------------------------------------------------------------- output
    def to_json(self, indent: int = 2) -> str:
        return json.dumps(self.model_dump(mode="json"), indent=indent, default=_jsonable, ensure_ascii=False)

    def to_markdown(self, max_rows: int = 15, max_citations: int = 10) -> str:
        out = [f"**Q:** {self.question}", "", f"**A:** {self.answer_text}", ""]
        if self.rows:
            out.append(_table(self.columns, self.rows[:max_rows]))
            if self.row_count > max_rows:
                out.append(f"_... {self.row_count - max_rows} more rows_")
            out.append("")
        if self.sql:
            out += ["<details><summary>SQL</summary>", "", "```sql", self.sql.strip(), "```", "</details>", ""]
        if self.definitions_used:
            out.append("**Definitions used**")
            out += [f"- *{d.term}*: {d.definition}" for d in self.definitions_used]
            out.append("")
        it = self.interpretation
        read = [f"intent `{it.intent}` ({it.planner} planner)"]
        if it.filters:
            read.append("filters " + ", ".join(f"{k}={v}" for k, v in it.filters.items()))
        if it.time_window:
            read.append(f"time {it.time_window}")
        out += ["**How the question was read:** " + "; ".join(read), ""]
        if self.citations:
            out.append(f"**Sources** ({self.citation_count:,} rows; first {min(max_citations, len(self.citations))})")
            for c in self.citations[:max_citations]:
                out.append(f"- `{c.table}` {c.key} <- {c.source} / {c.source_table} / row {c.source_row_id}"
                           + (f" (for {c.supports})" if c.supports else ""))
            out.append("")
        if self.warnings:
            out.append("**Warnings**")
            out += [f"- {w}" for w in self.warnings]
            out.append("")
        failed = [c for c in self.checks if not c.passed]
        out.append(f"_Checks: {len(self.checks) - len(failed)}/{len(self.checks)} passed; as of {self.as_of}_")
        return "\n".join(out)

    def to_text(self, max_rows: int = 15) -> str:
        """Plain terminal output."""
        out = [self.answer_text]
        if self.rows and self.answer_type != "scalar":
            out += ["", _plain(self.columns, self.rows[:max_rows])]
            if self.row_count > max_rows:
                out.append(f"... {self.row_count - max_rows} more rows")
        if self.definitions_used:
            out += ["", "Definitions: " + " | ".join(f"{d.term}: {d.definition}" for d in self.definitions_used)]
        if self.citations:
            c = self.citations[0]
            out += ["", f"Sources: {self.citation_count:,} rows, e.g. {c.table} {c.key} <- "
                        f"{c.source}/{c.source_table} row {c.source_row_id}"]
        out += [f"! {w}" for w in self.warnings]
        return "\n".join(out)


def _jsonable(v):
    if isinstance(v, (date, datetime)):
        return v.isoformat()
    if isinstance(v, Decimal):
        return float(v)
    return str(v)


def fmt(v) -> str:
    if v is None:
        return "-"
    if isinstance(v, float):
        return f"{v:,.2f}" if abs(v) < 1e6 else f"{v:,.0f}"
    if isinstance(v, datetime):
        return v.strftime("%Y-%m-%d %H:%M")
    if isinstance(v, date):
        return v.isoformat()
    return str(v)


def _table(cols: list[str], rows: list[dict]) -> str:
    lines = ["| " + " | ".join(cols) + " |", "|" + "---|" * len(cols)]
    for r in rows:
        lines.append("| " + " | ".join(fmt(r.get(c)).replace("|", "/") for c in cols) + " |")
    return "\n".join(lines)


def _plain(cols: list[str], rows: list[dict]) -> str:
    cells = [[fmt(r.get(c)) for c in cols] for r in rows]
    w = [max(len(c), *(len(x[i]) for x in cells)) if cells else len(c) for i, c in enumerate(cols)]
    line = lambda xs: "  ".join(x.ljust(w[i]) for i, x in enumerate(xs))
    return "\n".join([line(cols), line(["-" * n for n in w])] + [line(x) for x in cells])
