"""Rule-based query planner: question -> Plan (SQL + evidence SQL + how to phrase the answer).

It reads the question with the company dictionary (names, codenames, value words, business terms)
and the time parser, then picks the first intent that fits:

  not_in_data -> overloaded -> recurring_issues -> ticket_spike -> understaffed_team -> delay_causes
  -> project_delay -> team_delay -> lookup -> resolution_time -> hours -> aggregate (count / list / top-N)

Every plan is deterministic and explainable: the same question always gives the same SQL, and the
plan records which words triggered which filter. Questions it cannot read return None, so the engine
can hand them to the LLM planner (if configured) or say it could not answer.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date

from . import timeparse
from .dictionary import Dictionary, Mention, norm

OPEN_TASK = "('todo', 'in_progress', 'in_review', 'blocked')"
OPEN_TICKET = "('new', 'open', 'pending_customer', 'pending_vendor')"


# ====================================================================================== plan
@dataclass
class Plan:
    intent: str
    sql: str
    answer_type: str                       # scalar | set | ranked | top1 | table | none
    key_columns: list[str]
    evidence_sql: str | None = None        # returns _table, _key, _source, _source_table, _source_row_id, _supports
    terms: list[str] = field(default_factory=list)
    filters: dict = field(default_factory=dict)
    window: timeparse.Window | None = None
    warnings: list[str] = field(default_factory=list)
    confidence: float = 0.9
    planner: str = "template"
    subject: str = ""                      # what is counted/listed, for the answer text ("open tickets")
    value_label: str = ""                  # meaning of the main number column
    text: str | None = None                # fixed answer text (e.g. not in data)
    status: str = "answered"


def evidence(table: str, key: str, frm: str, where: str = "TRUE", supports: str = "NULL", alias: str = "") -> str:
    a = f"{alias}." if alias else ""
    k = key if "." in key else f"{a}{key}"
    return (f"SELECT '{table}' AS _table, CAST({k} AS VARCHAR) AS _key, {a}_source, {a}_source_table, "
            f"{a}_source_row_id, CAST({supports} AS VARCHAR) AS _supports\nFROM {frm}\nWHERE {where}")


# ====================================================================================== parsing
ENTITY_WORDS = {
    "tickets": r"tickets?|cases?|support requests?|requests?|incidents?|complaints?|complain(?:s|ing|ed)?|issues?",
    "tasks": r"tasks?|work items?|stories|story|jobs?|deliverables?|to-?dos?|open work|pile of (?:open )?work|workloads?",
    "employees": r"employees?|people|persons?|person|staff|headcount|engineers?|members?|workers?|hires?|agents?|reps?|individuals?|direct reports?|leavers?|turnover|attrition",
    "customers": r"customers?|accounts?|clients?",
    "projects": r"projects?|initiatives?",
    "teams": r"teams?",
    "departments": r"departments?",
    "time_entries": r"hours?|time logged|timesheets?|time entries|time spent",
}
GROUP_WORDS = {
    "team": r"teams?", "department": r"departments?|orgs?", "office": r"offices?|locations?|sites?",
    "manager": r"account managers?|managers?|bosses|boss|supervisors?",
    "customer": r"customers?|accounts?|clients?", "component": r"components?|product areas?|parts? of the product|modules?|features? area",
    "category": r"categor(?:y|ies)|types? of (?:issue|ticket|problem)s?|issue types?|ticket types?",
    "priority": r"priorit(?:y|ies)|severit(?:y|ies)", "status": r"status(?:es)?|states?",
    "channel": r"channels?", "month": r"months?|monthly", "week": r"weeks?|weekly", "quarter": r"quarters?|quarterly",
    "project": r"projects?", "employee": r"employees?|persons?|people|agents?|engineers?|assignees?|reps?|individuals?|staff members?|who",
    "segment": r"segments?", "region": r"regions?", "activity": r"activit(?:y|ies)",
    "task_type": r"task types?|types? of tasks?|kinds? of tasks?", "blocker": r"blockers?|blocker categor(?:y|ies)",
    "title": r"titles?|job titles?|roles?",
    "period": r"(?!x)x",   # before/after the help desk cutover; only set by _group_dim
    "weekday": r"days? of (?:the )?week|weekdays?|days?",
}
MOST = r"most|highest|largest|biggest|greatest|top|busiest|maximum|max|longest|worst|slowest"
LEAST = r"fewest|least|lowest|smallest|minimum|min|shortest|best|fastest"


@dataclass
class Parsed:
    raw: str
    q: str
    mentions: list[Mention]
    window: timeparse.Window | None
    d: Dictionary

    def ents(self, kind: str) -> list[str]:
        out = []
        for m in self.mentions:
            if m.kind == kind and m.value not in out:
                out.append(m.value)
        return out

    def ment(self, kind: str) -> list[Mention]:
        return [m for m in self.mentions if m.kind == kind]

    def has(self, pattern: str) -> re.Match | None:
        return re.search(pattern, self.q)

    def top_n(self) -> int | None:
        m = re.search(r"\b(?:top|first|bottom|worst|best|(?<!last )(?<!past ))\s*(\d+|three|five|ten|two|four)\b(?!\s*(?:days?|weeks?|months?|tickets|tasks|hours|%|times))", self.q)
        m2 = re.search(r"\b(\d+|three|five|ten|two|four)\s+(biggest|largest|most|worst|best|top|highest|lowest|\w+iest|\w{3,}est)\b", self.q)
        if m2:
            v = m2.group(1)
            return int(v) if v.isdigit() else {"two": 2, "three": 3, "four": 4, "five": 5, "ten": 10}[v]
        if m and re.search(r"\b(top|bottom|first|best|worst)\s+" + re.escape(m.group(1)), self.q):
            v = m.group(1)
            return int(v) if v.isdigit() else {"two": 2, "three": 3, "four": 4, "five": 5, "ten": 10}[v]
        return None


def parse(question: str, d: Dictionary) -> Parsed:
    as_of = date.fromisoformat(d.as_of)
    cut = date.fromisoformat(d.cutover) if d.cutover else None
    return Parsed(question, norm(question), d.find(question), timeparse.parse(question, as_of, cut), d)


# ====================================================================================== helpers
def _group_dim_word(p: Parsed, dim: str) -> bool:
    return bool(re.search(rf"\b(by|per|each|which|what)\s+(\w+\s+)?({GROUP_WORDS[dim]})\b", p.q))


def _team_join(p: Parsed, emp_col: str, alias: str = "e") -> tuple[str, list[str], dict]:
    """JOIN employees + WHERE for team/department/office filters on an employee column."""
    where, filt = [], {}
    if p.ents("team"):
        where.append(f"{alias}.team_id IN ({_in(p.ents('team'))})")
        filt["team"] = p.ents("team")
    if p.ents("department") and not p.ents("team"):
        where.append(f"{alias}.department_id IN ({_in(p.ents('department'))})")
        filt["department"] = p.ents("department")
    if p.ents("value:office"):
        where.append(f"{alias}.office IN ({_in(p.ents('value:office'))})")
        filt["office"] = p.ents("value:office")
    join = f"JOIN employees {alias} ON {alias}.employee_id = {emp_col}" if where else ""
    return join, where, filt


def _in(vals) -> str:
    return ", ".join("'" + str(v).replace("'", "''") + "'" for v in vals)


def _sql(select: list[str], frm: str, joins: list[str], where: list[str], group: list[str] | None = None,
         having: str | None = None, order: str | None = None, limit: int | None = None) -> str:
    s = "SELECT " + ",\n       ".join(select) + f"\nFROM {frm}"
    for j in dict.fromkeys(j for j in joins if j):
        s += f"\n{j}"
    if where:
        s += "\nWHERE " + "\n  AND ".join(where)
    if group:
        s += "\nGROUP BY " + ", ".join(group)
    if having:
        s += f"\nHAVING {having}"
    if order:
        s += f"\nORDER BY {order}"
    if limit:
        s += f"\nLIMIT {limit}"
    return s


def _delayed(d: Dictionary, a: str = "") -> str:
    sql = d.term("delayed_task").sql
    if a:
        for col in ("status", "completed_at", "due_date"):
            sql = re.sub(rf"(?<![\w.]){col}\b", f"{a}.{col}", sql)
    return sql


OPEN_ADJ = (r"\bopen (tickets?|tasks?|issues?|cases?|requests?|work|items?|incidents?|bugs?|ones|stories|jobs)\b"
            r"|\b(is|are|still|currently|remain|remains|left|stay|stays|being|kept)\s+(still\s+)?open\b"
            r"|\b(unresolved|outstanding|backlog|pending|unfinished|incomplete|remaining)\b|\bnot (yet )?(resolved|done|finished|completed)\b")


def _status_words(p: Parsed, kind: str) -> list[str]:
    """Status values named in the question; a bare 'open' only counts as a status when it describes something."""
    return [m.value for m in p.ment(kind) if m.text.lower() != "open"]


def _wants_count(p: Parsed) -> bool:
    return bool(p.has(r"\b(how many|number of|count|total number|how much|how big|how large|size of|headcount)\b"))


def _direction(p: Parsed) -> str | None:
    if p.has(rf"(?<!at )\b({LEAST})\b(?! (one|once|\d))"):
        return "ASC"
    if p.has(rf"\b({MOST})\b|\bthe most\b|\bmore than any\b"):
        return "DESC"
    if p.has(r"\b(?!(?:interest|request|latest|test|rest|honest|west|best)\b)\w{3,}(?:iest|est)\b"):
        return "DESC"   # noisiest, busiest, heaviest ... = the most
    return None


def _singular_which(p: Parsed) -> bool:
    """'which team has the most ...' (one answer) vs 'which teams ...' / 'top 5 ...' (several)."""
    if p.top_n():
        return False
    m = re.search(r"\b(which|what|who)\s+(\w+)", p.q)
    if m and m.group(1) == "who":
        return not p.has(r"\bwho (are|were)\b")
    if m and m.group(2).endswith("s") and m.group(2) not in ("status", "class", "process", "business", "is", "was", "has"):
        return False
    return bool(_direction(p))


# ====================================================================================== intents
def not_in_data(p: Parsed) -> Plan | None:
    hit = p.d.missing_data(p.raw)
    if not hit:
        return None
    topic, word = hit
    if topic == "satisfaction" and p.has(r"\b(ticket|resolution|resolve)\b") and word in ("happy",):
        return None
    if topic == "budget" and word == "spend" and p.has(r"\b(time|hours)\b"):
        return None
    what = {"revenue": "revenue, payment or cost", "satisfaction": "customer-satisfaction", "personal": "personal",
            "performance_review": "performance-review", "budget": "budget or spending", "salary": "salary or pay",
            "facilities": "office or facilities", "communication": "chat or message", "availability": "leave or vacation",
            "agile_metrics": "sprint or story-point"}.get(topic, topic.replace("_", " "))
    covers = ("The data covers employees and teams, projects and tasks, weekly timesheet hours, customers and "
              "support tickets.")
    if topic in ("opinion", "forecast"):
        text = f"That asks for {'a recommendation' if topic == 'opinion' else 'a prediction'}, which the data can't give. {covers}"
    else:
        text = f"There is no {what} data in these systems, so this can't be answered from the data. {covers}"
    return Plan("not_in_data", "", "none", [], text=text, status="unanswerable", confidence=0.95,
                filters={"missing": topic}, subject=topic)


def overloaded(p: Parsed) -> Plan | None:
    word = p.d.has_term(p.raw, "overloaded")
    if not word or (word in ("most work",) and not p.has(r"\b(who|which (employee|person))\b")):
        return None
    ratio = p.d.term("overloaded").params.get("ratio", 1.25)
    team_f = f"\n  AND e.team_id IN ({_in(p.ents('team'))})" if p.ents("team") else ""
    dept_f = f"\n  AND e.department_id IN ({_in(p.ents('department'))})" if p.ents("department") and not p.ents("team") else ""
    office_f = f"\n  AND e.office IN ({_in(p.ents('value:office'))})" if p.ents("value:office") else ""
    if p.ents("project"):
        office_f += (f"\n  AND e.employee_id IN (SELECT assignee_id FROM tasks WHERE project_id IN ({_in(p.ents('project'))}) "
                     f"AND status IN {OPEN_TASK})")
    base = f"""WITH open_t AS (
    SELECT assignee_id, count(*) AS n FROM tasks WHERE status IN {OPEN_TASK} GROUP BY 1),
emp AS (
    SELECT e.employee_id, e.full_name, e.team_id, e.department_id, e.office, coalesce(o.n, 0) AS open_tasks
    FROM employees e LEFT JOIN open_t o ON o.assignee_id = e.employee_id
    WHERE e.is_active),
