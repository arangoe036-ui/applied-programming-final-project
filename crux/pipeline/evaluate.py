"""Score a pipeline run against the generator's answer key (ground_truth/). Only this module reads it.

Writes <data>/evaluation/:
  README.md              summary
  entity_matching.csv    precision / recall / F1 of every linked field, vs ground_truth/entity_truth.csv
  entity_errors.csv      every wrong or missed link (for error analysis)
  duplicates.csv         duplicate people / accounts found vs planted
  table_accuracy.csv     crux.duckdb vs truth.duckdb: rows matched, missing, extra per table
  column_accuracy.csv    share of equal values per column on matched rows
  planted_facts.csv      the generator's planted-fact checks, run on crux.duckdb instead of the truth
  answer_agreement.csv   key business queries: same answer from crux.duckdb and truth.duckdb?
"""
from __future__ import annotations

import json
from pathlib import Path

import duckdb
import pandas as pd

from crux import schema
from crux.generator import verify

from .config import load_config
from .run import DEFAULT_CONFIG, _csv

TIME_TOLERANCE_S = 61  # legacy rows store times to the minute; the help desks to the second
KEYS = {t: [c for c, typ in cols if "PRIMARY KEY" in typ] for t, cols in schema.TABLES.items()}
KEYS["time_entries"] = ["employee_id", "week_start", "task_id", "activity"]


def _prf(correct: int, predicted: int, truth: int) -> tuple[float, float, float]:
    p = correct / predicted if predicted else 1.0
    r = correct / truth if truth else 1.0
    f = 2 * p * r / (p + r) if p + r else 0.0
    return round(p, 4), round(r, 4), round(f, 4)


def entity_scores(gt: Path, pl: Path, cfg) -> tuple[pd.DataFrame, pd.DataFrame, int]:
    truth = pd.read_csv(gt / "entity_truth.csv", dtype=str, keep_default_na=False)
    links = pd.read_csv(pl / "3_matched" / "_entity_links.csv", dtype=str, keep_default_na=False, encoding="utf-8-sig")
    logical = {}
    for ts in cfg.timesheets:
        logical[ts.columns["person"]] = "person"
        logical[ts.columns["task"]] = "task"
    links["field"] = links.apply(lambda r: logical.get(r.field, r.field) if r.source == "timesheets" else r.field, axis=1)
    key = ["entity_type", "source", "source_table", "source_row_id", "field"]
    j = truth.merge(links[key + ["canonical_id", "method", "confidence", "candidates"]], on=key, how="outer", indicator=True)
    extra = int((j._merge == "right_only").sum())  # links the answer key has no mention for
    j = j[j._merge != "right_only"].copy()
    j["predicted"] = j.canonical_id.fillna("") != ""
    j["correct"] = j.predicted & (j.canonical_id == j.true_id)
    rows = []
    for (et, src, fld), g in j.groupby(["entity_type", "source", "field"]):
        p, r, f = _prf(int(g.correct.sum()), int(g.predicted.sum()), len(g))
        rows.append({"entity_type": et, "source": src, "field": fld, "mentions": len(g), "linked": int(g.predicted.sum()),
                     "correct": int(g.correct.sum()), "wrong": int((g.predicted & ~g.correct).sum()),
                     "missed": int((~g.predicted).sum()), "precision": p, "recall": r, "f1": f})
    for et, g in list(j.groupby("entity_type")) + [("ALL", j)]:
        p, r, f = _prf(int(g.correct.sum()), int(g.predicted.sum()), len(g))
        rows.append({"entity_type": et, "source": "ALL", "field": "ALL", "mentions": len(g), "linked": int(g.predicted.sum()),
                     "correct": int(g.correct.sum()), "wrong": int((g.predicted & ~g.correct).sum()),
                     "missed": int((~g.predicted).sum()), "precision": p, "recall": r, "f1": f})
    errors = j[~j.correct][key + ["raw_value", "true_id", "canonical_id", "method", "confidence", "candidates"]]
    return pd.DataFrame(rows), errors, extra


def duplicate_scores(gt: Path, pl: Path) -> pd.DataFrame:
    cl = pd.read_csv(gt / "corruption_log.csv", dtype=str, keep_default_na=False)
    planted = cl[cl.kind == "duplicate_record"]
    merges = pd.read_csv(pl / "3_matched" / "_merge_log.csv", dtype=str, keep_default_na=False, encoding="utf-8-sig")
    rows = []
    for etype, src in [("employee", "hr_db"), ("customer", "crm")]:
        want = {(r.clean_value, r.dirty_value) for r in planted[planted.source == src].itertuples()}
        got = {(r.canonical_id, r.merged_source_row_id) for r in merges[merges.entity_type == etype].itertuples()}
        p, r, f = _prf(len(want & got), len(got), len(want))
        rows.append({"entity_type": etype, "planted_duplicates": len(want), "merged": len(got), "correct": len(want & got),
                     "precision": p, "recall": r, "f1": f,
                     "wrong_merges": "; ".join(f"{a}<-{b}" for a, b in sorted(got - want)),
                     "missed": "; ".join(f"{a}<-{b}" for a, b in sorted(want - got))})
    return pd.DataFrame(rows)


