"""Query planners: question -> Plan.

- TemplatePlanner: rule-based (crux/qa/templates.py). Offline, deterministic, explainable.
- LLMPlanner: Claude writes the SQL from the schema + company dictionary, as structured output.
  Used only when an Anthropic credential is available and the template planner cannot read the question
  (or when forced with planner="llm").
- HybridPlanner: template first; falls back to the LLM; if the checker rejects the LLM's SQL, the
  checker's message is sent back once for a repair.

Every plan, from either planner, goes through the same checker before it runs.
"""
from __future__ import annotations

import os
from dataclasses import dataclass

from pydantic import BaseModel, Field

from crux import schema

from . import templates
from .dictionary import Dictionary
from .templates import Plan

DEFAULT_MODEL = os.environ.get("CRUX_MODEL", "claude-opus-5-5")


class TemplatePlanner:
    name = "template"

    def __init__(self, d: Dictionary):
        self.d = d

    def plan(self, question: str) -> Plan | None:
        return templates.plan(question, self.d)


# ===================================================================================== LLM
class LLMPlanOut(BaseModel):
    """What Claude must return (structured output)."""
    answerable: bool = Field(description="false if the data cannot answer the question")
    reason_if_unanswerable: str = Field(description="why not, or empty string")
    intent: str = Field(description="short snake_case label, e.g. tickets_by_component")
    sql: str = Field(description="one DuckDB SELECT over the contract tables, or empty string")
    answer_type: str = Field(description="scalar | set | ranked | top1 | table")
    key_columns: list[str] = Field(description="output columns that identify an answer row")
    evidence_sql: str = Field(description="SELECT returning the source rows behind the answer with columns "
                                          "_table, _key, _source, _source_table, _source_row_id, _supports; or empty")
    terms_used: list[str] = Field(description="dictionary term keys used, e.g. overloaded, delayed_task")
    assumptions: list[str] = Field(description="interpretations a reader should know about")


def schema_text() -> str:
    lines = []
    for t, cols in schema.TABLES.items():
        lines.append(f"{t}(" + ", ".join(f"{c} {ty.split()[0]}" for c, ty in cols) + ", _source, _source_table, _source_row_id)")
    lines.append("Foreign keys: " + "; ".join(f"{a}.{b} -> {c}.{d}" for a, b, c, d in schema.FOREIGN_KEYS))
    lines.append("Canonical values: " + "; ".join(f"{k}: {', '.join(v)}" for k, v in getattr(schema, "VOCABULARIES", {}).items()))
    return "\n".join(lines)


SYSTEM = """You translate business questions about one company into a single DuckDB SQL query.

Rules:
- Read only these tables (schema main): departments, teams, employees, projects, tasks, time_entries, customers, tickets.
- Never use CURRENT_DATE, now() or similar: every question is answered as of the snapshot date given below.
- Use the business definitions exactly as given; list the term keys you used in terms_used.
- Map team nicknames, project codenames and component codenames to their IDs/codes.
- Put identifying columns first (IDs, then names), then the measure. Order results deterministically.
- If the data cannot answer the question (no such information), set answerable=false and explain.
- evidence_sql returns the source rows that support the answer, with columns
  _table (contract table name), _key (row ID as text), _source, _source_table, _source_row_id, _supports (answer key or NULL).
  It may repeat the answer query as a CTE.
- State any interpretation (time window, ambiguity, default filters) in assumptions."""


class LLMPlanner:
    name = "llm"

    def __init__(self, d: Dictionary, model: str = DEFAULT_MODEL, client=None):
        self.d, self.model = d, model
        self._client = client
        self.system = SYSTEM + "\n\nSCHEMA\n" + schema_text() + "\n\nCOMPANY DICTIONARY\n" + d.describe()

    @staticmethod
    def available() -> bool:
        if os.environ.get("CRUX_NO_LLM"):
            return False
        try:
            import anthropic  # noqa: F401
        except ImportError:
            return False
        return bool(os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_AUTH_TOKEN")
                    or os.path.isdir(os.path.expanduser("~/.config/anthropic")))

    @property
    def client(self):
        if self._client is None:
            import anthropic
            self._client = anthropic.Anthropic()
        return self._client

    def plan(self, question: str, feedback: str | None = None) -> Plan | None:
        import anthropic
        content = f"Question: {question}"
        if feedback:
            content += f"\n\nYour previous SQL was rejected by the checker: {feedback}\nReturn a corrected plan."
        try:
            resp = self.client.messages.parse(
                model=self.model,
                max_tokens=16000,
                system=[{"type": "text", "text": self.system, "cache_control": {"type": "ephemeral"}}],
                output_config={"effort": "medium"},
                messages=[{"role": "user", "content": content}],
                output_format=LLMPlanOut,
            )
        except anthropic.APIConnectionError as e:
            raise PlannerError(f"could not reach the Claude API: {e}") from e
        except anthropic.APIStatusError as e:
            raise PlannerError(f"Claude API error {e.status_code}: {e.message}") from e
        if resp.stop_reason == "refusal":
            raise PlannerError("the model declined to plan this question")
        out: LLMPlanOut | None = resp.parsed_output
        if out is None:
            raise PlannerError("the model did not return a plan")
        terms = [t for t in out.terms_used if t in self.d.terms]
        if not out.answerable or not out.sql.strip():
            return Plan("not_in_data", "", "none", [], text=f"CruX can't answer this: {out.reason_if_unanswerable}",
                        status="unanswerable", planner="llm", confidence=0.7)
        atype = out.answer_type if out.answer_type in ("scalar", "set", "ranked", "top1", "table") else "table"
        return Plan(out.intent or "llm", out.sql, atype, out.key_columns, out.evidence_sql or None, terms, {}, None,
                    [f"assumption: {a}" for a in out.assumptions], 0.7, planner="llm")


class PlannerError(Exception):
    pass


@dataclass
class HybridPlanner:
    d: Dictionary
    use_llm: bool | None = None   # None = use it when credentials are available
    min_template_confidence: float = 0.6

    def __post_init__(self):
        self.template = TemplatePlanner(self.d)
        want = LLMPlanner.available() if self.use_llm is None else self.use_llm
        self.llm = LLMPlanner(self.d) if want else None

    def plan(self, question: str) -> Plan | None:
        p = self.template.plan(question)
        if p is not None and (p.confidence >= self.min_template_confidence or self.llm is None):
            return p
        if self.llm is not None:
            return self.llm.plan(question)
        return p
