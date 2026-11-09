"""Step 3 - work out who and what every record refers to.

- People: HR duplicate records are merged (lowest ID wins). Every name, handle, e-mail or ID
  in every source is linked to one canonical employee, or left unlinked with a reason.
- Customers: duplicate CRM accounts are merged (lowest ID wins); ticket organizations are linked
  by account number when present, otherwise by name.
- Tickets: copies repeated across export pages are dropped; tickets migrated from the old help
  desk are linked to their original HD- ID (by legacy_id, or by customer + creation time + subject).
- Timesheet rows repeated across monthly exports are dropped.

Every decision is recorded: entity_links (one row per mention), merge_log (one row per merged
record), and the matched copy of each table (the clean table plus the resolved IDs).
"""
from __future__ import annotations

import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field

import pandas as pd
from rapidfuzz import fuzz, process
from rapidfuzz.distance import DamerauLevenshtein

from .config import PipelineConfig, load_nicknames
from .readers import PROV
from . import textnorm as tn

LINK_COLS = ["entity_type", "source", "source_table", "source_row_id", "field", "raw_value",
             "canonical_id", "method", "confidence", "candidates"]
MERGE_COLS = ["entity_type", "canonical_id", "kept_source_table", "kept_source_row_id",
              "merged_source_table", "merged_source_row_id", "rule", "evidence", "confidence"]

OPEN_TICKET = ("new", "open", "pending_customer", "pending_vendor")
METHOD_CONF = {"exact_name": 1.0, "preferred_name": 0.98, "hr_duplicate_alias": 0.95, "nickname_list": 0.92}


def close(a: str, b: str, fuzzy_min: float) -> bool:
    """Same string up to a typo: similarity >= fuzzy_min, or one keyboard slip (edit distance 1)."""
    return fuzz.ratio(a, b) >= fuzzy_min or DamerauLevenshtein.distance(a, b) <= 1


def best_fuzzy(key: str, pool: list[str], owners: dict, fuzzy_min: float, margin: float, allowed=None):
    """Fuzzy search `key` in `pool`; owners[k] = the entities a pool key belongs to.

    -> (entity, ratio) when one entity is clearly closest, else (None, [tied entities]).
    An entity qualifies with ratio >= fuzzy_min or a single edit; the runner-up must be at least
    one edit further away and `margin` points less similar.
    """
    best: dict[str, tuple[int, float]] = {}
    for k, score, _ in process.extract(key, pool, scorer=fuzz.ratio, limit=12, score_cutoff=70):
        d = DamerauLevenshtein.distance(key, k)
        for e in owners[k]:
            if allowed is not None and e not in allowed:
                continue
            cur = best.get(e)
            if cur is None or (d, -score) < (cur[0], -cur[1]):
                best[e] = (d, score)
    if not best:
        return None, []
    ranked = sorted(best.items(), key=lambda kv: (kv[1][0], -kv[1][1]))
    eid, (d1, s1) = ranked[0]
    if not (s1 >= fuzzy_min or d1 <= 1):
        return None, []
    if len(ranked) > 1:
        d2, s2 = ranked[1][1]
        if d2 <= d1 or s1 - s2 < margin:
            return None, [e for e, (d, sc) in ranked if d <= d1 or s1 - sc < margin]
    return eid, s1


def obj(values, index) -> pd.Series:
    """An object column that keeps None as None (pandas 3 turns a list of str/None into str with NaN)."""
    return pd.Series([None if (v is None or (isinstance(v, float) and v != v)) else v for v in values],
                     index=index, dtype=object)


@dataclass
class Result:
    canonical_id: str | None
    method: str
    confidence: float
    candidates: list[str] = field(default_factory=list)


