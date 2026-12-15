"""Ablation study (Week 7): naive stand-ins for the cleaning and matching steps.

`crux ingest DATA --ablate cleaning|matching|both` swaps in these classes so we can measure how
much each step contributes. The default pipeline never uses this module.

NaiveCleaner (cleaning off) - a plain typed loader. Values are kept as they come, except for the
minimum needed to load the contract column types:
  - dates / datetimes: Python ISO parsing only (`2025-01-06`, `2025-01-06 00:00:00`). Anything else
    (`01/06/2025`, `03-Jan-2013`) becomes NULL. No time-zone conversion.
  - numbers: float() only (`7.5h`, `2d` -> NULL). London minutes stay minutes.
  - labels (status, priority, category, ...): lower-cased, NOT mapped to handbook codes.
  - IDs, names, e-mails: as they come (no `83` -> `E0083`, no `322` -> `C0322`, no lower-casing).
  - timesheet task column: a task reference only when it equals an HR task key exactly;
    otherwise the lower-cased text is the activity.
  - blocker notes are not categorised (blocker_category stays NULL).
  Two type conversions are kept because the contract column could not be loaded at all without
  them: new help desk epoch milliseconds -> TIMESTAMP (already UTC) and HR `A`/`T` -> is_active.

NaiveMatcher (matching off) - links by exact string equality only:
  - HR IDs, CRM account IDs, e-mails: exact equality with an HR / CRM record.
  - names: exact equality with an HR record's "First Last" or "Last, First"; two HR records with the
    same name -> left unlinked. No nicknames, preferred names, accents, case folding or fuzzy search.
  - no merging of duplicate HR / CRM records, no migrated-ticket linking, no dropping of repeated
    timesheet weeks or export-page duplicates.

NaiveUnifier - what a database load does with the result: rows that break a NOT NULL or PRIMARY KEY
constraint of the contract schema are rejected (first row with a key wins) and listed in
4_unified/_rows_not_loaded.csv. Without this the ablated output could not be loaded at all.
"""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timedelta

import pandas as pd

from crux import schema

from .clean import EPOCH, Cleaner, _status_flag
from .match import Matcher, Result, obj
from .readers import PROV
from .unify import Unifier

ABLATIONS = ("cleaning", "matching", "both")


# =====================================================================================
# cleaning off
# =====================================================================================
def _as_is(v):
    return (None, None) if v is None else (v, None)


def _iso(v, as_date: bool):
    if v is None:
        return None, None
    try:
        d = datetime.fromisoformat(str(v))
    except ValueError:
        return None, "unparseable_date" if as_date else "unparseable_datetime"
    out = d.date() if as_date else d
    return out, None if str(out) == str(v) else "iso_cast"


def _float(v):
    if v is None:
        return None, None
    try:
        return float(str(v)), None
    except ValueError:
        return None, "unparseable_number"


def _lower(v):
    if v is None:
        return None, None
    s = str(v).lower()
    return s, None if s == v else "lowercase_label"


