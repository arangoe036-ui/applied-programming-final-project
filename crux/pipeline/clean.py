"""Step 2 - standardize values, one source table at a time.

Same rows, same order and same provenance as the raw copy, but canonical column names and
canonical values (dates, UTC times, hours, ID formats, labels). Nothing is merged or matched here.

Every value that changes is written to 2_clean/changes.csv (raw value, clean value, rule).
Values that cannot be cleaned become NULL and are written to dq_issues.csv.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pandas as pd

from .config import PipelineConfig, Vocabulary
from .readers import PROV
from . import textnorm as tn

EPOCH = datetime(1970, 1, 1)
CHANGE_COLS = ["source", "source_table", "source_row_id", "raw_column", "raw_value", "clean_column", "clean_value", "rule"]
ISSUE_COLS = ["step", "source", "source_table", "source_row_id", "field", "value", "issue", "action"]


class Cleaner:
    def __init__(self, cfg: PipelineConfig, vocab: Vocabulary):
        self.cfg, self.vocab = cfg, vocab
        self.changes: list[tuple] = []
        self.issues: list[tuple] = []
        self.decisions: list[dict] = []

    # --------------------------------------------------------------- helpers
    def issue(self, source, table, row_id, field, value, issue, action) -> None:
        self.issues.append(("clean", source, table, row_id, field, tn.fmt(value), issue, action))

    def apply(self, raw: pd.DataFrame, out: pd.DataFrame, raw_col: str | None, clean_col: str, fn) -> None:
        """out[clean_col] = fn(raw[raw_col]) value by value; fn returns (clean_value, rule or None)."""
        src = raw[raw_col].tolist() if raw_col and raw_col in raw.columns else [None] * len(raw)
        self.apply_values(raw, out, raw_col, clean_col, [fn(v) for v in src])

    def apply_values(self, raw, out, raw_col, clean_col, pairs: list[tuple]) -> None:
        """Store precomputed (clean_value, rule) pairs; log changes and problems."""
        src = raw[raw_col].tolist() if raw_col and raw_col in raw.columns else [None] * len(raw)
        vals = []
        for v, (clean, rule), (s, t, r) in zip(src, pairs, raw[PROV].itertuples(index=False, name=None)):
            if rule and (rule.startswith("unparseable") or rule.startswith("unmapped")):
                self.issue(s, t, r, raw_col or clean_col, v, rule, "set to NULL")
                clean = None
            elif rule:
                self.changes.append((s, t, r, raw_col, "" if v is None else str(v), clean_col, tn.fmt(clean), rule))
            vals.append(clean)
        out[clean_col] = pd.Series(vals, index=out.index, dtype=object)

    def copy(self, raw, out, raw_col, clean_col) -> None:
        self.apply(raw, out, raw_col, clean_col, self._trim)

    @staticmethod
    def _trim(v):
        if v is None:
            return None, None
        s = " ".join(str(v).split())
        return (s or None), (None if s == v else "trim_whitespace")

    def label(self, column: str):
        def fn(v):
            if v is None:
                return None, None
            code, source = self.vocab.lookup(column, v)
            if code is None:
                return None, f"unmapped_label ({column})"
            return code, None if code == v else source
        return fn

    def date_fn(self, raw: pd.DataFrame, col: str, default: str, dt: bool = False, name: str = ""):
        order, reason = tn.choose_slash_order(raw[col].tolist() if col in raw.columns else [], default)
        self.decisions.append({"table": name, "column": col, "decision": f"slash dates read as {order}", "reason": reason})
        if dt:
            return lambda v: tn.parse_datetime(v, order)
        return lambda v: tn.parse_date(v, order)

    @staticmethod
    def base(raw: pd.DataFrame) -> pd.DataFrame:
        return raw[PROV].copy()

    # ------------------------------------------------------------ HR tables
    def hr_departments(self, raw):
        out = self.base(raw)
        self.copy(raw, out, "dept_code", "department_id")
        self.copy(raw, out, "dept_name", "name")
        return out

    def hr_teams(self, raw):
        out = self.base(raw)
        self.copy(raw, out, "team_code", "team_id")
        self.copy(raw, out, "team_name", "name")
        self.copy(raw, out, "dept_code", "department_id")
        self.apply(raw, out, "lead_emp_no", "manager_ref", tn.employee_ref)
        return out

    def hr_employees(self, raw):
        out, n = self.base(raw), "hr_db.employees"
        self.apply(raw, out, "emp_no", "employee_ref", tn.employee_ref)
        for a, b in [("first_name", "first_name"), ("last_name", "last_name"), ("preferred_name", "preferred_name"),
                     ("dept_code", "department_id"), ("team_code", "team_id"), ("job_title", "title"), ("office", "office")]:
            self.copy(raw, out, a, b)
        self.apply(raw, out, "work_email", "email", _email)
        self.apply(raw, out, "mgr_emp_no", "manager_ref", tn.employee_ref)
        default = self.cfg.hr_db.slash_date_order
        self.apply(raw, out, "hire_date", "hire_date", self.date_fn(raw, "hire_date", default, name=n))
        self.apply(raw, out, "term_date", "termination_date", self.date_fn(raw, "term_date", default, name=n))
        self.apply(raw, out, "emp_status", "is_active", _status_flag)
        return out

    def hr_projects(self, raw):
        out, n = self.base(raw), "hr_db.projects"
        for a, b in [("proj_key", "project_id"), ("proj_name", "name"), ("codename", "codename"), ("dept_code", "department_id")]:
            self.copy(raw, out, a, b)
        self.apply(raw, out, "owner_emp_no", "owner_ref", tn.employee_ref)
        default = self.cfg.hr_db.slash_date_order
        self.apply(raw, out, "start_date", "start_date", self.date_fn(raw, "start_date", default, name=n))
        self.apply(raw, out, "target_end_date", "target_end_date", self.date_fn(raw, "target_end_date", default, name=n))
        self.apply(raw, out, "proj_status", "status", self.label("projects.status"))
        return out

    def hr_tasks(self, raw):
        out, n, keys = self.base(raw), "hr_db.tasks", self.vocab.project_keys
        self.apply(raw, out, "task_key", "task_id", lambda v: tn.task_ref(v, keys))
        self.copy(raw, out, "proj_key", "project_id")
        self.copy(raw, out, "summary", "title")
        self.apply(raw, out, "task_type", "task_type", self.label("tasks.task_type"))
        self.apply(raw, out, "priority", "priority", self.label("tasks.priority"))
        self.apply(raw, out, "status", "status", self.label("tasks.status"))
        self.apply(raw, out, "assignee", "assignee_ref", tn.employee_ref)
        default = self.cfg.hr_db.slash_date_order
        self.apply(raw, out, "created", "created_at", self.date_fn(raw, "created", default, dt=True, name=n))
        self.apply(raw, out, "due", "due_date", self.date_fn(raw, "due", default, name=n))
        self.apply(raw, out, "resolved", "completed_at", self.date_fn(raw, "resolved", default, dt=True, name=n))
        self.apply(raw, out, "est_hours", "estimated_hours", lambda v: tn.parse_hours_estimate(v, self.cfg.hr_db.day_hours))
        self.copy(raw, out, "blocker_note", "blocker_note")

        def cause(v):
            if v is None:
                return None, None
            code = self.vocab.blocker_category(v)
            return (code, "blocker_note_keywords") if code else (None, "unmapped_label (blocker note)")
        self.apply(raw, out, "blocker_note", "blocker_category", cause)
        prov = out[PROV].itertuples(index=False, name=None)
        for r, done_at, status in zip(prov, out["completed_at"], out["status"]):  # only done tasks have one
            if done_at is not None and status not in ("done", None):
                self.issue(*r, "resolved", done_at, f"completion time on a {status} task", "kept")
        return out

    # ------------------------------------------------------------ timesheets
    def timesheet(self, raw, ts):
        out, c, keys = self.base(raw), ts.columns, self.vocab.project_keys
        out["office"] = ts.office
        self.copy(raw, out, c["person"], "person_name")
        week = self.date_fn(raw, c["week"], ts.slash_date_order, name=f"timesheets.{ts.office.lower()}")
        self.apply(raw, out, c["week"], "week_start", week)
        if "project" in c:
            self.copy(raw, out, c["project"], "project")

        task_pairs = [tn.task_ref(v, keys) for v in raw[c["task"]]]
        self.apply_values(raw, out, c["task"], "task_id", task_pairs)
        act_pairs = []
        for v, (tid, _rule) in zip(raw[c["task"]], task_pairs):
            if tid is not None:
                act_pairs.append(("task", "derived: task reference means activity=task"))
            elif v is None:
                act_pairs.append((None, "unmapped_label (empty task column)"))
            else:
                code, _src = self.vocab.lookup("timesheet.activity", v)
                act_pairs.append((code, "activity_code") if code else (None, "unmapped_label (timesheet activity)"))
        self.apply_values(raw, out, c["task"], "activity", act_pairs)

        if ts.hours_unit == "minutes":
            def hours(v):
                x, rule = tn.parse_number(v)
                return (None, rule) if x is None else (x / 60.0, "minutes_to_hours")
        else:
            hours = tn.parse_number
        self.apply(raw, out, c["hours"], "hours", hours)
        if "notes" in c:
            self.copy(raw, out, c["notes"], "notes")

        # checks: weeks start on Monday; the project column agrees with the task reference
        for r, w in zip(out[PROV].itertuples(index=False, name=None), out["week_start"]):
            if w is not None and w.weekday() != 0:
                self.issue(*r, c["week"], w, "week does not start on a Monday", "kept")
        if "project" in c:
            cn = self.vocab.codename_to_project
            for r, p, t in zip(out[PROV].itertuples(index=False, name=None), out["project"], out["task_id"]):
                if t and p and cn.get(p.lower()) not in (None, t.split("-")[0]):
                    self.issue(*r, c["project"], p, f"project column disagrees with task {t}", "kept task")
        return out

    # ------------------------------------------------------------------ CRM
    def crm_accounts(self, raw):
        out = self.base(raw)
        self.copy(raw, out, "AccountId", "customer_ref")
        self.copy(raw, out, "AccountName", "name")
        self.apply(raw, out, "Segment", "segment", self.label("customers.segment"))
        self.apply(raw, out, "Region", "region", self.label("customers.region"))
        self.copy(raw, out, "Owner", "owner_name")
        self.apply(raw, out, "CreatedDate", "created_date", self.date_fn(raw, "CreatedDate", "month_first", name="crm.accounts"))
        return out

    # -------------------------------------------------------------- tickets
    def v1_tickets(self, raw):
        v1 = self.cfg.tickets.v1
        out, tz = self.base(raw), ZoneInfo(v1.timezone)
        self.copy(raw, out, "id", "ticket_ref")

        def local(v):
            if v is None:
                return None, None
            try:
                naive = datetime.fromisoformat(str(v))
            except ValueError:
                return None, "unparseable_datetime"
            a = naive.replace(tzinfo=tz, fold=0)
            b = naive.replace(tzinfo=tz, fold=1)
            if a.utcoffset() != b.utcoffset():
                return None, "unparseable_datetime (ambiguous local time at a DST change)"
            utc = a.astimezone(timezone.utc).replace(tzinfo=None)
            if utc.replace(tzinfo=timezone.utc).astimezone(tz).replace(tzinfo=None) != naive:
                return None, "unparseable_datetime (local time skipped by a DST change)"
            return utc, f"local_time_to_utc ({v1.timezone})"
        self.apply(raw, out, "created", "created_at", local)
        self.apply(raw, out, "solved_at", "resolved_at", local)
        self.copy(raw, out, "organization", "organization")

        def org(v):
            if v is None:
                return None, None
            s = str(v).strip()
            if not s.isdigit():
                return None, "unparseable_id"
            return f"{v1.customer_id_prefix}{int(s):0{v1.customer_id_digits}d}", "add_crm_prefix"
        self.apply(raw, out, "org_id", "org_ref", org)
        self.copy(raw, out, "agent", "agent")
        self.apply(raw, out, "status", "status", self.label("tickets_v1.status"))
        self.apply(raw, out, "priority", "priority", self.label("tickets_v1.priority"))
        self.apply(raw, out, "category", "category", self.label("tickets_v1.category"))
        self.apply(raw, out, "product_area", "component", self.label("tickets_v1.component"))
        self.apply(raw, out, "channel", "channel", self.label("tickets_v1.channel"))
        self.copy(raw, out, "subject", "subject")
        return out

    def v1_agents(self, raw):
        out = self.base(raw)
        self.copy(raw, out, "handle", "handle")
        self.copy(raw, out, "display_name", "display_name")
        self.apply(raw, out, "email", "email", _email)
        self.apply(raw, out, "active", "active", lambda v: (None, None) if v is None else (str(v).lower() == "true", None))
        return out

    def v2_tickets(self, raw):
        out = self.base(raw)
        self.copy(raw, out, "ticket_id", "ticket_ref")
        self.copy(raw, out, "legacy_id", "legacy_ref")

        def epoch(v):
            if v is None:
                return None, None
            try:
                return EPOCH + timedelta(milliseconds=int(str(v))), "epoch_ms_to_utc"
            except ValueError:
                return None, "unparseable_datetime"
        self.apply(raw, out, "created_at", "created_at", epoch)
        self.apply(raw, out, "resolved_at", "resolved_at", epoch)
        self.apply(raw, out, "status", "status", self.label("tickets_v2.status"))
        self.apply(raw, out, "priority", "priority", self.label("tickets_v2.priority"))
        self.apply(raw, out, "type", "category", self.label("tickets_v2.category"))
        self.apply(raw, out, "component", "component", self.label("tickets_v2.component"))
        self.apply(raw, out, "channel", "channel", self.label("tickets_v2.channel"))
        self.copy(raw, out, "subject", "subject")
        self.copy(raw, out, "account.id", "account_ref")
        self.copy(raw, out, "account.name", "account_name")
        self.apply(raw, out, "assignee.email", "assignee_email", _email)
        self.copy(raw, out, "assignee.name", "assignee_name")
        self.copy(raw, out, "tags", "tags")
        return out

    # ------------------------------------------------------------------ all
    def run(self, raw: dict[str, pd.DataFrame]) -> dict[str, pd.DataFrame]:
        steps = {
            "hr_db.departments": self.hr_departments, "hr_db.teams": self.hr_teams,
            "hr_db.employees": self.hr_employees, "hr_db.projects": self.hr_projects, "hr_db.tasks": self.hr_tasks,
            "crm.accounts": self.crm_accounts, "helpdesk_v1.tickets": self.v1_tickets,
            "helpdesk_v1.agents": self.v1_agents, "supporthub_v2.tickets": self.v2_tickets,
        }
        clean = {}
        for name, fn in steps.items():
            clean[name] = fn(raw[name])
        for ts in self.cfg.timesheets:
            name = f"timesheets.{ts.office.lower()}"
            clean[name] = self.timesheet(raw[name], ts)
        return clean

    def changes_frame(self) -> pd.DataFrame:
        return pd.DataFrame(self.changes, columns=CHANGE_COLS)

    def issues_frame(self) -> pd.DataFrame:
        return pd.DataFrame(self.issues, columns=ISSUE_COLS)


def _email(v):
    if v is None:
        return None, None
    s = str(v).strip().lower()
    return s, None if s == v else "lowercase_email"


def _status_flag(v):
    if v is None:
        return None, None
    s = str(v).strip().upper()
    if s in ("A", "ACTIVE"):
        return True, "status_code_to_boolean"
    if s in ("T", "TERMINATED", "INACTIVE"):
        return False, "status_code_to_boolean"
    return None, "unmapped_label (employee status)"


def value_map(changes: pd.DataFrame) -> pd.DataFrame:
    """Distinct raw -> clean mappings per column, with how many rows each covered."""
    if changes.empty:
        return pd.DataFrame(columns=["source", "raw_column", "clean_column", "rule", "raw_value", "clean_value", "rows"])
    g = changes.groupby(["source", "raw_column", "clean_column", "rule", "raw_value", "clean_value"], dropna=False)
    out = g.size().rename("rows").reset_index()
    return out.sort_values(["source", "raw_column", "rows"], ascending=[True, True, False]).reset_index(drop=True)
