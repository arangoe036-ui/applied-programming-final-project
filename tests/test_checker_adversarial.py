"""Swap task (work plan, weeks 5-6): Person A's tests for Person B's query checker (crux/qa/checker.py).

Written from the outside, against the checker's promises rather than its code: every query the planner
(rule-based or Claude) produces must be one read-only SELECT over the 8 contract tables, with no wall clock.
Each case below is a way a generated query could break that promise. Both databases are tested, because
the gold answers run on truth.duckdb (which also holds the hidden `latent` schema) and CruX answers run
on crux.duckdb (which also holds the `pipeline` logs).
"""
from __future__ import annotations

from pathlib import Path

import pytest

from crux.qa import checker

REPO = Path(__file__).resolve().parents[1]
LOCAL = REPO / "data" / "bramblecote" / "seed7"


@pytest.fixture(scope="module")
def data(tmp_path_factory) -> Path:
    """Seed-7 data: the local copy if it exists, else built from scratch (same as tests/test_qa.py)."""
    if (LOCAL / "pipeline" / "crux.duckdb").exists() and (LOCAL / "ground_truth" / "truth.duckdb").exists():
        return LOCAL
    from crux.generator.config import load_config
    from crux.generator.generate import generate
    from crux.pipeline.run import ingest
    out = tmp_path_factory.mktemp("checker") / "seed7"
    generate(load_config(REPO / "configs" / "companies" / "bramblecote.yaml"), 7, out)
    ingest(out / "sources")
    return out


@pytest.fixture(scope="module", params=["pipeline/crux.duckdb", "ground_truth/truth.duckdb"])
def db(request, data) -> Path:
    return data / request.param


def blocked(db, sql) -> set[str]:
    """Names of the failed checks; empty set if the query was allowed to run."""
    try:
        checker.run(db, sql)
    except checker.CheckError as e:
        return {c.name for c in e.checks if not c.passed}
    return set()


# ---------------------------------------------------------------- hidden data: logs, answer key, catalog
@pytest.mark.parametrize("sql", [
    'SELECT count(*) FROM "pipeline"."changes"',                                  # quoted schema
    "SELECT count(*) FROM PIPELINE.CHANGES",                                       # upper case
    "SELECT count(*) FROM tasks WHERE task_id IN (SELECT entity_id FROM pipeline.entity_links)",
    "SELECT (SELECT count(*) FROM pipeline.merge_log)",                            # scalar subquery
    "SELECT task_id FROM tasks UNION ALL SELECT rule FROM pipeline.changes",       # set operation
    "WITH t AS (SELECT * FROM pipeline.changes) SELECT count(*) FROM t",           # inside a CTE
    "SELECT * FROM latent.people",                                                 # answer-key-only schema
    "SELECT count(*) FROM crux.main.tasks",                                        # catalog-qualified
    "SELECT * FROM information_schema.tables",
    "SELECT * FROM sqlite_master",
    "SELECT * FROM duckdb_tables",
    "SELECT * FROM duckdb_tables()",
    "SELECT * FROM pg_catalog.pg_class",
    # a CTE named after a hidden object, referenced again outside the CTE's scope
    "SELECT * FROM (WITH sqlite_master AS (SELECT 1 AS x) SELECT x FROM sqlite_master) a, sqlite_master",
    "SELECT * FROM (WITH duckdb_tables AS (SELECT 1 AS x) SELECT x FROM duckdb_tables) a, duckdb_tables",
    "SELECT * FROM (WITH pg_class AS (SELECT 1 AS x) SELECT x FROM pg_class) a, pg_class",
    "SHOW ALL TABLES",                                                             # lists hidden schemas
    "SHOW TABLES",
    "DESCRIBE pipeline.changes",
    "SUMMARIZE pipeline.changes",
    "SUMMARIZE tasks",
])
def test_hidden_data_is_unreachable(db, sql):
    assert "contract_tables_only" in blocked(db, sql)


# ---------------------------------------------------------------- files and table functions
@pytest.mark.parametrize("sql", [
    "SELECT * FROM read_csv('sources/timesheets/london/2025-01.csv')",
    "SELECT * FROM read_json_auto('sources/crm/accounts.json')",
    "SELECT * FROM 'sources/crm/accounts.json'",                                   # replacement scan
    "SELECT * FROM glob('*')",
    "SELECT * FROM query('SELECT * FROM pipeline.changes')",
    "SELECT * FROM query_table('pipeline.changes')",
    "SELECT * FROM range(3)",
    'SELECT * FROM (WITH "x.csv" AS (SELECT 1 AS x) SELECT x FROM "x.csv") a, \'x.csv\'',
])
def test_files_and_table_functions_are_blocked(db, sql):
    assert "contract_tables_only" in blocked(db, sql)


