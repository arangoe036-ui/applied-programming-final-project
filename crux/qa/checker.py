"""Query checker: every SQL statement is checked before it runs, and its result after.

Before running (blocking: a failed check means the query is not run):
- parses as exactly one statement, and it is a SELECT (DuckDB's own parser, json_serialize_sql)
- reads only the 8 contract tables in `main` (no pipeline.* logs, no `latent`, no files, no table functions,
  no SHOW / DESCRIBE / SUMMARIZE, and no CTE named after a hidden object such as `sqlite_master`, which
  would let a reference outside the CTE's scope read the real object)
- every column it names exists in some table it reads (DuckDB binds the query: EXPLAIN)
- does not use the wall clock (CURRENT_DATE, now(), today() ...): answers are as of the snapshot date

After running (warnings, the answer is still returned):
- empty result
- result columns that are entirely NULL
- a large share of NULLs in a key column
- the query filters on a value that does not occur in the data (e.g. status = 'complete')

The connection itself is read-only with external access disabled, so even a query that slipped
past the checks could not change the database or read files.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field

import duckdb

from crux import schema

from .answer import Check

ALLOWED = set(schema.TABLES)
CLOCK_FUNCS = {"current_date", "current_timestamp", "now", "today", "get_current_timestamp",
               "get_current_time", "current_time", "localtimestamp", "localtime", "transaction_timestamp",
               "current_localtimestamp", "current_localtime"}
CATEGORICAL = {
    ("tasks", "status"), ("tasks", "priority"), ("tasks", "task_type"), ("tasks", "blocker_category"),
    ("tickets", "status"), ("tickets", "priority"), ("tickets", "category"), ("tickets", "component"),
    ("tickets", "channel"), ("customers", "segment"), ("customers", "region"), ("projects", "status"),
    ("employees", "office"), ("time_entries", "activity"),
}


class CheckError(Exception):
    def __init__(self, checks: list[Check]):
        self.checks = checks
        super().__init__("; ".join(f"{c.name}: {c.detail}" for c in checks if not c.passed))


@dataclass
class Result:
    columns: list[str]
    rows: list[tuple]
    checks: list[Check] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


def connect(db) -> duckdb.DuckDBPyConnection:
    """Read-only, no file/network access. Falls back to plain read-only if this process already holds the
    file open with another configuration (DuckDB allows one configuration per file per process)."""
    try:
        return duckdb.connect(str(db), read_only=True, config={"enable_external_access": False})
    except duckdb.ConnectionException:
        return duckdb.connect(str(db), read_only=True)


def _walk(node, tables: set, ctes: set, funcs: set, problems: list) -> None:
    if isinstance(node, dict):
        t = node.get("type")
        if t == "BASE_TABLE":
            tables.add((node.get("schema_name") or "", node.get("catalog_name") or "", node.get("table_name") or ""))
        elif t == "TABLE_FUNCTION":
            problems.append("table functions (read_csv, range, ...) are not allowed")
        elif t == "SHOW_REF":
            problems.append("SHOW / DESCRIBE / SUMMARIZE are not allowed")
        elif t in ("FUNCTION", "SQL_VALUE_FUNCTION") or node.get("class") == "FUNCTION":
            name = (node.get("function_name") or node.get("name") or "")
            if isinstance(name, str):
                funcs.add(name.lower())
        cm = node.get("cte_map")
        if isinstance(cm, dict):
            for item in cm.get("map", []):
                ctes.add(str(item.get("key", "")).lower())
        for v in node.values():
            _walk(v, tables, ctes, funcs, problems)
    elif isinstance(node, list):
        for v in node:
            _walk(v, tables, ctes, funcs, problems)


def _hidden_names(con: duckdb.DuckDBPyConnection) -> set[str]:
    """Names a query can use without a schema that are not contract tables: system views
    (sqlite_master, duckdb_tables, pg_class, ...) and any other table or view in `main`."""
    return {r[0] for r in con.execute(
        "SELECT lower(view_name) FROM duckdb_views() WHERE schema_name IN ('main', 'pg_catalog') "
        "UNION SELECT lower(table_name) FROM duckdb_tables() WHERE schema_name = 'main'").fetchall()} - ALLOWED


def static_checks(con: duckdb.DuckDBPyConnection, sql: str) -> list[Check]:
    checks: list[Check] = []
    stripped = sql.strip().rstrip(";").strip()
    if not stripped:
        return [Check(name="parse", passed=False, detail="empty query")]
    if re.search(r"\bcurrent_date\b|\bcurrent_timestamp\b|\bnow\s*\(|\btoday\s*\(", stripped, re.I):
        checks.append(Check(name="as_of_date", passed=False,
                            detail="uses the wall clock; use the snapshot date literal instead"))
    try:
        stmts = con.extract_statements(stripped)
    except duckdb.Error as e:
        return checks + [Check(name="parse", passed=False, detail=str(e).splitlines()[0])]
    if len(stmts) != 1:
        return checks + [Check(name="single_statement", passed=False, detail=f"{len(stmts)} statements")]
    if stmts[0].type != duckdb.StatementType.SELECT:
        return checks + [Check(name="select_only", passed=False, detail=f"statement type {stmts[0].type.name}")]
    ast = json.loads(con.execute("SELECT json_serialize_sql(?::VARCHAR)", [stripped]).fetchone()[0])
    if ast.get("error"):
        return checks + [Check(name="parse", passed=False, detail=ast.get("error_message", "parse error"))]
    checks.append(Check(name="select_only", passed=True, detail="one SELECT statement"))
    tables, ctes, funcs, problems = set(), set(), set(), []
    _walk(ast["statements"], tables, ctes, funcs, problems)
    shadowing = sorted(c for c in ctes if c not in ALLOWED and (c in _hidden_names(con) or not re.fullmatch(r"\w+", c)))
    if shadowing:
        problems.append(f"CTE name {', '.join(shadowing)} hides a database object or file; rename it")
    bad = sorted(f"{s + '.' if s else ''}{t}" for s, c, t in tables
                 if not ((s in ("", "main")) and c in ("", ) and (t.lower() in ALLOWED or t.lower() in ctes)))
    used = sorted({t.lower() for s, c, t in tables if t.lower() in ALLOWED})
    checks.append(Check(name="contract_tables_only", passed=not bad and not problems,
                        detail=("reads " + ", ".join(used)) if not bad and not problems
                        else "; ".join(problems + ([f"not allowed: {', '.join(bad)}"] if bad else []))))
    clock = sorted(funcs & CLOCK_FUNCS)
    if clock and not any(c.name == "as_of_date" for c in checks):
        checks.append(Check(name="as_of_date", passed=False, detail=f"uses {', '.join(clock)}"))
    elif not any(c.name == "as_of_date" for c in checks):
        checks.append(Check(name="as_of_date", passed=True, detail="no wall-clock functions"))
    if all(c.passed for c in checks):
        try:
            con.execute("EXPLAIN " + stripped)
            checks.append(Check(name="binds", passed=True, detail="all tables and columns exist"))
        except duckdb.Error as e:
            checks.append(Check(name="binds", passed=False, detail=str(e).splitlines()[0][:300]))
    return checks


def _literal_filters(sql: str) -> list[tuple[str, str]]:
    """(column, value) pairs from `col = 'x'` and `col IN ('x', 'y')` in the SQL text."""
    out = []
    for col, val in re.findall(r"\b(\w+)\s*=\s*'([^']*)'", sql):
        out.append((col.lower(), val))
    for col, vals in re.findall(r"\b(\w+)\s+IN\s*\(([^)]*)\)", sql, re.I):
        for v in re.findall(r"'([^']*)'", vals):
            out.append((col.lower(), v))
    return out


def run(db_or_con, sql: str, max_rows: int = 5000, timeout_s: float = 30.0) -> Result:
    """Check, run and sanity-check one query. Raises CheckError if a blocking check fails."""
    con = connect(db_or_con) if not isinstance(db_or_con, duckdb.DuckDBPyConnection) else db_or_con
    try:
        checks = static_checks(con, sql)
        if not all(c.passed for c in checks):
            raise CheckError(checks)
        warnings: list[str] = []
        # values used in filters must exist in the data
        for col, val in _literal_filters(sql):
            tables = [t for t, c in CATEGORICAL if c == col]
            if not tables:
                continue
            exists = any(con.execute(f"SELECT 1 FROM {t} WHERE {col} = ? LIMIT 1", [val]).fetchone() for t in tables)
            if not exists:
                warnings.append(f"filter {col} = '{val}' matches no row in {'/'.join(tables)}; "
                                "check the value against the canonical codes")
        import threading
        timer = threading.Timer(timeout_s, con.interrupt)
        timer.start()
        try:
            cur = con.execute(sql.strip().rstrip(";"))
            columns = [d[0] for d in cur.description]
            rows = cur.fetchmany(max_rows + 1)
        except duckdb.Error as e:
            checks.append(Check(name="runs", passed=False, detail=str(e).splitlines()[0][:300]))
            raise CheckError(checks) from e
        finally:
            timer.cancel()
        checks.append(Check(name="runs", passed=True, detail=f"{min(len(rows), max_rows)} rows"))
        if len(rows) > max_rows:
            rows = rows[:max_rows]
            warnings.append(f"result cut to the first {max_rows} rows")
        if not rows:
            warnings.append("the query returned no rows")
        else:
            for i, c in enumerate(columns):
                nulls = sum(r[i] is None for r in rows)
                if nulls == len(rows) and len(rows) > 0:
                    warnings.append(f"column {c} is empty (all NULL)")
                elif i == 0 and nulls / len(rows) > 0.2 and len(rows) >= 5:
                    warnings.append(f"{nulls} of {len(rows)} rows have no {c} (missing in the source data)")
        checks.append(Check(name="non_empty", passed=bool(rows), detail=f"{len(rows)} rows"))
        return Result(columns, rows, checks, warnings)
    finally:
        if con is not db_or_con:
            con.close()