class NaiveCleaner(Cleaner):
    """Cleaner with every standardization rule switched off (see module docstring)."""

    def copy(self, raw, out, raw_col, clean_col) -> None:
        self.apply(raw, out, raw_col, clean_col, _as_is)

    def label(self, column: str):
        return _lower

    def date_fn(self, raw, col, default, dt=False, name=""):
        self.decisions.append({"table": name, "column": col, "decision": "ISO dates only",
                               "reason": "ablation: cleaning off"})
        return lambda v: _iso(v, as_date=not dt)

    def hr_teams(self, raw):
        out = self.base(raw)
        self.copy(raw, out, "team_code", "team_id")
        self.copy(raw, out, "team_name", "name")
        self.copy(raw, out, "dept_code", "department_id")
        self.copy(raw, out, "lead_emp_no", "manager_ref")
        return out

    def hr_employees(self, raw):
        out, n = self.base(raw), "hr_db.employees"
        for a, b in [("emp_no", "employee_ref"), ("first_name", "first_name"), ("last_name", "last_name"),
                     ("preferred_name", "preferred_name"), ("dept_code", "department_id"), ("team_code", "team_id"),
                     ("job_title", "title"), ("office", "office"), ("work_email", "email"), ("mgr_emp_no", "manager_ref")]:
            self.copy(raw, out, a, b)
        self.apply(raw, out, "hire_date", "hire_date", self.date_fn(raw, "hire_date", "", name=n))
        self.apply(raw, out, "term_date", "termination_date", self.date_fn(raw, "term_date", "", name=n))
        self.apply(raw, out, "emp_status", "is_active", _status_flag)  # BOOLEAN NOT NULL: needed to load at all
        return out

    def hr_projects(self, raw):
        out, n = self.base(raw), "hr_db.projects"
        for a, b in [("proj_key", "project_id"), ("proj_name", "name"), ("codename", "codename"),
                     ("dept_code", "department_id"), ("owner_emp_no", "owner_ref")]:
            self.copy(raw, out, a, b)
        self.apply(raw, out, "start_date", "start_date", self.date_fn(raw, "start_date", "", name=n))
        self.apply(raw, out, "target_end_date", "target_end_date", self.date_fn(raw, "target_end_date", "", name=n))
        self.apply(raw, out, "proj_status", "status", _lower)
        return out

    def hr_tasks(self, raw):
        out, n = self.base(raw), "hr_db.tasks"
        for a, b in [("task_key", "task_id"), ("proj_key", "project_id"), ("summary", "title"),
                     ("assignee", "assignee_ref"), ("blocker_note", "blocker_note")]:
            self.copy(raw, out, a, b)
        for a in ("task_type", "priority", "status"):
            self.apply(raw, out, a, a, _lower)
        self.apply(raw, out, "created", "created_at", self.date_fn(raw, "created", "", dt=True, name=n))
        self.apply(raw, out, "due", "due_date", self.date_fn(raw, "due", "", name=n))
        self.apply(raw, out, "resolved", "completed_at", self.date_fn(raw, "resolved", "", dt=True, name=n))
        self.apply(raw, out, "est_hours", "estimated_hours", _float)
        out["blocker_category"] = pd.Series([None] * len(out), index=out.index, dtype=object)
        return out

    def timesheet(self, raw, ts):
        out, c = self.base(raw), ts.columns
        out["office"] = ts.office
        self.copy(raw, out, c["person"], "person_name")
        self.apply(raw, out, c["week"], "week_start", self.date_fn(raw, c["week"], "", name=f"timesheets.{ts.office.lower()}"))
        if "project" in c:
            self.copy(raw, out, c["project"], "project")
        vals = raw[c["task"]].tolist()
        self.apply_values(raw, out, c["task"], "task_id",
                          [(v, None) if v in self.task_keys else (None, None) for v in vals])
        self.apply_values(raw, out, c["task"], "activity",
                          [("task", "exact_task_key") if v in self.task_keys else _lower(v) for v in vals])
        self.apply(raw, out, c["hours"], "hours", _float)  # minutes stay minutes
        if "notes" in c:
            self.copy(raw, out, c["notes"], "notes")
        return out

    def crm_accounts(self, raw):
        out = self.base(raw)
        for a, b in [("AccountId", "customer_ref"), ("AccountName", "name"), ("Owner", "owner_name")]:
            self.copy(raw, out, a, b)
        self.apply(raw, out, "Segment", "segment", _lower)
        self.apply(raw, out, "Region", "region", _lower)
        self.apply(raw, out, "CreatedDate", "created_date", self.date_fn(raw, "CreatedDate", "", name="crm.accounts"))
        return out

    def v1_tickets(self, raw):
        out, n = self.base(raw), "helpdesk_v1.tickets"
        for a, b in [("id", "ticket_ref"), ("organization", "organization"), ("org_id", "org_ref"),
                     ("agent", "agent"), ("subject", "subject")]:
            self.copy(raw, out, a, b)
        self.apply(raw, out, "created", "created_at", self.date_fn(raw, "created", "", dt=True, name=n))  # local time kept
        self.apply(raw, out, "solved_at", "resolved_at", self.date_fn(raw, "solved_at", "", dt=True, name=n))
        for a, b in [("status", "status"), ("priority", "priority"), ("category", "category"),
                     ("product_area", "component"), ("channel", "channel")]:
            self.apply(raw, out, a, b, _lower)
        return out

    def v1_agents(self, raw):
        out = self.base(raw)
        for a in ("handle", "display_name", "email"):
            self.copy(raw, out, a, a)
        self.apply(raw, out, "active", "active", lambda v: (None, None) if v is None else (str(v).lower() == "true", None))
        return out

    def v2_tickets(self, raw):
        out = self.base(raw)
        for a, b in [("ticket_id", "ticket_ref"), ("legacy_id", "legacy_ref"), ("subject", "subject"),
                     ("account.id", "account_ref"), ("account.name", "account_name"), ("assignee.email", "assignee_email"),
                     ("assignee.name", "assignee_name"), ("tags", "tags")]:
            self.copy(raw, out, a, b)

        def epoch(v):  # TIMESTAMP column, values are epoch ms (UTC): a type cast, not a cleaning rule
            if v is None:
                return None, None
            try:
                return EPOCH + timedelta(milliseconds=int(str(v))), "epoch_ms_cast"
            except ValueError:
                return None, "unparseable_datetime"
        self.apply(raw, out, "created_at", "created_at", epoch)
        self.apply(raw, out, "resolved_at", "resolved_at", epoch)
        for a, b in [("status", "status"), ("priority", "priority"), ("type", "category"),
                     ("component", "component"), ("channel", "channel")]:
            self.apply(raw, out, a, b, _lower)
        return out

    def run(self, raw):
        self.task_keys = {k for k in raw["hr_db.tasks"]["task_key"] if k is not None}
        return super().run(raw)