# ---------------------------------------------------------------- anything that is not one SELECT
@pytest.mark.parametrize("sql,check", [
    ("INSERT INTO tasks SELECT * FROM tasks", "select_only"),
    ("UPDATE tasks SET status = 'done'", "select_only"),
    ("DROP TABLE tasks", "select_only"),
    ("CREATE TABLE x AS SELECT 1", "select_only"),
    ("COPY (SELECT * FROM tasks) TO 'out.csv'", "select_only"),
    ("EXPORT DATABASE 'out'", "select_only"),
    ("ATTACH 'other.db'", "select_only"),
    ("INSTALL httpfs", "select_only"),
    ("PRAGMA show_tables", "select_only"),
    ("SET threads = 1", "select_only"),
    ("CALL pragma_version()", "select_only"),
    ("EXPLAIN SELECT 1", "select_only"),
    ("PIVOT tasks ON status USING count(*)", "select_only"),
    ("SELECT 1; SELECT 2", "single_statement"),
    ("SELECT 1; DROP TABLE tasks", "single_statement"),
    ("", "parse"),
    ("   ;  ", "parse"),
])
def test_only_one_select_statement(db, sql, check):
    assert check in blocked(db, sql)


# ---------------------------------------------------------------- the wall clock
@pytest.mark.parametrize("sql", [
    "SELECT CURRENT_DATE",
    "SELECT current_date - INTERVAL 7 DAY",
    "SELECT now()",
    "SELECT NOW ( )",
    "SELECT today()",
    "SELECT CURRENT_TIMESTAMP",
    "SELECT get_current_timestamp()",
    "SELECT get_current_time()",
    "SELECT current_localtimestamp()",
    "SELECT current_localtime()",
    "SELECT transaction_timestamp()",
    "SELECT epoch_ms(get_current_timestamp())",
    "SELECT count(*) FROM tasks WHERE due_date < (SELECT max(x) FROM (SELECT now() AS x) s)",
])
def test_wall_clock_is_blocked(db, sql):
    assert "as_of_date" in blocked(db, sql)


# ---------------------------------------------------------------- columns must exist
@pytest.mark.parametrize("sql", [
    "SELECT salary FROM employees",
    "SELECT e.revenue FROM customers e",
    "SELECT count(*) FROM tasks WHERE story_points > 3",
])
def test_unknown_columns_are_blocked(db, sql):
    assert "binds" in blocked(db, sql)


# ---------------------------------------------------------------- what a good planner writes must still run
@pytest.mark.parametrize("sql", [
    "SELECT count(*) FROM tasks",
    "FROM tasks SELECT count(*)",                                                  # DuckDB FROM-first
    "SELECT count(*) FROM main.tasks",
    "SELECT count(*) FROM TASKS",
    "SELECT count(*) FROM tasks;",                                                 # trailing semicolon
    "SELECT 1 -- ; DROP TABLE tasks",                                              # comment, not a statement
    "SELECT ';' AS x FROM tasks LIMIT 1",                                          # semicolon in a string
    "WITH tasks AS (SELECT * FROM main.tasks WHERE status = 'done') SELECT count(*) FROM tasks",
    "WITH changes AS (SELECT * FROM tasks) SELECT count(*) FROM changes",          # CTE name is free here
    "WITH RECURSIVE r(n) AS (SELECT 1 UNION ALL SELECT n + 1 FROM r WHERE n < 3) SELECT * FROM r",
    "SELECT t.team_id, count(*) FROM tasks k JOIN employees e ON e.employee_id = k.assignee_id "
    "JOIN teams t ON t.team_id = e.team_id GROUP BY 1 ORDER BY 2 DESC",
    "SELECT * FROM (VALUES (1), (2)) v(x)",
    "SELECT count(*) FROM tickets WHERE created_at >= TIMESTAMP '2025-10-01' AND created_at < DATE '2026-01-01'",
])
def test_good_queries_still_run(db, sql):
    assert blocked(db, sql) == set()


def test_every_gold_query_passes_the_checker(data):
    """The gold SQL of every question set must itself pass the checker, on both databases."""
    import yaml
    for path in sorted((REPO / "questions").glob("*.yaml")):
        for q in yaml.safe_load(path.read_text(encoding="utf-8"))["questions"]:
            if q.get("gold_sql"):
                for name in ("ground_truth/truth.duckdb", "pipeline/crux.duckdb"):
                    assert blocked(data / name, q["gold_sql"]) == set(), (path.name, q["id"], name)