med AS (SELECT team_id, median(open_tasks) AS team_median FROM emp GROUP BY 1),
flagged AS (
    SELECT emp.employee_id, emp.full_name, emp.team_id, emp.open_tasks, med.team_median,
           round(emp.open_tasks / greatest(med.team_median, 1), 2) AS load_ratio
    FROM emp JOIN med USING (team_id)
    WHERE emp.open_tasks > {ratio} * med.team_median{team_f.replace('e.', 'emp.')}{dept_f.replace('e.', 'emp.')}{office_f.replace('e.', 'emp.')})"""
    filt = {k: v for k, v in (("team", p.ents("team")), ("department", p.ents("department")),
                              ("office", p.ents("value:office")), ("open tasks on project", p.ents("project"))) if v}
    n = p.top_n()
    most = bool(p.has(r"\b(most|top|highest|worst|heaviest|biggest)\b"))
    if p.has(r"\bhours?\b|\bweekly\b|\bworking\b.*\blong\b|\blogg?(ed|ing)?\b"):
        w = p.window
        wnote = []
        if not w:
            w = timeparse.Window(date.fromisoformat(p.d.as_of).replace(month=10, day=2), date(int(p.d.as_of[:4]) + 1, 1, 1),
                                 "", "")
            w = timeparse.parse("last 90 days", date.fromisoformat(p.d.as_of))
            wnote = ["no time window given: used the last 90 days before the as-of date"]
        if p.has(r"\b(compared?|versus|vs\.?|everyone else|everybody else|others|the rest|other (staff|people|employees))\b"):
            sql = base + f""",
hrs AS (
    SELECT te.employee_id, te.week_start, sum(te.hours) AS h
    FROM time_entries te JOIN employees e ON e.employee_id = te.employee_id
    WHERE e.is_active AND {w.sql('te.week_start', True)} GROUP BY 1, 2)
SELECT CASE WHEN employee_id IN (SELECT employee_id FROM flagged) THEN 'overloaded' ELSE 'others' END AS grp,
       count(DISTINCT employee_id) AS employees, round(avg(h), 1) AS avg_weekly_hours
FROM hrs GROUP BY 1 ORDER BY 1 DESC"""
            ev = base + f"\n{evidence('time_entries', 'te.employee_id', 'time_entries te JOIN flagged f ON f.employee_id = te.employee_id', w.sql('te.week_start', True), 'f.employee_id', 'te')}"
            return Plan("overloaded_hours_vs_others", sql, "table", ["grp"], ev, ["overloaded", "open_task", "active_employee"],
                        filt, w, wnote + ["weekly hours = average over employee-weeks with any time logged"], 0.85,
                        subject="weekly hours, overloaded vs others", value_label="avg_weekly_hours")
        hours_first = bool(p.has(r"\b(most|longest|highest|more) (hours|time)\b|\blogged the most\b|\bworked the most\b"))
        sql = base + f""",
hrs AS (
    SELECT employee_id, sum(hours) AS total_hours,
           sum(hours) / count(DISTINCT week_start) AS avg_weekly_hours, count(DISTINCT week_start) AS weeks
    FROM time_entries WHERE {w.sql('week_start', True)} GROUP BY 1)
SELECT f.employee_id, f.full_name, f.team_id, f.open_tasks, round(h.total_hours, 1) AS total_hours,
       round(h.avg_weekly_hours, 1) AS avg_weekly_hours, h.weeks
FROM flagged f LEFT JOIN hrs h USING (employee_id)
ORDER BY {'h.total_hours DESC NULLS LAST, ' if hours_first else ''}f.load_ratio DESC, f.open_tasks DESC, f.employee_id"""
        ev = base + f"\n{evidence('time_entries', 'te.employee_id', 'time_entries te JOIN flagged f ON f.employee_id = te.employee_id', w.sql('te.week_start', True), 'f.employee_id', 'te')}"
        return Plan("overloaded_hours", sql, "top1" if hours_first and _singular_which(p) else "table", ["employee_id"], ev, ["overloaded", "open_task"], filt, w,
                    wnote, 0.85, subject="overloaded employees", value_label="avg_weekly_hours")
    sql = base + "\nSELECT employee_id, full_name, team_id, open_tasks, team_median, load_ratio\nFROM flagged\n" \
                 "ORDER BY load_ratio DESC, open_tasks DESC, employee_id"
    if n:
        sql += f"\nLIMIT {n}"
    ev = base + "\n" + evidence("tasks", "t.task_id", "tasks t JOIN flagged f ON f.employee_id = t.assignee_id",
                                f"t.status IN {OPEN_TASK}", "f.employee_id", "t")
    if _wants_count(p):
        sql = base + "\nSELECT count(*) AS overloaded_employees FROM flagged"
        return Plan("overloaded_count", sql, "scalar", ["overloaded_employees"], ev, ["overloaded", "open_task"], filt,
                    None, [], 0.9, subject="overloaded employees", value_label="overloaded_employees")
    atype = "ranked" if n else ("top1" if most and _singular_which(p) else "ranked" if most else "set")
    return Plan("overloaded", sql, atype, ["employee_id"], ev, ["overloaded", "open_task"], filt, None, [], 0.92,
                subject="overloaded employees", value_label="open_tasks")


def recurring(p: Parsed) -> Plan | None:
    if not (p.d.has_term(p.raw, "recurring_issue") or p.has(r"\bsame (\w+ ){0,2}(problems?|issues?|complaints?)\b")):
        return None
    t = p.d.term("recurring_issue").params
    k, gap = t.get("min_streak", 5), t.get("max_gap_days", 21)
    where = ["customer_id IS NOT NULL", "component IS NOT NULL"]
    filt = {}
    for kind, col in (("customer", "customer_id"), ("component", "component"), ("category", "category")):
        if p.ents(kind):
            where.append(f"{col} IN ({_in(p.ents(kind))})")
            filt[kind] = p.ents(kind)
    if p.window:
        where.append(p.window.sql("created_at"))
    base = f"""WITH s AS (
    SELECT ticket_id, customer_id, category, component, created_at,
           CASE WHEN created_at - lag(created_at) OVER w <= INTERVAL {gap} DAY THEN 0 ELSE 1 END AS new_streak
    FROM tickets WHERE {' AND '.join(where)}
    WINDOW w AS (PARTITION BY customer_id, category, component ORDER BY created_at)),
g AS (
    SELECT *, sum(new_streak) OVER (PARTITION BY customer_id, category, component ORDER BY created_at) AS streak_id
    FROM s),
streaks AS (
    SELECT customer_id, category, component, streak_id, count(*) AS n,
           min(created_at) AS first_ticket, max(created_at) AS last_ticket
    FROM g GROUP BY ALL),
best AS (
    SELECT customer_id, category, component, max(n) AS longest_streak FROM streaks GROUP BY ALL HAVING max(n) >= {k})"""
    sql = base + """
SELECT b.customer_id, c.name AS customer_name, b.category, b.component, b.longest_streak,
       CAST(min(s.first_ticket) AS DATE) AS first_ticket, CAST(max(s.last_ticket) AS DATE) AS last_ticket
FROM best b
JOIN streaks s ON s.customer_id = b.customer_id AND s.category = b.category AND s.component = b.component AND s.n = b.longest_streak
LEFT JOIN customers c ON c.customer_id = b.customer_id
GROUP BY ALL
ORDER BY b.longest_streak DESC, b.customer_id, b.category, b.component"""
    n = p.top_n()
    if n:
        sql += f"\nLIMIT {n}"
    ev = base + "\n" + evidence(
        "tickets", "t.ticket_id",
        "g JOIN streaks s ON s.customer_id = g.customer_id AND s.category = g.category AND s.component = g.component "
        "AND s.streak_id = g.streak_id\nJOIN best b ON b.customer_id = s.customer_id AND b.category = s.category "
        "AND b.component = s.component AND b.longest_streak = s.n\nJOIN tickets t ON t.ticket_id = g.ticket_id",
        "TRUE", "t.customer_id", "t")
    if _wants_count(p):
        sql = base + "\nSELECT count(*) AS recurring_issues FROM best"
        return Plan("recurring_count", sql, "scalar", ["recurring_issues"], ev, ["recurring_issue"], filt, p.window,
                    [], 0.9, subject="recurring issues", value_label="recurring_issues")
    most = _direction(p) == "DESC"
    atype = "top1" if most and _singular_which(p) else "ranked" if n else "set"
    return Plan("recurring_issues", sql, atype, ["customer_id", "category", "component"], ev, ["recurring_issue"],
                filt, p.window, [], 0.92, subject="recurring issues", value_label="longest_streak")


def ticket_spike(p: Parsed) -> Plan | None:
    spike = p.d.has_term(p.raw, "ticket_spike")
    weekly = p.has(r"\b(busiest|peak|worst) week\b|\bweek (with|had) the most tickets\b|\bweekly ticket")
    if not (spike or weekly) or (_wants_count(p) and not p.has(r"\bweek")):
        return None
    where = ["TRUE"]
    filt = {}
    for kind, col in (("component", "component"), ("category", "category"), ("customer", "customer_id")):
        if p.ents(kind):
            where.append(f"{col} IN ({_in(p.ents(kind))})")
            filt[kind] = p.ents(kind)
    if p.window:
        where.append(p.window.sql("created_at"))
    w = " AND ".join(where)
    if p.has(r"\b(which|what) (component|product area|part|module|feature|category)") and not p.ents("component"):
        by = "category" if p.has(r"\bcategor") else "component"
        sql = f"""WITH wk AS (
    SELECT {by}, CAST(date_trunc('week', created_at) AS DATE) AS week, count(*) AS n
    FROM tickets WHERE {w} AND {by} IS NOT NULL GROUP BY ALL),
stats AS (
    SELECT {by}, max(n) AS peak_tickets, median(n) AS median_week, arg_max(week, n) AS peak_week
    FROM wk GROUP BY 1)
SELECT {by}, peak_week, peak_tickets, median_week, round(peak_tickets / median_week, 1) AS peak_vs_median
FROM stats ORDER BY peak_vs_median DESC, {by}"""
        ev = sql.split("\nSELECT")[0].rstrip() + ",\ntop AS (SELECT * FROM stats ORDER BY peak_tickets / median_week DESC LIMIT 1)\n" + evidence(
            "tickets", "t.ticket_id", f"tickets t JOIN top ON t.{by} = top.{by}",
            f"CAST(date_trunc('week', t.created_at) AS DATE) = top.peak_week", f"t.{by}", "t")
        return Plan("ticket_spike_by_" + by, sql, "top1" if _singular_which(p) or True else "ranked", [by], ev,
                    ["ticket_spike"], filt, p.window, [], 0.85, subject=f"{by} with the biggest weekly spike",
                    value_label="peak_vs_median")
    sql = f"""WITH wk AS (
    SELECT CAST(date_trunc('week', created_at) AS DATE) AS week, count(*) AS tickets
    FROM tickets WHERE {w} GROUP BY 1)
SELECT week, tickets, round(tickets / (SELECT median(tickets) FROM wk), 1) AS vs_median_week
FROM wk ORDER BY tickets DESC, week"""
    ev = (f"WITH wk AS (SELECT CAST(date_trunc('week', created_at) AS DATE) AS week, count(*) AS n FROM tickets WHERE {w} GROUP BY 1),\n"
          f"top AS (SELECT week FROM wk ORDER BY n DESC, week LIMIT 1)\n"
          + evidence("tickets", "t.ticket_id", "tickets t JOIN top ON CAST(date_trunc('week', t.created_at) AS DATE) = top.week",
                     w.replace("created_at", "t.created_at").replace("component", "t.component").replace("category", "t.category").replace("customer_id", "t.customer_id"),
                     "top.week", "t"))
    return Plan("ticket_spike", sql, "top1", ["week"], ev, ["ticket_spike"], filt, p.window, [], 0.88,
                subject="weekly tickets", value_label="tickets")


def understaffed(p: Parsed) -> Plan | None:
    two_part = (p.has(r"\bteams?\b") and not p.ents("team")
                and (p.d.has_term(p.raw, "delayed_task") or p.d.has_term(p.raw, "delay_rate"))
                and p.has(r"\b(blockers?|causes?|reasons?|behind|holding|why|bottlenecks?)\b"))
    if not (p.d.has_term(p.raw, "understaffed_team") or two_part):
        return None
    k = p.d.term("delay_rate").params.get("min_team_tasks", 30)
    dl = _delayed(p.d, "t")
    only_delayed = f" AND {dl}" if two_part else ""
    sql = f"""WITH rates AS (
    SELECT e.team_id, count(*) AS dated_tasks, avg(CASE WHEN {dl} THEN 1 ELSE 0 END) AS delay_rate
    FROM tasks t JOIN employees e ON e.employee_id = t.assignee_id
    WHERE t.due_date IS NOT NULL AND t.status <> 'cancelled'
    GROUP BY 1 HAVING count(*) >= {k}),
