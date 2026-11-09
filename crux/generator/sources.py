"""Render the messy source systems (layer 3) from the truth, and record the answer key for them.

Every record written here is tracked:
- entity mentions  -> ground_truth/entity_truth.csv   (which real person/customer/task/ticket a raw value refers to)
- corruptions      -> ground_truth/corruption_log.csv (every piece of random mess, with the clean value)
- provenance       -> _source/_source_table/_source_row_id columns of the truth tables
"""
from __future__ import annotations

import json
import sqlite3
from collections import defaultdict
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import yaml

from .text import company_variant, render_name, strip_accents, typo
from .world import World, choice, missing, stage_rng

HR_DDL = """
CREATE TABLE departments (dept_code TEXT PRIMARY KEY, dept_name TEXT);
CREATE TABLE teams (team_code TEXT PRIMARY KEY, team_name TEXT, dept_code TEXT, lead_emp_no TEXT);
CREATE TABLE employees (
    emp_no TEXT PRIMARY KEY, first_name TEXT, last_name TEXT, preferred_name TEXT, work_email TEXT,
    dept_code TEXT, team_code TEXT, job_title TEXT, office TEXT, mgr_emp_no TEXT,
    hire_date TEXT, term_date TEXT, emp_status TEXT);
CREATE TABLE projects (
    proj_key TEXT PRIMARY KEY, proj_name TEXT, codename TEXT, dept_code TEXT, owner_emp_no TEXT,
    start_date TEXT, target_end_date TEXT, proj_status TEXT);
CREATE TABLE tasks (
    task_key TEXT PRIMARY KEY, proj_key TEXT, summary TEXT, task_type TEXT, priority TEXT, status TEXT,
    assignee TEXT, created TEXT, due TEXT, resolved TEXT, est_hours NUMERIC, blocker_note TEXT);
"""

NOTE_SNIPPETS = ["", "", "", "", "", "", "pairing", "sprint planning", "client call", "follow-up", "code review", "on-call"]


def _s(x) -> str:
    return "" if missing(x) else str(x)


def _iso(d) -> str | None:
    if missing(d):
        return None
    return pd.Timestamp(d).strftime("%Y-%m-%d %H:%M:%S") if isinstance(d, (datetime, pd.Timestamp)) else d.isoformat()


def _id_variant(eid: str, rng: np.random.Generator) -> str:
    num = int(eid[1:])
    return choice(rng, [str(num), f"EMP-{num:04d}", eid.lower(), f"E-{num:04d}", f"E{num}"])


def _task_ref_variant(task_id: str, rng: np.random.Generator) -> str:
    key, num = task_id.split("-")
    n = int(num)
    return choice(rng, [f"{key}-{n}", f"{key.lower()}-{num}", f"{key} {num}", f"{key}{num}", f"{key.lower()} {n}"])


