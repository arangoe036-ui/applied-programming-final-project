"""Tests for the synthetic data generator (Person A, week 2)."""
from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path

import duckdb
import pandas as pd
import pytest

from crux import schema
from crux.generator.config import load_config
from crux.generator.generate import generate
from crux.generator.verify import run_checks

CONFIG = Path(__file__).resolve().parents[1] / "configs" / "companies" / "bramblecote.yaml"


@pytest.fixture(scope="module")
def full(tmp_path_factory) -> Path:
    out = tmp_path_factory.mktemp("full")
    generate(load_config(CONFIG), 7, out)
    return out


def _truth(out: Path) -> duckdb.DuckDBPyConnection:
    return duckdb.connect(str(out / "ground_truth" / "truth.duckdb"), read_only=True)


def _digest(out: Path) -> str:
    """Hash of everything that must be reproducible (xlsx files embed timestamps, so read their cells)."""
    h = hashlib.sha256()
    con = _truth(out)
    for t in schema.TABLES:
        h.update(con.execute(f"SELECT * FROM {t} ORDER BY ALL").df().to_csv(index=False).encode())
    con.close()
    src = out / "sources"
    for p in sorted(src.rglob("*")):
        if p.suffix in {".json", ".csv", ".yaml", ".md"}:
            h.update(p.read_bytes())
        elif p.suffix == ".xlsx":
            h.update(pd.read_excel(p).to_csv(index=False).encode())
        elif p.suffix == ".db":
            c = sqlite3.connect(p)
            for (t,) in c.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"):
                h.update(repr(c.execute(f"SELECT * FROM {t} ORDER BY 1").fetchall()).encode())
            c.close()
    return h.hexdigest()


def test_sizes_match_proposal(full):
    con = _truth(full)
    counts = {t: con.execute(f"SELECT count(*) FROM {t}").fetchone()[0] for t in ["employees", "tasks", "tickets", "customers"]}
    con.close()
    assert counts == {"employees": 300, "tasks": 2000, "tickets": 10000, "customers": 450}


def test_all_planted_facts_recoverable(full):
    facts = json.loads((full / "ground_truth" / "planted_facts.json").read_text(encoding="utf-8"))
    con = _truth(full)
    failed = [c for c in run_checks(con, facts["facts"], facts["as_of"]) if not c.ok]
    con.close()
    assert not failed, [(c.name, c.detail) for c in failed]


def test_three_source_shapes_exist(full):
    src = full / "sources"
    assert (src / "hr_projects.db").exists()
    assert len(list((src / "timesheets").rglob("*.xlsx"))) == 12
    assert len(list((src / "timesheets").rglob("*.csv"))) == 12
    assert (src / "tickets" / "helpdesk_v1" / "tickets_export.json").exists()
    assert len(list((src / "tickets" / "supporthub_v2").glob("page_*.json"))) >= 2
    assert (src / "crm" / "accounts.json").exists()


def test_every_truth_row_has_provenance(full):
    con = _truth(full)
    for t in schema.TABLES:
        bad = con.execute(f"SELECT count(*) FROM {t} WHERE _source IS NULL OR _source = 'generator'").fetchone()[0]
        assert bad == 0, t
    con.close()


def test_entity_truth_points_at_real_entities(full):
    et = pd.read_csv(full / "ground_truth" / "entity_truth.csv")
    con = _truth(full)
    ids = {
        "employee": set(con.execute("SELECT employee_id FROM employees").df().employee_id),
        "customer": set(con.execute("SELECT customer_id FROM customers").df().customer_id),
        "task": set(con.execute("SELECT task_id FROM tasks").df().task_id),
        "ticket": set(con.execute("SELECT ticket_id FROM tickets").df().ticket_id),
    }
    con.close()
    for etype, group in et.groupby("entity_type"):
        assert set(group.true_id) <= ids[etype], etype


def test_duplicate_records_map_to_lower_canonical_id(full):
    log = pd.read_csv(full / "ground_truth" / "corruption_log.csv")
    dups = log[log.kind == "duplicate_record"]
    assert len(dups) > 0
    for r in dups.itertuples():
        assert int(r.clean_value[1:]) < int(r.dirty_value[1:])


def test_name_collisions_are_distinct_people(full):
    facts = json.loads((full / "ground_truth" / "planted_facts.json").read_text(encoding="utf-8"))
    pairs = facts["facts"]["name_collisions"]["pairs"]
    assert len(pairs) == 3
    assert all(a != b for a, b in (p["employee_ids"] for p in pairs))


def test_same_seed_is_reproducible(tmp_path):
    cfg = load_config(CONFIG, scale=0.2)
    a, b = generate(cfg, 3, tmp_path / "a"), generate(cfg, 3, tmp_path / "b")
    assert _digest(a) == _digest(b)


def test_different_seed_differs(tmp_path):
    cfg = load_config(CONFIG, scale=0.2)
    assert _digest(generate(cfg, 3, tmp_path / "a")) != _digest(generate(cfg, 4, tmp_path / "b"))


def test_noise_zero_has_no_random_corruption(tmp_path):
    out = generate(load_config(CONFIG, noise_level=0.0, scale=0.2), 5, tmp_path / "clean")
    log = pd.read_csv(out / "ground_truth" / "corruption_log.csv")
    assert log.empty, log.kind.value_counts().to_dict()


def test_more_noise_means_more_corruption(tmp_path):
    cfg = lambda lvl: load_config(CONFIG, noise_level=lvl, scale=0.2)  # noqa: E731
    lo = len(pd.read_csv(generate(cfg(0.5), 5, tmp_path / "lo") / "ground_truth" / "corruption_log.csv"))
    hi = len(pd.read_csv(generate(cfg(2.0), 5, tmp_path / "hi") / "ground_truth" / "corruption_log.csv"))
    assert hi > 1.5 * lo


def test_refuses_to_overwrite_foreign_folder(tmp_path):
    (tmp_path / "mine.txt").write_text("keep me")
    with pytest.raises(FileExistsError):
        generate(load_config(CONFIG, scale=0.2), 1, tmp_path)
