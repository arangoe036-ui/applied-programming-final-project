"""Write the answer key: truth.duckdb (canonical schema + hidden `latent` schema) and side files."""
from __future__ import annotations

import json
from pathlib import Path

import duckdb
import pandas as pd

from crux import schema

from .world import missing

LATENT_TABLES = {
    "people": "people",
    "tasks": "task_latent",
    "customers": "customer_latent",
    "tickets": "ticket_latent",
}


def _keystr(x) -> str:
    return "" if missing(x) else str(x)


def _base_type(sql_type: str) -> str:
    return sql_type.split()[0]


def load_canonical(con: duckdb.DuckDBPyConnection, world, provenance: dict[str, pd.DataFrame] | None = None) -> None:
    """Create every canonical table and insert the world's truth rows (with provenance columns)."""
    for table, cols in schema.TABLES.items():
        df = getattr(world, table).copy()
        if provenance and table in provenance:
            prov = provenance[table].copy()
            key = [c for c in df.columns if c in prov.columns and not c.startswith("_")]
            for k in key:  # string keys so NULL (e.g. time_entries.task_id) matches NULL
                df[f"__k_{k}"] = df[k].map(_keystr)
                prov[f"__k_{k}"] = prov[k].map(_keystr)
            kcols = [f"__k_{k}" for k in key]
            df = df.merge(prov.drop(columns=key), on=kcols, how="left").drop(columns=kcols)
            if df["_source"].isna().any():
                raise ValueError(f"{table}: {int(df['_source'].isna().sum())} rows have no provenance")
        for c, _ in schema.PROVENANCE:
            if c not in df.columns:
                df[c] = "generator"
        con.execute(f"DROP TABLE IF EXISTS {table}")
        con.execute(schema.ddl(table))
        names = schema.columns(table)
        types = dict(cols + schema.PROVENANCE)
        select = ", ".join(f"CAST({c} AS {_base_type(types[c])}) AS {c}" for c in names)
        con.register("_df", df[names])
        con.execute(f"INSERT INTO {table} SELECT {select} FROM _df")
        con.unregister("_df")


def write_truth(world, provenance: dict[str, pd.DataFrame], entity_truth: pd.DataFrame,
                corruption_log: pd.DataFrame, out_dir: Path) -> Path:
    gt = out_dir / "ground_truth"
    gt.mkdir(parents=True, exist_ok=True)
    db_path = gt / "truth.duckdb"
    if db_path.exists():
        db_path.unlink()
    con = duckdb.connect(str(db_path))
    try:
        load_canonical(con, world, provenance)
        con.execute("CREATE SCHEMA latent")
        for name, attr in LATENT_TABLES.items():
            con.register("_df", getattr(world, attr))
            con.execute(f"CREATE TABLE latent.{name} AS SELECT * FROM _df")
            con.unregister("_df")
    finally:
        con.close()

    entity_truth.to_csv(gt / "entity_truth.csv", index=False)
    corruption_log.to_csv(gt / "corruption_log.csv", index=False)
    cfg = world.cfg
    payload = {
        "company": cfg.company.name,
        "seed": world.seed,
        "as_of": cfg.as_of.isoformat(),
        "noise_level": cfg.noise.level,
        "note": "Answer key. Never give this folder to the pipeline or the question-answering side.",
        "facts": world.facts,
    }
    (gt / "planted_facts.json").write_text(json.dumps(payload, indent=2, default=str), encoding="utf-8")
    return db_path