def _equal(a: pd.Series, b: pd.Series, sql_type: str) -> pd.Series:
    both_null = a.isna() & b.isna()
    if sql_type.startswith("TIMESTAMP"):
        diff = (pd.to_datetime(a) - pd.to_datetime(b)).abs()
        return both_null | (diff <= pd.Timedelta(seconds=TIME_TOLERANCE_S))
    if sql_type.startswith("DOUBLE"):
        return both_null | ((a.astype(float) - b.astype(float)).abs() < 1e-6)
    return both_null | (a.astype(object) == b.astype(object))


def table_scores(truth_db: Path, crux_db: Path) -> tuple[pd.DataFrame, pd.DataFrame]:
    t_con = duckdb.connect(str(truth_db), read_only=True)
    c_con = duckdb.connect(str(crux_db), read_only=True)
    trows, crows = [], []
    try:
        for table, cols in schema.TABLES.items():
            names = [c for c, _ in cols]
            t = t_con.execute(f"SELECT {', '.join(names)} FROM {table}").df()
            c = c_con.execute(f"SELECT {', '.join(names)} FROM {table}").df()
            key = KEYS[table]
            for df in (t, c):
                parts = [df[k].map(lambda v: "" if pd.isna(v) else str(v)) for k in key]
                df["_k"] = ["|".join(p) for p in zip(*parts)]
            dup = int(c._k.duplicated().sum())
            m = t.merge(c, on="_k", how="outer", suffixes=("_t", "_c"), indicator=True)
            both = m[m._merge == "both"]
            trows.append({"table": table, "rows_truth": len(t), "rows_crux": len(c), "matched": len(both),
                          "missing_in_crux": int((m._merge == "left_only").sum()),
                          "extra_in_crux": int((m._merge == "right_only").sum()), "duplicate_keys_in_crux": dup,
                          "row_recall": round(len(both) / len(t), 4) if len(t) else 1.0,
                          "row_precision": round(len(both) / len(c), 4) if len(c) else 1.0})
            for col, typ in cols:
                if col in key:
                    continue
                eq = _equal(both[f"{col}_t"], both[f"{col}_c"], typ)
                bad = both[~eq]
                ex = "; ".join(f"{k}: truth={a!s} crux={b!s}" for k, a, b in
                               bad[["_k", f"{col}_t", f"{col}_c"]].head(3).itertuples(index=False))
                crows.append({"table": table, "column": col, "compared": len(both), "equal": int(eq.sum()),
                              "accuracy": round(float(eq.mean()), 4) if len(both) else 1.0, "examples_of_differences": ex})
    finally:
        t_con.close()
        c_con.close()
    return pd.DataFrame(trows), pd.DataFrame(crows)


ANSWERS = {
    "overloaded employees (1.25x team median)": verify.SQL_OVERLOADED,
    "delay causes": verify.SQL_DELAY_CAUSE,
    "project delay rates": verify.SQL_PROJECT_DELAY,
    "team delay rates": verify.SQL_TEAM_DELAY,
    "recurring issues": verify.SQL_RECURRING,
}


def answer_agreement(truth_db: Path, crux_db: Path, as_of: str) -> pd.DataFrame:
    delayed = verify.DELAYED.format(as_of=as_of)
    rows = []
    for name, sql in ANSWERS.items():
        q = sql.format(delayed=delayed) if "{delayed}" in sql else sql
        res = []
        for db in (truth_db, crux_db):
            con = duckdb.connect(str(db), read_only=True)
            try:
                res.append(con.execute(q).fetchall())
            finally:
                con.close()
        width = 3 if name == "recurring issues" else 1  # what identifies an answer row
        t_rows, c_rows = ([tuple(_round(x) for x in r) for r in rs] for rs in res)
        t_keys, c_keys = ([r[0] if width == 1 else r[:width] for r in rs] for rs in (t_rows, c_rows))
        rows.append({"question": name, "rows_truth": len(t_rows), "rows_crux": len(c_rows),
                     "same_answer_rows": set(map(str, t_keys)) == set(map(str, c_keys)),
                     "same_first_answer": bool(t_rows and c_rows) and (t_rows[0] == c_rows[0] or t_rows[0][width:] == c_rows[0][width:]),
                     "identical_values": sorted(map(str, t_rows)) == sorted(map(str, c_rows)),
                     "truth_top_3": "; ".join(map(str, t_keys[:3])), "crux_top_3": "; ".join(map(str, c_keys[:3]))})
    return pd.DataFrame(rows)


def _round(x):
    return round(x, 6) if isinstance(x, float) else x


