"""Step 4 - build the unified tables (contract schema in crux/schema.py) and write crux.duckdb.

Survivorship rules when records are merged:
- people / customers: the lowest-ID record wins; its empty fields are filled from the merged duplicates.
- tickets migrated between help desks: the new help desk's values win (latest state); empty fields
  are filled from the old export.
- time entries: the first copy wins (earliest monthly file, then row number).
Disagreements between merged records are written to dq_issues.
"""
from __future__ import annotations

from pathlib import Path

import duckdb
import pandas as pd

from crux import schema

from .readers import PROV
from . import textnorm as tn

PIPELINE_SCHEMA = "pipeline"


class Unifier:
    def __init__(self, matched: dict[str, pd.DataFrame], cfg):
        self.m, self.cfg = matched, cfg
        self.issues: list[tuple] = []
        self.dropped: list[dict] = []

    def issue(self, prov, field, value, issue, action) -> None:
        self.issues.append(("unify", *prov, field, tn.fmt(value), issue, action))

    def _survive(self, df: pd.DataFrame, id_col: str, dup_col: str, fields: list[str], etype: str) -> pd.DataFrame:
        keep = df[df[dup_col].isna()].copy().set_index(id_col, drop=False)
        for r in df[df[dup_col].notna()].to_dict("records"):
            c = r[dup_col]
            for f in fields:
                mine, theirs = keep.at[c, f], r[f]
                if _empty(mine) and not _empty(theirs):
                    keep.at[c, f] = theirs
                elif not _empty(mine) and not _empty(theirs) and mine != theirs:
                    self.issue(_prov(r), f, theirs,
                               f"merged {etype} record disagrees with {c} ({tn.fmt(mine)})", f"kept {c}'s value")
        return keep.reset_index(drop=True)

    def build(self) -> dict[str, pd.DataFrame]:
        m, out = self.m, {}
        out["departments"] = m["hr_db.departments"].assign()
        out["teams"] = m["hr_db.teams"]

        emp = m["hr_db.employees"].copy()
        emp = self._survive(emp, "employee_id", "duplicate_of",
                            ["email", "preferred_name", "title", "office", "manager_id", "hire_date", "termination_date"],
                            "employee")
        emp["full_name"] = [f"{a} {b}" for a, b in zip(emp.first_name, emp.last_name)]
        out["employees"] = emp

        out["projects"] = m["hr_db.projects"]
        out["tasks"] = m["hr_db.tasks"]

        te = []
        for ts in self.cfg.timesheets:
            df = m[f"timesheets.{ts.office.lower()}"]
            reasons = pd.Series(None, index=df.index, dtype=object)
            reasons[df.duplicate_of.notna()] = "repeat of an earlier row (see merge_log)"
            reasons[df.employee_id.isna() & reasons.isna()] = "person not linked (see dq_issues)"
            bad = df.week_start.isna() | df.activity.isna() | df.hours.isna()
            reasons[bad & reasons.isna()] = "week, activity or hours could not be cleaned"
            unknown_task = (df.activity == "task") & (df.task_known != True)  # noqa: E712
            reasons[unknown_task & reasons.isna()] = "task reference not in the HR task list"
            for r, why in zip(df[PROV].itertuples(index=False, name=None), reasons):
                if isinstance(why, str):
                    self.dropped.append({"table": "time_entries", "source_table": r[1], "source_row_id": r[2], "reason": why})
            te.append(df[reasons.isna()])
        out["time_entries"] = pd.concat(te, ignore_index=True)

        crm = m["crm.accounts"].copy()
        out["customers"] = self._survive(crm, "customer_id", "duplicate_of",
                                         ["segment", "region", "account_manager_id"], "customer")

        v1, v2 = m["helpdesk_v1.tickets"], m["supporthub_v2.tickets"]
        fields = ["customer_id", "assignee_id", "created_at", "resolved_at", "status", "priority", "category",
                  "component", "channel", "subject"]
        new = v2[v2.duplicate_of.isna()].copy()
        old = v1.set_index("ticket_id")
        for i, r in new[new.ticket_id != new.ticket_ref].iterrows():  # migrated: fill gaps from the old export
            o = old.loc[r.ticket_id]
            for f in ["customer_id", "assignee_id", "category", "component", "channel", "subject", "priority"]:
                if _empty(r[f]) and not _empty(o[f]):
                    new.at[i, f] = o[f]
                elif not _empty(r[f]) and not _empty(o[f]) and r[f] != o[f]:
                    self.issue(_prov(r), f, o[f],
                               f"old export of {r.ticket_id} disagrees ({tn.fmt(r[f])})", "kept new help desk value")
        for r in v2[v2.duplicate_of.notna()].to_dict("records"):
            self.dropped.append({"table": "tickets", "source_table": r["_source_table"], "source_row_id": r["_source_row_id"],
                                 "reason": f"same ticket already read from {r['duplicate_of']}"})
        for r in v1[v1.migrated_to.notna()].to_dict("records"):
            self.dropped.append({"table": "tickets", "source_table": r["_source_table"], "source_row_id": r["_source_row_id"],
                                 "reason": f"migrated; the new help desk record {r['migrated_to']} is used"})
        out["tickets"] = pd.concat([v1[v1.migrated_to.isna()][["ticket_id"] + fields + PROV],
                                    new[["ticket_id"] + fields + PROV]], ignore_index=True)

        self.tables = {t: out[t][schema.columns(t)].reset_index(drop=True) for t in schema.TABLES}
        self.check_keys()
        return self.tables

    def check_keys(self) -> None:
        t = self.tables
        for table, cols in schema.TABLES.items():
            pk = [c for c, typ in cols if "PRIMARY KEY" in typ]
            if pk and t[table][pk[0]].duplicated().any():
                raise ValueError(f"{table}: duplicate {pk[0]} after unification")
        for child, col, parent, pcol in schema.FOREIGN_KEYS:
            known = set(t[parent][pcol])
            for r in t[child][t[child][col].notna() & ~t[child][col].isin(known)].to_dict("records"):
                self.issue(_prov(r), col, r[col],
                           f"{child}.{col} points to a missing {parent}", "kept")

    def dropped_frame(self) -> pd.DataFrame:
        return pd.DataFrame(self.dropped, columns=["table", "source_table", "source_row_id", "reason"])


def _prov(r: dict) -> tuple:
    return r["_source"], r["_source_table"], r["_source_row_id"]


def _empty(v) -> bool:
    return v is None or (isinstance(v, float) and v != v) or v is pd.NaT


def write_duckdb(path: Path, tables: dict[str, pd.DataFrame], meta: dict[str, pd.DataFrame]) -> None:
    if path.exists():
        path.unlink()
    con = duckdb.connect(str(path))
    try:
        for table, cols in schema.TABLES.items():
            con.execute(schema.ddl(table))
            types = dict(cols + schema.PROVENANCE)
            names = schema.columns(table)
            df = tables[table][names].astype(object).where(tables[table][names].notna(), None)
            con.register("_df", df)
            select = ", ".join(f"CAST({c} AS {types[c].split()[0]}) AS {c}" for c in names)
            con.execute(f"INSERT INTO {table} SELECT {select} FROM _df")
            con.unregister("_df")
        con.execute(f"CREATE SCHEMA {PIPELINE_SCHEMA}")
        for name, df in meta.items():
            con.register("_df", df.astype(object).where(df.notna(), None) if len(df) else df)
            con.execute(f"CREATE TABLE {PIPELINE_SCHEMA}.{name} AS SELECT * FROM _df")
            con.unregister("_df")
    finally:
        con.close()