causes AS (
    SELECT e.team_id, t.blocker_category, count(*) AS n,
           row_number() OVER (PARTITION BY e.team_id ORDER BY count(*) DESC, t.blocker_category) AS rk
    FROM tasks t JOIN employees e ON e.employee_id = t.assignee_id
    WHERE t.blocker_category IS NOT NULL{only_delayed} GROUP BY 1, 2)
SELECT r.team_id, tm.name AS team_name, r.dated_tasks, round(r.delay_rate, 3) AS delay_rate,
       c.blocker_category AS top_blocker, c.n AS top_blocker_tasks
FROM rates r JOIN teams tm USING (team_id) LEFT JOIN causes c ON c.team_id = r.team_id AND c.rk = 1
ORDER BY r.delay_rate DESC, r.team_id{chr(10) + 'LIMIT 1' if two_part and _singular_which(p) else ''}"""
    ev = sql.split("\nSELECT r.team_id")[0] + ",\ntop AS (SELECT team_id FROM rates ORDER BY delay_rate DESC, team_id LIMIT 1)\n" + evidence(
        "tasks", "t.task_id", "tasks t JOIN employees e ON e.employee_id = t.assignee_id JOIN top ON top.team_id = e.team_id",
        f"t.due_date IS NOT NULL AND t.status <> 'cancelled' AND {dl}", "e.team_id", "t")
    return Plan("understaffed_team", sql, "top1", ["team_id"], ev,
                (["delay_rate", "delayed_task", "delay_cause"] if two_part else ["understaffed_team", "delay_rate", "delayed_task"]),
                {}, None, ["top blocker counted over the team's delayed tasks" if two_part else
                           "top blocker counted over all of the team's tasks with a recorded blocker"], 0.88,
                subject="team delay rates", value_label="delay_rate")


def delay_causes(p: Parsed) -> Plan | None:
    cause = p.d.has_term(p.raw, "delay_cause") or (p.has(r"\b(holding|slowing)\b.*\b(up|back|down)\b") and "holding up")
    delay = p.d.has_term(p.raw, "delayed_task")
    if not cause or (cause in ("why",) and not delay):
        return None
    if not (delay or p.has(r"\bblocker|\bblocked\b|\bbottleneck|\bholding\b|\bslowing\b")):
        return None
    where, joins, filt = ["t.blocker_category IS NOT NULL"], [], {}
    terms = ["delay_cause"]
    if delay:
        where.insert(0, _delayed(p.d, "t"))
        terms.append("delayed_task")
    if p.ents("project"):
        where.append(f"t.project_id IN ({_in(p.ents('project'))})")
        filt["project"] = p.ents("project")
    j, w, f = _team_join(p, "t.assignee_id")
    joins.append(j)
    where += w
    filt.update(f)
    if p.window:
        where.append(p.window.sql("t.created_at"))
    sql = _sql(["t.blocker_category", "count(*) AS tasks"], "tasks t", joins, where, ["1"], order="tasks DESC, 1")
    ev = f"WITH top AS ({sql.replace(chr(10), ' ')} LIMIT 1)\n" + evidence(
        "tasks", "t.task_id", "tasks t " + " ".join(joins) + " JOIN top ON top.blocker_category = t.blocker_category",
        " AND ".join(where), "t.blocker_category", "t")
    atype = "top1" if p.has(r"\b(top|main|biggest|most common|primary|number one|leading|#1|the most|most often)\b|\bwhat is the (cause|reason)\b") else "ranked"
    return Plan("delay_causes", sql, atype, ["blocker_category"], ev, terms, filt, p.window, [], 0.9,
                subject="delayed tasks by blocker" if delay else "tasks by blocker", value_label="tasks")


def project_delay(p: Parsed) -> Plan | None:
    delay = p.d.has_term(p.raw, "delayed_task") or p.d.has_term(p.raw, "delay_rate") or p.d.has_term(p.raw, "late_project") \
        or p.has(r"\bon track\b|\bon time\b|\bbehind\b")
    if not delay or not (p.has(r"\bprojects?\b") or p.ents("project")):
        return None
    if _wants_count(p) and p.has(r"\btasks?\b"):
        return None  # "how many tasks in Falcon are late" -> aggregate
    dl = _delayed(p.d, "t")
    where = ["t.due_date IS NOT NULL", "t.status <> 'cancelled'"]
    filt = {}
    if p.ents("project"):
        where.append(f"t.project_id IN ({_in(p.ents('project'))})")
        filt["project"] = p.ents("project")
    sql = _sql(["t.project_id", "p.codename", "p.status AS project_status", "p.target_end_date", "count(*) AS dated_tasks",
                f"sum(CASE WHEN {dl} THEN 1 ELSE 0 END) AS delayed_tasks",
                f"round(avg(CASE WHEN {dl} THEN 1 ELSE 0 END), 3) AS delay_rate",
                f"(p.status NOT IN ('completed') AND p.target_end_date < DATE '{p.d.as_of}') AS past_target"],
               "tasks t", ["JOIN projects p ON p.project_id = t.project_id"], where, ["ALL"],
               order="delay_rate DESC, t.project_id")
    top = "LIMIT 1" if not p.ents("project") else ""
    ev = (f"WITH top AS (SELECT project_id FROM ({sql}) x {top})\n" +
          evidence("tasks", "t.task_id", "tasks t JOIN top ON top.project_id = t.project_id",
                   f"t.due_date IS NOT NULL AND t.status <> 'cancelled' AND {dl}", "t.project_id", "t"))
    atype = "table" if p.ents("project") else ("top1" if _singular_which(p) or p.has(r"\b(most|worst|latest|furthest)\b") else "ranked")
    return Plan("project_delay", sql, atype, ["project_id"], ev, ["delay_rate", "delayed_task", "late_project"], filt,
                None, [], 0.88, subject="project delay rates", value_label="delay_rate")


def team_delay(p: Parsed) -> Plan | None:
    delay = p.d.has_term(p.raw, "delayed_task") or p.d.has_term(p.raw, "delay_rate")
    if not delay or not p.has(r"\bteams?\b") or _wants_count(p):
        return None
    k = p.d.term("delay_rate").params.get("min_team_tasks", 30)
    dl = _delayed(p.d, "t")
    where = ["t.due_date IS NOT NULL", "t.status <> 'cancelled'"]
    having = f"count(*) >= {k}"
    filt = {}
    if p.ents("team"):
        where.append(f"e.team_id IN ({_in(p.ents('team'))})")
        filt["team"] = p.ents("team")
        having = None
    sql = _sql(["e.team_id", "tm.name AS team_name", "count(*) AS dated_tasks",
                f"sum(CASE WHEN {dl} THEN 1 ELSE 0 END) AS delayed_tasks",
                f"round(avg(CASE WHEN {dl} THEN 1 ELSE 0 END), 3) AS delay_rate"],
               "tasks t", ["JOIN employees e ON e.employee_id = t.assignee_id", "JOIN teams tm ON tm.team_id = e.team_id"],
               where, ["1, 2"], having, "delay_rate DESC, e.team_id")
    ev = (f"WITH top AS (SELECT team_id FROM ({sql}) x LIMIT 1)\n" +
          evidence("tasks", "t.task_id", "tasks t JOIN employees e ON e.employee_id = t.assignee_id JOIN top ON top.team_id = e.team_id",
                   f"t.due_date IS NOT NULL AND t.status <> 'cancelled' AND {dl}", "e.team_id", "t"))
    atype = "table" if p.ents("team") else ("top1" if _singular_which(p) else "ranked")
    return Plan("team_delay", sql, atype, ["team_id"], ev, ["delay_rate", "delayed_task"], filt, None,
                [] if p.ents("team") else [f"only teams with at least {k} dated tasks are compared"], 0.87,
                subject="team delay rates", value_label="delay_rate")


def lookup(p: Parsed) -> Plan | None:
    teams, emps, projs, custs = p.ents("team"), p.ents("employee"), p.ents("project"), p.ents("customer")
    q = p.q
    mgr_words = r"\b(manag(es|er|ing)|leads?|heads?|runs?|in charge of|lead of|boss)\b"
    if teams and len(teams) == 1 and p.has(mgr_words) and not p.has(r"\b(account manager|how many)\b"):
        t = teams[0]
        sql = (f"SELECT tm.team_id, tm.name AS team_name, tm.manager_id, e.full_name AS manager_name, e.title, e.office\n"
               f"FROM teams tm LEFT JOIN employees e ON e.employee_id = tm.manager_id\nWHERE tm.team_id = '{t}'")
        ev = evidence("teams", "team_id", "teams", f"team_id = '{t}'", "team_id")
        return Plan("team_manager", sql, "top1", ["manager_id"], ev, [], {"team": [t]}, subject="team manager",
                    value_label="manager_name", confidence=0.93)
    if teams and len(teams) == 1 and p.has(r"\b(department|division|org|belongs?|part of|sits? (in|under)|under which)\b") \
            and not p.has(r"\b(how many|tickets?|tasks?|hours?)\b"):
        t = teams[0]
        sql = (f"SELECT tm.team_id, tm.name AS team_name, d.department_id, d.name AS department_name\n"
               f"FROM teams tm JOIN departments d USING (department_id)\nWHERE tm.team_id = '{t}'")
        return Plan("team_department", sql, "top1", ["department_id"], evidence("teams", "team_id", "teams", f"team_id = '{t}'", "team_id"),
                    [], {"team": [t]}, subject="department", value_label="department_name", confidence=0.9)
    if projs and len(projs) == 1 and p.has(r"\b(owns?|owner|leads?|lead|in charge|responsible|runs?|manag(es|er))\b") \
            and not p.has(r"\b(tasks?|delay|late)\b"):
        pid = projs[0]
        sql = (f"SELECT p.project_id, p.codename, p.owner_id, e.full_name AS owner_name, e.team_id\n"
               f"FROM projects p LEFT JOIN employees e ON e.employee_id = p.owner_id\nWHERE p.project_id = '{pid}'")
        return Plan("project_owner", sql, "top1", ["owner_id"], evidence("projects", "project_id", "projects", f"project_id = '{pid}'"),
                    [], {"project": [pid]}, subject="project owner", value_label="owner_name", confidence=0.92)
    if projs and len(projs) == 1 and p.has(r"\b(status|target|due|deadline|end date|start(ed)?|when|finish|complete[ds]?|codename|code name|called|name of|what is)\b") \
            and not p.has(r"\b(tasks?|how many|tickets?)\b"):
        pid = projs[0]
        sql = (f"SELECT project_id, name, codename, status, start_date, target_end_date, department_id\n"
               f"FROM projects WHERE project_id = '{pid}'")
        return Plan("project_info", sql, "table", ["project_id"], evidence("projects", "project_id", "projects", f"project_id = '{pid}'"),
                    [], {"project": [pid]}, subject="project", confidence=0.88)
    if custs and len(custs) == 1 and p.has(r"\b(account manager|owner|owns|manages|rep)\b") and not p.has(r"\btickets?\b"):
        c = custs[0]
        sql = (f"SELECT c.customer_id, c.name, c.account_manager_id, e.full_name AS account_manager, c.segment, c.region\n"
               f"FROM customers c LEFT JOIN employees e ON e.employee_id = c.account_manager_id WHERE c.customer_id = '{c}'")
        return Plan("account_manager", sql, "top1", ["account_manager_id"], evidence("customers", "customer_id", "customers", f"customer_id = '{c}'"),
                    [], {"customer": [c]}, subject="account manager", value_label="account_manager", confidence=0.92)
    if emps and len(emps) == 1 and not p.has(r"\b(tasks?|tickets?|hours?|how many)\b"):
        e = emps[0]
        if p.has(r"\b(who reports to|direct reports|reports? to (him|her|them)|reporting to)\b") and not p.has(r"\bdoes\b.*\breport to\b"):
            sql = (f"SELECT employee_id, full_name, title, team_id FROM employees\n"
                   f"WHERE manager_id = '{e}' AND is_active ORDER BY employee_id")
            return Plan("direct_reports", sql, "set", ["employee_id"], evidence("employees", "employee_id", "employees", f"manager_id = '{e}'"),
                        [], {"employee": [e]}, subject="direct reports", confidence=0.85)
        if p.has(r"\b(report to|reports to|manager|boss|managed by|supervisor)\b"):
            sql = (f"SELECT e.employee_id, e.full_name, e.manager_id, m.full_name AS manager_name, m.title AS manager_title\n"
                   f"FROM employees e LEFT JOIN employees m ON m.employee_id = e.manager_id WHERE e.employee_id = '{e}'")
            return Plan("employee_manager", sql, "top1", ["manager_id"], evidence("employees", "employee_id", "employees", f"employee_id = '{e}'"),
                        [], {"employee": [e]}, subject="manager", value_label="manager_name", confidence=0.9)
        sql = (f"SELECT e.employee_id, e.full_name, e.title, e.team_id, t.name AS team_name, e.department_id, e.office, "
               f"e.email, e.hire_date, e.termination_date, e.is_active\nFROM employees e LEFT JOIN teams t USING (team_id)\n"
               f"WHERE e.employee_id = '{e}'")
        return Plan("employee_info", sql, "table", ["employee_id"], evidence("employees", "employee_id", "employees", f"employee_id = '{e}'"),
                    [], {"employee": [e]}, subject="employee", confidence=0.8)
    return None


def resolution_time(p: Parsed) -> Plan | None:
    if not (p.d.has_term(p.raw, "resolution_time") or p.has(r"\bhow (long|quickly|fast)\b.*\b(resolv|clos|fix|handl)")
            or p.has(r"\b(slowest|fastest) to (resolve|close)\b")
            or p.has(r"\btime to (close|resolve|fix|resolution|closure|solve)\b|\b(close|closing|resolution|fix) times?\b")
            or p.has(r"\b(resolv|clos|fix|solv)\w*\b.*\b(fastest|quickest|slowest|fastest)\b|\b(fastest|quickest|slowest)\b.*\b(resolv|clos|fix|solv)")
            or p.has(r"\b(takes?|took|taking) (the )?(longest|most time|shortest|least time|longer|less time) to (resolve|close|fix|handle)\b")):
        return None
    unit = "days" if p.has(r"\bdays?\b") else "hours"
    div = 86400.0 if unit == "days" else 3600.0
    stat = "median" if p.has(r"\bmedian\b|\btypical\b") else "avg"
    val = f"round({stat}(epoch(t.resolved_at - t.created_at)) / {div}, 2)"
    where, joins, filt = ["t.resolved_at IS NOT NULL"], [], {}
    _ticket_filters(p, where, joins, filt)
    dim = _group_dim(p, "tickets")
    if dim == "period" and p.window:
        where.remove(p.window.sql(f"t.{'resolved_at' if p.has(r'\b(resolved|closed|solved) (in|during|last|this|since|between)\b') else 'created_at'}"))
    label = f"{stat}_resolution_{unit}"
    if dim:
        sel, grp, j2, key = _dim_select(dim, "tickets", p)
        joins += j2
        d = "ASC" if p.has(r"\b(fastest|quickest|shortest|least time|less time)\b") else _direction(p)
        timed = dim in ("month", "week", "quarter") and not d
        sql = _sql(sel + [f"{val} AS {label}", "count(*) AS resolved_tickets"], "tickets t", joins, where, grp,
                   order="1" if timed else f"{label} {d or 'DESC'}, 1")
        n = p.top_n()
        if n:
            sql += f"\nLIMIT {n}"
        atype = "table" if timed else "top1" if _singular_which(p) else "ranked"
        keys = [key]
    else:
        sql = _sql([f"{val} AS {label}", "count(*) AS resolved_tickets"], "tickets t", joins, where)
        atype, keys = "scalar", [label]
    ev = evidence("tickets", "t.ticket_id", "tickets t " + " ".join(dict.fromkeys(joins)), " AND ".join(where), "NULL", "t")
    return Plan("resolution_time", sql, atype, keys, ev, ["resolution_time"], filt, p.window,
                ["only tickets with a recorded resolved time are included"], 0.85,
                subject="resolution time", value_label=label)


def hours(p: Parsed) -> Plan | None:
    if not p.has(r"\bhours?\b|\btime (logged|spent|tracked)\b|\btimesheets?\b|\blogg?ed\b|\bspend(s|ing)? (the most )?time\b|\bspent\b"):
        return None
    if p.has(r"\bresol|\btickets?\b") and not p.has(r"\bsupport queue\b"):
        return None
    if p.has(r"\bestimat"):
        return None
    where, joins, filt = [], [], {}
    if p.ents("employee"):
        where.append(f"te.employee_id IN ({_in(p.ents('employee'))})")
        filt["employee"] = p.ents("employee")
    j, w, f = _team_join(p, "te.employee_id")
    joins.append(j)
    where += w
    filt.update(f)
    if p.ents("value:activity"):
        acts = p.ents("value:activity")
        where.append(f"te.activity IN ({_in(acts)})")
        filt["activity"] = acts
    if p.ents("project"):
        joins.append("JOIN tasks k ON k.task_id = te.task_id")
        where.append(f"k.project_id IN ({_in(p.ents('project'))})")
        filt["project"] = p.ents("project")
    if p.window:
        where.append(p.window.sql("te.week_start", True))
    per_week = bool(p.has(r"\b(per week|a week|weekly|each week|average week|typical week)\b"))
    share = bool(p.has(r"\b(share|percent|percentage|proportion|fraction|%)\b"))
    dim = _group_dim(p, "time_entries")
    if share and not dim:
        dim = "activity"
    if dim:
        sel, grp, j2, key = _dim_select(dim, "time_entries", p)
        joins += j2
        if per_week:
            val = "round(sum(te.hours) / count(DISTINCT te.employee_id || CAST(te.week_start AS VARCHAR)), 1) AS avg_weekly_hours"
            lab = "avg_weekly_hours"
        elif share:
            val = "round(100.0 * sum(te.hours) / sum(sum(te.hours)) OVER (), 1) AS pct_of_hours"
            lab = "pct_of_hours"
        else:
            val, lab = "round(sum(te.hours), 1) AS total_hours", "total_hours"
        d = _direction(p)
        timed = dim in ("month", "week", "quarter") and not d
        sql = _sql(sel + [val], "time_entries te", joins, where, grp, order="1" if timed else f"{lab} {d or 'DESC'}, 1")
        n = p.top_n()
        if n:
            sql += f"\nLIMIT {n}"
        atype, keys = ("table" if timed else "top1" if _singular_which(p) else "ranked"), [key]
    else:
        if per_week:
            val = "round(sum(te.hours) / count(DISTINCT te.employee_id || CAST(te.week_start AS VARCHAR)), 1) AS avg_weekly_hours"
            lab = "avg_weekly_hours"
        else:
            val, lab = "round(sum(te.hours), 1) AS total_hours", "total_hours"
        sql = _sql([val], "time_entries te", joins, where)
        atype, keys = "scalar", [lab]
    ev = evidence("time_entries", "te.employee_id", "time_entries te " + " ".join(dict.fromkeys(joins)),
                  " AND ".join(where) or "TRUE", "te.week_start", "te")
    warn = ["time entries are weekly; a week is counted in a window when its Monday falls inside it"] if p.window else []
    return Plan("hours", sql, atype, keys, ev, [], filt, p.window, warn, 0.8, subject="hours logged", value_label=lab)


# ---------------------------------------------------------------- generic aggregate
def _ticket_filters(p: Parsed, where: list, joins: list, filt: dict, a: str = "t") -> None:
    for kind, col in (("customer", "customer_id"), ("component", "component"), ("category", "category"),
                      ("value:priority", "priority"), ("value:channel", "channel")):
        v = p.ents(kind)
        if kind == "value:priority" and v and not p.has(r"\b(critical|urgent|p[1-4]|priority|sev)"):
            v = []
        if v:
            where.append(f"{a}.{col} IN ({_in(v)})")
            filt[kind.split(':')[-1]] = v
    st = list(dict.fromkeys(_status_words(p, "value:ticket_status")))
    if p.has(OPEN_ADJ) and "resolved" not in st:
        where.append(f"{a}.status IN {OPEN_TICKET}")
        filt["status"] = "open"
    elif st:
        if set(st) & {"resolved", "closed"} and p.has(r"\b(resolved|closed)\b") and not p.has(r"\bstatus\b|\bin (resolved|closed)\b"):
            where.append(f"{a}.status IN ('resolved', 'closed')")
            filt["status"] = ["resolved", "closed"]
        else:
            where.append(f"{a}.status IN ({_in(st)})")
            filt["status"] = st
    if p.has(r"\b(on|over|during)?\s*(the )?weekends?\b") and not _group_dim_word(p, "weekday"):
        where.append(f"dayofweek({a}.created_at) IN (0, 6)")
        filt["created"] = "on a weekend (Sat/Sun)"
    elif p.has(r"\bon weekdays\b|\bduring the week\b"):
        where.append(f"dayofweek({a}.created_at) BETWEEN 1 AND 5")
        filt["created"] = "on a weekday"
    if p.ents("value:segment") or p.ents("value:region"):
        joins.append(f"JOIN customers c ON c.customer_id = {a}.customer_id")
        for kind, col in (("value:segment", "segment"), ("value:region", "region")):
            if p.ents(kind):
                where.append(f"c.{col} IN ({_in(p.ents(kind))})")
                filt[col] = p.ents(kind)
    if p.ents("employee"):
        where.append(f"{a}.assignee_id IN ({_in(p.ents('employee'))})")
        filt["assignee"] = p.ents("employee")
    j, w, f = _team_join(p, f"{a}.assignee_id")
    if w:
        joins.append(j)
        where += w
        filt.update(f)
    if p.window:
        col = "resolved_at" if p.has(r"\b(resolved|closed|solved) (in|during|last|this|since|between)\b") else "created_at"
        where.append(p.window.sql(f"{a}.{col}"))
    if p.has(r"\bunassigned\b|\bno assignee\b|\bnot assigned\b"):
        where.append(f"{a}.assignee_id IS NULL")
        filt["assignee"] = None


def _task_filters(p: Parsed, where: list, joins: list, filt: dict, a: str = "k") -> list[str]:
    terms = []
    if p.ents("project"):
        where.append(f"{a}.project_id IN ({_in(p.ents('project'))})")
        filt["project"] = p.ents("project")
    st = list(dict.fromkeys(_status_words(p, "value:task_status")))
    if p.d.has_term(p.raw, "late_completion"):
        sql_ = p.d.term("late_completion").sql
        for col in ("status", "completed_at", "due_date"):
            sql_ = re.sub(rf"(?<![\w.]){col}\b", f"{a}.{col}", sql_)
        where.append(sql_)
        filt["finished_late"] = True
        terms.append("late_completion")
    elif p.d.has_term(p.raw, "overdue_task"):
        sql_ = p.d.term("overdue_task").sql
        for col in ("status", "due_date"):
            sql_ = re.sub(rf"(?<![\w.]){col}\b", f"{a}.{col}", sql_)
        where.append(sql_)
        filt["overdue"] = True
        terms.append("overdue_task")
    elif p.d.has_term(p.raw, "delayed_task"):
        where.append(_delayed(p.d, a))
        filt["delayed"] = True
        terms.append("delayed_task")
    elif p.has(OPEN_ADJ):
        where.append(f"{a}.status IN {OPEN_TASK}")
        filt["status"] = "open"
        terms.append("open_task")
    elif st:
        where.append(f"{a}.status IN ({_in(st)})")
        filt["status"] = st
    if p.ents("value:priority") and p.has(r"\b(critical|urgent|p[1-4]|priority)"):
        where.append(f"{a}.priority IN ({_in(p.ents('value:priority'))})")
        filt["priority"] = p.ents("value:priority")
    types = [t for t in p.d.labels.get("task_type", {}) if re.search(rf"\b{t}s?\b", p.q)]
    if types:
        where.append(f"{a}.task_type IN ({_in(types)})")
        filt["task_type"] = types
    if p.ents("blocker"):
        where.append(f"{a}.blocker_category IN ({_in(p.ents('blocker'))})")
        filt["blocker"] = p.ents("blocker")
    elif p.has(r"\b(had|have|with|hit) (a )?blockers?\b|\bever blocked\b"):
        where.append(f"{a}.blocker_category IS NOT NULL")
        filt["blocker"] = "any"
    if p.ents("employee"):
        where.append(f"{a}.assignee_id IN ({_in(p.ents('employee'))})")
        filt["assignee"] = p.ents("employee")
    j, w, f = _team_join(p, f"{a}.assignee_id")
    if w:
        joins.append(j)
        where += w
        filt.update(f)
    if p.window:
        col = ("completed_at" if p.has(r"\b(completed?|finish(ed)?|done|closed?|close out|closed out|delivered|shipped)\b") else
               "due_date" if p.has(r"\bdue\b") else "created_at")
        where.append(p.window.sql(f"{a}.{col}", col == "due_date"))
    if p.has(r"\bunassigned\b|\bno assignee\b"):
        where.append(f"{a}.assignee_id IS NULL")
        filt["assignee"] = None
    return terms


def _employee_filters(p: Parsed, where: list, joins: list, filt: dict, a: str = "e") -> list[str]:
    warns = []
    if p.ents("team"):
        where.append(f"{a}.team_id IN ({_in(p.ents('team'))})")
        filt["team"] = p.ents("team")
    elif p.ents("department"):
        where.append(f"{a}.department_id IN ({_in(p.ents('department'))})")
        filt["department"] = p.ents("department")
    if p.ents("value:office"):
        where.append(f"{a}.office IN ({_in(p.ents('value:office'))})")
        filt["office"] = p.ents("value:office")
    hired = p.has(r"\b(hired|hire|hiring|joined|new hires?|started|onboarded)\b")
    left = p.has(r"\b(left|terminated|quit|departed|resigned|leavers?|former|fired|turnover|attrition|lost|lose|losing)\b")
    if p.ents("employee") and p.has(r"\b(called|named|share|sharing|same name|with the name)\b"):
        where.append(f"{a}.employee_id IN ({_in(p.ents('employee'))})")
        filt["name"] = p.ment("employee")[0].text
        return ["people are matched by exact name; each employee ID is a different person"]
    if hired and p.window:
        where.append(p.window.sql(f"{a}.hire_date", True))
        filt["hired"] = p.window.meaning
    elif hired and p.has(r"\bnew hires?\b|\bhired (this|in)\b"):
        where.append(f"year({a}.hire_date) = {p.d.as_of[:4]}")
        filt["hired"] = p.d.as_of[:4]
    if left:
        where.append(f"{a}.termination_date IS NOT NULL")
        if p.window:
            where.append(p.window.sql(f"{a}.termination_date", True))
        filt["left"] = True
    elif not hired and not p.has(r"\b(all|ever|total|including former|in total)\b.*\b(employees|people|staff)\b|\bever\b"):
        where.append(f"{a}.is_active")
        filt["active"] = True
        warns.append("counted active employees only (as of the snapshot date)")
    if p.ents("employee") and p.has(r"\breport(s|ing)? to\b"):
        where.append(f"{a}.manager_id IN ({_in(p.ents('employee'))})")
        filt["manager"] = p.ents("employee")
    m = re.search(r"\b(engineers?|managers?|designers?|analysts?|account managers?|support (?:engineers?|specialists?|representatives?)|directors?|vps?|leads?)\b", p.q)
    as_group = m and re.search(r"\b(which|what|by|per|each|every)\s+" + re.escape(m.group(1)), p.q)
    if m and not as_group and p.has(r"\b(how many|which|list|who are)\b") and not p.has(r"\bmanagers? of\b"):
        stem = re.sub(r"s$", "", m.group(1))
        where.append(f"lower({a}.title) LIKE '%{stem}%'")
        filt["title_contains"] = stem
    return warns


def _group_dim(p: Parsed, entity: str) -> str | None:
    """The 'by X' / 'which X' dimension, if any."""
    q = p.q
    if p.d.cutover and p.has(r"\b(versus|vs\.?|compared (to|with)|before and after|before vs|against)\b") \
            and p.has(r"\b(cutover|cut-over|switch|switchover|switch-over|old help ?desk|new help ?desk|supporthub|helpdeskly)\b"):
        return "period"
    if re.search(r"\bmanag(?:es|ing)? the most\b|\bmost (?:direct )?reports\b|\blargest number of reports\b", q) and entity == "employees":
        return "manager"
    mc = re.search(r"\b(?:most|least) (?:common|frequent|popular|used|reported|usual)\s+(?:\w+\s+)?(\w+(?:\s\w+)?)\b", q)
    if mc:
        for dim, pat in GROUP_WORDS.items():
            if dim not in ("period", "employee") and re.search(rf"\b({pat})\b", mc.group(1)) and ENTITY_PLURAL.get(dim) != entity:
                return dim
    m = re.search(r"\b(?:rank|sort|order|compare|list|show)\s+(?:the\s+|our\s+|all\s+)?(\w+(?:\s\w+)?)\s+(?:by|on|according to)\b", q)
    if m:
        for dim, pat in GROUP_WORDS.items():
            if re.fullmatch(rf"(?:\w+\s)?({pat})", m.group(1)) and ENTITY_PLURAL.get(dim) != entity:
                return dim
    hits = []
    for dim, pat in GROUP_WORDS.items():
        m = re.search(rf"\b(?:by|per|each|every|across|for each|broken down by|breakdown by|split by)\s+(?:the\s+)?(?:\w+\s+)?({pat})\b", q)
        if m:
            hits.append((m.end(), -len(m.group(1)), dim))
    if hits:
        return max(hits)[2]
    m = re.search(r"\b(which|what)\s+(?:\w+\s+){0,2}?(" + "|".join(f"(?P<{k}>{v})" for k, v in GROUP_WORDS.items()) + r")\b", q)
    if m:
        for k in GROUP_WORDS:
            if m.group(k):
                if ENTITY_PLURAL.get(k) == entity:
                    return None
                return k
    if entity == "tickets" and re.search(r"\b(filers?|requesters?|submitters?|reporters?|raisers?)\b", q):
        return "customer"
    if re.search(r"\bwho\b", q) and entity in ("tickets", "tasks", "time_entries"):
        return "employee"
    if re.search(r"\b(monthly|month by month|per month|each month|over time|trend)\b", q):
        return "month"
    if re.search(r"\b(weekly|week by week|per week|each week)\b", q) and entity != "time_entries":
        return "week"
    m = re.search(rf"\b(top|bottom)\s+(?:\d+|three|five|ten)?\s*({'|'.join(GROUP_WORDS.values())})\b", q)
    if m:
        for k, v in GROUP_WORDS.items():
            if re.fullmatch(v, m.group(2)) and ENTITY_PLURAL.get(k) != entity:
                return k
    return None


ENTITY_PLURAL = {"team": "teams", "customer": "customers", "project": "projects", "employee": "employees",
                 "department": "departments"}


def _dim_select(dim: str, entity: str, p: Parsed) -> tuple[list[str], list[str], list[str], str]:
    """SELECT columns, GROUP BY, extra joins and the key column for one dimension on one entity."""
    a = {"tickets": "t", "tasks": "k", "employees": "e", "customers": "c", "projects": "pr", "time_entries": "te"}[entity]
    emp_col = {"tickets": "t.assignee_id", "tasks": "k.assignee_id", "time_entries": "te.employee_id",
               "employees": "e.employee_id", "customers": "c.account_manager_id", "projects": "pr.owner_id"}[entity]
    time_col = {"tickets": "t.created_at", "tasks": "k.created_at", "time_entries": "te.week_start",
                "employees": "e.hire_date", "customers": "c.created_date", "projects": "pr.start_date"}[entity]
    if entity == "tasks" and p.has(r"\b(completed?|finish(ed)?|done|closed?|delivered|shipped)\b"):
        time_col = "k.completed_at"
    if dim in ("team", "department", "office", "title"):
        if entity == "employees":
            col = {"team": "e.team_id", "department": "e.department_id", "office": "e.office", "title": "e.title"}[dim]
            if dim == "team":
                return ["e.team_id", "tm.name AS team_name"], ["1, 2"], ["JOIN teams tm ON tm.team_id = e.team_id"], "team_id"
            return [f"{col} AS {dim if dim != 'department' else 'department_id'}"], ["1"], [], dim if dim != "department" else "department_id"
        if entity == "projects" and dim == "department":
            return ["pr.department_id"], ["1"], [], "department_id"
        j = f"JOIN employees e ON e.employee_id = {emp_col}"
        if dim == "team":
            return ["e.team_id", "tm.name AS team_name"], ["1, 2"], [j, "JOIN teams tm ON tm.team_id = e.team_id"], "team_id"
        col = {"department": "department_id", "office": "office", "title": "title"}[dim]
        return [f"e.{col}"], ["1"], [j], col
    if dim == "manager":
        if entity == "customers":
            return (["c.account_manager_id", "am.full_name AS account_manager"], ["1, 2"],
                    ["LEFT JOIN employees am ON am.employee_id = c.account_manager_id"], "account_manager_id")
        if entity == "employees":
            return (["e.manager_id AS employee_id", "m.full_name"], ["1, 2"],
                    ["JOIN employees m ON m.employee_id = e.manager_id"], "employee_id")
    if dim == "period":
        c = p.d.cutover
        return ([f"CASE WHEN {time_col} >= TIMESTAMP '{c}' THEN 'after_cutover' ELSE 'before_cutover' END AS period"],
                ["1"], [], "period")
    if dim == "employee":
        if entity == "employees":
            return ["e.employee_id", "e.full_name"], ["1, 2"], [], "employee_id"
        return ([f"{emp_col} AS employee_id", "emp.full_name"], ["1, 2"],
                [f"LEFT JOIN employees emp ON emp.employee_id = {emp_col}"], "employee_id")
    if dim == "customer":
        if entity == "customers":
            return ["c.customer_id", "c.name AS customer_name"], ["1, 2"], [], "customer_id"
        return (["t.customer_id", "cu.name AS customer_name"], ["1, 2"],
                ["LEFT JOIN customers cu ON cu.customer_id = t.customer_id"], "customer_id")
    if dim == "project":
        if entity in ("tasks",):
            return ["k.project_id", "pj.codename"], ["1, 2"], ["JOIN projects pj ON pj.project_id = k.project_id"], "project_id"
        if entity == "time_entries":
            return (["k2.project_id"], ["1"], ["JOIN tasks k2 ON k2.task_id = te.task_id"], "project_id")
        if entity == "projects":
            return ["pr.project_id", "pr.codename"], ["1, 2"], [], "project_id"
    if dim in ("segment", "region"):
        if entity == "customers":
            return [f"c.{dim}"], ["1"], [], dim
        if entity == "tickets":
            return [f"cs.{dim}"], ["1"], ["LEFT JOIN customers cs ON cs.customer_id = t.customer_id"], dim
    if dim == "weekday":
        return [f"dayname({time_col}) AS weekday"], ["1"], [], "weekday"
    if dim == "month":
        return [f"strftime({time_col}, '%Y-%m') AS month"], ["1"], [], "month"
    if dim == "week":
        return [f"CAST(date_trunc('week', {time_col}) AS DATE) AS week"], ["1"], [], "week"
    if dim == "quarter":
        return [f"'Q' || quarter({time_col}) AS quarter"], ["1"], [], "quarter"
    col = {"component": "component", "category": "category", "priority": "priority", "status": "status",
           "channel": "channel", "activity": "activity", "task_type": "task_type", "blocker": "blocker_category"}.get(dim)
    if col:
        return [f"{a}.{col}"], ["1"], [], col
    raise KeyError(dim)


def _entity(p: Parsed) -> str | None:
    q = p.q
    if p.has(r"\bestimat") and p.has(r"\b(tasks?|effort|work)\b"):
        return "tasks"
    rk = re.search(r"\b(?:rank|sort|order|compare)\s+(?:the\s+|our\s+|all\s+)?\w+(?:\s\w+)?\s+by\s+(.*)", q)
    if rk:
        for k, pat in ENTITY_WORDS.items():
            if re.search(rf"\b({pat})\b", rk.group(1)):
                return k
    if p.has(r"\b(who('s| is| are| works?)\s+(on|in|at)|members? of|who belongs to|(everyone|everybody|anyone|people|staff|all the people)\s+(currently\s+)?(on|in|at|working (on|in|at))\b)") \
            and not p.has(r"\b(tickets?|tasks?|hours?)\b"):
        return "employees"
    # the thing being counted: after "how many / number of / most / fewest", else the first entity word
    m = re.search(r"\b(?:how many|number of|count of|count|total|most|fewest|least|more|top \d+|list|show|all|highest|lowest|biggest|largest)\s+(?:\w+\s+){0,3}?("
                  + "|".join(f"(?P<{k}>{v})" for k, v in ENTITY_WORDS.items()) + r")\b", q)
    if m:
        for k in ENTITY_WORDS:
            if m.group(k):
                return k
    best = None
    for k, pat in ENTITY_WORDS.items():
        mm = re.search(rf"\b({pat})\b", q)
        if mm and (best is None or mm.start() < best[1]):
            best = (k, mm.start())
    if best:
        return best[0]
    if p.ents("component") or p.ents("category"):
        return "tickets"
    # a place or team with no countable noun only means "its people" when the wording says so;
    # otherwise ("rent for the London office", "Slack messages Bedrock posted") the question is about
    # something CruX has no data on, and guessing "count employees" would give a confident wrong answer
    if p.has(r"\b(how big|how large|size of|headcount|who('s| is| are| works?)\s+(on|in|at)|members? of)\b"):
        return "employees"
    return None


def aggregate(p: Parsed) -> Plan | None:
    entity = _entity(p)
    if entity in ("teams", "departments"):
        dim0 = _group_dim(p, entity)
        if dim0 is None and not _wants_count(p) and not p.has(r"\b(list|which|what|show|name)\b"):
            return None
        if entity == "teams":
            where, filt = [], {}
            if p.ents("department"):
                where.append(f"department_id IN ({_in(p.ents('department'))})")
                filt["department"] = p.ents("department")
            sql = _sql(["count(*) AS teams"] if _wants_count(p) else ["team_id", "name", "department_id", "manager_id"],
                       "teams", [], where, order=None if _wants_count(p) else "team_id")
            return Plan("count_teams" if _wants_count(p) else "list_teams", sql, "scalar" if _wants_count(p) else "set",
                        ["teams"] if _wants_count(p) else ["team_id"], evidence("teams", "team_id", "teams", " AND ".join(where) or "TRUE"),
                        [], filt, None, [], 0.8, subject="teams", value_label="teams")
        sql = "SELECT count(*) AS departments FROM departments" if _wants_count(p) else "SELECT department_id, name FROM departments ORDER BY 1"
        return Plan("departments", sql, "scalar" if _wants_count(p) else "set", ["departments"] if _wants_count(p) else ["department_id"],
                    evidence("departments", "department_id", "departments"), [], {}, None, [], 0.8, subject="departments",
                    value_label="departments")
    if entity is None:
        return None
    where, joins, filt, warns, terms = [], [], {}, [], []
    frm, a, key = {"tickets": ("tickets t", "t", "ticket_id"), "tasks": ("tasks k", "k", "task_id"),
                   "employees": ("employees e", "e", "employee_id"), "customers": ("customers c", "c", "customer_id"),
                   "projects": ("projects pr", "pr", "project_id"), "time_entries": ("time_entries te", "te", "employee_id")}[entity]
    if entity == "time_entries":
        return None  # hours() handles these
    if entity == "tickets":
        _ticket_filters(p, where, joins, filt)
        if p.d.has_term(p.raw, "open_ticket"):
            terms.append("open_ticket")
    elif entity == "tasks":
        terms += _task_filters(p, where, joins, filt)
    elif entity == "employees":
        if p.has(r"\b(same name|share (exactly )?(the same|a|one) name|sharing a name|duplicate names?|identical names?|same full name)\b"):
            sql = ("SELECT full_name, count(*) AS employees, string_agg(employee_id, ', ' ORDER BY employee_id) AS employee_ids\n"
                   "FROM employees GROUP BY 1 HAVING count(*) > 1 ORDER BY 1")
            ev = ("WITH dup AS (SELECT full_name FROM employees GROUP BY 1 HAVING count(*) > 1)\n" +
                  evidence("employees", "e.employee_id", "employees e JOIN dup USING (full_name)", "TRUE", "e.full_name", "e"))
            return Plan("same_name_employees", sql, "set", ["full_name"], ev, [], {}, None,
                        ["different employee IDs with an identical name are different people; they are never merged"],
                        0.85, subject="names shared by more than one employee", value_label="employees")
        warns += _employee_filters(p, where, joins, filt)
        if p.has(r"\b(no|zero|without) (open )?tasks\b"):
            where.append(f"NOT EXISTS (SELECT 1 FROM tasks x WHERE x.assignee_id = e.employee_id AND x.status IN {OPEN_TASK})")
            filt["no_open_tasks"] = True
    elif entity == "customers":
        for kind, col in (("value:segment", "segment"), ("value:region", "region")):
            if p.ents(kind):
                where.append(f"c.{col} IN ({_in(p.ents(kind))})")
                filt[col] = p.ents(kind)
        if p.ents("employee"):
            where.append(f"c.account_manager_id IN ({_in(p.ents('employee'))})")
            filt["account_manager"] = p.ents("employee")
        if p.has(r"\bno tickets\b|\bnever (opened|filed|raised)\b|\bwithout (any )?tickets\b"):
            where.append("NOT EXISTS (SELECT 1 FROM tickets x WHERE x.customer_id = c.customer_id)")
            filt["no_tickets"] = True
        if p.window and p.has(r"\b(new|created|signed|joined|added|acquired)\b"):
            where.append(p.window.sql("c.created_date", True))
        if p.ents("component") or p.ents("category") or p.has(r"\b(with|have|had|opened|filed|raised) (the most |more )?(open )?tickets\b"):
            # customers with tickets matching ticket filters -> group customers by tickets
            pass
    elif entity == "projects":
        words = {"active": r"active|ongoing|running|in flight", "completed": r"completed?|finished|done|wrapped up|delivered|closed",
                 "planned": r"planned|upcoming|not started", "on_hold": r"on hold|paused"}
        st = [k for k, w in words.items() if re.search(rf"(?<!not )(?<!n't )(?<!still not )\b({w})\b", p.q)]
        neg = [k for k, w in words.items() if re.search(rf"\b(not|n't|still not|yet to be)\s+(yet\s+)?({w})\b", p.q)]
        if neg:
            where.append(f"pr.status NOT IN ({_in(neg)})")
            filt["status_not"] = neg
            st = [x for x in st if x not in neg]
        if st:
            where.append(f"pr.status IN ({_in(st)})")
            filt["status"] = st
        if p.ents("department"):
            where.append(f"pr.department_id IN ({_in(p.ents('department'))})")
            filt["department"] = p.ents("department")
        if p.has(r"\b(past|missed|overdue|behind) (its |their )?(target|deadline|end date)\b|\bpast due\b"):
            where.append(f"pr.target_end_date < DATE '{p.d.as_of}' AND pr.status <> 'completed'")
            filt["past_target"] = True

    dim = _group_dim(p, entity)
    # "which customers have the most tickets": the subject is customers but we count tickets
    if entity == "customers" and not p.has(r"\b(never|no tickets|without (any )?tickets|zero tickets|not (yet )?(filed|opened|raised))\b") \
            and (p.has(r"\btickets?\b|\bcomplain\w*|\bcomplaints?\b") or p.ents("component") or p.ents("category")):
        entity, dim = "tickets", "customer"
        where2, joins2, filt2 = [], [], {}
        _ticket_filters(p, where2, joins2, filt2)
        where, joins, filt = where2, joins2, filt2
        frm, a, key = "tickets t", "t", "ticket_id"
    if entity == "employees" and p.has(r"\b(open )?tasks\b") and dim is None and _direction(p):
        entity, dim, frm, a, key = "tasks", "employee", "tasks k", "k", "task_id"
        where, joins, filt = [], [], {}
        terms = _task_filters(p, where, joins, filt)
        warns = []
    if entity == "employees" and p.has(r"\btickets?\b") and _direction(p):
        entity, dim, frm, a, key = "tickets", "employee", "tickets t", "t", "ticket_id"
        where, joins, filt = [], [], {}
        _ticket_filters(p, where, joins, filt)
        warns = []

    if entity == "tickets" and dim == "customer" and _wants_count(p) and not _direction(p) \
            and p.has(r"\bhow many (\w+ )*(customers?|accounts?|clients?)\b"):
        sql = _sql(["count(DISTINCT t.customer_id) AS customers"], frm, joins, where + ["t.customer_id IS NOT NULL"])
        ev = evidence("tickets", "t.ticket_id", frm + " " + " ".join(dict.fromkeys(joins)), " AND ".join(where) or "TRUE",
                      "t.customer_id", "t")
        return Plan("count_customers_with_tickets", sql, "scalar", ["customers"], ev, terms, filt, p.window, warns, 0.75,
                    subject="customers", value_label="customers")
    if dim == "period" and p.window:
        where = [w for w in where if p.window.sql(f"{a}.created_at") != w and p.window.sql(f"{a}.resolved_at") != w]
    n = p.top_n()
    direction = _direction(p)
    avg_est = entity == "tasks" and p.has(r"\bestimat")
    if dim:
        sel, grp, j2, gkey = _dim_select(dim, entity, p)
        joins += j2
        if gkey not in ("month", "week", "quarter", "period"):
            gexpr = sel[0].split(" AS ")[0]
            where = where + [f"{gexpr} IS NOT NULL"]
            warns.append(f"rows with no {gkey.replace('_', ' ')} recorded are left out of the breakdown")
        per = re.search(r"\b(?:per|a|each|every|average|avg)\s+(customer|employee|person|agent|project|team)\b", p.q)
        per_col = {"customer": "t.customer_id" if entity == "tickets" else None,
                   "employee": f"{a}.assignee_id" if entity in ("tickets",) else "k.assignee_id" if entity == "tasks" else None,
                   "person": "k.assignee_id" if entity == "tasks" else "t.assignee_id" if entity == "tickets" else None,
                   "agent": "t.assignee_id" if entity == "tickets" else None,
                   "project": "k.project_id" if entity == "tasks" else None}.get(per.group(1) if per else "", None)
        if avg_est:
            val, lab = "round(avg(k.estimated_hours), 1) AS avg_estimated_hours", "avg_estimated_hours"
        elif per_col and p.has(r"\b(average|avg|on average|mean|typical)\b") and per_col.split(".")[1] != gkey:
            noun = per.group(1)
            val, lab = f"round(count(*) / count(DISTINCT {per_col}), 2) AS {entity}_per_{noun}", f"{entity}_per_{noun}"
        elif p.has(r"\b(share|percent|percentage|proportion|%)\b"):
            val, lab = "round(100.0 * count(*) / sum(count(*)) OVER (), 1) AS pct", "pct"
        else:
            val, lab = f"count(*) AS {entity}", entity
        order = f"{lab} {direction or 'DESC'}, 1" if dim not in ("month", "week", "quarter", "period") or direction else "1"
        thr = re.search(r"\b(more than|over|at least|fewer than|less than|under|above|below|exactly)\s+(\d+)\b(?!\s*(days?|weeks?|months?|hours?|%))", p.q)
        having = None
        if thr and lab == entity:
            op = {"more than": ">", "over": ">", "above": ">", "at least": ">=", "fewer than": "<", "less than": "<",
                  "under": "<", "below": "<", "exactly": "="}[thr.group(1)]
            having = f"count(*) {op} {thr.group(2)}"
            filt["having"] = f"{entity} {op} {thr.group(2)}"
        sql = _sql(sel + [val], frm, joins, where, grp, having=having, order=order, limit=n)
        if having:
            atype = "set"
        elif direction and not n and _singular_which(p):
            atype = "top1"
        elif dim in ("month", "week", "quarter") and not direction:
            atype = "table"
        else:
            atype = "ranked" if (direction or n) else "table"
        keys = [gkey]
        if atype == "top1":
            ev_where = where + [f"({', '.join(s.split(' AS ')[0] for s in sel)}) IN (SELECT ({', '.join(s.split(' AS ')[-1].split('.')[-1] for s in sel)}) FROM ({sql}) x LIMIT 1)"]
        else:
            ev_where = where
    elif _wants_count(p) or not p.has(r"\b(which|list|show|who|name|what are)\b"):
        if avg_est:
            sql = _sql(["round(avg(k.estimated_hours), 1) AS avg_estimated_hours"], frm, joins, where)
            keys, lab = ["avg_estimated_hours"], "avg_estimated_hours"
        else:
            sql = _sql([f"count(*) AS {entity}"], frm, joins, where)
            keys, lab = [entity], entity
        atype, ev_where = "scalar", where
    else:
        cols = {"tickets": ["t.ticket_id", "t.customer_id", "t.created_at", "t.status", "t.priority", "t.category", "t.component", "t.subject"],
                "tasks": ["k.task_id", "k.project_id", "k.assignee_id", "k.title", "k.status", "k.priority", "k.due_date"],
                "employees": ["e.employee_id", "e.full_name", "e.title", "e.team_id", "e.office"],
                "customers": ["c.customer_id", "c.name", "c.segment", "c.region", "c.account_manager_id"],
                "projects": ["pr.project_id", "pr.name", "pr.codename", "pr.status", "pr.target_end_date", "pr.owner_id"]}[entity]
        sql = _sql(cols, frm, joins, where, order=f"{a}.{key}", limit=n)
        atype, keys, lab, ev_where = "set", [key], "", where
    ev = evidence(entity, f"{a}.{key}", frm + " " + " ".join(dict.fromkeys(joins)), " AND ".join(ev_where) or "TRUE",
                  "NULL", a)
    subject = " ".join(str(v) if not isinstance(v, list) else "/".join(map(str, v)) for k, v in filt.items()
                       if k in ("status",) and v) + " " + entity.replace("_", " ")
    if not filt and not dim and atype == "scalar" and not p.window and len(p.q.split()) > 12:
        warns.append("no filters recognised: this counts every row; rephrase if you meant a subset")
    return Plan(f"aggregate_{entity}", sql, atype, keys, ev, terms, filt, p.window, warns,
                0.75 if (dim or filt or p.window) else 0.6, subject=subject.strip(), value_label=lab)


def estimate_vs_actual(p: Parsed) -> Plan | None:
    if not (p.has(r"\bestimat") and p.has(r"\b(logged|actual(ly)?|spent|took|compare[ds]?|versus|vs\.?|against|over ?run|under ?run)\b")):
        return None
    where, filt = ["k.estimated_hours IS NOT NULL", "k.status <> 'cancelled'"], {}
    if p.has(r"\b(finished|done|completed?|closed|delivered)\b"):
        where[1] = "k.status = 'done'"
        filt["status"] = "done"
    if p.ents("project"):
        where.append(f"k.project_id IN ({_in(p.ents('project'))})")
        filt["project"] = p.ents("project")
    proj_active = "\nWHERE pr.status = 'active'" if p.has(r"\bactive projects?\b|\beach active\b") else ""
    if proj_active:
        filt["project_status"] = "active"
    by_team = p.has(r"\b(by|per|each|which) team\b")
    key, sel, join = (("team_id", "e.team_id, tm.name AS team_name",
                       "JOIN employees e ON e.employee_id = d.assignee_id JOIN teams tm ON tm.team_id = e.team_id")
                      if by_team else ("project_id", "d.project_id, pr.codename", ""))
    sql = f"""WITH d AS (
    SELECT k.task_id, k.project_id, k.assignee_id, k.estimated_hours FROM tasks k
    WHERE {' AND '.join(where)}),
