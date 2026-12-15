"""Run the whole pipeline: original sources -> 1_raw -> 2_clean -> 3_matched -> 4_unified + crux.duckdb.

The pipeline reads only the `sources/` folder (never `ground_truth/`) and never writes to it.
Every step saves its own copy of the data, so each value can be followed from the original file
to the final database.
"""
from __future__ import annotations

import json
import shutil
import time
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd

from crux import schema

from . import readers
from .ablate import classes
from .clean import ISSUE_COLS, value_map
from .config import Vocabulary, load_config
from .report import write_report
from .unify import write_duckdb

MARKER = ".crux_pipeline"
REPO = Path(__file__).resolve().parents[2]
DEFAULT_CONFIG = REPO / "configs" / "pipeline" / "bramblecote.yaml"


def _csv(df: pd.DataFrame, path: Path) -> None:
    """UTF-8 with BOM so Excel shows accented names correctly."""
    path.parent.mkdir(parents=True, exist_ok=True)
    out = df.copy()
    for c in out.columns:
        if out[c].dtype == object:
            out[c] = out[c].map(lambda v: v if isinstance(v, str) or v is None else _fmt(v))
    out.to_csv(path, index=False, encoding="utf-8-sig")


def _fmt(v):
    from .textnorm import fmt
    if isinstance(v, float) and v != v:
        return None
    return fmt(v)


def _fname(table: str) -> str:
    return table.replace(".", "__") + ".csv"


def _prepare(out: Path) -> None:
    if out.exists() and any(out.iterdir()):
        if not (out / MARKER).exists():
            raise SystemExit(f"{out} is not empty and was not made by the pipeline; choose another --out")
        for child in out.iterdir():  # empty it (not rmdir: the folder may be open in Explorer or a shell)
            shutil.rmtree(child) if child.is_dir() else child.unlink()
    out.mkdir(parents=True, exist_ok=True)
    (out / MARKER).write_text("made by crux.pipeline; safe to delete and rebuild\n", encoding="utf-8")


def ingest(sources: Path, out: Path | None = None, config: Path | None = None, ablate: str | None = None) -> dict:
    """ablate: None (full pipeline) or "cleaning" / "matching" / "both" to swap in the naive
    stand-ins from crux/pipeline/ablate.py (the ablation study, docs/ablation.md)."""
    Cleaner, Matcher, Unifier = classes(ablate)
    sources = Path(sources).resolve()
    if sources.name == "ground_truth" or not (sources / "README.md").exists():
        raise SystemExit(f"{sources} does not look like a sources/ folder")
    out = Path(out).resolve() if out else sources.parent / "pipeline"
    if out == sources or sources in out.parents:
        raise SystemExit("--out must be outside sources/ (the originals are never written to)")
    config = Path(config or DEFAULT_CONFIG)
    cfg = load_config(config)
    _prepare(out)
    t0, timings = time.perf_counter(), {}

    # 0. inventory of the originals
    before = readers.inventory(sources)

    # 1. raw copy
    t = time.perf_counter()
    raw = readers.read_all(sources, cfg)
    for name, df in raw.items():
        _csv(df, out / "1_raw" / _fname(name))
    cols, values = readers.profile(raw)
    _csv(cols, out / "1_raw" / "_profile_columns.csv")
    _csv(values, out / "1_raw" / "_profile_values.csv")
    timings["1_raw"] = time.perf_counter() - t

    # 2. clean copy
    t = time.perf_counter()
    cleaner = Cleaner(cfg, Vocabulary(cfg, sources))
    clean = cleaner.run(raw)
    for name, df in clean.items():
        _csv(df, out / "2_clean" / _fname(name))
    changes = cleaner.changes_frame()
    vmap = value_map(changes)
    decisions = pd.DataFrame(cleaner.decisions)
    _csv(changes, out / "2_clean" / "_changes.csv")
    _csv(vmap, out / "2_clean" / "_value_map.csv")
    _csv(decisions, out / "2_clean" / "_decisions.csv")
    timings["2_clean"] = time.perf_counter() - t

    # 3. matched copy
    t = time.perf_counter()
    matcher = Matcher(cfg, raw, clean)
    matched = matcher.run()
    for name, df in matched.items():
        _csv(df, out / "3_matched" / _fname(name))
    links, merges = matcher.links_frame(), matcher.merges_frame()
    review = links[(links.confidence < cfg.matching.review_below)].copy()
    _csv(links, out / "3_matched" / "_entity_links.csv")
    _csv(merges, out / "3_matched" / "_merge_log.csv")
    _csv(review, out / "3_matched" / "_review_queue.csv")
    timings["3_matched"] = time.perf_counter() - t

    # 4. unified tables + database
    t = time.perf_counter()
    uni = Unifier(matched, cfg)
    tables = uni.build()
    for name, df in tables.items():
        _csv(df, out / "4_unified" / f"{name}.csv")
    dropped = uni.dropped_frame()
    _csv(dropped, out / "4_unified" / "_rows_not_loaded.csv")
    issues = pd.DataFrame(cleaner.issues + matcher.issues + uni.issues, columns=ISSUE_COLS)
    _csv(issues, out / "dq_issues.csv")
    meta = {"entity_links": links, "merge_log": merges, "dq_issues": issues, "changes": changes,
            "value_map": vmap, "decisions": decisions, "rows_not_loaded": dropped}
    write_duckdb(out / "crux.duckdb", tables, meta)
    timings["4_unified"] = time.perf_counter() - t

    after = readers.inventory(sources)
    unchanged = before.equals(after)
    _csv(before.assign(unchanged_after_run=unchanged), out / "0_inventory.csv")
    if not unchanged:
        raise RuntimeError("source files changed during the run")

    summary = {
        "company": cfg.company,
        "sources": str(sources),
        "output": str(out),
        "config": str(config),
        "finished_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "seconds": round(time.perf_counter() - t0, 1),
        "step_seconds": {k: round(v, 1) for k, v in timings.items()},
        "originals_unchanged": unchanged,
        "source_files": len(before),
        "raw_rows": {k: len(v) for k, v in raw.items()},
        "changes": len(changes),
        "entity_links": len(links),
        "unlinked_mentions": int(links.canonical_id.isna().sum()),
        "review_queue": len(review),
        "review_below": cfg.matching.review_below,
        "merges": merges.groupby("rule").size().to_dict(),
        "dq_issues": len(issues),
        "unified_rows": {k: len(v) for k, v in tables.items()},
        "rows_not_loaded": len(dropped),
    }
    if ablate:
        summary["ablate"] = ablate
    (out / "run.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    write_report(out, summary, raw=raw, changes=changes, decisions=decisions, links=links, merges=merges,
                 review=review, issues=issues, tables=tables, dropped=dropped)
    return summary


def check_schema(db: Path) -> list[str]:
    """Columns of crux.duckdb vs the contract; returns a list of problems (empty = matches)."""
    import duckdb
    con = duckdb.connect(str(db), read_only=True)
    try:
        problems = []
        for table in schema.TABLES:
            got = [r[0] for r in con.execute(f"DESCRIBE {table}").fetchall()]
            if got != schema.columns(table):
                problems.append(f"{table}: {got} != {schema.columns(table)}")
        return problems
    finally:
        con.close()