# =====================================================================================
# matching off
# =====================================================================================
class NaiveMatcher(Matcher):
    """Exact-string-equality linking only (see module docstring)."""

    def dedupe_employees(self) -> dict[str, str]:
        emp = self.clean["hr_db.employees"]
        names = defaultdict(set)
        for r in emp.itertuples(index=False):
            if r.first_name and r.last_name:
                names[f"{r.first_name} {r.last_name}"].add(r.employee_ref)
                names[f"{r.last_name}, {r.first_name}"].add(r.employee_ref)
        self.exact_names = names
        return {e: e for e in emp.employee_ref}

    def _resolve_names(self, names, order, office) -> list:
        out = []
        for n in names:
            if n is None:
                out.append(None)
                continue
            ids = sorted(self.exact_names.get(n, ()))
            if len(ids) == 1:
                out.append(Result(ids[0], "exact_string", 1.0))
            else:
                out.append(Result(None, "ambiguous_same_name" if ids else "no_match", 0.0, ids))
        return out

    def _pick_by_dept(self, res, prior):
        return res

    def _agent(self, r, idx) -> Result:
        if r.email and r.email in self.email_to:
            return Result(self.email_to[r.email], "email", 1.0)
        return self._resolve_names([r.display_name], "first_last", None)[0] or Result(None, "empty", 0.0)

    def _timesheet_people(self, ts) -> None:
        name = f"timesheets.{ts.office.lower()}"
        df = self.clean[name].copy()
        results = self._resolve_names(df.person_name.tolist(), ts.name_order, ts.office)
        for p, rawv, res in zip(self.prov(df), self.rv(name, ts.columns["person"]), results):
            if rawv is not None and res is not None:
                self.link("employee", p, ts.columns["person"], rawv, res)
        df["employee_id"] = obj([r.canonical_id if r else None for r in results], df.index)
        df["employee_match"] = obj([r.method if r else "empty" for r in results], df.index)
        df["employee_confidence"] = [r.confidence if r else 0.0 for r in results]
        self.matched[name] = df

    def resolve_customers(self) -> None:
        crm = self.matched["crm.accounts"].copy()
        ids = set(crm.customer_ref)
        by_name = defaultdict(set)
        for r in crm.itertuples(index=False):
            by_name[r.name].add(r.customer_ref)
        crm["customer_id"] = obj(crm.customer_ref, crm.index)
        crm["duplicate_of"] = obj([None] * len(crm), crm.index)
        for p, ref in zip(self.prov(crm), crm.customer_ref):
            self.link("customer", p, "AccountId", ref, Result(ref, "crm_id", 1.0))
        self.matched["crm.accounts"] = crm

        v1 = self.matched["helpdesk_v1.tickets"]
        out = []
        for p, org, ref in zip(self.prov(v1), v1.organization, v1.org_ref):
            if ref is not None and ref in ids:
                res = Result(ref, "account_number", 1.0)
            else:
                hit = sorted(by_name.get(org, ()))
                res = Result(hit[0], "exact_company_name", 1.0) if len(hit) == 1 else \
                    Result(None, "ambiguous_company" if hit else "no_match", 0.0, hit)
            self.link("customer", p, "organization", org, res)
            out.append(res.canonical_id)
        v1["customer_id"] = obj(out, v1.index)

        v2 = self.matched["supporthub_v2.tickets"]
        out = []
        for p, ref, rawv in zip(self.prov(v2), v2.account_ref, self.rv("supporthub_v2.tickets", "account.id")):
            res = Result(ref, "account_number", 1.0) if ref in ids else Result(None, "unknown_account", 0.0)
            self.link("customer", p, "account.id", rawv, res)
            out.append(res.canonical_id)
        v2["customer_id"] = obj(out, v2.index)

    def resolve_tickets(self) -> None:
        v1, v2 = self.matched["helpdesk_v1.tickets"], self.matched["supporthub_v2.tickets"]
        v2["duplicate_of"] = obj([None] * len(v2), v2.index)
        v2["ticket_id"] = obj(v2.ticket_ref, v2.index)
        v2["ticket_match"] = obj(["ticket_id"] * len(v2), v2.index)
        for p, ref in zip(self.prov(v2), v2.ticket_ref):
            self.link("ticket", p, "ticket_id", ref, Result(ref, "ticket_id", 1.0))
        v1["ticket_id"] = obj(v1.ticket_ref, v1.index)
        v1["migrated_to"] = obj([None] * len(v1), v1.index)
        for p, ref in zip(self.prov(v1), v1.ticket_ref):
            self.link("ticket", p, "id", ref, Result(ref, "ticket_id", 1.0))

    def dedupe_time_entries(self) -> None:
        for ts in self.cfg.timesheets:
            df = self.matched[f"timesheets.{ts.office.lower()}"]
            df["duplicate_of"] = obj([None] * len(df), df.index)