logged AS (SELECT task_id, sum(hours) AS h FROM time_entries WHERE task_id IS NOT NULL GROUP BY 1)
SELECT {sel}, count(*) AS tasks, round(sum(coalesce(l.h, 0)), 1) AS logged_hours,
       round(sum(d.estimated_hours), 1) AS estimated_hours,
       round(sum(coalesce(l.h, 0)) / nullif(sum(d.estimated_hours), 0), 3) AS logged_vs_estimate
FROM d LEFT JOIN logged l USING (task_id) JOIN projects pr ON pr.project_id = d.project_id {join}{proj_active}
GROUP BY ALL ORDER BY logged_vs_estimate DESC, 1"""
    ev = evidence("tasks", "k.task_id", "tasks k", " AND ".join(where), "k.project_id", "k")
    atype = "top1" if _singular_which(p) else "table"
    return Plan("estimate_vs_actual", sql, atype, [key], ev, [], filt, None,
                ["logged hours = timesheet hours booked against the task; tasks with no time logged count as 0"], 0.8,
                subject="logged vs estimated hours", value_label="logged_vs_estimate")


def _windows(p: Parsed) -> tuple | None:
    """Two time windows in one question ('H2 vs H1', 'Q4 compared with Q3', 'in December than in November')."""
    if not p.has(r"\b(than|vs\.?|versus|compared|relative to|against|as many|as much|change[ds]?|grew|growth|increase[ds]?|"
                 r"decrease[ds]?|rose|fell|dropped|declined|doubled|tripled|from .+ to)\b"):
        return None
    as_of = date.fromisoformat(p.d.as_of)
    cut = date.fromisoformat(p.d.cutover) if p.d.cutover else None
    a = timeparse.parse(p.q, as_of, cut)
    if not a or not a.text:
        return None
    b = timeparse.parse(p.q.replace(a.text, " ", 1), as_of, cut)
    if not a or not b or (a.start, a.end) == (b.start, b.end):
        return None
    return (a, b) if (a.start or date.min) > (b.start or date.min) else (b, a)


def period_compare(p: Parsed) -> Plan | None:
    w = _windows(p)
    if not w:
        return None
    later, earlier = w
    entity = _entity(p) or "tickets"
    if entity not in ("tickets", "tasks"):
        if p.has(r"\btickets?\b"):
            entity = "tickets"
        elif p.has(r"\btasks?\b"):
            entity = "tasks"
        else:
            return None
    q0 = Parsed(p.raw, p.q, p.mentions, None, p.d)
    where, joins, filt = [], [], {}
    if entity == "tickets":
        frm, a, tcol = "tickets t", "t", "t.created_at"
        _ticket_filters(q0, where, joins, filt)
    else:
        frm, a, tcol = "tasks k", "k", ("k.completed_at" if p.has(r"\b(completed?|finished|done|closed)\b") else "k.created_at")
        _task_filters(q0, where, joins, filt)
    dim = _group_dim(q0, entity)
    if dim in ("month", "week", "quarter", "period"):
        dim = None
    sel, grp, j2, key = _dim_select(dim, entity, q0) if dim else ([], [], [], None)
    joins += j2
    m = re.search(r"\b(more than|at least|over)?\s*(twice|double[ds]?|two times|2x|triple[ds]?|three times|3x)\b", p.q)
    ratio = None
    if m:
        k = 3 if re.search(r"tripl|three|3x", m.group(2)) else 2
        ratio = (k, ">=" if (m.group(1) == "at least" or m.group(2).startswith("double")) and m.group(1) != "more than" else ">")
    cnt_l = f"count(*) FILTER (WHERE {later.sql(tcol)})"
    cnt_e = f"count(*) FILTER (WHERE {earlier.sql(tcol)})"
    lab_l, lab_e = "n_later", "n_earlier"
    cols = [f"{cnt_e} AS {lab_e}", f"{cnt_l} AS {lab_l}", f"{cnt_l} - {cnt_e} AS change",
            f"round({cnt_l} / nullif({cnt_e}, 0), 2) AS ratio"]
    w_all = where + [f"(({later.sql(tcol)}) OR ({earlier.sql(tcol)}))"]
    if dim:
        gexpr = sel[0].split(" AS ")[0]
        w_all.append(f"{gexpr} IS NOT NULL")
        having = None
        if ratio:
            having = f"{cnt_e} > 0 AND {cnt_l} {ratio[1]} {ratio[0]} * {cnt_e}"
        elif p.has(r"\b(fell|dropped|decreas|declin|fewer|less)\w*"):
            pass
        d_ = "ASC" if p.has(r"\b(fell|dropped|decreas|declin)\w*") else "DESC"
        sql = _sql(sel + cols, frm, joins, w_all, grp, having, f"change {d_}, 1")
        atype = "set" if ratio else ("top1" if _singular_which(p) else "ranked")
        keys = [key]
    else:
        sql = _sql(cols, frm, joins, w_all)
        atype, keys = "table", [lab_l]
    ev = evidence(entity, f"{a}.{'ticket_id' if entity == 'tickets' else 'task_id'}",
                  frm + " " + " ".join(dict.fromkeys(joins)), " AND ".join(w_all), "NULL", a)
    filt.update({"later": later.meaning, "earlier": earlier.meaning})
    if ratio:
        filt["ratio"] = f"later {ratio[1]} {ratio[0]} x earlier"
    return Plan("period_compare", sql, atype, keys, ev, [], filt, later,
                [f"compares {later.meaning} (n_later) with {earlier.meaning} (n_earlier)"]
                + (["groups with nothing in the earlier period are left out"] if ratio else []), 0.8,
                subject=f"{entity} by period", value_label="change")


def share(p: Parsed) -> Plan | None:
    if not p.has(r"\b(share|percent|percentage|proportion|fraction|what part|how much of)\b|%"):
        return None
    entity = _entity(p)
    if entity not in ("tickets", "tasks") or _group_dim(p, entity):
        return None
    kinds = ("value:channel", "value:priority", "category", "component", "value:segment", "value:region", "customer",
             "value:ticket_status", "value:task_status", "blocker", "employee", "team", "project", "value:office")
    applies = {"tickets": {"value:channel", "value:priority", "category", "component", "value:segment", "value:region",
                           "customer", "value:ticket_status", "employee", "team", "value:office"},
               "tasks": {"value:priority", "value:task_status", "blocker", "employee", "team", "project", "value:office"}}[entity]
    cands = [m for m in p.mentions if m.kind in kinds and m.kind in applies and m.text.lower() != "open"]
    within = re.search(r"\b(?:within|in under|in less than|under)\s+(\d+|a|one|two|three)\s+(hours?|days?|business days?)\b", p.q)
    if within and entity == "tickets" and p.has(r"\b(resolv|clos|solv|fix)"):
        n = {"a": 1, "one": 1, "two": 2, "three": 3}.get(within.group(1), None) or int(within.group(1))
        secs = n * (86400 if within.group(2).startswith(("day", "business")) else 3600)
        wb, jb, fb = [], [], {}
        _ticket_filters(Parsed(p.raw, p.q.replace("resolved", "_").replace("closed", "_"),
                               [m for m in p.mentions if m.kind != "value:ticket_status"], p.window, p.d), wb, jb, fb)
        cond = f"t.resolved_at IS NOT NULL AND epoch(t.resolved_at - t.created_at) <= {secs}"
        sql = _sql([f"count(*) FILTER (WHERE {cond}) AS matching", "count(*) AS total",
                    f"round(count(*) FILTER (WHERE {cond}) / nullif(count(*), 0), 4) AS share",
                    f"round(100.0 * count(*) FILTER (WHERE {cond}) / nullif(count(*), 0), 1) AS pct"], "tickets t", jb, wb)
        ev = evidence("tickets", "t.ticket_id", "tickets t " + " ".join(jb), " AND ".join(wb + [cond]), "NULL", "t")
        return Plan("share", sql, "scalar", ["share"], ev, ["resolution_time"], {"part": f"resolved within {within.group(0)}", "of": fb},
                    p.window, ["share of all matching tickets, including ones not resolved yet"], 0.8,
                    subject="share of tickets", value_label="share")
    late = p.d.has_term(p.raw, "late_completion") or p.d.has_term(p.raw, "overdue_task") or p.d.has_term(p.raw, "delayed_task")
    types = [t for t in p.d.labels.get("task_type", {}) if re.search(rf"\b{t}s?\b", p.q)] if entity == "tasks" else []
    if types and not cands and not late:
        wf, jf, ff = [], [], {}
        _task_filters(p, wf, jf, ff)
        base_q = re.sub(r"\b(" + "|".join(types) + r")s?\b", " ", p.q)
        wb, jb, fb = [], [], {}
        _task_filters(Parsed(base_q, base_q, p.mentions, p.window, p.d), wb, jb, fb)
        cond = " AND ".join(c for c in wf if c not in wb) or "TRUE"
        sql = _sql([f"count(*) FILTER (WHERE {cond}) AS matching", "count(*) AS total",
                    f"round(count(*) FILTER (WHERE {cond}) / nullif(count(*), 0), 4) AS share",
                    f"round(100.0 * count(*) FILTER (WHERE {cond}) / nullif(count(*), 0), 1) AS pct"], "tasks k", jb, wb)
        ev = evidence("tasks", "k.task_id", "tasks k " + " ".join(jb), " AND ".join(wb + [cond]) or "TRUE", "NULL", "k")
        return Plan("share", sql, "scalar", ["share"], ev, [], {"part": {"task_type": types}, "of": fb}, p.window, [], 0.8,
                    subject="share of tasks", value_label="share")
    if not cands and not late:
        return None
    builder = _ticket_filters if entity == "tickets" else _task_filters
    frm, a = ("tickets t", "t") if entity == "tickets" else ("tasks k", "k")
    wf, jf, ff = [], [], {}
    builder(p, wf, jf, ff)
    if cands:
        num = cands[-1]
        base_p = Parsed(p.raw, p.q[:num.start] + " " * (num.end - num.start) + p.q[num.end:], [m for m in p.mentions if m is not num], p.window, p.d)
    else:
        base_p = Parsed(p.raw, re.sub(r"\b(late|overdue|delayed|after (their|its|the) due date|past due)\b", " ", p.q),
                        p.mentions, p.window, p.d)
        base_p.raw = base_p.q
    wb, jb, fb = [], [], {}
    builder(base_p, wb, jb, fb)
    num_conds = [c for c in wf if c not in wb]
    if not num_conds:
        return None
    joins = list(dict.fromkeys(jb + jf))
    cond = " AND ".join(num_conds)
    sql = _sql([f"count(*) FILTER (WHERE {cond}) AS matching", "count(*) AS total",
                f"round(count(*) FILTER (WHERE {cond}) / count(*), 4) AS share",
                f"round(100.0 * count(*) FILTER (WHERE {cond}) / count(*), 1) AS pct"], frm, joins, wb)
    ev = evidence(entity, f"{a}.{'ticket_id' if entity == 'tickets' else 'task_id'}", frm + " " + " ".join(joins),
                  " AND ".join(wb + num_conds) or "TRUE", "NULL", a)
    return Plan("share", sql, "scalar", ["share"], ev, [], {"part": {k: v for k, v in ff.items() if k not in fb or fb[k] != v},
                "of": fb}, p.window, [], 0.8, subject=f"share of {entity}", value_label="share")


def unknown_subject(p: Parsed) -> str | None:
    """For questions no intent could read: the thing asked about, if it is clearly not in the data."""
    m = re.search(r"\b(?:how many|how much|number of|total|amount of|what(?:'s| is| are| was)?(?: the| our)?|which|list(?: the)?)\s+"
                  r"((?:[a-z'-]+\s+){0,3}?[a-z'-]+)", p.q)
    if not m:
        return None
    words = [w for w in re.findall(r"[a-z'-]+", m.group(1)) if w not in ("the", "our", "we", "do", "did", "does", "is",
                                                                      "are", "was", "of", "in", "on", "for", "a", "an", "are")]
    known = "|".join(list(ENTITY_WORDS.values()) + [v for v in GROUP_WORDS.values() if "(?!x)" not in v] +
                     [r"hours?", r"time", r"delays?", r"rates?", r"share", r"average", r"median", r"spike", r"blockers?",
                      r"names?", r"codenames?", r"status", r"dates?", r"targets?", r"deadlines?", r"estimat\w*", r"open",
                      r"work", r"load", r"days?", r"weeks?", r"months?", r"most", r"many", r"much"])
    for w in words:
        if re.fullmatch(rf"(?:{known})", w):
            return None
        for t in p.d.terms.values():
            if any(w in syn.split() for syn in t.synonyms):
                return None
    phrase = " ".join(words).strip()
    return phrase or None


def extreme_record(p: Parsed) -> Plan | None:
    """newest / oldest / most recent single records: the newest hire, the oldest open ticket ..."""
    m = re.search(r"\b(newest|most recent(?:ly)?|latest|last|oldest|earliest|longest[- ]serving|longest[- ]open|"
                  r"longest[- ]running|first)\b", p.q)
    if not m or p.top_n() and not p.has(r"\b(newest|oldest|latest|earliest)\b"):
        return None
    if p.window and m.group(1) in ("last", "first"):
        return None
    word = m.group(1)
    newest = word.startswith(("newest", "most recent", "latest", "last"))
    q = p.q
    if p.has(r"\b(employees?|hires?|people|person|staff|joined|hired|someone|engineers?|who)\b") and \
            not p.has(r"\b(tickets?|tasks?|customers?|projects?)\b"):
        active = "" if p.has(r"\b(left|former|ever)\b") else "WHERE e.is_active"
        if p.has(r"\b(left|quit|departed|terminated)\b"):
            col, active, what = "e.termination_date", "WHERE e.termination_date IS NOT NULL", "left"
        else:
            col, what = "e.hire_date", "hired"
        sql = (f"SELECT e.employee_id, e.full_name, e.title, e.team_id, {col} AS {what}_on\nFROM employees e\n{active}\n"
               f"ORDER BY {col} {'DESC' if newest else 'ASC'} NULLS LAST, e.employee_id\nLIMIT 5")
        ev = evidence("employees", "e.employee_id", "employees e", active.replace("WHERE ", "") or "TRUE", "e.employee_id", "e")
        return Plan("extreme_employee", sql, "top1", ["employee_id"], ev, ["active_employee"] if "is_active" in active else [],
                    {"order": f"{what} date, {'newest' if newest else 'oldest'} first"}, None, [], 0.85,
                    subject="employees", value_label=f"{what}_on")
    if p.has(r"\btickets?\b"):
        where = [f"t.status IN {OPEN_TICKET}"] if p.has(OPEN_ADJ) or word.startswith("longest") else []
        sql = (f"SELECT t.ticket_id, t.customer_id, c.name AS customer_name, t.created_at, t.status, t.subject\n"
               f"FROM tickets t LEFT JOIN customers c USING (customer_id)\n" + (f"WHERE {where[0]}\n" if where else "") +
               f"ORDER BY t.created_at {'DESC' if newest else 'ASC'}, t.ticket_id\nLIMIT 5")
        ev = evidence("tickets", "t.ticket_id", "tickets t", where[0] if where else "TRUE", "t.ticket_id", "t")
        return Plan("extreme_ticket", sql, "top1", ["ticket_id"], ev, ["open_ticket"] if where else [],
                    {"order": f"created, {'newest' if newest else 'oldest'} first", **({"status": "open"} if where else {})},
                    None, [], 0.85, subject="tickets", value_label="created_at")
    if p.has(r"\b(customers?|accounts?|clients?)\b"):
        sql = (f"SELECT customer_id, name, segment, region, created_date\nFROM customers\n"
               f"ORDER BY created_date {'DESC' if newest else 'ASC'} NULLS LAST, customer_id\nLIMIT 5")
        return Plan("extreme_customer", sql, "top1", ["customer_id"], evidence("customers", "customer_id", "customers"),
                    [], {"order": f"account created, {'newest' if newest else 'oldest'} first"}, None, [], 0.85,
                    subject="customers", value_label="created_date")
    return None


def summary(p: Parsed) -> Plan | None:
    """'Tell me about Riverbed', 'How is Falcon doing?', 'Overview of Acme' -> a short profile."""
    if not p.has(r"\b(tell me about|overview|summary|summari[sz]e|profile|how (is|are) .+ doing|what does .+ (work on|do)|"
                 r"status of|update on|what'?s going on with|report on)\b"):
        return None
    dl = _delayed(p.d, "k")
    if p.ents("team") and len(p.ents("team")) == 1:
        t = p.ents("team")[0]
        sql = f"""SELECT tm.team_id, tm.name AS team_name, m.full_name AS manager,
       (SELECT count(*) FROM employees e WHERE e.team_id = tm.team_id AND e.is_active) AS active_people,
       (SELECT count(*) FROM tasks k JOIN employees e ON e.employee_id = k.assignee_id
         WHERE e.team_id = tm.team_id AND k.status IN {OPEN_TASK}) AS open_tasks,
       (SELECT round(avg(CASE WHEN {dl} THEN 1 ELSE 0 END), 3) FROM tasks k JOIN employees e ON e.employee_id = k.assignee_id
         WHERE e.team_id = tm.team_id AND k.due_date IS NOT NULL AND k.status <> 'cancelled') AS delay_rate,
       (SELECT k.blocker_category FROM tasks k JOIN employees e ON e.employee_id = k.assignee_id
         WHERE e.team_id = tm.team_id AND k.blocker_category IS NOT NULL
         GROUP BY 1 ORDER BY count(*) DESC, 1 LIMIT 1) AS top_blocker,
       (SELECT string_agg(project_id, ', ' ORDER BY n DESC) FROM (SELECT k.project_id, count(*) AS n FROM tasks k
         JOIN employees e ON e.employee_id = k.assignee_id WHERE e.team_id = tm.team_id GROUP BY 1)) AS projects
