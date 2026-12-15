"""Scoring script: run a question set through CruX and grade every answer against the answer key.

    crux score data/bramblecote/seed7                                   # v1 questions, default output
    crux score data/bramblecote/seed7 --questions questions/bramblecote_v2_holdout.yaml
    crux score data/bramblecote/seed7 --db pipeline_ablate_cleaning/crux.duckdb --out evaluation/qa_ablation

Gold answers come from running each question's gold SQL on ground_truth/truth.duckdb. CruX answers
from the pipeline's crux.duckdb, so the score is end to end: a wrong answer can come from the
question-answering side or from the data pipeline. To tell them apart, the gold SQL is also run on
crux.duckdb: `pipeline_ok` = False means the pipeline's data alone already gives a different answer.

Grading by answer_type (the question's, from the gold file):
- scalar:  the gold value appears among the first answer row's values (1% / 0.05 tolerance)
- set / table: same set of key values (key columns matched to CruX's columns by value overlap)
- top1:    same first row key
- ranked:  same keys in the same order (or same set with the same first row)
- unanswerable: CruX says unanswerable
"""
from __future__ import annotations

import json
import math
import time
from collections import defaultdict
from pathlib import Path

import pandas as pd
import yaml

REPO = Path(__file__).resolve().parents[1]
DEFAULT_QUESTIONS = REPO / "questions" / "bramblecote_v1.yaml"


def _norm(v):
    if isinstance(v, float):
        return round(v, 1)
    if hasattr(v, "isoformat"):
        return v.isoformat()[:10]
    return v


def _close(a, b) -> bool:
    try:
        return math.isclose(float(a), float(b), rel_tol=0.01, abs_tol=0.051)
    except (TypeError, ValueError):
        return str(a)[:10] == str(b)[:10]


def grade(answer_type: str, key_columns: list[str], gold_cols: list[str], gold_rows: list,
          status: str, cols: list[str], rows: list[dict]) -> tuple[bool, str]:
    """-> (correct, reason)."""
    if answer_type == "unanswerable":
        return status == "unanswerable", f"status {status}"
    if status == "unanswerable":
        return False, "said unanswerable"
    if status != "answered":
        return False, f"status {status}"
    gk = [gold_cols.index(k) for k in key_columns]
    if answer_type == "scalar":
        ok = bool(rows) and any(_close(v, gold_rows[0][gk[0]]) for v in rows[0].values())
        return ok, "" if ok else f"gold {gold_rows[0][gk[0]]}, got {list(rows[0].values())[:3]}"
    ours = [[r[c] for c in cols] for r in rows]
    idx = []
    for gi in gk:
        gv = {_norm(r[gi]) for r in gold_rows}
        best = max(range(len(cols)), key=lambda c: len(gv & {_norm(r[c]) for r in ours}))
        idx.append(best)
    gold = [tuple(_norm(r[i]) for i in gk) for r in gold_rows]
    mine = [tuple(_norm(r[i]) for i in idx) for r in ours]
    if answer_type == "top1":
        ok = bool(mine) and mine[0] == gold[0]
        return ok, "" if ok else f"gold {gold[0]}, got {mine[0] if mine else None}"
    if answer_type == "ranked":
        ok = mine[:len(gold)] == gold or (set(mine) == set(gold) and bool(mine) and mine[0] == gold[0])
    else:
        ok = set(mine) == set(gold)
    if ok:
        return True, ""
    missing, extra = set(gold) - set(mine), set(mine) - set(gold)
    return False, f"{len(missing)} missing, {len(extra)} extra (gold {len(gold)} rows)"