def evaluate(data_dir: Path, pipeline_dir: Path | None = None, out: Path | None = None, config: Path | None = None) -> dict:
    data_dir = Path(data_dir)
    gt, pl = data_dir / "ground_truth", Path(pipeline_dir or data_dir / "pipeline")
    out = Path(out or data_dir / "evaluation")
    out.mkdir(parents=True, exist_ok=True)
    cfg = load_config(config or DEFAULT_CONFIG)
    facts = json.loads((gt / "planted_facts.json").read_text(encoding="utf-8"))

    ent, errors, extra = entity_scores(gt, pl, cfg)
    dups = duplicate_scores(gt, pl)
    tables, columns = table_scores(gt / "truth.duckdb", pl / "crux.duckdb")
    con = duckdb.connect(str(pl / "crux.duckdb"), read_only=True)
    try:
        checks = verify.run_checks(con, facts["facts"], facts["as_of"])
    finally:
        con.close()
    planted = pd.DataFrame([{"check": c.name, "passed": c.ok, "detail": c.detail} for c in checks])
    answers = answer_agreement(gt / "truth.duckdb", pl / "crux.duckdb", facts["as_of"])

    for name, df in [("entity_matching", ent), ("entity_errors", errors), ("duplicates", dups),
                     ("table_accuracy", tables), ("column_accuracy", columns), ("planted_facts", planted),
                     ("answer_agreement", answers)]:
        _csv(df, out / f"{name}.csv")

    overall = ent[(ent.entity_type == "ALL")].iloc[0]
    by_type = ent[ent.source == "ALL"][["entity_type", "mentions", "correct", "wrong", "missed", "precision", "recall", "f1"]]
    summary = {
        "entity_f1": float(overall.f1), "entity_precision": float(overall.precision), "entity_recall": float(overall.recall),
        "entity_mentions": int(overall.mentions), "entity_wrong": int(overall.wrong), "entity_missed": int(overall.missed),
        "links_without_answer_key_entry": extra,
        "duplicates": dups[["entity_type", "precision", "recall"]].to_dict("records"),
        "column_accuracy_min": float(columns.accuracy.min()), "cells_equal": float(
            (columns.equal.sum() / columns.compared.sum()) if columns.compared.sum() else 1.0),
        "planted_checks_passed": f"{int(planted.passed.sum())}/{len(planted)}",
        "answers_identical": f"{int(answers.identical_values.sum())}/{len(answers)}",
    }
    (out / "evaluation.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    _write_readme(out, data_dir, summary, by_type, dups, tables, columns, planted, answers, errors)
    return summary


def _md(df: pd.DataFrame) -> str:
    if df.empty:
        return "_none_\n"
    lines = ["| " + " | ".join(map(str, df.columns)) + " |", "|" + "---|" * len(df.columns)]
    for r in df.itertuples(index=False):
        lines.append("| " + " | ".join(str(v).replace("|", "/") for v in r) + " |")
    return "\n".join(lines) + "\n"


def _write_readme(out, data_dir, s, by_type, dups, tables, columns, planted, answers, errors) -> None:
    worst = columns[columns.accuracy < 1].sort_values("accuracy").head(10)
    failed = planted[~planted.passed]
    text = f"""# Evaluation: pipeline vs answer key

Data: `{data_dir}`. This compares `pipeline/crux.duckdb` and `pipeline/3_matched/_entity_links.csv`
with `ground_truth/`. The pipeline itself never reads `ground_truth/`.

## Headline

- **Entity matching:** F1 **{s['entity_f1']:.4f}** over {s['entity_mentions']:,} mentions
  ({s['entity_wrong']} wrong, {s['entity_missed']} left unlinked)
- **Cell accuracy** of the final tables vs the truth: **{s['cells_equal']:.2%}**. Times are compared within {TIME_TOLERANCE_S} s,
  because legacy rows only store minutes.
- **Planted facts recoverable from crux.duckdb:** {s['planted_checks_passed']} checks pass
- **Business answers identical to the answer key:** {s['answers_identical']}

## Entity matching by type

{_md(by_type)}
Per source and field: `entity_matching.csv`. Every error: `entity_errors.csv` ({len(errors)} rows).
{s['links_without_answer_key_entry']} links have no entry in the answer key. These are references inside merged duplicate
records (e.g. the manager of a duplicate HR row) and are not scored.

## Duplicate records

{_md(dups)}
## Final tables vs truth

{_md(tables)}
Columns below 100%:

{_md(worst[['table', 'column', 'accuracy', 'examples_of_differences']])}
## Planted facts, checked on crux.duckdb

{'All checks pass.' if failed.empty else _md(failed)}

## Same answer as the answer key?

The generator's own check queries, run on both databases. `identical_values` ignores row order, because
rows with equal counts can come back in either order.

{_md(answers)}
**Caveat:** the same team wrote the generator and the pipeline, so these scores are an upper bound.
Unseen real data will have mess this pipeline was not built for.
"""
    (out / "README.md").write_text(text, encoding="utf-8")
