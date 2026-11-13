"""Question -> checked SQL -> Answer (with rows, citations, definitions and warnings).

    from crux.qa import Engine
    eng = Engine("data/bramblecote/seed7/pipeline/crux.duckdb")
    ans = eng.ask("Who is the most overloaded person on Lighthouse?")
    print(ans.to_text())
"""
from __future__ import annotations

import time
from pathlib import Path

from . import checker
from .answer import Answer, Check, Citation, Definition, Interpretation, fmt
from .dictionary import Dictionary
from .planner import HybridPlanner, LLMPlanner, PlannerError
from .templates import Plan

MAX_ROWS = 5000
MAX_CITATIONS = 50


class Engine:
    def __init__(self, db, dictionary: Path | None = None, use_llm: bool | None = None, handbook: Path | None = None):
        self.db = Path(db)
        if not self.db.exists():
            raise FileNotFoundError(f"{self.db} not found (run `crux ingest` first)")
        self.d = Dictionary(dictionary, db=self.db, handbook=handbook)
        self.planner = HybridPlanner(self.d, use_llm)

    # ----------------------------------------------------------------- public
    def ask(self, question: str) -> Answer:
        t0 = time.perf_counter()
        try:
            plan = self.planner.plan(question)
        except PlannerError as e:
            return self._failed(question, f"the planner failed: {e}", t0)
        if plan is None:
            from .templates import parse, unknown_subject
            subject = unknown_subject(parse(question, self.d))
            if subject:
                return self._failed(question, f"CruX can't answer this: there is no data about '{subject}' in the "
                                              "company data (employees and teams, projects and tasks, weekly timesheet "
                                              "hours, customers, support tickets).", t0, status="unanswerable")
            return self._failed(question, "CruX could not work out what this question asks for. Try naming what to "
                                          "count or list (tickets, tasks, employees, customers, projects, hours) and "
                                          "any filter (team, project, customer, time period).", t0, status="failed")
        if plan.status == "unanswerable":
            return self._answer(question, plan, None, [], [], t0)
        con = checker.connect(self.db)
        try:
            try:
                res = checker.run(con, plan.sql, MAX_ROWS)
            except checker.CheckError as e:
                if plan.planner == "llm" and isinstance(self.planner.llm, LLMPlanner):
                    plan = self.planner.llm.plan(question, feedback=str(e)) or plan
                    try:
                        res = checker.run(con, plan.sql, MAX_ROWS)
                    except checker.CheckError as e2:
                        return self._failed(question, f"the query did not pass the checker: {e2}", t0, plan, e2.checks)
                else:
                    return self._failed(question, f"the query did not pass the checker: {e}", t0, plan, e.checks)
            citations, n_cit, cit_warn, cit_checks = self._citations(con, plan)
        finally:
            con.close()
        return self._answer(question, plan, res, citations, res.warnings + cit_warn, t0, n_cit, cit_checks)

    # ----------------------------------------------------------------- helpers
    def _citations(self, con, plan: Plan):
        if not plan.evidence_sql:
            return [], 0, ["no source rows attached to this answer"], []
        try:
            checks = checker.static_checks(con, plan.evidence_sql)
            if not all(c.passed for c in checks):
                raise checker.CheckError(checks)
            n = con.execute(f"SELECT count(*) FROM ({plan.evidence_sql}) x").fetchone()[0]
            rows = con.execute(f"SELECT * FROM ({plan.evidence_sql}) x ORDER BY _supports NULLS LAST, _key "
                               f"LIMIT {MAX_CITATIONS}").fetchall()
        except Exception as e:  # citations must never break an answer
            return [], 0, [f"source rows could not be attached ({str(e).splitlines()[0][:150]})"], \
                [Check(name="citations", passed=False, detail=str(e).splitlines()[0][:150])]
        cites = [Citation(table=r[0], key=str(r[1]), source=str(r[2]), source_table=str(r[3]),
                          source_row_id=str(r[4]), supports=None if r[5] is None else str(r[5])) for r in rows]
        return cites, int(n), [], [Check(name="citations", passed=n > 0, detail=f"{n} source rows")]

    def _defs(self, plan: Plan) -> list[Definition]:
        return [Definition(term=t.replace("_", " "), definition=self.d.term(t).definition)
                for t in dict.fromkeys(plan.terms) if t in self.d.terms]

    def _interp(self, plan: Plan | None) -> Interpretation:
        if plan is None:
            return Interpretation(intent="unknown", planner="none", confidence=0.0)
        return Interpretation(intent=plan.intent, planner=plan.planner, filters=plan.filters,
                              time_window=plan.window.meaning if plan.window else None,
                              matched_terms=[repr(m) for m in getattr(plan, "mentions", [])], confidence=plan.confidence)

    def _failed(self, question, text, t0, plan=None, checks=None, status="failed") -> Answer:
        return Answer(question=question, as_of=self.d.as_of, status=status, answer_text=text, answer_type="none",
                      sql=plan.sql if plan else None, interpretation=self._interp(plan), checks=checks or [],
                      warnings=self.d.warnings, elapsed_ms=int((time.perf_counter() - t0) * 1000))

    def _answer(self, question, plan: Plan, res, citations, warnings, t0, n_cit=0, cit_checks=()) -> Answer:
        if res is None:
            return Answer(question=question, as_of=self.d.as_of, status=plan.status, answer_text=plan.text or "",
                          answer_type="none", interpretation=self._interp(plan), definitions_used=self._defs(plan),
                          elapsed_ms=int((time.perf_counter() - t0) * 1000))
        rows = [dict(zip(res.columns, r)) for r in res.rows]
        status = "answered" if rows else "no_data"
        return Answer(
            question=question, as_of=self.d.as_of, status=status,
            answer_text=describe(plan, res.columns, rows, self.d),
            answer_type=plan.answer_type, sql=plan.sql, columns=res.columns, rows=rows, row_count=len(rows),
            rows_truncated=len(res.rows) >= MAX_ROWS, evidence_sql=plan.evidence_sql, citations=citations,
            citation_count=n_cit, definitions_used=self._defs(plan), interpretation=self._interp(plan),
            warnings=list(dict.fromkeys(plan.warnings + warnings + self.d.warnings)),
            checks=res.checks + list(cit_checks), elapsed_ms=int((time.perf_counter() - t0) * 1000))


