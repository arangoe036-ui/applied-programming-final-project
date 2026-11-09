"""Simulate the hidden world, then derive the observed truth tables.

Layer 1 (latent): every hidden variable - who is overloaded, the true cause of each
delay, which tickets belong to a recurring-issue cluster.
Layer 2 (truth): what a perfect pipeline could recover - the canonical tables, with
never-recorded values left NULL. Messy sources (layer 3) are rendered in sources.py.
"""
from __future__ import annotations

import zlib
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta

import numpy as np
import pandas as pd
from faker import Faker

from .config import CompanyConfig, Project
from .text import ascii_slug, nickname_for, strip_accents

DAY = timedelta(days=1)


def stage_rng(seed: int, stage: str) -> np.random.Generator:
    """Independent, reproducible random stream per generation stage."""
    return np.random.default_rng([seed, zlib.crc32(stage.encode())])


def allocate(total: int, weights: list[float]) -> list[int]:
    """Split `total` into integer parts proportional to `weights` (largest remainder)."""
    w = np.asarray(weights, dtype=float)
    raw = w / w.sum() * total
    base = np.floor(raw).astype(int)
    for i in np.argsort(-(raw - base))[: total - base.sum()]:
        base[i] += 1
    return base.tolist()


def choice(rng: np.random.Generator, items: list, weights=None):
    if weights is None:
        return items[int(rng.integers(len(items)))]
    p = np.asarray(weights, dtype=float)
    return items[int(rng.choice(len(items), p=p / p.sum()))]


def quarter(h: float) -> float:
    return round(h * 4) / 4


def missing(x) -> bool:
    """True for None / NaN / NaT (pandas may store a missing date any of these ways)."""
    return x is None or x is pd.NaT or (isinstance(x, float) and x != x)


@dataclass
class World:
    cfg: CompanyConfig
    seed: int
    departments: pd.DataFrame
    teams: pd.DataFrame
    employees: pd.DataFrame
    projects: pd.DataFrame
    tasks: pd.DataFrame
    time_entries: pd.DataFrame
    customers: pd.DataFrame
    tickets: pd.DataFrame
    people: pd.DataFrame          # latent person attributes
    task_latent: pd.DataFrame
    customer_latent: pd.DataFrame
    ticket_latent: pd.DataFrame
    facts: dict = field(default_factory=dict)


# --------------------------------------------------------------------------- org


class _Fakers:
    def __init__(self, seed: int):
        self.seed, self._f = seed, {}

    def __call__(self, locale: str) -> Faker:
        if locale not in self._f:
            f = Faker(locale)
            f.seed_instance(self.seed * 7919 + zlib.crc32(locale.encode()))
            self._f[locale] = f
        return self._f[locale]