# =====================================================================================
# People
# =====================================================================================
class PersonIndex:
    """Name keys -> canonical employees, built from HR (incl. merged duplicates and nicknames)."""

    def __init__(self, employees: pd.DataFrame, canonical: dict[str, str], nicknames: dict[str, set[str]]):
        self.people = employees[employees.employee_ref == employees.employee_ref.map(canonical)].set_index("employee_ref")
        self.keys: dict[str, dict[str, str]] = defaultdict(dict)  # key -> {emp_id: method}
        self.office: dict[str, str] = self.people["office"].to_dict()
        self.dept: dict[str, str] = self.people["department_id"].to_dict()
        self.last: dict[str, str] = {e: tn.person_key(r.last_name) for e, r in self.people.iterrows()}
        self.first: dict[str, set[str]] = defaultdict(set)
        nick_lookup = {tn.person_key(k): v for k, v in nicknames.items()}

        def add(first, last, eid, method):
            if not first or not last:
                return
            key = tn.person_key(f"{first} {last}")
            old = self.keys[key].get(eid)
            if old is None or METHOD_CONF[method] > METHOD_CONF[old]:
                self.keys[key][eid] = method
            self.first[eid].add(tn.person_key(first))

        for r in employees.itertuples(index=False):
            eid = canonical[r.employee_ref]
            method = "exact_name" if eid == r.employee_ref else "hr_duplicate_alias"
            add(r.first_name, r.last_name, eid, method)
            if r.preferred_name:
                add(r.preferred_name, r.last_name, eid, "preferred_name" if method == "exact_name" else method)
            for nick in nick_lookup.get(tn.person_key(r.first_name), ()):
                add(nick, r.last_name, eid, "nickname_list")
        self.key_list = list(self.keys)
        self.office_people: dict[str, set[str]] = defaultdict(set)
        for e, o in self.office.items():
            self.office_people[o].add(e)
        self.office_keys: dict[str, list[str]] = defaultdict(list)
        for k, ids in self.keys.items():
            for o in {self.office.get(e) for e in ids}:
                self.office_keys[o].append(k)

    def lookup(self, key: str, office: str | None, fuzzy_min: float, margin: float) -> Result:
        if not key:
            return Result(None, "empty", 0.0)
        hit = self.keys.get(key)
        if hit:
            ids = list(hit)
            if office and len(ids) > 1:
                same = [e for e in ids if self.office.get(e) == office]
                ids = same or ids
            if len(ids) == 1:
                return Result(ids[0], hit[ids[0]], METHOD_CONF[hit[ids[0]]])
            best = max(METHOD_CONF[hit[e]] for e in ids)
            top = [e for e in ids if METHOD_CONF[hit[e]] == best]
            if len(top) == 1:  # e.g. "Mike Wells": one person's recorded preferred name vs another's possible nickname
                return Result(top[0], f"{hit[top[0]]}+preferred_over_nickname", best - 0.1, sorted(ids))
            return Result(None, "ambiguous_same_name", 0.0, sorted(top))
        for pool, allowed in ([(self.office_keys.get(office, []), self.office_people.get(office, set()))] if office
                              else []) + [(self.key_list, None)]:
            res = self._fuzzy(key, pool, fuzzy_min, margin, allowed)
            if res.canonical_id or res.candidates:
                return res
        return self._last_name_rule(key, office)

    def _fuzzy(self, key, pool, fuzzy_min, margin, allowed=None) -> Result:
        if not pool:
            return Result(None, "no_match", 0.0)
        eid, info = best_fuzzy(key, pool, self.keys, fuzzy_min, margin, allowed)
        if eid:
            return Result(eid, "fuzzy_name", round(0.95 * info / 100, 3))
        return Result(None, "ambiguous_fuzzy" if info else "no_match", 0.0, sorted(info))

    def _last_name_rule(self, key, office) -> Result:
        """Unknown first-name form (e.g. a nickname not in the list): same last name + same initial, unique in office."""
        toks = key.split()
        if len(toks) < 2:
            return Result(None, "no_match", 0.0)
        cands = [e for e, last in self.last.items()
                 if (not office or self.office.get(e) == office) and key.endswith(" " + last)
                 and any(f[:1] == toks[0][:1] for f in self.first[e])]
        if len(cands) == 1:
            return Result(cands[0], "last_name_and_initial", 0.7)
        return Result(None, "no_match" if not cands else "ambiguous_last_name", 0.0, sorted(cands))


