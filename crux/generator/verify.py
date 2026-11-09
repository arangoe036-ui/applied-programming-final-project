"""Check that every planted fact is recoverable from the truth tables with plain SQL.

Run against truth.duckdb (or any database in the canonical schema):
    python -m crux.generator.verify data/bramblecote/seed7
"""
from __future__ import annotations

import json
import sys
from dataclasses import dataclass
from pathlib import Path

import duckdb

from crux import schema

OPEN = "('" + "','".join(schema.OPEN_TASK_STATUSES) + "')"

SQL_OVERLOADED = f"""
WITH open_t AS (
    SELECT assignee_id, count(*) AS n FROM tasks WHERE status IN {OPEN} GROUP BY 1),
emp AS (
    SELECT e.employee_id, e.full_name, e.team_id, coalesce(o.n, 0) AS open_tasks
    FROM employees e LEFT JOIN open_t o ON o.assignee_id = e.employee_id
    WHERE e.is_active),
med AS (SELECT team_id, median(open_tasks) AS team_median FROM emp GROUP BY 1)
SELECT emp.employee_id, emp.full_name, emp.team_id, emp.open_tasks, med.team_median
FROM emp JOIN med USING (team_id)
WHERE emp.open_tasks > 1.25 * med.team_median
ORDER BY emp.open_tasks / greatest(med.team_median, 1) DESC, emp.open_tasks DESC
"""

DELAYED = f"""(
    (status = 'done' AND CAST(completed_at AS DATE) > due_date)
    OR (status IN {OPEN} AND due_date < DATE '{{as_of}}'))"""

SQL_DELAY_CAUSE = """
SELECT blocker_category, count(*) AS n FROM tasks
WHERE {delayed} AND blocker_category IS NOT NULL
GROUP BY 1 ORDER BY n DESC
"""

SQL_PROJECT_DELAY = """
SELECT project_id, count(*) AS n, avg(CASE WHEN {delayed} THEN 1 ELSE 0 END) AS delay_rate
FROM tasks WHERE due_date IS NOT NULL AND status <> 'cancelled'
GROUP BY 1 ORDER BY delay_rate DESC
"""

SQL_TEAM_DELAY = """
SELECT e.team_id, count(*) AS n, avg(CASE WHEN {delayed} THEN 1 ELSE 0 END) AS delay_rate
FROM tasks t JOIN employees e ON e.employee_id = t.assignee_id
WHERE t.due_date IS NOT NULL AND t.status <> 'cancelled'
GROUP BY 1 HAVING count(*) >= 30 ORDER BY delay_rate DESC
"""

SQL_TEAM_TOP_CAUSE = """
SELECT t.blocker_category, count(*) AS n
FROM tasks t JOIN employees e ON e.employee_id = t.assignee_id
WHERE e.team_id = '{team}' AND t.blocker_category IS NOT NULL
GROUP BY 1 ORDER BY n DESC
"""

# recurring issue = same customer + category + component, >= 5 tickets in a row, each within 21 days of the previous
SQL_RECURRING = """
WITH s AS (
    SELECT customer_id, category, component, created_at,
           CASE WHEN created_at - lag(created_at) OVER w <= INTERVAL 21 DAY THEN 0 ELSE 1 END AS new_streak
    FROM tickets WHERE customer_id IS NOT NULL AND component IS NOT NULL
    WINDOW w AS (PARTITION BY customer_id, category, component ORDER BY created_at)),
g AS (
    SELECT *, sum(new_streak) OVER (PARTITION BY customer_id, category, component ORDER BY created_at) AS streak_id
    FROM s),
streaks AS (SELECT customer_id, category, component, streak_id, count(*) AS n FROM g GROUP BY ALL)
SELECT customer_id, category, component, max(n) AS longest_streak
FROM streaks GROUP BY ALL HAVING max(n) >= 5 ORDER BY longest_streak DESC, customer_id
"""

SQL_COMPONENT_WEEKLY = """
SELECT date_trunc('week', created_at) AS wk, count(*) AS n
FROM tickets WHERE component = '{component}' GROUP BY 1 ORDER BY 1
"""


@dataclass
class Check:
    name: str
    ok: bool
    detail: str


def _q(con, sql: str):
    return con.execute(sql).fetchall()