FROM teams tm LEFT JOIN employees m ON m.employee_id = tm.manager_id
WHERE tm.team_id = '{t}'"""
        ev = evidence("employees", "e.employee_id", "employees e", f"e.team_id = '{t}' AND e.is_active", "e.team_id", "e")
        return Plan("team_summary", sql, "table", ["team_id"], ev, ["open_task", "delay_rate", "delayed_task"],
                    {"team": [t]}, None, [], 0.85, subject="team profile")
    if p.ents("project") and len(p.ents("project")) == 1:
        pid = p.ents("project")[0]
        sql = f"""SELECT pr.project_id, pr.codename, pr.name, pr.status, pr.target_end_date, o.full_name AS owner,
       count(k.task_id) AS tasks,
       count(k.task_id) FILTER (WHERE k.status IN {OPEN_TASK}) AS open_tasks,
       count(k.task_id) FILTER (WHERE k.status = 'done') AS done_tasks,
       round(avg(CASE WHEN {dl} THEN 1 ELSE 0 END) FILTER (WHERE k.due_date IS NOT NULL AND k.status <> 'cancelled'), 3) AS delay_rate,
       (pr.status <> 'completed' AND pr.target_end_date < DATE '{p.d.as_of}') AS past_target
FROM projects pr LEFT JOIN employees o ON o.employee_id = pr.owner_id LEFT JOIN tasks k ON k.project_id = pr.project_id
WHERE pr.project_id = '{pid}'
GROUP BY ALL"""
        ev = evidence("tasks", "k.task_id", "tasks k", f"k.project_id = '{pid}'", "k.project_id", "k")
        return Plan("project_summary", sql, "table", ["project_id"], ev, ["open_task", "delay_rate", "delayed_task"],
                    {"project": [pid]}, None, [], 0.85, subject="project profile")
    if p.ents("customer") and len(p.ents("customer")) == 1:
        c = p.ents("customer")[0]
        sql = f"""SELECT cu.customer_id, cu.name, cu.segment, cu.region, am.full_name AS account_manager,
       count(t.ticket_id) AS tickets,
       count(t.ticket_id) FILTER (WHERE t.status IN {OPEN_TICKET}) AS open_tickets,
       mode(t.category) AS most_common_category
