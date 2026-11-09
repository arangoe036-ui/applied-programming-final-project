"""Week 3: ingestion, cleaning, matching and the unified database."""
from __future__ import annotations

import csv
import json
import shutil
from pathlib import Path

import duckdb
import pandas as pd
import pytest

from crux import schema
from crux.generator.config import load_config as load_company
from crux.generator.generate import generate
from crux.pipeline import readers
from crux.pipeline.evaluate import evaluate
from crux.pipeline.run import check_schema, ingest

REPO = Path(__file__).resolve().parents[1]
COMPANY = REPO / "configs" / "companies" / "bramblecote.yaml"


def _read(path: Path) -> pd.DataFrame:
    return pd.read_csv(path, dtype=str, keep_default_na=False, encoding="utf-8-sig")


@pytest.fixture(scope="module")
def run(tmp_path_factory):
    data = tmp_path_factory.mktemp("bramblecote") / "seed7"
    generate(load_company(COMPANY), 7, data)
    before = readers.inventory(data / "sources")
    summary = ingest(data / "sources")
    scores = evaluate(data)
    return {"data": data, "pl": data / "pipeline", "before": before, "summary": summary, "scores": scores}


def test_originals_untouched(run):
    after = readers.inventory(run["data"] / "sources")
    assert run["before"].equals(after)
    assert run["summary"]["originals_unchanged"]
    inv = _read(run["pl"] / "0_inventory.csv")
    assert len(inv) == len(after) and set(inv.unchanged_after_run) == {"True"}


def test_every_step_keeps_its_own_copy(run):
    pl = run["pl"]
    for name, n in run["summary"]["raw_rows"].items():
        f = name.replace(".", "__") + ".csv"
        raw, clean, matched = (_read(pl / step / f) for step in ("1_raw", "2_clean", "3_matched"))
        assert len(raw) == len(clean) == len(matched) == n, name
        for col in readers.PROV:  # same rows in the same order at every step
            assert raw[col].tolist() == clean[col].tolist() == matched[col].tolist(), (name, col)
    for t in schema.TABLES:
        assert (pl / "4_unified" / f"{t}.csv").exists()
    for f in ["2_clean/_changes.csv", "2_clean/_value_map.csv", "3_matched/_entity_links.csv",
              "3_matched/_merge_log.csv", "dq_issues.csv", "README.md", "run.json", "crux.duckdb"]:
        assert (pl / f).exists(), f


def test_raw_copy_is_exact(run):
    src = run["data"] / "sources" / "timesheets" / "london" / "2025-03_clockwise.csv"
    with open(src, encoding="utf-8", newline="") as fh:
        original = list(csv.DictReader(fh))
    raw = _read(run["pl"] / "1_raw" / "timesheets__london.csv")
    raw = raw[raw._source_table == "timesheets/london/2025-03_clockwise.csv"]
    assert raw.drop(columns=readers.PROV).to_dict("records") == original


def test_every_change_is_logged(run):
    pl = run["pl"]
    raw, clean = _read(pl / "1_raw" / "hr_db__tasks.csv"), _read(pl / "2_clean" / "hr_db__tasks.csv")
    changes = _read(pl / "2_clean" / "_changes.csv")
    for raw_col, clean_col in [("status", "status"), ("priority", "priority"), ("assignee", "assignee_ref"),
                               ("est_hours", "estimated_hours"), ("created", "created_at")]:
        differs = int((raw[raw_col] != clean[clean_col]).sum())
        logged = changes[(changes.source == "hr_db") & (changes.raw_column == raw_col) & (changes.clean_column == clean_col)]
        assert len(logged) == differs, raw_col
        assert (logged.raw_value != logged.clean_value).all()


def test_contract_schema(run):
    assert check_schema(run["pl"] / "crux.duckdb") == []
    con = duckdb.connect(str(run["pl"] / "crux.duckdb"), read_only=True)
    try:
        main = {r[0] for r in con.execute("SELECT table_name FROM information_schema.tables WHERE table_schema='main'").fetchall()}
        logs = {r[0] for r in con.execute("SELECT table_name FROM information_schema.tables WHERE table_schema='pipeline'").fetchall()}
    finally:
        con.close()
    assert main == set(schema.TABLES)  # Person B only sees the contract tables
    assert {"entity_links", "merge_log", "dq_issues", "changes"} <= logs


def test_provenance_points_at_raw_rows(run):
    pl = run["pl"]
    raw_keys = set()
    for name in run["summary"]["raw_rows"]:
        df = _read(pl / "1_raw" / (name.replace(".", "__") + ".csv"))
        raw_keys |= set(zip(df._source_table, df._source_row_id))
    for t in schema.TABLES:
        df = _read(pl / "4_unified" / f"{t}.csv")
        missing = set(zip(df._source_table, df._source_row_id)) - raw_keys
        assert not missing, (t, list(missing)[:3])


def test_refuses_the_answer_key_folder(run):
    with pytest.raises(SystemExit):
        ingest(run["data"] / "ground_truth")


def test_name_collisions_not_merged(run):
    facts = json.loads((run["data"] / "ground_truth" / "planted_facts.json").read_text(encoding="utf-8"))["facts"]
    emp = _read(run["pl"] / "4_unified" / "employees.csv").set_index("employee_id")
    for pair in facts["name_collisions"]["pairs"]:
        a, b = pair["employee_ids"]
        assert a in emp.index and b in emp.index
        assert emp.at[a, "full_name"] == emp.at[b, "full_name"] == pair["name"]


def test_matching_quality(run):
    s = run["scores"]
    assert s["entity_f1"] >= 0.999
    assert s["entity_precision"] >= 0.9995
    for d in s["duplicates"]:
        assert d["precision"] == 1.0 and d["recall"] == 1.0, d
    assert s["cells_equal"] >= 0.999


def test_planted_facts_survive_the_pipeline(run):
    checks = _read(run["data"] / "evaluation" / "planted_facts.csv")
    failed = checks[checks.passed != "True"]
    assert failed.empty, failed.to_dict("records")


def test_same_result_without_the_answer_key_nearby(run, tmp_path):
    """Copy only sources/ somewhere else (no ground_truth/ anywhere near it) and rerun:
    the output must be identical, so the pipeline cannot be using the answer key."""
    isolated = tmp_path / "isolated" / "sources"
    shutil.copytree(run["data"] / "sources", isolated)
    ingest(isolated)
    for t in schema.TABLES:
        a = _read(run["pl"] / "4_unified" / f"{t}.csv")
        b = _read(isolated.parent / "pipeline" / "4_unified" / f"{t}.csv")
        assert a.equals(b), t


def test_refuses_foreign_output_folder(run, tmp_path):
    foreign = tmp_path / "mine"
    foreign.mkdir()
    (foreign / "notes.txt").write_text("keep me", encoding="utf-8")
    with pytest.raises(SystemExit):
        ingest(run["data"] / "sources", foreign)
    assert (foreign / "notes.txt").exists()