def run_checks(con: duckdb.DuckDBPyConnection, facts: dict, as_of: str) -> list[Check]:
    delayed = DELAYED.format(as_of=as_of)
    checks: list[Check] = []

    # schema conformance
    for table in schema.TABLES:
        cols = [r[0] for r in _q(con, f"SELECT column_name FROM information_schema.columns "
                                      f"WHERE table_name = '{table}' AND table_schema = 'main' ORDER BY ordinal_position")]
        want = schema.columns(table)
        checks.append(Check(f"schema:{table}", cols == want, "ok" if cols == want else f"got {cols}"))

    # referential integrity
    for t, c, rt, rc in schema.FOREIGN_KEYS:
        bad = _q(con, f"SELECT count(*) FROM {t} x WHERE x.{c} IS NOT NULL "
                      f"AND NOT EXISTS (SELECT 1 FROM {rt} y WHERE y.{rc} = x.{c})")[0][0]
        checks.append(Check(f"fk:{t}.{c}", bad == 0, f"{bad} dangling"))

    # overloaded employees under the agreed definition
    planted = {e["employee_id"] for e in facts["overloaded_employees"]["employees"]}
    rows = _q(con, SQL_OVERLOADED)
    flagged = {r[0] for r in rows}
    missing = planted - flagged
    checks.append(Check("overloaded:planted_all_flagged", not missing,
                        f"{len(planted)} planted, {len(flagged)} flagged by definition, missing {sorted(missing)}"))
    top = [r[0] for r in rows[: len(planted)]]
    checks.append(Check("overloaded:planted_are_top", len(planted & set(top)) >= len(planted) - 1,
                        f"{len(planted & set(top))}/{len(planted)} planted in the top {len(planted)} by open tasks / team median"))
    active = _q(con, "SELECT count(*) FROM employees WHERE is_active")[0][0]
    checks.append(Check("overloaded:definition_is_selective", len(flagged) <= 0.12 * active,
                        f"{len(flagged)} of {active} active employees flagged ({len(flagged) / active:.0%})"))

    # delays
    cause_rows = _q(con, SQL_DELAY_CAUSE.format(delayed=delayed))
    want = facts["top_delay_cause"]["blocker_category"]
    checks.append(Check("delays:top_cause", bool(cause_rows) and cause_rows[0][0] == want,
                        ", ".join(f"{c}={n}" for c, n in cause_rows[:4])))
    proj_rows = _q(con, SQL_PROJECT_DELAY.format(delayed=delayed))
    want = facts["late_project"]["project_id"]
    checks.append(Check("delays:late_project", bool(proj_rows) and proj_rows[0][0] == want,
                        ", ".join(f"{p}={r:.2f}" for p, _, r in proj_rows[:4])))
    team_rows = _q(con, SQL_TEAM_DELAY.format(delayed=delayed))
    want = facts["understaffed_team"]["team_id"]
    checks.append(Check("delays:understaffed_team", bool(team_rows) and team_rows[0][0] == want,
                        ", ".join(f"{t}={r:.2f}" for t, _, r in team_rows[:4])))
    tc = _q(con, SQL_TEAM_TOP_CAUSE.format(team=want))
    checks.append(Check("delays:understaffed_team_cause", bool(tc) and tc[0][0] == facts["understaffed_team"]["blocker_category"],
                        ", ".join(f"{c}={n}" for c, n in tc[:3])))

    # recurring-issue clusters
    clusters = facts["recurring_issue_clusters"]["clusters"]
    rec = _q(con, SQL_RECURRING)
    found = {(c, cat, comp) for c, cat, comp, _ in rec}
    k = len(clusters)
    hit = sum((c["customer_id"], c["category"], c["component"]) in found for c in clusters)
    checks.append(Check("tickets:recurring_clusters_found", hit == k, f"{hit}/{k} planted clusters meet the definition"))
    top = {(c, cat, comp) for c, cat, comp, _ in rec[: 2 * k]}
    prominent = sum((c["customer_id"], c["category"], c["component"]) in top for c in clusters)
    checks.append(Check("tickets:recurring_clusters_prominent", prominent >= k - 2,
                        f"{prominent}/{k} planted in the top {2 * k} longest streaks ({len(rec)} groups meet the definition)"))

    # incident spike
    sp = facts["incident_spike"]
    weekly = _q(con, SQL_COMPONENT_WEEKLY.format(component=sp["component"]))
    counts = sorted(n for _, n in weekly)
    median = counts[len(counts) // 2] if counts else 0
    peak = max((n for wk, n in weekly if sp["start"] <= str(wk.date()) <= sp["end"]), default=0)
    checks.append(Check("tickets:incident_spike", peak >= 3 * max(1, median),
                        f"peak week {peak} vs median week {median}"))

    # name collisions survive in the truth (two IDs, one name)
    for pair in facts["name_collisions"]["pairs"]:
        a, b = pair["employee_ids"]
        n = _q(con, f"SELECT count(DISTINCT full_name) FROM employees WHERE employee_id IN ('{a}', '{b}')")[0][0]
        checks.append(Check(f"names:collision:{a}/{b}", n == 1, pair["name"]))
    return checks


def report(checks: list[Check]) -> bool:
    width = max(len(c.name) for c in checks)
    for c in checks:
        print(f"  {'PASS' if c.ok else 'FAIL'}  {c.name:<{width}}  {c.detail}")
    failed = [c for c in checks if not c.ok]
    print(f"  {len(checks) - len(failed)}/{len(checks)} checks passed")
    return not failed


def verify_dir(out_dir: str | Path) -> bool:
    out = Path(out_dir)
    facts = json.loads((out / "ground_truth" / "planted_facts.json").read_text(encoding="utf-8"))
    con = duckdb.connect(str(out / "ground_truth" / "truth.duckdb"), read_only=True)
    try:
        return report(run_checks(con, facts["facts"], facts["as_of"]))
    finally:
        con.close()


if __name__ == "__main__":
    sys.exit(0 if verify_dir(sys.argv[1]) else 1)