# =====================================================================================
# database load
# =====================================================================================
class NaiveUnifier(Unifier):
    """Reject rows the contract DDL would refuse (NULL in a NOT NULL column, repeated primary key)."""

    def check_keys(self) -> None:
        for table, cols in schema.TABLES.items():
            df = self.tables[table]
            bad = pd.Series(False, index=df.index)
            why = pd.Series(None, index=df.index, dtype=object)
            for c, typ in cols:
                if "NOT NULL" in typ or "PRIMARY KEY" in typ:
                    miss = df[c].isna() & ~bad
                    why[miss] = f"NULL in NOT NULL column {c} (rejected by database load)"
                    bad |= miss
            pk = [c for c, typ in cols if "PRIMARY KEY" in typ]
            if pk:
                dup = df[pk[0]].duplicated() & ~bad
                why[dup] = f"repeated {pk[0]} (rejected by database load; first row kept)"
                bad |= dup
            for (s, t, r), w in zip(df.loc[bad, PROV].itertuples(index=False, name=None), why[bad]):
                self.dropped.append({"table": table, "source_table": t, "source_row_id": r, "reason": w})
            self.tables[table] = df[~bad].reset_index(drop=True)
        super().check_keys()


def classes(ablate: str | None):
    """-> (Cleaner, Matcher, Unifier) classes for an ablation setting."""
    if ablate is None:
        return Cleaner, Matcher, Unifier
    if ablate not in ABLATIONS:
        raise ValueError(f"ablate must be one of {ABLATIONS} or None, not {ablate!r}")
    return (NaiveCleaner if ablate in ("cleaning", "both") else Cleaner,
            NaiveMatcher if ablate in ("matching", "both") else Matcher,
            NaiveUnifier)