class SourceWriter:
    def __init__(self, world: World, out_dir: Path):
        self.w, self.cfg = world, world.cfg
        self.root = out_dir / "sources"
        self.rng = stage_rng(world.seed, "sources")
        self.noise = self.cfg.noise
        self._mentions: list[tuple] = []
        self._corruptions: list[tuple] = []
        self._prov: dict[str, list[dict]] = defaultdict(list)
        merged = world.employees.merge(world.people, on="employee_id")
        merged = merged.astype(object).where(merged.notna(), None)  # NaN -> None (pandas 3 stores missing str as NaN)
        self.emp = {r.employee_id: r for r in merged.itertuples(index=False)}
        self.dup_emp: dict[str, str] = {}
        self.dup_cust: dict[str, tuple[str, str]] = {}
        collisions = world.facts["name_collisions"]["pairs"]
        self.collision_ids = {i for p in collisions for i in p["employee_ids"]}

    # ---------------------------------------------------------------- tracking
    def hit(self, rate_name: str) -> bool:
        return self.rng.random() < self.noise.rate(rate_name)

    def uses_nick(self, p, base: float) -> bool:
        """People who go by a nickname write it some of the time; scaled by noise level (0 = never)."""
        return bool(p.nickname and p.uses_nickname and self.rng.random() < min(1.0, base * self.noise.level))

    def corrupt(self, source, table, row_id, field, kind, clean, dirty) -> None:
        self._corruptions.append((source, table, str(row_id), field, kind, _s(clean), _s(dirty)))

    def mention(self, etype, true_id, source, table, row_id, field, raw) -> None:
        if not missing(true_id):
            self._mentions.append((etype, true_id, source, table, str(row_id), field, _s(raw)))

    def prov(self, table: str, key: dict, source: str, src_table: str, row_id) -> None:
        self._prov[table].append({**key, "_source": source, "_source_table": src_table, "_source_row_id": str(row_id)})

    def entity_truth(self) -> pd.DataFrame:
        return pd.DataFrame(self._mentions, columns=["entity_type", "true_id", "source", "source_table",
                                                     "source_row_id", "field", "raw_value"])

    def corruption_log(self) -> pd.DataFrame:
        return pd.DataFrame(self._corruptions, columns=["source", "source_table", "source_row_id", "field",
                                                        "kind", "clean_value", "dirty_value"])

    def provenance(self) -> dict[str, pd.DataFrame]:
        out = {}
        for table, rows in self._prov.items():
            df = pd.DataFrame(rows)
            key = [c for c in df.columns if not c.startswith("_")]
            out[table] = df.drop_duplicates(subset=key, keep="first")
        return out

    def write_all(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        self.write_hr()
        self.write_timesheets()
        self.write_crm()
        self.write_tickets()
        self.write_handbook()
        self.write_readme()

    # ------------------------------------------------------------------ HR DB
    def write_hr(self) -> None:
        w, cfg, rng, L = self.w, self.cfg, self.rng, self.cfg.labels
        src, path = "hr_db", self.root / "hr_projects.db"
        if path.exists():
            path.unlink()
        con = sqlite3.connect(path)
        con.executescript(HR_DDL)

        def fmt_date(d, legacy: bool, with_time: bool = False):
            if missing(d):
                return None
            if not legacy:
                return _iso(d)
            return pd.Timestamp(d).strftime("%m/%d/%Y %H:%M" if with_time else choice(rng, ["%m/%d/%Y", "%d-%b-%Y"]))

        for d in w.departments.itertuples():
            con.execute("INSERT INTO departments VALUES (?,?)", (d.department_id, d.name))
            self.prov("departments", {"department_id": d.department_id}, src, "departments", d.department_id)
        for t in w.teams.itertuples():
            con.execute("INSERT INTO teams VALUES (?,?,?,?)", (t.team_id, t.name, t.department_id, t.manager_id))
            self.prov("teams", {"team_id": t.team_id}, src, "teams", t.team_id)
            self.mention("employee", t.manager_id, src, "teams", t.team_id, "lead_emp_no", t.manager_id)

        for e in w.employees.itertuples():
            p = self.emp[e.employee_id]
            legacy = self.hit("hr_legacy_row_format")
            hire, term = fmt_date(e.hire_date, legacy), fmt_date(e.termination_date, legacy)
            if legacy:
                self.corrupt(src, "employees", e.employee_id, "hire_date", "date_format", _iso(e.hire_date), hire)
            con.execute("INSERT INTO employees VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)", (
                e.employee_id, e.first_name, e.last_name, p.nickname if p.uses_nickname else None, e.email,
                e.department_id, e.team_id, e.title, e.office, None if missing(e.manager_id) else e.manager_id,
                hire, term, "A" if e.is_active else "T"))
            self.prov("employees", {"employee_id": e.employee_id}, src, "employees", e.employee_id)
            self.mention("employee", e.employee_id, src, "employees", e.employee_id, "emp_no", e.employee_id)
            if not missing(e.manager_id):
                self.mention("employee", e.manager_id, src, "employees", e.employee_id, "mgr_emp_no", e.manager_id)

        # duplicate person records (double data entry); the canonical ID is the lower one
        cand = [e for e in w.employees.itertuples()
                if self.emp[e.employee_id].role == "ic" and e.is_active and e.employee_id not in self.collision_ids]
        n_dup = int(round(len(w.employees) * self.noise.rate("hr_duplicate_employee")))
        next_no = len(w.employees) + 1
        for i in rng.choice(len(cand), size=min(n_dup, len(cand)), replace=False):
            e = cand[int(i)]
            p = self.emp[e.employee_id]
            dup_no = f"E{next_no:04d}"
            next_no += 1
            first, last, r = e.first_name, e.last_name, rng.random()
            if p.nickname and r < 0.5:
                first = p.nickname
            elif r < 0.75:
                last = typo(last, rng)
            elif r < 0.9:
                first = typo(first, rng)
            hire = e.hire_date + timedelta(days=int(rng.integers(0, 30)))
            con.execute("INSERT INTO employees VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)", (
                dup_no, first, last, None, e.email if rng.random() < 0.5 else None, e.department_id, e.team_id,
                e.title, e.office, e.manager_id, _iso(hire), None, "A"))
            self.dup_emp[e.employee_id] = dup_no
            self.mention("employee", e.employee_id, src, "employees", dup_no, "emp_no", dup_no)
            self.corrupt(src, "employees", dup_no, "*", "duplicate_record", e.employee_id, dup_no)

        for pr in w.projects.itertuples():
            con.execute("INSERT INTO projects VALUES (?,?,?,?,?,?,?,?)", (
                pr.project_id, pr.name, pr.codename, pr.department_id, pr.owner_id, _iso(pr.start_date),
                _iso(pr.target_end_date), L.project_status[pr.status].primary))
            self.prov("projects", {"project_id": pr.project_id}, src, "projects", pr.project_id)
            self.mention("employee", pr.owner_id, src, "projects", pr.project_id, "owner_emp_no", pr.owner_id)

        vendors = cfg.planted.vendors
        notes = {c.code: c.note_variants for c in cfg.blocker_causes}
        for t in w.tasks.itertuples():
            legacy = self.hit("hr_legacy_row_format")
            raw = t.assignee_id
            if t.assignee_id in self.dup_emp and rng.random() < 0.3:
                raw = self.dup_emp[t.assignee_id]
            if self.hit("hr_assignee_id_format"):
                new = _id_variant(raw, rng)
                self.corrupt(src, "tasks", t.task_id, "assignee", "id_format", raw, new)
                raw = new
            self.mention("employee", t.assignee_id, src, "tasks", t.task_id, "assignee", raw)
            self.mention("task", t.task_id, src, "tasks", t.task_id, "task_key", t.task_id)
            status = L.task_status[t.status]
            prio = L.task_priority[t.priority]
            status_lbl = choice(rng, status.legacy) if legacy and status.legacy else status.primary
            prio_lbl = choice(rng, prio.legacy) if legacy and prio.legacy else prio.primary
            created = fmt_date(t.created_at, legacy, with_time=True)
            due = None if missing(t.due_date) else (pd.Timestamp(t.due_date).strftime("%m/%d/%Y") if legacy else _iso(t.due_date))
            resolved = fmt_date(t.completed_at, legacy, with_time=True)
            est = None if missing(t.estimated_hours) else float(t.estimated_hours)
            est_raw = est
            if legacy and est is not None:
                est_raw = f"{est / 8:g}d" if est % 8 == 0 else f"{est:g}h"
            if legacy:
                for field, clean, dirty in [("status", status.primary, status_lbl), ("priority", prio.primary, prio_lbl),
                                            ("created", _iso(t.created_at), created), ("est_hours", est, est_raw)]:
                    if _s(clean) != _s(dirty):
                        self.corrupt(src, "tasks", t.task_id, field, "legacy_format", clean, dirty)
            note = None
            if not missing(t.blocker_category):
                vendor = vendors[0] if t.project_id == cfg.planted.late_project else choice(rng, vendors)
                note = choice(rng, notes[t.blocker_category]).format(vendor=vendor)
            con.execute("INSERT INTO tasks VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", (
                t.task_id, t.project_id, t.title, t.task_type, prio_lbl, status_lbl, raw, created, due, resolved,
                est_raw, note))
            self.prov("tasks", {"task_id": t.task_id}, src, "tasks", t.task_id)
        con.commit()
        con.close()

    # -------------------------------------------------------------- timesheets
    def write_timesheets(self) -> None:
        w, cfg, rng = self.w, self.cfg, self.rng
        src = "timesheets"
        act_codes = {a.code: a.timesheet_codes for a in cfg.activities}
        codename = dict(zip(w.projects.project_id, w.projects.codename))
        te = w.time_entries.merge(w.employees[["employee_id", "office", "last_name", "first_name"]], on="employee_id")
        months = pd.period_range(cfg.period.start, cfg.as_of, freq="M")
        for office in cfg.offices:
            lay = office.timesheet
            cols = lay.columns
            sub = te[te.office == office.name]
            accent_rate = min(0.95, lay.strips_accents * self.noise.level)
            for m in months:
                m_start, m_end = m.start_time.date(), m.end_time.date()
                # an export for a month contains every week that overlaps the month
                rows = sub[(sub.week_start <= m_end) & (sub.week_start.map(lambda d: d + timedelta(days=4)) >= m_start)]
                rows = rows.sort_values(["week_start", "last_name", "first_name", "employee_id", "activity", "task_id"],
                                        na_position="first")
                rel = f"timesheets/{office.name.lower()}/{m.strftime('%Y-%m')}_{lay.file_suffix}.{lay.file_format}"
                out_rows = []
                for r in rows.itertuples(index=False):
                    p = self.emp[r.employee_id]
                    rec, mentions = self._render_timesheet_row(r, p, lay, accent_rate, act_codes, codename, rel, len(out_rows) + 1)
                    out_rows.append(rec)
                    if self.hit("ts_duplicate_row"):
                        self._render_timesheet_mentions(r, mentions, rel, len(out_rows) + 1)
                        self.corrupt(src, rel, len(out_rows) + 1, "*", "duplicate_row", len(out_rows), len(out_rows) + 1)
                        out_rows.append(dict(rec))
                df = pd.DataFrame(out_rows, columns=[cols[k] for k in ("person", "week", "project", "task", "hours", "notes") if k in cols])
                path = self.root / rel
                path.parent.mkdir(parents=True, exist_ok=True)
                if lay.file_format == "xlsx":
                    with pd.ExcelWriter(path, engine="openpyxl", date_format="MM/DD/YYYY") as xw:
                        df.to_excel(xw, index=False, sheet_name="Timesheet")
                else:
                    df.to_csv(path, index=False)

    def _render_timesheet_row(self, r, p, lay, accent_rate, act_codes, codename, rel, row_no):
        rng, src, cols = self.rng, "timesheets", lay.columns
        first, last = p.first_name, p.last_name
        if self.uses_nick(p, 0.85) or (p.nickname and self.hit("ts_nickname_occasional")):
            first = p.nickname
        name = render_name(first, last, lay.name_style)
        clean = render_name(p.first_name, p.last_name, lay.name_style)
        if rng.random() < accent_rate and strip_accents(name) != name:
            name = strip_accents(name)
        if self.hit("ts_typo"):
            if rng.random() < 0.5:
                first = typo(first, rng)
            else:
                last = typo(last, rng)
            name = render_name(first, last, lay.name_style)
        if self.hit("ts_case"):
            name = name.upper() if rng.random() < 0.6 else name.lower()
        if name != clean:
            self.corrupt(src, rel, row_no, "person", "name_variant", clean, name)

        week = r.week_start
        if lay.date_format == "excel":
            week_val = week
            if self.hit("ts_text_date"):
                week_val = week.strftime("%m/%d/%Y")
                self.corrupt(src, rel, row_no, "week", "text_date", week.isoformat(), week_val)
        else:
            week_val = week.strftime(lay.date_format)

        if r.activity == "task":
            task_val = r.task_id
            if self.hit("ts_task_ref_format"):
                task_val = _task_ref_variant(r.task_id, rng)
                self.corrupt(src, rel, row_no, "task", "id_format", r.task_id, task_val)
            project_val = codename[r.task_id.split("-")[0]]
        else:
            task_val, project_val = choice(rng, act_codes[r.activity]), "Internal"
        hours = int(round(r.hours * 60)) if lay.hours_unit == "minutes" else r.hours
        rec = {cols["person"]: name, cols["week"]: week_val, cols["task"]: task_val, cols["hours"]: hours}
        if "project" in cols:
            rec[cols["project"]] = project_val
        if "notes" in cols:
            rec[cols["notes"]] = choice(rng, NOTE_SNIPPETS)
        mentions = {"person": name, "task": task_val}
        self._render_timesheet_mentions(r, mentions, rel, row_no)
        key = {"employee_id": r.employee_id, "week_start": r.week_start,
               "task_id": None if missing(r.task_id) else r.task_id, "activity": r.activity}
        self.prov("time_entries", key, src, rel, row_no)
        return rec, mentions

    def _render_timesheet_mentions(self, r, mentions, rel, row_no) -> None:
        self.mention("employee", r.employee_id, "timesheets", rel, row_no, "person", mentions["person"])
        if r.activity == "task":
            self.mention("task", r.task_id, "timesheets", rel, row_no, "task", mentions["task"])

    # --------------------------------------------------------------------- CRM
    def write_crm(self) -> None:
        w, cfg, rng, L = self.w, self.cfg, self.rng, self.cfg.labels
        src, rel = "crm", "crm/accounts.json"

        def label(group, value):
            if missing(value):
                return None
            lv = group[value]
            return choice(rng, lv.legacy) if lv.legacy and self.hit("crm_label_variant") else lv.primary

        def owner_name(eid):
            p = self.emp[eid]
            return f"{p.nickname if self.uses_nick(p, 0.7) else p.first_name} {p.last_name}"

        records = []
        for c in w.customers.itertuples():
            owner = owner_name(c.account_manager_id)
            records.append({"attributes": {"type": "Account"}, "AccountId": c.customer_id, "AccountName": c.name,
                            "Segment": label(L.segment, c.segment), "Region": label(L.region, c.region),
                            "Owner": owner, "CreatedDate": c.created_date.isoformat()})
            self.prov("customers", {"customer_id": c.customer_id}, src, rel, c.customer_id)
            self.mention("customer", c.customer_id, src, rel, c.customer_id, "AccountId", c.customer_id)
            self.mention("employee", c.account_manager_id, src, rel, c.customer_id, "Owner", owner)

        old = [c for c in w.customers.itertuples() if c.created_date < cfg.period.start]
        n_dup = int(round(len(w.customers) * self.noise.rate("crm_duplicate_account")))
        next_no = len(w.customers) + 1
        for i in rng.choice(len(old), size=min(n_dup, len(old)), replace=False):
            c = old[int(i)]
            dup_id, dup_name = f"C{next_no:04d}", company_variant(c.name, rng)
            next_no += 1
            created = min(c.created_date + timedelta(days=int(rng.integers(30, 900))), cfg.as_of - timedelta(days=30))
            owner = owner_name(c.account_manager_id)
            records.append({"attributes": {"type": "Account"}, "AccountId": dup_id, "AccountName": dup_name,
                            "Segment": label(L.segment, c.segment),
                            "Region": label(L.region, c.region) if rng.random() < 0.6 else None,
                            "Owner": owner, "CreatedDate": created.isoformat()})
            self.dup_cust[c.customer_id] = (dup_id, dup_name)
            self.mention("customer", c.customer_id, src, rel, dup_id, "AccountId", dup_id)
            self.mention("employee", c.account_manager_id, src, rel, dup_id, "Owner", owner)
            self.corrupt(src, rel, dup_id, "*", "duplicate_record", c.customer_id, dup_id)
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"totalSize": len(records), "done": True, "records": records}, indent=1,
                                   ensure_ascii=False), encoding="utf-8")

    # ----------------------------------------------------------------- tickets
    def write_tickets(self) -> None:
        w, cfg, rng, L, tk = self.w, self.cfg, self.rng, self.cfg.labels, self.cfg.ticketing
        tz = ZoneInfo(tk.v1_timezone)
        cats = {c.code: c for c in cfg.ticket_categories}
        comps = {c.code: c for c in cfg.components}
        names = dict(zip(w.customers.customer_id, w.customers.name))
        t = w.tickets.merge(w.ticket_latent, on="ticket_id")
        migration = pd.Timestamp(tk.migration_date)

        def local(ts) -> str | None:
            return None if missing(ts) else pd.Timestamp(ts).tz_localize("UTC").tz_convert(tz).strftime("%Y-%m-%d %H:%M:%S")

        def epoch_ms(ts) -> int | None:
            return None if missing(ts) else int(pd.Timestamp(ts).tz_localize("UTC").timestamp() * 1000)

        def account(cid):
            if cid in self.dup_cust and self.hit("crm_duplicate_ref"):
                return self.dup_cust[cid]
            return cid, names[cid]

        # ---- old help desk: one export at the migration date
        v1_src, v1_rel, ag_rel = "helpdesk_v1", "tickets/helpdesk_v1/tickets_export.json", "tickets/helpdesk_v1/agents.json"
        v1 = t[t.created_at < migration].sort_values("created_at")
        handles, used, agents = {}, set(), []
        for eid in sorted(set(v1.assignee_id.dropna())):
            p = self.emp[eid]
            base = (strip_accents(p.first_name)[:1] + strip_accents(p.last_name)).lower().replace(" ", "").replace("'", "")
            h, i = base, 2
            while h in used:
                h, i = f"{base}{i}", i + 1
            used.add(h)
            handles[eid] = h
            first = p.nickname if self.uses_nick(p, 1.0) else p.first_name
            agents.append({"handle": h, "display_name": f"{first} {p.last_name[:1]}.",
                           "email": p.email if rng.random() < 0.6 else None, "active": bool(p.is_active)})
            self.mention("employee", eid, v1_src, ag_rel, h, "handle", h)
        v1_records = []
        for r in v1.itertuples(index=False):
            acct_id, acct_name = account(r.customer_id)
            org = acct_name
            if self.hit("ticket_customer_name_variant"):
                org = company_variant(acct_name, rng)
                self.corrupt(v1_src, v1_rel, r.ticket_id, "organization", "name_variant", acct_name, org)
            org_id = str(int(acct_id[1:]))
            if self.hit("ticket_missing_org_id"):
                self.corrupt(v1_src, v1_rel, r.ticket_id, "org_id", "dropped_id", org_id, None)
                org_id = None
            agent = None
            if not missing(r.assignee_id):
                p = self.emp[r.assignee_id]
                if rng.random() < self.noise.agent_display_name:
                    first = p.nickname if self.uses_nick(p, 0.7) else p.first_name
                    agent = f"{first} {p.last_name}"
                    if first != p.first_name:
                        self.corrupt(v1_src, v1_rel, r.ticket_id, "agent", "name_variant", f"{p.first_name} {p.last_name}", agent)
                else:
                    agent = handles[r.assignee_id]
                self.mention("employee", r.assignee_id, v1_src, v1_rel, r.ticket_id, "agent", agent)
            self.mention("customer", r.customer_id, v1_src, v1_rel, r.ticket_id, "organization", org)
            self.mention("ticket", r.ticket_id, v1_src, v1_rel, r.ticket_id, "id", r.ticket_id)
            v1_records.append({
                "id": r.ticket_id, "created": local(r.created_at),
                "solved_at": None if r.migrated else local(r.resolved_at),
                "organization": org, "org_id": org_id, "agent": agent,
                "status": L.ticket_status[r.v1_status].v1, "priority": L.ticket_priority[r.priority].v1,
                "category": cats[r.category].v1_label,
                "product_area": None if missing(r.component) else comps[r.component].name,
                "channel": L.ticket_channel[r.channel].v1, "subject": r.subject,
            })
            if not r.migrated:
                self.prov("tickets", {"ticket_id": r.ticket_id}, v1_src, v1_rel, r.ticket_id)
        for rel, payload in [(v1_rel, v1_records), (ag_rel, agents)]:
            path = self.root / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(payload, indent=1, ensure_ascii=False), encoding="utf-8")

        # ---- new help desk: full export at the as-of date, paginated
        v2_src = "supporthub_v2"
        v2 = t[t.v2_id.notna()].copy()
        v2["_n"] = v2.v2_id.str[4:].astype(int)
        v2 = v2.sort_values("_n")
        extra_tags = ["vip", "renewal", "onboarding", "sla-breach", "escalated"]
        recs = []
        for r in v2.itertuples(index=False):
            acct_id, acct_name = account(r.customer_id)
            legacy = r.ticket_id if r.migrated else None
            dropped = bool(legacy) and self.hit("ticket_missing_legacy_id")
            if dropped:
                legacy = None
            tags = [cats[r.category].v2_type] + ([r.component] if not missing(r.component) else [])
            if rng.random() < 0.15:
                tags.append(choice(rng, extra_tags))
            assignee = None
            if not missing(r.assignee_id):
                p = self.emp[r.assignee_id]
                assignee = {"email": p.email, "name": f"{p.first_name} {p.last_name}"}
            recs.append((r, dropped, {
                "ticket_id": r.v2_id, "legacy_id": legacy, "created_at": epoch_ms(r.created_at),
                "resolved_at": epoch_ms(r.resolved_at), "status": L.ticket_status[r.status].v2,
                "priority": L.ticket_priority[r.priority].v2, "type": cats[r.category].v2_type,
                "component": None if missing(r.component) else comps[r.component].codename,
                "tags": tags, "channel": L.ticket_channel[r.channel].v2, "subject": r.subject,
                "account": {"id": acct_id, "name": acct_name}, "assignee": assignee,
            }))
        size = tk.v2_page_size
        overlap = int(round(size * self.noise.rate("ticket_page_overlap")))
        pages, i = [], 0
        while i < len(recs):
            start = max(0, i - overlap) if pages else 0  # flaky pagination repeats the tail of the previous page
            pages.append((start, recs[start:i + size]))
            i += size
        for n, (start, page) in enumerate(pages, 1):
            rel = f"tickets/supporthub_v2/page_{n:03d}.json"
            for j, (r, dropped, rec) in enumerate(page):
                first_time = start + j >= (n - 1) * size
                if not first_time:
                    self.corrupt(v2_src, rel, rec["ticket_id"], "*", "duplicate_row", None, rec["ticket_id"])
                else:
                    self.prov("tickets", {"ticket_id": r.ticket_id}, v2_src, rel, r.v2_id)
                    if dropped:
                        self.corrupt(v2_src, rel, r.v2_id, "legacy_id", "dropped_id", r.ticket_id, None)
                self.mention("ticket", r.ticket_id, v2_src, rel, r.v2_id, "ticket_id", r.v2_id)
                self.mention("customer", r.customer_id, v2_src, rel, r.v2_id, "account.id", rec["account"]["id"])
                if rec["assignee"]:
                    self.mention("employee", r.assignee_id, v2_src, rel, r.v2_id, "assignee.email", rec["assignee"]["email"])
            payload = {"export": cfg.ticketing.v2_tool, "version": 2, "exported_at": f"{cfg.as_of.isoformat()}T23:59:59Z",
                       "page": n, "total_pages": len(pages), "results": [rec for _, _, rec in page]}
            path = self.root / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(payload, indent=1, ensure_ascii=False), encoding="utf-8")

    # ---------------------------------------------------------------- handbook
    def write_handbook(self) -> None:
        cfg, L = self.cfg, self.cfg.labels
        handbook = {
            "note": "Internal wiki summary given to the data team. Official vocabulary only; it is not exhaustive.",
            "company": {"name": cfg.company.name, "description": cfg.company.description},
            "data_snapshot_date": cfg.as_of.isoformat(),
            "departments": [{"id": d.id, "name": d.name,
                             "teams": [{"id": t.id, "name": t.name, "nickname": t.nickname} for t in d.teams]}
                            for d in cfg.departments],
            "projects": [{"key": p.key, "name": p.name, "codename": p.codename, "status": p.status} for p in cfg.projects],
            "product_components": [{"code": c.code, "name": c.name, "codename": c.codename} for c in cfg.components],
            "ticket_categories": [{"code": c.code, "label": c.label, f"{cfg.ticketing.v1_tool} category": c.v1_label,
                                   f"{cfg.ticketing.v2_tool} type": c.v2_type} for c in cfg.ticket_categories],
            "task_types": [t.code for t in cfg.task_types],
            "blocker_categories": [{"code": c.code, "label": c.label} for c in cfg.blocker_causes],
            "timesheet_activities": ["task"] + [a.code for a in cfg.activities],
            "status_meanings": {
                "tasks (HR & projects DB)": {k: v.primary for k, v in L.task_status.items()},
                "task priority": {k: v.primary for k, v in L.task_priority.items()},
                "projects": {k: v.primary for k, v in L.project_status.items()},
                f"tickets ({cfg.ticketing.v1_tool})": {k: v.v1 for k, v in L.ticket_status.items()},
                f"tickets ({cfg.ticketing.v2_tool})": {k: v.v2 for k, v in L.ticket_status.items()},
                "ticket priority": {k: {"old": v.v1, "new": v.v2} for k, v in L.ticket_priority.items()},
                "customer segment": {k: v.primary for k, v in L.segment.items()},
                "customer region": {k: v.primary for k, v in L.region.items()},
            },
        }
        path = self.root / "docs" / "org_handbook.yaml"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(yaml.safe_dump(handbook, sort_keys=False, allow_unicode=True), encoding="utf-8")

    def write_readme(self) -> None:
        cfg, tk = self.cfg, self.cfg.ticketing
        ts = "\n".join(
            f"- `timesheets/{o.name.lower()}/YYYY-MM_{o.timesheet.file_suffix}.{o.timesheet.file_format}` - "
            f"{o.name} office, exported monthly from {o.timesheet.tool}. Hours unit: {o.timesheet.hours_unit}. "
            f"Each monthly export includes every week that overlaps the month."
            for o in cfg.offices)
        text = f"""# Source systems - {cfg.company.name}

What the IT team told us when they handed over the exports (snapshot date {cfg.as_of.isoformat()}).

## HR & projects database
- `hr_projects.db` - SQLite copy of the HR and project-tracking system.
  Tables: departments, teams, employees, projects, tasks. Timestamps are UTC. Some older rows were
  migrated from a previous system.

## Time tracking
{ts}
- People are identified by name only (the time-tracking tools are not connected to HR).

## Customer support
- `tickets/helpdesk_v1/` - the old help desk, {tk.v1_tool}. Exported once on {tk.migration_date.isoformat()}, the day
  we switched tools. Timestamps are local time ({tk.v1_timezone}). `agents.json` lists help desk users.
  `org_id` is the CRM account number (without the C prefix) when the agent filled it in.
- `tickets/supporthub_v2/page_*.json` - the new help desk, {tk.v2_tool}, full export via its API (paginated).
  Timestamps are Unix epoch milliseconds (UTC). Tickets that were still open at the switch were migrated
  and carry `legacy_id` when the migration script recorded it.

## CRM
- `crm/accounts.json` - customer accounts exported from the CRM.

## Company vocabulary
- `docs/org_handbook.yaml` - team nicknames, project codenames, product component codenames and what each
  system's status labels mean.
"""
        (self.root / "README.md").write_text(text, encoding="utf-8")