# ===================================================================================== answer text
def _name(row: dict, keys: list[str], d: Dictionary) -> str:
    """Readable label for one answer row: 'James Hernandez (E0037)'."""
    for idc, namec, kind in (("employee_id", "full_name", "employee"), ("manager_id", "manager_name", "employee"),
                             ("owner_id", "owner_name", "employee"), ("account_manager_id", "account_manager", "employee"),
                             ("customer_id", "customer_name", "customer"), ("team_id", "team_name", "team"),
                             ("project_id", "codename", "project")):
        if idc in row and (not keys or idc in keys or keys[0] in (idc,)):
            nm = row.get(namec) or d.label(kind, row[idc])
            return f"{nm} ({row[idc]})" if nm and nm != row[idc] else str(row[idc])
    k = keys[0] if keys and keys[0] in row else next(iter(row))
    v = row[k]
    for kind in ("component", "category", "blocker"):
        if v in d.labels.get(kind, {}):
            return f"{v} ({d.label(kind, v)})"
    return fmt(v)


def describe(plan: Plan, cols: list[str], rows: list[dict], d: Dictionary) -> str:
    if not rows:
        return f"No {plan.subject or 'rows'} match this question as of {d.as_of}."
    keys = [k for k in plan.key_columns if k in cols]
    val = plan.value_label if plan.value_label in cols else (cols[-1] if len(cols) > 1 else cols[0])
    first = rows[0]
    it = plan.intent
    if plan.answer_type == "scalar":
        v = first[val] if val in first else next(iter(first.values()))
        extra = ""
        if len(cols) > 1:
            extra = " (" + ", ".join(f"{c.replace('_', ' ')}: {fmt(first[c])}" for c in cols if c != val) + ")"
        return f"{val.replace('_', ' ').capitalize()}: {fmt(v)}{extra}."
    if it in ("team_manager", "employee_manager", "project_owner", "account_manager"):
        who = {"team_manager": ("manager_name", "manager_id", f"{first.get('team_name')} is managed by"),
               "employee_manager": ("manager_name", "manager_id", f"{first.get('full_name')} reports to"),
               "project_owner": ("owner_name", "owner_id", f"{first.get('codename')} ({first.get('project_id')}) is owned by"),
               "account_manager": ("account_manager", "account_manager_id", f"{first.get('name')}'s account manager is")}[it]
        return f"{who[2]} {first.get(who[0]) or 'nobody on record'} ({first.get(who[1]) or '-'})."
    if it == "understaffed_team":
        return (f"{first['team_name']} ({first['team_id']}) has the highest delay rate: {first['delay_rate']:.0%} of "
                f"{first['dated_tasks']} dated tasks were late; its most common blocker is {first['top_blocker']} "
                f"({first['top_blocker_tasks']} tasks). Next: " +
                ", ".join(f"{r['team_id']} {r['delay_rate']:.0%}" for r in rows[1:3]) + ".")
    if it == "project_delay" and plan.answer_type == "table" and len(rows) == 1:
        r = first
        past = " It is past its target end date and still open." if r.get("past_target") else ""
        return (f"{r['codename']} ({r['project_id']}): {r['delayed_tasks']} of {r['dated_tasks']} dated tasks delayed "
                f"({r['delay_rate']:.0%}); status {r['project_status']}, target {fmt(r['target_end_date'])}.{past}")
    if it.startswith("ticket_spike"):
        if it == "ticket_spike":
            return (f"The busiest week started {fmt(first['week'])} with {first['tickets']} tickets, "
                    f"{first['vs_median_week']}x the median week.")
        k = keys[0]
        return (f"{_name(first, keys, d)} had the biggest spike: {first['peak_tickets']} tickets in the week of "
                f"{fmt(first['peak_week'])}, {first['peak_vs_median']}x its median week.")
    n = len(rows)
    names = [_name(r, keys, d) for r in rows]
    vtxt = lambda r: f" ({fmt(r[val])} {val.replace('_', ' ')})" if val in r and val not in keys else ""
    if plan.answer_type == "top1":
        tie = [names[i] for i in range(1, n) if val in rows[i] and rows[i][val] == first.get(val) and val not in keys]
        s = f"{names[0]}{vtxt(first)}"
        if tie:
            s += " - tied with " + ", ".join(tie[:3])
        nxt = f" Next: {names[1]}{vtxt(rows[1])}." if n > 1 and not tie else ""
        return f"{s}.{nxt}"
    if plan.answer_type in ("set", "ranked"):
        shown = ", ".join(f"{names[i]}{vtxt(rows[i])}" for i in range(min(n, 8)))
        more = f", and {n - 8} more" if n > 8 else ""
        return f"{n} {plan.subject or 'results'}: {shown}{more}."
    if n == 1:
        return "; ".join(f"{c.replace('_', ' ')}: {fmt(first[c])}" for c in cols) + "."
    return f"{n} rows. First: " + ", ".join(f"{names[i]}{vtxt(rows[i])}" for i in range(min(n, 5))) + ("..." if n > 5 else ".")