FROM customers cu LEFT JOIN employees am ON am.employee_id = cu.account_manager_id
LEFT JOIN tickets t ON t.customer_id = cu.customer_id
WHERE cu.customer_id = '{c}'
GROUP BY ALL"""
        ev = evidence("tickets", "t.ticket_id", "tickets t", f"t.customer_id = '{c}'", "t.customer_id", "t")
        return Plan("customer_summary", sql, "table", ["customer_id"], ev, ["open_ticket"], {"customer": [c]}, None, [],
                    0.85, subject="customer profile")
    return None


INTENTS = [not_in_data, overloaded, recurring, ticket_spike, understaffed, delay_causes, project_delay, team_delay,
           summary, lookup, extreme_record, estimate_vs_actual, period_compare, resolution_time, hours, share, aggregate]


def plan(question: str, d: Dictionary) -> Plan | None:
    p = parse(question, d)
    for intent in INTENTS:
        pl = intent(p)
        if pl is not None:
            if p.window and not pl.window and pl.intent not in ("not_in_data",) and pl.intent.startswith(("team_manager", "project", "lookup")) is False:
                pl.warnings.append(f"the time phrase '{p.window.text}' was not applied to this kind of question")
            pl.filters = {k: v for k, v in pl.filters.items()}
            pl.mentions = p.mentions  # type: ignore[attr-defined]
            return _guard(pl, p)
    return None


GENERIC = ("aggregate_", "list_teams", "count_teams", "departments", "share", "hours", "resolution_time",
           "period_compare", "count_customers_with_tickets", "employee_info")
MEASURE_WORDS = [r"hours?", r"time", r"resol\w*", r"clos\w*", r"complet\w*", r"finish\w*", r"done", r"logg\w*", r"spent",
                 r"late", r"delay\w*", r"overdue", r"open\w*", r"active", r"new", r"creat\w*", r"assign\w*", r"unassigned",
                 r"estimat\w*", r"effort", r"weeks?", r"months?", r"quarters?", r"years?", r"days?", r"weekends?",
                 r"weekdays?", r"hir\w*", r"joined", r"left", r"lost", r"leav\w*", r"turnover", r"in", r"currently",
                 r"recent\w*", r"pending", r"blocked", r"names?", r"called", r"titles?", r"roles?", r"bugs?", r"common",
                 r"frequent", r"popular", r"filers?", r"raisers?", r"requesters?", r"customers?", r"tickets?", r"split",
                 r"based", r"located", r"belong\w*", r"report\w*", r"manag\w*", r"lead\w*", r"owns?", r"owner",
                 r"run\w*", r"own", r"currently", r"still", r"total", r"average", r"per", r"each", r"week", r"breakdown",
                 r"volume", r"load", r"workload", r"backlog", r"status", r"statuses", r"channels?", r"came", r"come"]


def _guard(pl: Plan, p: Parsed) -> Plan:
    """Refuse a general plan that ignored part of the question (see crux/qa/coverage.py)."""
    if not pl.intent.startswith(GENERIC) or pl.status != "answered":
        return pl
    from .coverage import leftover_words, superlatives
    pats = list(ENTITY_WORDS.values()) + [v for v in GROUP_WORDS.values() if "(?!x)" not in v] + MEASURE_WORDS
    left = leftover_words(p.raw, p.d, p.mentions, p.window, pats)
    sup = superlatives(p.raw)
    ranked = pl.answer_type in ("top1", "ranked") or "having" in pl.filters
    # a plan that used nothing from the question beyond the table it counts: "count / list every X"
    trivial = (pl.answer_type in ("scalar", "set") and pl.window is None
               and not [k for k in pl.filters if k not in ("active",)])
    if left and trivial:
        words = ", ".join(f"'{w}'" for w in dict.fromkeys(left))
        return Plan(pl.intent, "", "none", [], text=(
            f"I'm not sure what {words} means here, so I didn't guess. I can count, list, rank and compare employees, "
            "teams, projects, tasks, timesheet hours, customers and support tickets, by team, project, customer, "
            "category, component, priority, status or time period."), status="failed", confidence=0.0,
            filters={"not_understood": list(dict.fromkeys(left))})
    if sup and not ranked:
        return Plan(pl.intent, "", "none", [], text=(
            f"'{sup[0]}' needs something to rank by, and the question doesn't say what. Try e.g. "
            "'which customer has the most tickets' or 'which team has the most open tasks'."), status="failed",
            confidence=0.0, filters={"not_understood": [sup[0]]})
    return pl
