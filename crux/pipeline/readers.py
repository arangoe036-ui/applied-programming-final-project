"""Step 1 - read every original source file into tables, changing nothing.

Each raw table keeps the source's own column names, every value as text exactly as read
(None for an empty cell), plus three provenance columns:
  _source         system name (hr_db, timesheets, crm, helpdesk_v1, supporthub_v2)
  _source_table   table name, or file path relative to sources/
  _source_row_id  primary key in that system, or the 1-based data row number in a spreadsheet

The SQLite database is opened read-only and every file is hashed before and after the run,
so the originals are provably untouched.
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime
from pathlib import Path

import pandas as pd
from sqlalchemy import create_engine, inspect, text

from .config import PipelineConfig

PROV = ["_source", "_source_table", "_source_row_id"]


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def inventory(sources: Path) -> pd.DataFrame:
    rows = [{"file": p.relative_to(sources).as_posix(), "bytes": p.stat().st_size, "sha256": sha256(p)}
            for p in sorted(sources.rglob("*")) if p.is_file()]
    return pd.DataFrame(rows, columns=["file", "bytes", "sha256"])


def _text(v) -> str | None:
    """Render one raw cell as text without interpreting it."""
    if v is None:
        return None
    if isinstance(v, float):
        if v != v:  # NaN = empty cell
            return None
        s = repr(v)
        return s[:-2] if s.endswith(".0") else s
    if isinstance(v, (pd.Timestamp, datetime)):
        return pd.Timestamp(v).isoformat(sep=" ")
    if isinstance(v, (list, dict)):
        return json.dumps(v, ensure_ascii=False)
    s = str(v)
    return s if s != "" else None


def _frame(records: list[dict], columns: list[str], source: str, table: list[str] | str, row_ids: list) -> pd.DataFrame:
    df = pd.DataFrame([[_text(r.get(c)) for c in columns] for r in records], columns=columns, dtype=object)
    df["_source"] = source
    df["_source_table"] = table
    df["_source_row_id"] = [str(x) for x in row_ids]
    return df


def read_hr(sources: Path, cfg: PipelineConfig) -> dict[str, pd.DataFrame]:
    path = (sources / cfg.hr_db.path).resolve()
    engine = create_engine(f"sqlite:///file:{path.as_posix()}?mode=ro&uri=true")
    out = {}
    try:
        insp = inspect(engine)
        with engine.connect() as con:
            for table in insp.get_table_names():
                cols = [c["name"] for c in insp.get_columns(table)]
                pk = insp.get_pk_constraint(table)["constrained_columns"]
                rows = [dict(r._mapping) for r in con.execute(text(f'SELECT * FROM "{table}"'))]
                ids = [r[pk[0]] for r in rows] if pk else list(range(1, len(rows) + 1))
                out[f"hr_db.{table}"] = _frame(rows, cols, "hr_db", table, ids)
    finally:
        engine.dispose()
    return out


def read_timesheets(sources: Path, cfg: PipelineConfig) -> dict[str, pd.DataFrame]:
    out = {}
    for ts in cfg.timesheets:
        frames = []
        for path in sorted(sources.glob(ts.glob)):
            rel = path.relative_to(sources).as_posix()
            if ts.format == "xlsx":
                df = pd.read_excel(path, dtype=object, sheet_name=0)
            else:
                df = pd.read_csv(path, dtype=str, keep_default_na=False, encoding="utf-8")
            cols = [str(c) for c in df.columns]
            records = df.to_dict("records")
            frames.append(_frame(records, cols, "timesheets", rel, range(1, len(records) + 1)))
        out[f"timesheets.{ts.office.lower()}"] = pd.concat(frames, ignore_index=True) if frames else pd.DataFrame()
    return out


def _flatten(rec: dict, prefix: str = "") -> dict:
    flat = {}
    for k, v in rec.items():
        if isinstance(v, dict):
            flat.update(_flatten(v, f"{prefix}{k}."))
        else:
            flat[f"{prefix}{k}"] = v
    return flat


def _columns(records: list[dict]) -> list[str]:
    cols: dict[str, None] = {}
    for r in records:
        cols.update(dict.fromkeys(r))
    return list(cols)


def read_crm(sources: Path, cfg: PipelineConfig) -> dict[str, pd.DataFrame]:
    rel = cfg.crm.path
    payload = json.loads((sources / rel).read_text(encoding="utf-8"))
    recs = [_flatten(r) for r in payload["records"]]
    return {"crm.accounts": _frame(recs, _columns(recs), "crm", rel, [r["AccountId"] for r in recs])}


def read_tickets(sources: Path, cfg: PipelineConfig) -> dict[str, pd.DataFrame]:
    v1 = cfg.tickets.v1
    recs = [_flatten(r) for r in json.loads((sources / v1.path).read_text(encoding="utf-8"))]
    agents = json.loads((sources / v1.agents).read_text(encoding="utf-8"))
    out = {
        "helpdesk_v1.tickets": _frame(recs, _columns(recs), "helpdesk_v1", v1.path, [r["id"] for r in recs]),
        "helpdesk_v1.agents": _frame(agents, _columns(agents), "helpdesk_v1", v1.agents, [a["handle"] for a in agents]),
    }
    rows, tables, ids = [], [], []
    for path in sorted(sources.glob(cfg.tickets.v2.glob)):
        rel = path.relative_to(sources).as_posix()
        for r in json.loads(path.read_text(encoding="utf-8"))["results"]:
            rows.append(_flatten(r))
            tables.append(rel)
            ids.append(r["ticket_id"])
    out["supporthub_v2.tickets"] = _frame(rows, _columns(rows), "supporthub_v2", tables, ids)
    return out


def read_all(sources: Path, cfg: PipelineConfig) -> dict[str, pd.DataFrame]:
    raw = {}
    raw.update(read_hr(sources, cfg))
    raw.update(read_timesheets(sources, cfg))
    raw.update(read_crm(sources, cfg))
    raw.update(read_tickets(sources, cfg))
    return raw


def profile(raw: dict[str, pd.DataFrame], top: int = 60) -> tuple[pd.DataFrame, pd.DataFrame]:
    """-> (one row per column: counts + examples, the `top` most common values of every column).

    This is what the cleaning rules in configs/pipeline/*.yaml were written from.
    """
    cols, values = [], []
    for name, df in raw.items():
        for c in df.columns:
            if c in PROV:
                continue
            s = df[c]
            vc = s.value_counts(dropna=True)
            cols.append({"table": name, "column": c, "rows": len(s), "empty": int(s.isna().sum()),
                         "distinct": len(vc), "examples": " | ".join(str(v) for v in vc.index[:5])})
            complete = len(vc) <= top
            values += [{"table": name, "column": c, "value": v, "count": int(n), "list_complete": complete}
                       for v, n in vc.head(top).items()]
    return pd.DataFrame(cols), pd.DataFrame(values, columns=["table", "column", "value", "count", "list_complete"])