def _build_org(cfg: CompanyConfig, seed: int, fakers: _Fakers):
    rng = stage_rng(seed, "org")
    start, as_of, dyn, pl = cfg.period.start, cfg.as_of, cfg.dynamics, cfg.planted
    office_w = [o.share for o in cfg.offices]
    used: set[tuple[str, str]] = set()
    people: list[dict] = []
    team_mgr: dict[str, int] = {}
    dept_head: dict[str, int] = {}

    def new_name(locale: str) -> tuple[str, str]:
        f = fakers(locale)
        for _ in range(200):
            first, last = f.first_name(), f.last_name()
            key = (strip_accents(first).lower(), strip_accents(last).lower())
            if key not in used:
                used.add(key)
                return first, last
        raise RuntimeError("could not find a unique name")

    for dept, n in zip(cfg.departments, allocate(cfg.size.employees, [d.share for d in cfg.departments])):
        n = max(n, len(dept.teams))
        first_person = True
        for team, tn in zip(dept.teams, allocate(n, [t.weight for t in dept.teams])):
            ic_i = 0
            for k in range(max(tn, 1)):
                if first_person:
                    role, title, first_person = "head", dept.head_title, False
                    dept_head[dept.id] = team_mgr[team.id] = len(people)
                elif k == 0:
                    role, title = "manager", team.manager_title
                    team_mgr[team.id] = len(people)
                else:
                    role = "ic"
                    title = team.titles[ic_i % len(team.titles)] if team.cycle_titles else choice(rng, team.titles)
                    ic_i += 1
                office = choice(rng, cfg.offices, office_w)
                locale = choice(rng, office.name_locales)
                first, last = new_name(locale)
                if role == "ic" and rng.random() < dyn.new_hire_rate:
                    hire = start + timedelta(days=int(rng.integers(0, 300)))
                elif role == "ic":
                    hire = start - timedelta(days=int(min(rng.exponential(3.5 * 365), 12 * 365)) + 1)
                else:
                    hire = start - timedelta(days=int(rng.integers(400, 4000)))
                term = None
                if role == "ic" and rng.random() < dyn.turnover_rate:
                    lo = max(hire + timedelta(days=60), start + timedelta(days=30))
                    hi = as_of - timedelta(days=14)
                    if lo < hi:
                        term = lo + timedelta(days=int(rng.integers(0, (hi - lo).days)))
                people.append(dict(pid=len(people), first=first, last=last, locale=locale, office=office.name,
                                   dept=dept.id, team=team.id, title=title, role=role, hire=hire, term=term))

    # manager chain: IC -> team manager -> department head -> CEO
    ceo = dept_head[cfg.departments[0].id]
    for p in people:
        if p["role"] == "head":
            p["mgr"] = None if p["pid"] == ceo else ceo
        elif p["role"] == "manager":
            p["mgr"] = dept_head[p["dept"]]
        else:
            p["mgr"] = team_mgr[p["team"]]

    # planted: two different people sharing a name (tests that matching does not over-merge)
    collisions: list[tuple[int, int]] = []
    stable_ics = [p for p in people if p["role"] == "ic" and p["term"] is None]
    taken: set[int] = set()
    for _ in range(pl.name_collisions):
        a = choice(rng, [p for p in stable_ics if p["pid"] not in taken])
        b = choice(rng, [p for p in stable_ics if p["pid"] not in taken and p["dept"] != a["dept"] and p is not a])
        b["first"], b["last"], b["locale"] = a["first"], a["last"], a["locale"]
        taken |= {a["pid"], b["pid"]}
        collisions.append((a["pid"], b["pid"]))

    # planted: overloaded employees, one per busy task team
    as_of_dt = datetime.combine(as_of, time(23, 59, 59))
    win_lo = as_of - timedelta(days=pl.overloaded_window_days)
    team_load: dict[str, float] = defaultdict(float)
    for pr in cfg.projects:
        if pr.status != "active":
            continue
        lo, hi = _task_window(cfg, pr)
        overlap = max(0, (hi - max(lo, win_lo)).days)
        span = max(1, (hi - lo).days)
        for t in pr.teams:
            team_load[t] += pr.task_share * overlap / span / len(pr.teams)
    task_teams = sorted((t for t, v in team_load.items() if v > 0), key=lambda t: -team_load[t])
    pools = {t: [p for p in stable_ics if p["team"] == t and p["pid"] not in taken
                 and p["hire"] < win_lo - timedelta(days=60)] for t in task_teams}
    cap = {t: min(2, len(pools[t]) // 4) for t in task_teams}  # at most 2 per team, and only in teams of 4+
    overloaded: set[int] = set()
    while len(overloaded) < pl.overloaded_count and any(cap.values()):
        for t in task_teams:  # round-robin, busiest teams first
            if cap[t] and len(overloaded) < pl.overloaded_count:
                pick = choice(rng, [p for p in pools[t] if p["pid"] not in overloaded])
                overloaded.add(pick["pid"])
                cap[t] -= 1

    # nicknames and emails (after collisions so duplicate names get numbered emails)
    emails: set[str] = set()
    for p in people:
        p["nickname"] = nickname_for(p["first"], rng)
        p["uses_nickname"] = bool(p["nickname"] and rng.random() < 0.3)
        local_first = p["nickname"] if p["uses_nickname"] and rng.random() < 0.5 else p["first"]
        base = f"{ascii_slug(local_first)}.{ascii_slug(p['last'])}"
        email, i = f"{base}@{cfg.company.email_domain}", 2
        while email in emails:
            email, i = f"{base}{i}@{cfg.company.email_domain}", i + 1
        emails.add(email)
        p["email"] = email

    # IDs in hire order, like a real HR system
    people.sort(key=lambda p: (p["hire"], p["pid"]))
    pid_to_eid = {p["pid"]: f"E{i + 1:04d}" for i, p in enumerate(people)}
    for p in people:
        p["eid"] = pid_to_eid[p["pid"]]

    employees = pd.DataFrame({
        "employee_id": [p["eid"] for p in people],
        "first_name": [p["first"] for p in people],
        "last_name": [p["last"] for p in people],
        "full_name": [f"{p['first']} {p['last']}" for p in people],
        "email": [p["email"] for p in people],
        "department_id": [p["dept"] for p in people],
        "team_id": [p["team"] for p in people],
        "title": [p["title"] for p in people],
        "office": [p["office"] for p in people],
        "manager_id": [pid_to_eid[p["mgr"]] if p["mgr"] is not None else None for p in people],
        "hire_date": [p["hire"] for p in people],
        "termination_date": [p["term"] for p in people],
        "is_active": [p["term"] is None or p["term"] > as_of for p in people],
    })
    people_df = pd.DataFrame({
        "employee_id": [p["eid"] for p in people],
        "role": [p["role"] for p in people],
        "locale": [p["locale"] for p in people],
        "nickname": [p["nickname"] for p in people],
        "uses_nickname": [p["uses_nickname"] for p in people],
        "is_overloaded": [p["pid"] in overloaded for p in people],
    })
    departments = pd.DataFrame({"department_id": [d.id for d in cfg.departments],
                                "name": [d.name for d in cfg.departments]})
    teams = pd.DataFrame([
        {"team_id": t.id, "name": t.name, "department_id": d.id, "manager_id": pid_to_eid[team_mgr[t.id]]}
        for d in cfg.departments for t in d.teams if t.id in team_mgr
    ])
    projects = pd.DataFrame([
        {"project_id": pr.key, "name": pr.name, "codename": pr.codename, "department_id": pr.department,
         "owner_id": pid_to_eid[team_mgr[pr.teams[0]]], "start_date": pr.start, "target_end_date": pr.target_end,
         "status": pr.status}
        for pr in cfg.projects
    ])
    collision_ids = [(pid_to_eid[a], pid_to_eid[b]) for a, b in collisions]
    return departments, teams, employees, projects, people_df, collision_ids, as_of_dt


def _task_window(cfg: CompanyConfig, pr: Project) -> tuple[date, date]:
    lo = max(pr.start, cfg.period.start)
    hi = cfg.as_of - DAY
    if pr.status == "completed":
        hi = min(hi, pr.target_end - timedelta(days=10))
    return lo, max(hi, lo + timedelta(days=7))


# ------------------------------------------------------------------------- tasks


def _simulate_tasks(cfg: CompanyConfig, seed: int, employees: pd.DataFrame, people: pd.DataFrame, as_of_dt: datetime):
    rng = stage_rng(seed, "tasks")
    dyn, pl, miss = cfg.dynamics, cfg.planted, cfg.missing
    start = cfg.period.start
    window_start = as_of_dt - timedelta(days=pl.overloaded_window_days)
    emp = employees.merge(people[["employee_id", "role", "is_overloaded"]], on="employee_id")
    task_depts = {d.id for d in cfg.departments if d.does_tasks}
    ics = emp[(emp.role == "ic") & emp.department_id.isin(task_depts)]
    by_team: dict[str, list[tuple]] = defaultdict(list)
    for r in ics.itertuples():
        by_team[r.team_id].append((r.employee_id, r.hire_date, r.termination_date, bool(r.is_overloaded)))
    team_of = dict(zip(emp.employee_id, emp.team_id))
    types, causes = cfg.task_types, cfg.blocker_causes
    cause_codes = [c.code for c in causes]
    prio_codes = list(cfg.distributions["task_priority"])
    prio_w = list(cfg.distributions["task_priority"].values())

    # creation times, numbered per project in creation order
    specs = []
    total_days = (cfg.as_of - start).days
    for pr, n in zip(cfg.projects, allocate(cfg.size.tasks, [p.task_share for p in cfg.projects])):
        lo, hi = _task_window(cfg, pr)
        days = pd.bdate_range(lo, hi)
        frac = np.asarray((days - pd.Timestamp(start)).days) / total_days
        w = 1 + dyn.task_growth * frac
        picks = np.sort(rng.choice(len(days), size=n, p=w / w.sum()))
        for i, d in enumerate(picks):
            created = datetime.combine(days[d].date(), time()) + timedelta(minutes=int(rng.integers(13 * 60, 22 * 60)))
            specs.append((created, pr, f"{pr.key}-{i + 1:04d}"))
    specs.sort(key=lambda s: (s[0], s[2]))

    closes: dict[str, list[datetime]] = defaultdict(list)
    rows, latent = [], []
    for created, pr, task_id in specs:
        cday = created.date()
        pool = [e for t in pr.teams for e in by_team[t]
                if e[1] <= cday and (missing(e[2]) or e[2] > cday + timedelta(days=45))]
        if not pool:
            pool = [e for lst in by_team.values() for e in lst if e[1] <= cday and missing(e[2])]
        boosted = created >= window_start - timedelta(days=21)
        who = None
        for e in (pool if boosted else []):  # the go-to people get a fixed share of new work and never say no
            if e[3] and rng.random() < pl.overloaded_task_share:
                who = e
                break
        if who is None:  # managers balance load: least-loaded of a few candidates
            normal = [e for e in pool if not (boosted and e[3])] or pool
            idx = rng.choice(len(normal), size=min(dyn.assignment_candidates, len(normal)), replace=False)
            cand = [normal[int(i)] for i in idx]
            loads = [sum(1 for c in closes[c[0]] if c > created) for c in cand]
            best = [c for c, l in zip(cand, loads) if l == min(loads)]
            who = best[int(rng.integers(len(best)))]
        assignee, _, term, is_over = who
        team = team_of[assignee]

        tt = choice(rng, types, [t.weight for t in types])
        est = max(1.0, round(float(np.exp(rng.normal(np.log(tt.est_hours_median), 0.5))) * 2) / 2)
        work_days = est / dyn.task_focus_hours_per_day * 7 / 5  # people juggle several tasks at once
        backlog = rng.random() < dyn.backlog_share
        wait = rng.exponential(dyn.backlog_wait_days_mean if backlog else 2.0)
        planned_lead = 3 + work_days + (dyn.backlog_wait_days_mean if backlog else 2.0)
        lateness = float(np.exp(rng.normal(dyn.lateness_mu, dyn.lateness_sigma)))
        slow_reason = None
        if is_over and boosted:
            lateness *= pl.overloaded_slowdown
            slow_reason = "overloaded_assignee"
        elif team == pl.understaffed_team:
            lateness *= pl.understaffed_slowdown
            slow_reason = "understaffed_team"
        p_block = dyn.base_block_prob
        if pr.key == pl.late_project:
            p_block *= pl.late_project_block_boost
        if team == pl.understaffed_team:
            p_block *= pl.understaffed_block_boost
        had_blocker = rng.random() < min(p_block, 0.9)
        cause, block_days = None, 0.0
        if had_blocker:
            if pr.key == pl.late_project and rng.random() < pl.late_project_cause_share:
                cause = pl.late_project_cause
            elif team == pl.understaffed_team and rng.random() < 0.5:
                cause = pl.understaffed_cause
            else:
                cause = choice(rng, cause_codes, [c.weight for c in causes])
            block_days = float(rng.uniform(*dyn.blocker_days))
            if cause == pl.late_project_cause and pr.key == pl.late_project:
                block_days *= 2.0
        start_work = created + timedelta(days=wait)
        close = start_work + timedelta(days=work_days * lateness + block_days, hours=float(rng.uniform(-3, 3)))
        close = max(close, created + timedelta(hours=4))
        if not missing(term) and close.date() >= term:
            close = max(created + DAY, datetime.combine(term, time(17)) - timedelta(days=int(rng.integers(0, 3))))
        cancelled = rng.random() < dyn.cancel_rate and close <= as_of_dt
        if pr.status == "completed":
            wrap_up = datetime.combine(pr.target_end, time(17))
            if close > wrap_up + timedelta(days=14):
                if start_work > wrap_up:
                    cancelled = True  # backlog cleaned up when the project closed
                close = wrap_up + timedelta(days=float(rng.uniform(0, 14)))
        closes[assignee].append(close)

        if cancelled:
            status, completed = "cancelled", None
        elif close <= as_of_dt:
            status, completed = "done", close
        elif had_blocker and rng.random() < 0.7:
            status, completed = "blocked", None
        elif start_work > as_of_dt or created > as_of_dt - timedelta(days=7):
            status, completed = "todo", None
        else:
            status, completed = choice(rng, ["in_progress", "in_review", "todo"], [0.6, 0.15, 0.25]), None
        due = (created + timedelta(days=planned_lead)).date()
        noun = choice(rng, pr.nouns)
        rows.append({
            "task_id": task_id, "project_id": pr.key, "assignee_id": assignee,
            "title": choice(rng, tt.templates).format(noun=noun), "task_type": tt.code,
            "priority": choice(rng, prio_codes, prio_w), "status": status, "created_at": created,
            "due_date": None if (rng.random() < miss.task_due_date
                                 or (backlog and rng.random() >= dyn.backlog_due_date_share)) else due,
            "completed_at": completed,
            "estimated_hours": None if rng.random() < miss.task_estimated_hours else est,
            "blocker_category": cause if (cause and rng.random() >= miss.task_blocker_note) else None,
        })
        latent.append({
            "task_id": task_id, "true_due_date": due, "had_blocker": had_blocker, "true_cause": cause,
            "backlog": backlog, "start_work": start_work, "close_time": close,
            "actual_hours": round(est * float(rng.uniform(0.8, 1.5)), 2), "slow_reason": slow_reason,
        })
    tasks = pd.DataFrame(rows).sort_values("task_id", ignore_index=True)
    task_latent = pd.DataFrame(latent).sort_values("task_id", ignore_index=True)
    return tasks, task_latent


# ------------------------------------------------------------------ time entries


def _simulate_time(cfg, seed, employees, people, tasks, task_latent, as_of_dt):
    rng = stage_rng(seed, "time")
    dyn, pl = cfg.dynamics, cfg.planted
    first_monday = cfg.period.start + timedelta(days=(7 - cfg.period.start.weekday()) % 7)
    mondays = [d.date() for d in pd.date_range(first_monday, cfg.as_of - timedelta(days=4), freq="7D")]
    over_from = (as_of_dt - timedelta(days=pl.overloaded_window_days + 14)).date()

    task_hours: dict[tuple[str, date], list[tuple[str, float]]] = defaultdict(list)
    t = tasks.merge(task_latent[["task_id", "start_work", "close_time", "actual_hours"]], on="task_id")
    for r in t.itertuples():
        s, e = r.start_work, min(r.close_time, as_of_dt)
        if e <= s:
            continue
        total = r.actual_hours
        if r.close_time > as_of_dt:
            total *= (as_of_dt - s) / (r.close_time - s)
        weeks = [m for m in mondays if datetime.combine(m, time()) < e and datetime.combine(m, time()) + timedelta(days=5) > s]
        if not weeks:
            continue
        per = total / len(weeks)
        for m in weeks:
            task_hours[(r.assignee_id, m)].append((r.task_id, max(0.5, quarter(per * float(rng.uniform(0.85, 1.15))))))

    dept_acts = {d.id: d.activities for d in cfg.departments}
    over = set(people.loc[people.is_overloaded, "employee_id"])
    rows = []
    for e in employees.itertuples():
        weeks = [m for m in mondays if e.hire_date <= m + timedelta(days=4)
                 and (missing(e.termination_date) or m <= e.termination_date)]
        if not weeks:
            continue
        lo, hi = dyn.pto_weeks
        pto = set(rng.choice(len(weeks), size=min(len(weeks) - 1, int(rng.integers(lo, hi + 1))), replace=False).tolist())
        acts = dept_acts[e.department_id]
        codes, w = list(acts), np.array(list(acts.values()))
        for i, m in enumerate(weeks):
            if i in pto:
                continue
            if e.employee_id in over and m >= over_from:
                target = rng.normal(pl.overloaded_weekly_hours, 3)
            else:
                target = rng.normal(dyn.weekly_hours_mean, dyn.weekly_hours_sd)
            th = task_hours.get((e.employee_id, m), [])
            for task_id, h in th:
                rows.append((e.employee_id, m, task_id, "task", h))
            other = max(2.0, target - sum(h for _, h in th))
            shares = rng.dirichlet(w * 20)
            for code, sh in zip(codes, shares):
                h = quarter(other * sh)
                if h >= 0.5:
                    rows.append((e.employee_id, m, None, code, h))
    return pd.DataFrame(rows, columns=["employee_id", "week_start", "task_id", "activity", "hours"])


# --------------------------------------------------------------------- customers


def _simulate_customers(cfg, seed, employees, people, fakers):
    rng = stage_rng(seed, "customers")
    dist = cfg.distributions
    segs, seg_w = list(dist["segment"]), list(dist["segment"].values())
    regs, reg_w = list(dist["region"]), list(dist["region"].values())
    seg_mult = {k: float(v) for k, v in dist["segment_ticket_multiplier"].items()}
    am_depts = {d.id for d in cfg.departments if d.account_managers}
    emp = employees.merge(people[["employee_id", "role"]], on="employee_id")
    ams = emp[emp.department_id.isin(am_depts) & (emp.role == "ic") & emp.is_active].employee_id.tolist()
    used, rows = set(), []
    for _ in range(cfg.size.customers):
        region = choice(rng, regs, reg_w)
        f = fakers(str(dist["region_locales"][region]))
        for _ in range(100):
            name = f.company()
            key = ascii_slug(name)
            if key not in used:
                used.add(key)
                break
        if rng.random() < 0.85:
            created = cfg.period.start - timedelta(days=int(rng.integers(1, 7 * 365)))
        else:
            created = cfg.period.start + timedelta(days=int(rng.integers(0, 320)))
        seg = choice(rng, segs, seg_w)
        rows.append({"name": name, "segment": seg, "region": region, "account_manager_id": choice(rng, ams),
                     "created_date": created,
                     "activity": float(np.exp(rng.normal(0, cfg.dynamics.customer_activity_sigma))) * seg_mult.get(seg, 1.0)})
    rows.sort(key=lambda r: (r["created_date"], r["name"]))
    for i, r in enumerate(rows):
        r["customer_id"] = f"C{i + 1:04d}"
    customers = pd.DataFrame([{
        "customer_id": r["customer_id"], "name": r["name"], "segment": r["segment"],
        "region": None if rng.random() < cfg.missing.customer_region else r["region"],
        "account_manager_id": r["account_manager_id"], "created_date": r["created_date"]} for r in rows])
    latent = pd.DataFrame([{"customer_id": r["customer_id"], "true_region": r["region"], "activity": r["activity"]}
                           for r in rows])
    return customers, latent


# ----------------------------------------------------------------------- tickets


def _simulate_tickets(cfg, seed, employees, people, customers, customer_latent, as_of_dt):
    rng = stage_rng(seed, "tickets")
    pl, tk, dyn, miss, dist = cfg.planted, cfg.ticketing, cfg.dynamics, cfg.missing, cfg.distributions
    cats = {c.code: c for c in cfg.ticket_categories}
    comp_names = {c.code: c.name for c in cfg.components}
    all_comps = list(comp_names)
    prio_codes, prio_base = list(dist["ticket_priority"]), np.array(list(dist["ticket_priority"].values()))
    chan_codes, chan_w = list(dist["ticket_channel"]), list(dist["ticket_channel"].values())
    prio_mult = {"critical": 0.3, "high": 0.6, "medium": 1.0, "low": 1.5}

    sup_depts = [d for d in cfg.departments if d.handles_tickets]
    tier1 = {d.teams[0].id for d in sup_depts}
    emp = employees.merge(people[["employee_id", "role"]], on="employee_id")
    agents = emp[emp.department_id.isin({d.id for d in sup_depts}) & (emp.role != "head")]
    agent_rows = list(agents[["employee_id", "team_id", "hire_date", "termination_date"]].itertuples(index=False))

    cust = customers.merge(customer_latent[["customer_id", "activity"]], on="customer_id")
    cust = cust.sort_values("created_date", ignore_index=True)
    c_ids, c_created = cust.customer_id.tolist(), list(cust.created_date)
    c_cum = np.cumsum(cust.activity.to_numpy())

    c_created_np = np.array(c_created, dtype="datetime64[D]")

    def pick_customer(day: date) -> str:
        n = int(np.searchsorted(c_created_np, np.datetime64(day), side="right"))
        n = max(n, 1)
        return c_ids[int(np.searchsorted(c_cum[:n], rng.random() * c_cum[n - 1], side="right"))]

    def ts(day: date) -> datetime:  # UTC; support hours ~ 8am-9pm US Eastern
        return datetime.combine(day, time(12)) + timedelta(minutes=int(rng.integers(0, 13 * 60)), seconds=int(rng.integers(60)))

    def component_for(cat) -> str:
        return choice(rng, all_comps if cat.components == ["*"] else cat.components)

    def priority_for(cat) -> str:
        p = prio_base.copy()
        p[:2] *= cat.high_priority_bias
        return choice(rng, prio_codes, p)

    specs = []  # (created, customer, category, component, priority, subject, cluster_id, is_spike)
    # planted recurring-issue clusters
    clusters = []
    elig = cust[cust.segment.isin(["mid_market", "enterprise"]) & (cust.created_date < cfg.period.start)]
    picks = rng.choice(len(elig), size=min(pl.cluster_count, len(elig)), replace=False,
                       p=elig.activity.to_numpy() / elig.activity.sum())
    for i, ci in enumerate(picks):
        cid = elig.iloc[int(ci)].customer_id
        cat = cats[pl.cluster_categories[i % len(pl.cluster_categories)]]
        comp = component_for(cat)
        subject = choice(rng, cat.subjects).format(component=comp_names[comp])
        n = int(rng.integers(pl.cluster_tickets[0], pl.cluster_tickets[1] + 1))
        day = cfg.period.start + timedelta(days=int(rng.integers(30, 200)))
        days = []
        for _ in range(n):
            if day >= cfg.as_of:
                break
            days.append(day)
            day += timedelta(days=int(rng.integers(pl.cluster_gap_days[0], pl.cluster_gap_days[1] + 1)))
        cluster_id = f"cluster_{i + 1}"
        clusters.append({"cluster_id": cluster_id, "customer_id": cid, "category": cat.code, "component": comp,
                         "subject": subject, "first": days[0], "last": days[-1], "n": len(days)})
        for d in days:
            subj = subject if rng.random() < 0.6 else f"{subject} - again"
            specs.append((ts(d), cid, cat, comp, priority_for(cat), subj, cluster_id, False))
    # planted incident spike after a bad release
    spike_end = pl.spike_start + timedelta(days=pl.spike_days)
    per_customer: dict[str, int] = defaultdict(int)  # during an outage a customer files 1-2 tickets, not 10
    while sum(per_customer.values()) < pl.spike_tickets:
        d = pl.spike_start + timedelta(days=int(rng.integers(0, pl.spike_days)))
        cid = pick_customer(d)
        if per_customer[cid] >= 2:
            continue
        per_customer[cid] += 1
        cat = cats[pl.spike_category] if rng.random() < 0.8 else cats.get("bug", cats[pl.spike_category])
        prio = choice(rng, prio_codes, [0.2, 0.4, 0.3, 0.1])
        specs.append((ts(d), cid, cat, pl.spike_component, prio, choice(rng, pl.spike_subjects), None, True))
    # baseline tickets
    n_base = cfg.size.tickets - len(specs)
    days = pd.date_range(cfg.period.start, cfg.as_of - DAY, freq="D")
    frac = np.arange(len(days)) / len(days)
    w = (1 + dyn.ticket_growth * frac) * np.where(days.day_of_week >= 5, dyn.weekend_ticket_share * 5 / 2, 1.0)
    cat_list = list(cats.values())
    cat_w = [c.weight for c in cat_list]
    for di in rng.choice(len(days), size=n_base, p=w / w.sum()):
        d = days[int(di)].date()
        cat = choice(rng, cat_list, cat_w)
        comp = component_for(cat)
        specs.append((ts(d), pick_customer(d), cat, comp, priority_for(cat),
                      choice(rng, cat.subjects).format(component=comp_names[comp]), None, False))
    specs.sort(key=lambda s: s[0])

    migration_dt = datetime.combine(tk.migration_date, time())
    auto_close = timedelta(days=tk.auto_close_days)
    fix_time = datetime.combine(spike_end, time(15)) + timedelta(days=2)
    rows, latent = [], []
    for created, cid, cat, comp, prio, subject, cluster_id, is_spike in specs:
        cday = created.date()
        tier2 = prio in ("critical", "high") and rng.random() < 0.7
        pool = [a for a in agent_rows if a.hire_date <= cday and (missing(a.termination_date) or a.termination_date > cday)
                and ((a.team_id not in tier1) == tier2)] or [a for a in agent_rows if a.hire_date <= cday]
        assignee = choice(rng, pool).employee_id
        hours = float(np.exp(rng.normal(np.log(cat.resolution_hours_median * prio_mult[prio]), 0.8)))
        resolved = created + timedelta(hours=hours)
        if is_spike:
            resolved = max(resolved, fix_time + timedelta(hours=float(rng.exponential(30))))
        if resolved <= as_of_dt:
            status = "closed" if resolved <= as_of_dt - auto_close else "resolved"
            obs_resolved = None if rng.random() < miss.ticket_resolved_at else resolved
        else:
            obs_resolved = None
            if created > as_of_dt - DAY:
                status = "new"
                if rng.random() < 0.7:
                    assignee = None
            else:
                pv = 0.25 if cat.code in ("integration", "billing") else 0.08
                status = choice(rng, ["open", "pending_customer", "pending_vendor"], [0.92 - pv - 0.25, 0.25, pv])
        if assignee is not None and rng.random() < miss.ticket_assignee:
            assignee = None
        migrated = created < migration_dt and resolved >= migration_dt
        if created >= migration_dt:
            v1_status = None
        elif migrated:
            v1_status = "new" if created > migration_dt - DAY else choice(rng, ["open", "pending_customer", "pending_vendor"], [0.65, 0.25, 0.10])
        else:
            v1_status = "closed"
        rows.append({"customer_id": cid, "assignee_id": assignee, "created_at": created, "resolved_at": obs_resolved,
                     "status": status, "priority": prio, "category": cat.code,
                     "component": None if rng.random() < miss.ticket_component else comp,
                     "channel": choice(rng, chan_codes, chan_w), "subject": subject})
        latent.append({"true_resolved_at": resolved, "true_component": comp, "migrated": migrated,
                       "v1_status": v1_status, "cluster_id": cluster_id, "is_spike": is_spike})

    # IDs: HD- in the old tool; SUP- in the new tool (migrated tickets numbered first at cutover)
    hd_n, sup_n = 100001, 200001
    ids, v2_ids = [None] * len(rows), [None] * len(rows)
    for i, r in enumerate(rows):
        if r["created_at"] < migration_dt:
            ids[i] = f"HD-{hd_n}"
            hd_n += 1
    for i, lt in enumerate(latent):
        if lt["migrated"]:
            v2_ids[i] = f"SUP-{sup_n}"
            sup_n += 1
    for i, r in enumerate(rows):
        if r["created_at"] >= migration_dt:
            ids[i] = v2_ids[i] = f"SUP-{sup_n}"
            sup_n += 1
    for i in range(len(rows)):
        rows[i] = {"ticket_id": ids[i], **rows[i]}
        latent[i] = {"ticket_id": ids[i], "v2_id": v2_ids[i], **latent[i]}
    return pd.DataFrame(rows), pd.DataFrame(latent), clusters


# ------------------------------------------------------------------------ facade


def build_world(cfg: CompanyConfig, seed: int) -> World:
    fakers = _Fakers(seed)
    departments, teams, employees, projects, people, collisions, as_of_dt = _build_org(cfg, seed, fakers)
    tasks, task_latent = _simulate_tasks(cfg, seed, employees, people, as_of_dt)
    time_entries = _simulate_time(cfg, seed, employees, people, tasks, task_latent, as_of_dt)
    customers, customer_latent = _simulate_customers(cfg, seed, employees, people, fakers)
    tickets, ticket_latent, clusters = _simulate_tickets(cfg, seed, employees, people, customers, customer_latent, as_of_dt)
    pl = cfg.planted
    over = people[people.is_overloaded].merge(employees[["employee_id", "full_name", "team_id"]], on="employee_id")
    names = dict(zip(employees.employee_id, employees.full_name))
    facts = {
        "overloaded_employees": {
            "description": "Employees overloaded at the as-of date: in the last "
                           f"{pl.overloaded_window_days} days they received extra tasks, finished them "
                           f"{pl.overloaded_slowdown}x slower and logged ~{pl.overloaded_weekly_hours:g} h/week.",
            "definition": "open tasks at as-of > 1.25 x median open tasks of active members of the same team",
            "employees": [{"employee_id": r.employee_id, "name": r.full_name, "team_id": r.team_id} for r in over.itertuples()],
        },
        "top_delay_cause": {
            "description": "Most common recorded blocker category among delayed tasks.",
            "blocker_category": pl.late_project_cause,
            "mechanism": f"Project {pl.late_project} depends on external vendor {pl.vendors[0]}; its tasks are "
                         f"{pl.late_project_block_boost}x more likely to be blocked, {pl.late_project_cause_share:.0%} of those by the vendor.",
        },
        "late_project": {
            "description": "Project with the highest share of delayed tasks; still active after its target end date.",
            "project_id": pl.late_project,
            "codename": next(p.codename for p in cfg.projects if p.key == pl.late_project),
        },
        "understaffed_team": {
            "description": "Team whose tasks are slowest relative to plan; its most common recorded blocker is resourcing.",
            "team_id": pl.understaffed_team, "slowdown": pl.understaffed_slowdown, "blocker_category": pl.understaffed_cause,
        },
        "recurring_issue_clusters": {
            "description": "A specific customer reports the same problem (category + component) every "
                           f"{pl.cluster_gap_days[0]}-{pl.cluster_gap_days[1]} days.",
            "definition": "same customer + category + component, at least 5 tickets in a row, each within 21 days of the previous",
            "clusters": [{**c, "first": c["first"].isoformat(), "last": c["last"].isoformat(),
                          "ticket_ids": ticket_latent.loc[ticket_latent.cluster_id == c["cluster_id"], "ticket_id"].tolist()}
                         for c in clusters],
        },
        "incident_spike": {
            "description": "A bad release broke a component and caused a burst of tickets.",
            "component": pl.spike_component, "category": pl.spike_category,
            "start": pl.spike_start.isoformat(), "end": (pl.spike_start + timedelta(days=pl.spike_days)).isoformat(),
            "extra_tickets": int(ticket_latent.is_spike.sum()),
        },
        "name_collisions": {
            "description": "Different people who share exactly the same name (must NOT be merged).",
            "pairs": [{"employee_ids": [a, b], "name": names[a]} for a, b in collisions],
        },
    }
    return World(cfg, seed, departments, teams, employees, projects, tasks, time_entries, customers, tickets,
                 people, task_latent, customer_latent, ticket_latent, facts)
