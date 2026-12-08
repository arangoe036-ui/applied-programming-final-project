"""Checks for the benchmark question set (questions/bramblecote_v1.yaml)."""
from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
QUESTIONS = ROOT / "questions" / "bramblecote_v1.yaml"
SEED_DIR = ROOT / "data" / "bramblecote" / "seed7"
TRUTH_DB = SEED_DIR / "ground_truth" / "truth.duckdb"
PIPELINE_DB = SEED_DIR / "pipeline" / "crux.duckdb"

CATEGORIES = {"workload", "delays", "projects", "teams", "tickets", "customers", "time", "org", "lookup",
              "unanswerable"}
DIFFICULTIES = {"easy", "medium", "hard"}
ANSWER_TYPES = {"scalar", "set", "ranked", "top1", "table", "unanswerable"}
REQUIRED = {"id", "question", "category", "difficulty", "answer_type", "key_columns", "terms", "gold_sql", "notes"}
FORBIDDEN = re.compile(r"current_date|current_timestamp|\bnow\s*\(|\blatent\b|\btoday\s*\(", re.IGNORECASE)


def _load() -> dict:
    return yaml.safe_load(QUESTIONS.read_text(encoding="utf-8"))


DOC = _load()
ANSWERABLE = [q for q in DOC["questions"] if q.get("gold_sql")]


def test_header():
    assert DOC["version"] == 1
    assert DOC["company"] == "bramblecote"
    assert str(DOC["as_of"]) == "2025-12-31"
    assert len(DOC["questions"]) >= 50


def test_ids_unique():
    ids = [q["id"] for q in DOC["questions"]]
    assert len(ids) == len(set(ids)), [i for i in ids if ids.count(i) > 1]


@pytest.mark.parametrize("q", DOC["questions"], ids=lambda q: q["id"])
def test_fields_valid(q):
    assert REQUIRED <= set(q), REQUIRED - set(q)
    assert re.fullmatch(r"q\d{3}", q["id"])
    assert isinstance(q["question"], str) and q["question"].strip()
    assert q["category"] in CATEGORIES
    assert q["difficulty"] in DIFFICULTIES
    assert q["answer_type"] in ANSWER_TYPES
    assert isinstance(q["key_columns"], list)
    assert isinstance(q["terms"], list)
    unanswerable = q["answer_type"] == "unanswerable"
    assert (q["category"] == "unanswerable") == unanswerable
    if unanswerable:
        assert q["gold_sql"] is None
    else:
        assert isinstance(q["gold_sql"], str) and q["gold_sql"].strip()
        assert q["key_columns"], "answerable questions need key_columns"
        if q["answer_type"] == "scalar":
            assert len(q["key_columns"]) == 1
        assert not FORBIDDEN.search(q["gold_sql"]), "gold SQL must use DATE '2025-12-31', not now()/latent"


@pytest.fixture(scope="module")
def truth_con():
    if not TRUTH_DB.exists():
        pytest.skip(f"{TRUTH_DB} not generated")
    duckdb = pytest.importorskip("duckdb")
    con = duckdb.connect(str(TRUTH_DB), read_only=True)
    yield con
    con.close()


@pytest.fixture(scope="module")
def pipeline_con():
    if not PIPELINE_DB.exists():
        pytest.skip(f"{PIPELINE_DB} not built")
    duckdb = pytest.importorskip("duckdb")
    con = duckdb.connect(str(PIPELINE_DB), read_only=True)
    yield con
    con.close()


@pytest.mark.parametrize("q", ANSWERABLE, ids=lambda q: q["id"])
def test_gold_sql_on_truth(truth_con, q):
    cur = truth_con.execute(q["gold_sql"])
    cols = [d[0] for d in cur.description]
    rows = cur.fetchall()
    assert rows, "gold SQL returned no rows"
    missing = [k for k in q["key_columns"] if k not in cols]
    assert not missing, f"key_columns {missing} not in output {cols}"
    if q["answer_type"] in ("scalar", "top1"):
        assert len(rows) == 1, f"{q['answer_type']} should return exactly one row, got {len(rows)}"


@pytest.mark.parametrize("q", ANSWERABLE, ids=lambda q: q["id"])
def test_gold_sql_on_pipeline(pipeline_con, q):
    pipeline_con.execute(q["gold_sql"]).fetchall()