def score(data: Path, questions: Path | None = None, db: Path | None = None, out: Path | None = None,
          use_llm: bool | None = False, engine=None) -> dict:
    from crux.qa import Engine
    from crux.qa.checker import connect

    data = Path(data)
    questions = Path(questions or DEFAULT_QUESTIONS)
    db = Path(db or data / "pipeline" / "crux.duckdb")
    truth = data / "ground_truth" / "truth.duckdb"
    out = Path(out or data / "evaluation" / f"qa_{questions.stem}")
    out.mkdir(parents=True, exist_ok=True)
    qs = yaml.safe_load(questions.read_text(encoding="utf-8"))["questions"]
    eng = engine or Engine(db, use_llm=use_llm, handbook=data / "sources" / "docs" / "org_handbook.yaml")
    tcon, ccon = connect(truth), connect(db)
    tracer = None
    if (data / "sources").exists():
        from crux.qa.trace import Tracer
        tracer = Tracer(data, db)
    rows = []
    t0 = time.perf_counter()
    try:
        for q in qs:
            gold_cols, gold_rows, pipeline_ok = [], [], True
            if q.get("gold_sql"):
                cur = tcon.execute(q["gold_sql"])
                gold_cols, gold_rows = [d[0] for d in cur.description], cur.fetchall()
                try:
                    alt = ccon.execute(q["gold_sql"]).fetchall()
                    pipeline_ok = sorted(map(str, alt)) == sorted(map(str, gold_rows)) or all(
                        _close(a, b) for x, y in zip(sorted(alt, key=str), sorted(gold_rows, key=str)) for a, b in zip(x, y)) \
                        and len(alt) == len(gold_rows)
                except Exception:
                    pipeline_ok = False
            a = eng.ask(q["question"])
            cv, cn = tracer.verify(a) if tracer else (0, 0)
            ok, why = grade(q["answer_type"], q.get("key_columns") or [], gold_cols, gold_rows,
                            a.status, a.columns, a.rows)
            rows.append({"id": q["id"], "question": q["question"], "category": q.get("category"),
                         "difficulty": q.get("difficulty"), "answer_type": q["answer_type"], "correct": ok,
                         "reason": why, "status": a.status, "intent": a.interpretation.intent,
                         "planner": a.interpretation.planner, "pipeline_ok": pipeline_ok,
                         "citations": a.citation_count, "citations_checked": cn, "citations_found": cv,
                         "warnings": len(a.warnings), "ms": a.elapsed_ms,
                         "answer": a.answer_text[:300], "sql": a.sql})
    finally:
        tcon.close()
        ccon.close()
    df = pd.DataFrame(rows)
    df.to_csv(out / "per_question.csv", index=False, encoding="utf-8-sig")

    def acc(g):
        return {k: f"{int(v.correct.sum())}/{len(v)}" for k, v in df.groupby(g)}
    answered = df[df.status == "answered"]
    summary = {
        "questions": str(questions.relative_to(REPO) if questions.is_relative_to(REPO) else questions),
        "database": str(db),
        "accuracy": round(float(df.correct.mean()), 4),
        "correct": int(df.correct.sum()), "total": len(df),
        "by_difficulty": acc("difficulty"), "by_category": acc("category"), "by_answer_type": acc("answer_type"),
        "by_planner": acc("planner"),
        "answered_with_citations": f"{int((answered.citations > 0).sum())}/{len(answered)}",
        "citations_found_in_original_files": f"{int(df.citations_found.sum())}/{int(df.citations_checked.sum())}",
        "wrong_because_of_pipeline_data": int((~df.correct & ~df.pipeline_ok).sum()),
        "failed_to_plan": int((df.status == "failed").sum()),
        "seconds": round(time.perf_counter() - t0, 1),
    }
    (out / "summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    wrong = df[~df.correct]
    md = [f"# QA score: {summary['questions']}", "",
          f"**Accuracy {summary['correct']}/{summary['total']} = {summary['accuracy']:.1%}** on `{db.name}`", "",
          "| by | result |", "|---|---|"]
    for k in ("by_difficulty", "by_category", "by_answer_type", "by_planner"):
        md.append(f"| {k[3:]} | " + ", ".join(f"{a} {b}" for a, b in summary[k].items()) + " |")
    md += ["", f"Answered with citations: {summary['answered_with_citations']}; cited rows found in the original "
               f"source files: {summary['citations_found_in_original_files']}; wrong because the pipeline's data "
               f"differs from the answer key: {summary['wrong_because_of_pipeline_data']}; could not plan: "
               f"{summary['failed_to_plan']}.", "", "## Wrong answers", ""]
    md += [f"- **{r.id}** ({r.answer_type}) {r.question} -> `{r.intent}`: {r.reason}" for r in wrong.itertuples()] or ["_none_"]
    (out / "README.md").write_text("\n".join(md) + "\n", encoding="utf-8")
    summary["out"] = str(out)
    return summary