class Matcher:
    def __init__(self, cfg: PipelineConfig, raw: dict[str, pd.DataFrame], clean: dict[str, pd.DataFrame]):
        self.cfg, self.m = cfg, cfg.matching
        self.raw, self.clean = raw, clean
        self.links: list[tuple] = []
        self.merges: list[tuple] = []
        self.issues: list[tuple] = []
        self.matched: dict[str, pd.DataFrame] = {}

    # ------------------------------------------------------------- recording
    def link(self, etype, prov, fld, raw, res: Result) -> None:
        if raw is None:
            return
        self.links.append((etype, *prov, fld, str(raw), res.canonical_id, res.method, round(res.confidence, 3),
                           "|".join(res.candidates)))
        if res.canonical_id is None:
            self.issues.append(("match", *prov, fld, str(raw), f"{etype} not linked: {res.method}",
                                "left unlinked" + (f" (candidates {'|'.join(res.candidates)})" if res.candidates else "")))

    def merge(self, etype, canonical_id, kept, merged, rule, evidence, conf) -> None:
        self.merges.append((etype, canonical_id, kept[0], kept[1], merged[0], merged[1], rule, evidence, round(conf, 3)))

    @staticmethod
    def prov(df: pd.DataFrame):
        return list(df[PROV].itertuples(index=False, name=None))

    def rv(self, table: str, col: str) -> list:
        """Original (raw) values of one source column, for the entity_links raw_value."""
        df = self.raw[table]
        return df[col].tolist() if col in df.columns else [None] * len(df)

    # ------------------------------------------------------------- HR people
    def dedupe_employees(self) -> dict[str, str]:
        """Two HR records are one person when they agree on team, title, office and manager, their names
        are near-identical (typo or nickname), and their e-mails do not conflict. Lowest ID wins."""
        emp = self.clean["hr_db.employees"]
        nick = {tn.person_key(k): {tn.person_key(n) for n in v} for k, v in load_nicknames().items()}
        canonical = {e: e for e in emp.employee_ref}
        recs = emp.sort_values("employee_ref").to_dict("records")
        groups = defaultdict(list)
        for r in recs:
            groups[(r["team_id"], r["title"], r["office"], r["manager_ref"])].append(r)
        for block in groups.values():
            for i, a in enumerate(block):
                for b in block[i + 1:]:
                    if canonical[b["employee_ref"]] != b["employee_ref"]:
                        continue
                    if a["email"] and b["email"] and a["email"] != b["email"]:
                        continue
                    la, lb = tn.person_key(a["last_name"]), tn.person_key(b["last_name"])
                    fa, fb = tn.person_key(a["first_name"]), tn.person_key(b["first_name"])
                    last_ok = close(la, lb, self.m.fuzzy_min)
                    first_ok = (close(fa, fb, self.m.fuzzy_min) or fb in nick.get(fa, ())
                                or fa in nick.get(fb, ()) or tn.person_key(a["preferred_name"] or "") == fb)
                    if not (last_ok and first_ok):
                        continue
                    same_email = bool(a["email"] and a["email"] == b["email"])
                    evidence = (f"same team/title/office/manager; names '{a['first_name']} {a['last_name']}' vs "
                                f"'{b['first_name']} {b['last_name']}'; e-mail {'identical' if same_email else 'missing on one'}")
                    canonical[b["employee_ref"]] = canonical[a["employee_ref"]]
                    self.merge("employee", canonical[a["employee_ref"]], ("employees", a["employee_ref"]),
                               ("employees", b["employee_ref"]), "hr_duplicate_record", evidence,
                               0.99 if same_email else 0.9)
        return canonical

    def emp_ref(self, ref, canonical) -> Result:
        if ref is None:
            return Result(None, "empty", 0.0)
        if ref in canonical:
            c = canonical[ref]
            return Result(c, "hr_id" if c == ref else "hr_id_of_merged_duplicate", 1.0 if c == ref else 0.98)
        return Result(None, "unknown_hr_id", 0.0)

    def resolve_people(self) -> None:
        c, m = self.clean, self.m
        canonical = self.canonical_emp = self.dedupe_employees()
        idx = self.persons = PersonIndex(c["hr_db.employees"], canonical, load_nicknames())
        email_to = {}
        for r in c["hr_db.employees"].itertuples(index=False):
            if r.email:
                email_to.setdefault(r.email, canonical[r.employee_ref])
        self.email_to = email_to

        # HR references
        emp = c["hr_db.employees"].copy()
        emp["employee_id"] = obj(emp.employee_ref.map(canonical), emp.index)
        emp["duplicate_of"] = obj([canonical[e] if canonical[e] != e else None for e in emp.employee_ref], emp.index)
        mgr = []
        raw_no, raw_mgr = self.rv("hr_db.employees", "emp_no"), self.rv("hr_db.employees", "mgr_emp_no")
        for p, r, rn, rm in zip(self.prov(emp), emp.itertuples(index=False), raw_no, raw_mgr):
            self.link("employee", p, "emp_no", rn, self.emp_ref(r.employee_ref, canonical))
            res = self.emp_ref(r.manager_ref, canonical)
            self.link("employee", p, "mgr_emp_no", rm, res)
            mgr.append(res.canonical_id)
        emp["manager_id"] = obj(mgr, emp.index)
        self.matched["hr_db.employees"] = emp
        for name, ref_col, out_col, fld in [("hr_db.teams", "manager_ref", "manager_id", "lead_emp_no"),
                                            ("hr_db.projects", "owner_ref", "owner_id", "owner_emp_no"),
                                            ("hr_db.tasks", "assignee_ref", "assignee_id", "assignee")]:
            df = c[name].copy()
            ids = []
            for p, ref, rawv in zip(self.prov(df), df[ref_col], self.rv(name, fld)):
                res = self.emp_ref(ref, canonical)
                self.link("employee", p, fld, rawv, res)
                ids.append(res.canonical_id)
            df[out_col] = obj(ids, df.index)
            self.matched[name] = df

        # help desk agents: e-mail, else handle pattern (first initial + last name) and display name
        ag = c["helpdesk_v1.agents"].copy()
        handle_to, ids, how = {}, [], []
        results = [self._agent(r, idx) for r in ag.itertuples(index=False)]
        prior = self._dept_prior(results)  # agents work in support: settles two people with one name
        results = [self._pick_by_dept(r, prior) for r in results]
        for p, r, rawv, res in zip(self.prov(ag), ag.itertuples(index=False), self.rv("helpdesk_v1.agents", "handle"), results):
            self.link("employee", p, "handle", rawv, res)
            handle_to[r.handle] = res
            ids.append(res.canonical_id)
            how.append(res.method)
        ag["employee_id"], ag["match_method"] = obj(ids, ag.index), obj(how, ag.index)
        self.matched["helpdesk_v1.agents"] = ag
        self.handle_to = handle_to

        # names with a department prior learned from the unambiguous matches in the same field
        self._name_field("crm.accounts", "owner_name", "Owner", "first_last", None, "account_manager_id")
        v1 = c["helpdesk_v1.tickets"].copy()
        self.matched["helpdesk_v1.tickets"] = v1
        self._v1_agents(v1)

        v2 = c["supporthub_v2.tickets"].copy()
        ids = []
        for p, e, rawv in zip(self.prov(v2), v2.assignee_email, self.rv("supporthub_v2.tickets", "assignee.email")):
            res = Result(email_to[e], "email", 1.0) if e in email_to else Result(None, "unknown_email", 0.0)
            if e is not None:
                self.link("employee", p, "assignee.email", rawv, res)
            ids.append(res.canonical_id if e is not None else None)
        v2["assignee_id"] = obj(ids, v2.index)
        self.matched["supporthub_v2.tickets"] = v2

        for ts in self.cfg.timesheets:
            self._timesheet_people(ts)

    def _agent(self, r, idx: PersonIndex) -> Result:
        if r.email and r.email in self.email_to:
            return Result(self.email_to[r.email], "email", 1.0)
        base = re.sub(r"\d+$", "", r.handle or "")
        disp = (r.display_name or "").split()
        first = tn.person_key(" ".join(disp[:-1])) if len(disp) > 1 else ""
        initial = tn.person_key(disp[-1])[:1] if disp else ""
        cands = []
        for eid, p in idx.people.iterrows():
            if tn.slug(p.first_name[:1] + p.last_name) != tn.slug(base):
                continue
            if first and first not in idx.first[eid]:
                continue
            if initial and tn.person_key(p.last_name)[:1] != initial:
                continue
            cands.append(eid)
        if len(cands) == 1:
            return Result(cands[0], "handle_and_display_name", 0.95)
        return Result(None, "ambiguous_handle" if cands else "no_match", 0.0, sorted(cands))

    def _dept_prior(self, results: list[Result]) -> Counter:
        return Counter(self.persons.dept[r.canonical_id] for r in results if r.canonical_id)

    def _pick_by_dept(self, res: Result, prior: Counter) -> Result:
        if res.canonical_id or not res.candidates:
            return res
        scores = sorted(((prior.get(self.persons.dept[e], 0) + 0.5, e) for e in res.candidates), reverse=True)
        if len(scores) > 1 and scores[0][0] >= self.m.context_ratio * scores[1][0]:
            return Result(scores[0][1], res.method + "+department_context", 0.8, res.candidates)
        return res

    def _resolve_names(self, names, order, office) -> list[Result]:
        cache: dict[tuple, Result] = {}
        out = []
        for n in names:
            if n is None:
                out.append(None)
                continue
            key = (tn.name_key(n, order), office)
            if key not in cache:
                cache[key] = self.persons.lookup(key[0], office, self.m.fuzzy_min, self.m.fuzzy_margin)
            out.append(cache[key])
        return out

    def _name_field(self, table, col, fld, order, office, out_col) -> None:
        df = self.matched.get(table, self.clean[table]).copy()
        results = self._resolve_names(df[col].tolist(), order, office)
        prior = self._dept_prior([r for r in results if r])
        results = [self._pick_by_dept(r, prior) if r else r for r in results]
        for p, rawv, res in zip(self.prov(df), self.rv(table, fld), results):
            if res:
                self.link("employee", p, fld, rawv, res)
        df[out_col] = obj([r.canonical_id if r else None for r in results], df.index)
        self.matched[table] = df

    def _v1_agents(self, v1: pd.DataFrame) -> None:
        results = []
        names = [a if a is not None and a not in self.handle_to else None for a in v1.agent]
        by_name = self._resolve_names(names, "first_last", None)
        prior = self._dept_prior([r for r in by_name if r] + [r for r in self.handle_to.values()])
        for a, rn in zip(v1.agent, by_name):
            if a is None:
                results.append(None)
            elif a in self.handle_to:
                h = self.handle_to[a]
                results.append(Result(h.canonical_id, "agent_handle", h.confidence, h.candidates))
            else:
                results.append(self._pick_by_dept(rn, prior))
        for p, a, res in zip(self.prov(v1), v1.agent, results):
            if res:
                self.link("employee", p, "agent", a, res)
        v1["assignee_id"] = obj([r.canonical_id if r else None for r in results], v1.index)

    # ------------------------------------------------------------- timesheets
    def _timesheet_people(self, ts) -> None:
        name = f"timesheets.{ts.office.lower()}"
        df = self.clean[name].copy()
        tasks = self.matched["hr_db.tasks"].set_index("task_id")["assignee_id"].to_dict()
        results = self._resolve_names(df.person_name.tolist(), ts.name_order, ts.office)
        # activity profile per department, from rows that matched one person
        prof: dict[str, Counter] = defaultdict(Counter)
        for r, act in zip(results, df.activity):
            if r and r.canonical_id:
                prof[self.persons.dept[r.canonical_id]][act] += 1
        ids = [r.canonical_id if r else None for r in results]
        methods = [r.method if r else "empty" for r in results]
        confs = [r.confidence if r else 0.0 for r in results]

        amb = [i for i, r in enumerate(results) if r and r.canonical_id is None and len(r.candidates) > 1]
        group = [i for i, r in enumerate(results) if r and len(r.candidates) > 1]  # incl. tie-broken rows
        for i in amb:  # same exact name: the task's assignee, else the department's typical activities
            cands, act, tid = results[i].candidates, df.activity.iat[i], df.task_id.iat[i]
            if tid and tasks.get(tid) in cands:
                ids[i], methods[i], confs[i] = tasks[tid], "same_name+task_assignee", 0.9
                continue
            share = sorted(((prof[self.persons.dept[e]][act] + 0.5) / (sum(prof[self.persons.dept[e]].values()) + 1), e)
                           for e in cands)[::-1]
            if share[0][0] >= self.m.context_ratio * share[1][0]:
                ids[i], methods[i], confs[i] = share[0][1], "same_name+activity_profile", 0.8
        self._segment_collisions(df, results, ids, methods, confs, group)

        for i, (p, rawv) in enumerate(zip(self.prov(df), self.rv(name, ts.columns["person"]))):
            if rawv is None:
                continue
            res = Result(ids[i], methods[i], confs[i], results[i].candidates if results[i] else [])
            self.link("employee", p, ts.columns["person"], rawv, res)
        df["employee_id"], df["employee_match"] = obj(ids, df.index), obj(methods, df.index)
        df["employee_confidence"] = confs
        self.matched[name] = df

    def _segment_collisions(self, df, results, ids, methods, confs, group) -> None:
        """Rows of two people with the same name in the same week: a person has one row per activity per
        week and an export lists a person's rows together, so split the block where an activity repeats,
        then give each part the person its resolved rows point to."""
        blocks = defaultdict(list)
        for i in group:
            blocks[(df._source_table.iat[i], df.week_start.iat[i], tuple(results[i].candidates))].append(i)
        for (_t, _w, cands), rows in blocks.items():
            rows.sort(key=lambda i: int(df._source_row_id.iat[i]))
            segs, seen, last_raw = [[]], set(), None
            for i in rows:
                k = (df.activity.iat[i], df.task_id.iat[i])
                raw = (df.person_name.iat[i], df.activity.iat[i], df.task_id.iat[i], df.hours.iat[i])
                if k in seen and raw != last_raw:
                    segs.append([])
                    seen = set()
                seen.add(k)
                segs[-1].append(i)
                last_raw = raw
            labels = []
            for seg in segs:
                votes = Counter(ids[i] for i in seg if ids[i])
                labels.append(votes.most_common(1)[0][0] if votes else None)
            if len(cands) == 2 and len(segs) == 2 and labels.count(None) == 1:
                known = next(l for l in labels if l)
                other = next(c for c in cands if c != known)
                labels = [l or other for l in labels]
            for seg, lab in zip(segs, labels):
                for i in seg:
                    if ids[i] is None and lab:
                        ids[i], methods[i], confs[i] = lab, "same_name+row_group", 0.6

    # ============================================================== customers
    def resolve_customers(self) -> None:
        crm = self.matched["crm.accounts"].copy()
        canonical = {c: c for c in crm.customer_ref}
        recs = crm.sort_values("customer_ref").to_dict("records")
        for r in recs:
            r["key"] = tn.company_key(r["name"])
            r["core"] = tn.company_core(r["key"])
        by_owner = defaultdict(list)
        for r in recs:
            by_owner[r["account_manager_id"]].append(r)
        for owner, block in by_owner.items():
            if owner is None:
                continue
            for i, a in enumerate(block):
                for b in block[i + 1:]:
                    if canonical[b["customer_ref"]] != b["customer_ref"]:
                        continue
                    rule = self._same_company(a, b)
                    if not rule:
                        continue
                    if a["segment"] and b["segment"] and a["segment"] != b["segment"]:
                        continue
                    canonical[b["customer_ref"]] = canonical[a["customer_ref"]]
                    self.merge("customer", canonical[a["customer_ref"]], (crm._source_table.iat[0], a["customer_ref"]),
                               (crm._source_table.iat[0], b["customer_ref"]), "crm_duplicate_account",
                               f"same account manager {owner}; names '{a['name']}' vs '{b['name']}' ({rule})",
                               0.97 if rule != "fuzzy_name" else 0.9)
        self.canonical_cust = canonical
        crm["customer_id"] = obj(crm.customer_ref.map(canonical), crm.index)
        crm["duplicate_of"] = obj([canonical[c] if canonical[c] != c else None for c in crm.customer_ref], crm.index)
        for p, r in zip(self.prov(crm), crm.itertuples(index=False)):
            c = canonical[r.customer_ref]
            self.link("customer", p, "AccountId", r.customer_ref,
                      Result(c, "crm_id" if c == r.customer_ref else "crm_id_of_merged_duplicate", 1.0 if c == r.customer_ref else 0.95))
        self.matched["crm.accounts"] = crm

        # name index over every CRM record (duplicates included) -> canonical customer
        self.co_key, self.co_core = defaultdict(set), defaultdict(set)
        for r in recs:
            self.co_key[r["key"]].add(canonical[r["customer_ref"]])
            self.co_core[r["core"]].add(canonical[r["customer_ref"]])
        self.co_keys = list(self.co_key)

        v1 = self.matched["helpdesk_v1.tickets"]
        cache, ids = {}, []
        for p, org, ref in zip(self.prov(v1), v1.organization, v1.org_ref):
            if ref is not None and ref in canonical:
                c = canonical[ref]
                res = Result(c, "account_number" if c == ref else "account_number_of_merged_duplicate", 1.0)
            else:
                k = tn.company_key(org or "")
                if k not in cache:
                    cache[k] = self._company_by_name(k)
                res = cache[k]
            self.link("customer", p, "organization", org, res)
            ids.append(res.canonical_id)
        v1["customer_id"] = obj(ids, v1.index)

        v2 = self.matched["supporthub_v2.tickets"]
        ids = []
        for p, ref, rawv in zip(self.prov(v2), v2.account_ref, self.rv("supporthub_v2.tickets", "account.id")):
            c = canonical.get(ref)
            res = Result(c, "account_number" if c == ref else "account_number_of_merged_duplicate", 1.0) if c \
                else Result(None, "unknown_account", 0.0)
            self.link("customer", p, "account.id", rawv, res)
            ids.append(c)
        v2["customer_id"] = obj(ids, v2.index)

    def _same_company(self, a, b) -> str | None:
        if a["key"] == b["key"]:
            return "same_name_ignoring_case_and_punctuation"
        if a["core"] == b["core"] and (a["core"] == a["key"] or b["core"] == b["key"]):
            return "same_name_except_legal_suffix"
        if close(a["key"], b["key"], self.m.fuzzy_min + 4):
            return "fuzzy_name"
        return None

    def _company_by_name(self, key: str) -> Result:
        if not key:
            return Result(None, "empty", 0.0)
        hit = self.co_key.get(key)
        if hit and len(hit) == 1:
            return Result(next(iter(hit)), "company_name", 0.97)
        core = tn.company_core(key)
        hit_core = self.co_core.get(core)
        if not hit and hit_core and len(hit_core) == 1 and core == key:
            return Result(next(iter(hit_core)), "company_name_without_suffix", 0.9)
        cid, info = best_fuzzy(key, self.co_keys, self.co_key, self.m.fuzzy_min, self.m.fuzzy_margin)
        if cid:
            return Result(cid, "fuzzy_company_name", round(0.9 * info / 100, 3))
        if hit_core and len(hit_core) == 1:
            return Result(next(iter(hit_core)), "company_name_without_suffix", 0.85)
        cands = sorted(hit or hit_core or info)
        return Result(None, "ambiguous_company" if cands else "no_match", 0.0, cands)

    # ================================================================ tickets
    def resolve_tickets(self) -> None:
        v1, v2 = self.matched["helpdesk_v1.tickets"], self.matched["supporthub_v2.tickets"]
        tol = pd.Timedelta(seconds=self.m.ticket_time_tolerance_s)
        cutover = pd.Timestamp(self.cfg.tickets.v2.cutover)

        # 1. the same ticket on two overlapping export pages: keep the first page
        first_seen, dup = {}, []
        for p, ref in zip(self.prov(v2), v2.ticket_ref):
            if ref in first_seen:
                dup.append(first_seen[ref])
                self.merge("ticket_record", ref, first_seen[ref][1:], p[1:], "repeated_on_next_export_page",
                           "same ticket_id", 1.0)
            else:
                first_seen[ref] = p
                dup.append(None)
        v2["duplicate_of"] = obj([f"{d[1]}#{d[2]}" if d else None for d in dup], v2.index)

        # 2. migrated tickets -> original HD- id
        v1_ids = set(v1.ticket_ref)
        open_v1 = v1[v1.status.isin(OPEN_TICKET)]
        by_key = defaultdict(list)
        for r in open_v1.itertuples(index=False):
            by_key[(r.customer_id, r.subject)].append(r)
        canon, method, conf = [], [], []
        for r in v2.itertuples(index=False):
            if r.legacy_ref and r.legacy_ref in v1_ids:
                canon.append(r.legacy_ref); method.append("legacy_id"); conf.append(1.0)
            elif r.legacy_ref:
                canon.append(r.ticket_ref); method.append("legacy_id_not_in_old_export"); conf.append(0.5)
            elif r.created_at is not None and pd.Timestamp(r.created_at) < cutover:
                hits = [h for h in by_key.get((r.customer_id, r.subject), [])
                        if abs(pd.Timestamp(h.created_at) - pd.Timestamp(r.created_at)) <= tol]
                if len(hits) == 1:
                    canon.append(hits[0].ticket_ref); method.append("customer+created_at+subject"); conf.append(0.95)
                else:
                    canon.append(r.ticket_ref)
                    method.append("created_before_cutover_but_no_unique_original")
                    conf.append(0.5)
            else:
                canon.append(r.ticket_ref); method.append("new_ticket"); conf.append(1.0)
        v2["ticket_id"], v2["ticket_match"] = obj(canon, v2.index), obj(method, v2.index)
        migrated_to = {}
        for p, r, c, mth, cf in zip(self.prov(v2), v2.itertuples(index=False), canon, method, conf):
            self.link("ticket", p, "ticket_id", r.ticket_ref, Result(c, mth, cf))
            if c != r.ticket_ref and r.duplicate_of is None:
                migrated_to[c] = r.ticket_ref
                self.merge("ticket", c, (v1._source_table.iat[0], c), (p[1], r.ticket_ref),
                           "migrated_to_new_help_desk", f"matched by {mth}", cf)
            if mth.startswith("created_before") or mth.startswith("legacy_id_not"):
                self.issues.append(("match", *p, "legacy_id", r.legacy_ref or "", f"ticket: {mth}", "kept as its own ticket"))
        v1["ticket_id"] = obj(v1.ticket_ref, v1.index)
        v1["migrated_to"] = obj(v1.ticket_ref.map(migrated_to), v1.index)
        for p, ref in zip(self.prov(v1), v1.ticket_ref):
            self.link("ticket", p, "id", ref, Result(ref, "ticket_id", 1.0))
        for r, p in zip(v1.itertuples(index=False), self.prov(v1)):
            if r.status in OPEN_TICKET and r.ticket_ref not in migrated_to:
                self.issues.append(("match", *p, "id", r.ticket_ref, "open in the old export but not found in the new one",
                                    "kept with its old-export status"))

    # =================================================================== tasks
    def resolve_tasks(self) -> None:
        known = set(self.matched["hr_db.tasks"].task_id)
        for p, t in zip(self.prov(self.matched["hr_db.tasks"]), self.matched["hr_db.tasks"].task_id):
            self.link("task", p, "task_key", t, Result(t, "task_key", 1.0))
        for ts in self.cfg.timesheets:
            name = f"timesheets.{ts.office.lower()}"
            df, col = self.matched[name], ts.columns["task"]
            for p, tid, rawv, act in zip(self.prov(df), df.task_id, self.rv(name, col), df.activity):
                if act != "task":
                    continue
                res = Result(tid, "task_reference", 1.0) if tid in known else Result(None, "unknown_task", 0.0)
                self.link("task", p, col, rawv, res)
            df["task_known"] = obj([t in known if t else None for t in df.task_id], df.index)

    # ============================================================ time entries
    def dedupe_time_entries(self) -> None:
        """A week that overlaps two months is exported in both monthly files (and some rows are doubled):
        keep the first copy of each (employee, week, task/activity)."""
        for ts in self.cfg.timesheets:
            name = f"timesheets.{ts.office.lower()}"
            df = self.matched[name]
            order = sorted(range(len(df)), key=lambda i: (df._source_table.iat[i], int(df._source_row_id.iat[i])))
            first: dict[tuple, int] = {}
            dup = [None] * len(df)
            for i in order:
                if df.employee_id.iat[i] is None or df.week_start.iat[i] is None:
                    continue
                k = (df.employee_id.iat[i], df.week_start.iat[i], df.task_id.iat[i], df.activity.iat[i])
                if k in first:
                    j = first[k]
                    dup[i] = f"{df._source_table.iat[j]}#{df._source_row_id.iat[j]}"
                    same_file = df._source_table.iat[i] == df._source_table.iat[j]
                    rule = "doubled_row_in_same_file" if same_file else "week_repeated_in_next_monthly_export"
                    if abs((df.hours.iat[i] or 0) - (df.hours.iat[j] or 0)) > 1e-9:
                        self.issues.append(("match", df._source.iat[i], df._source_table.iat[i], df._source_row_id.iat[i],
                                            "hours", tn.fmt(df.hours.iat[i]),
                                            f"repeat of {dup[i]} with different hours ({tn.fmt(df.hours.iat[j])})",
                                            "kept first copy"))
                    self.merge("time_entry_row", k[0], (df._source_table.iat[j], df._source_row_id.iat[j]),
                               (df._source_table.iat[i], df._source_row_id.iat[i]), rule,
                               f"same employee, week {tn.fmt(k[1])}, {k[3]} {k[2] or ''}".strip(), 1.0)
                else:
                    first[k] = i
            df["duplicate_of"] = obj(dup, df.index)

    # ===================================================================== run
    def run(self) -> dict[str, pd.DataFrame]:
        self.resolve_people()
        self.resolve_customers()
        self.resolve_tickets()
        self.resolve_tasks()
        self.dedupe_time_entries()
        for name, df in self.clean.items():
            self.matched.setdefault(name, df.copy())
        return self.matched

    def links_frame(self) -> pd.DataFrame:
        return pd.DataFrame(self.links, columns=LINK_COLS)

    def merges_frame(self) -> pd.DataFrame:
        return pd.DataFrame(self.merges, columns=MERGE_COLS)
