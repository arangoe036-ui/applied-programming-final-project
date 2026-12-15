"""Person B: dictionary, time parsing, query checker, planners, engine and answer format."""
from __future__ import annotations

import json
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from crux.generator import verify
from crux.qa import Engine, checker, timeparse
from crux.qa.answer import Answer
from crux.qa.dictionary import Dictionary
from crux.qa.planner import LLMPlanner, LLMPlanOut

REPO = Path(__file__).resolve().parents[1]
LOCAL = REPO / "data" / "bramblecote" / "seed7"
AS_OF = date(2025, 12, 31)


@pytest.fixture(scope="module")
def data(tmp_path_factory) -> Path:
    """Seed-7 data: the local copy if it exists, else built from scratch (CI)."""
    if (LOCAL / "pipeline" / "crux.duckdb").exists() and (LOCAL / "ground_truth" / "truth.duckdb").exists():
        return LOCAL
    from crux.generator.config import load_config
    from crux.generator.generate import generate
    from crux.pipeline.run import ingest
    out = tmp_path_factory.mktemp("qa") / "seed7"
    generate(load_config(REPO / "configs" / "companies" / "bramblecote.yaml"), 7, out)
    ingest(out / "sources")
    return out


@pytest.fixture(scope="module")
def db(data) -> Path:
    return data / "pipeline" / "crux.duckdb"


@pytest.fixture(scope="module")
def eng(db) -> Engine:
    return Engine(db, use_llm=False)


@pytest.fixture(scope="module")
def d(eng) -> Dictionary:
    return eng.d


# ------------------------------------------------------------------ dictionary
@pytest.mark.parametrize("question,kind,value", [
    ("How is Riverbed doing?", "team", "DATA"),
    ("open tasks on Bedrock", "team", "PLAT"),
    ("Is Falcon late?", "project", "FAL"),
    ("tickets about Conduit", "component", "conduit"),
    ("tickets sitting in Solved", "value:ticket_status", "resolved"),
    ("tasks marked Won't Do", "value:task_status", "cancelled"),
    ("P1 tickets", "value:priority", "critical"),
    ("Support Tier 1 headcount", "team", "T1"),
])
def test_dictionary_finds_company_names(d, question, kind, value):
    assert (kind, value) in {(m.kind, m.value) for m in d.find(question)}


def test_common_words_need_a_capital(d):
    assert not [m for m in d.find("which customers keep reporting the same problem") if m.kind == "component"]
    assert [m for m in d.find("tickets about Reporting") if m.kind == "component"]


def test_shared_names_stay_ambiguous(d, db):
    import duckdb
    con = duckdb.connect(str(db), read_only=True)
    name, n = con.execute("SELECT full_name, count(*) FROM employees GROUP BY 1 HAVING count(*) > 1 LIMIT 1").fetchone()
    con.close()
    assert len([m for m in d.find(f"How many people are called {name}?") if m.kind == "employee"]) == n


def test_terms_and_missing_data(d):
    assert d.has_term("Who is burning out?", "overloaded")
    assert d.has_term("which customers keep reporting the same problem", "recurring_issue")
    assert d.missing_data("What is the average salary in Sales?")[0] == "salary"
    assert d.missing_data("How many tickets came by phone?") is None
    assert "1.25" in d.term("overloaded").definition


# ------------------------------------------------------------------ time
@pytest.mark.parametrize("phrase,start,end", [
    ("tickets last quarter", date(2025, 7, 1), date(2025, 10, 1)),
    ("this quarter", date(2025, 10, 1), date(2026, 1, 1)),
    ("in Q2", date(2025, 4, 1), date(2025, 7, 1)),
    ("in the last 90 days", date(2025, 10, 3), date(2026, 1, 1)),
    ("last month", date(2025, 11, 1), date(2025, 12, 1)),
    ("in August", date(2025, 8, 1), date(2025, 9, 1)),
    ("between Aug 11 and Sep 1", date(2025, 8, 11), date(2025, 9, 2)),
    ("since the cutover", date(2025, 7, 1), date(2026, 1, 1)),
    ("before the cutover", None, date(2025, 7, 1)),
    ("in the first half", date(2025, 1, 1), date(2025, 7, 1)),
])
def test_time_windows(phrase, start, end):
    w = timeparse.parse(phrase, AS_OF, date(2025, 7, 1))
    assert w is not None and (w.start, w.end) == (start, end), w


def test_no_time_phrase():
    assert timeparse.parse("Who manages Riverbed?", AS_OF) is None
    assert timeparse.parse("Who may be overloaded?", AS_OF) is None


# ------------------------------------------------------------------ checker
@pytest.mark.parametrize("sql,failed", [
    ("DELETE FROM tasks", "select_only"),
    ("SELECT * FROM pipeline.changes", "contract_tables_only"),
    ("SELECT * FROM latent.employee_load", "contract_tables_only"),
    ("SELECT * FROM read_csv('x.csv')", "contract_tables_only"),
    ("SELECT count(*) FROM tasks WHERE due_date < current_date", "as_of_date"),
    ("SELECT 1; SELECT 2", "single_statement"),
    ("SELECT no_such_column FROM tasks", "binds"),
    ("SELEC 1", "parse"),
])
def test_checker_blocks(db, sql, failed):
    with pytest.raises(checker.CheckError) as e:
        checker.run(db, sql)
    assert failed in {c.name for c in e.value.checks if not c.passed}


def test_checker_passes_and_warns(db):
    ok = checker.run(db, "WITH x AS (SELECT * FROM tasks) SELECT count(*) FROM x")
    assert ok.rows[0][0] > 0 and all(c.passed for c in ok.checks)
    bad = checker.run(db, "SELECT count(*) FROM tasks WHERE status = 'complete'")
    assert any("matches no row" in w for w in bad.warnings)


def test_connection_is_read_only(db):
    con = checker.connect(db)
    try:
        with pytest.raises(Exception):
            con.execute("CREATE TABLE x AS SELECT 1")
    finally:
        con.close()


# ------------------------------------------------------------------ engine: planted facts
def _gold(db, sql):
    con = checker.connect(db)
    try:
        return con.execute(sql).fetchall()
    finally:
        con.close()


def test_overloaded_matches_definition(eng, db):
    a = eng.ask("Who is overloaded right now?")
    assert a.status == "answered" and a.answer_type == "set"
    assert {r["employee_id"] for r in a.rows} == {r[0] for r in _gold(db, verify.SQL_OVERLOADED)}
    assert any(x.term == "overloaded" for x in a.definitions_used)
    assert a.citations and all(c.source and c.source_table and c.source_row_id for c in a.citations)


def test_most_overloaded_on_a_team(eng, db):
    a = eng.ask("Who is the most overloaded person on Lighthouse?")
    gold = [r for r in _gold(db, verify.SQL_OVERLOADED) if r[2] == "APPS"]
    assert a.answer_type == "top1" and a.rows[0]["employee_id"] == gold[0][0]
    assert a.interpretation.filters["team"] == ["APPS"]


def test_top_delay_cause(eng, db):
    gold = _gold(db, verify.SQL_DELAY_CAUSE.format(delayed=verify.DELAYED.format(as_of="2025-12-31")))
    a = eng.ask("What is the top cause of delays?")
    assert a.answer_type == "top1" and a.rows[0]["blocker_category"] == gold[0][0] == "vendor_dependency"


def test_late_project_and_understaffed_team(eng):
    assert eng.ask("Which project is most behind schedule?").rows[0]["project_id"] == "FAL"
    a = eng.ask("Which team is understaffed?")
    assert a.rows[0]["team_id"] == "DATA" and a.rows[0]["top_blocker"] == "resourcing"
    assert "Data Engineering" in a.answer_text


def test_recurring_issues(eng, data, db):
    facts = json.loads((data / "ground_truth" / "planted_facts.json").read_text())["facts"]
    planted = {(c["customer_id"], c["category"], c["component"]) for c in facts["recurring_issue_clusters"]["clusters"]}
    a = eng.ask("Which customers keep reporting the same problem?")
    got = {(r["customer_id"], r["category"], r["component"]) for r in a.rows}
    assert got == {tuple(r[:3]) for r in _gold(db, verify.SQL_RECURRING)} and planted <= got


def test_conduit_spike(eng):
    a = eng.ask("When was the incident spike on Conduit?")
    assert a.rows[0]["week"].isoformat() >= "2025-08-11" and a.rows[0]["vs_median_week"] > 3


def test_lookup_and_aggregate(eng, db):
    a = eng.ask("Who manages Riverbed?")
    assert a.rows[0]["manager_id"] == _gold(db, "SELECT manager_id FROM teams WHERE team_id = 'DATA'")[0][0]
    n = eng.ask("How many open tickets are there?").rows[0]
    gold = _gold(db, "SELECT count(*) FROM tickets WHERE status IN ('new','open','pending_customer','pending_vendor')")
    assert list(n.values())[0] == gold[0][0]
    a = eng.ask("How many tickets did customers open in Q3?")  # 'open' as a verb is not a status
    assert "status" not in a.interpretation.filters


def test_unanswerable_and_unknown(eng):
    a = eng.ask("What is the average salary of engineers?")
    assert a.status == "unanswerable" and a.sql is None
    b = eng.ask("blorp zib?")
    assert b.status == "failed"


def test_same_answer_on_answer_key(data):
    truth = Engine(data / "ground_truth" / "truth.duckdb", use_llm=False,
                   handbook=data / "sources" / "docs" / "org_handbook.yaml")
    crux = Engine(data / "pipeline" / "crux.duckdb", use_llm=False)
    for q in ["Who is overloaded right now?", "Which team is understaffed?", "What is the top cause of delays?"]:
        assert truth.ask(q).sql == crux.ask(q).sql
        assert [r for r in truth.ask(q).rows][:3] == [r for r in crux.ask(q).rows][:3]


# ------------------------------------------------------------------ answer format
def test_answer_format_round_trip(eng):
    a = eng.ask("Which customer opened the most tickets in Q3?")
    j = json.loads(a.to_json())
    for key in ("question", "as_of", "status", "answer_text", "sql", "rows", "citations", "definitions_used",
                "interpretation", "warnings", "checks", "format_version"):
        assert key in j
    assert Answer.model_validate(j).answer_text == a.answer_text
    assert j["interpretation"]["time_window"].startswith("Q3 2025")
    md = a.to_markdown()
    assert "```sql" in md and "**Sources**" in md


# ------------------------------------------------------------------ LLM planner (no network: fake client)
class FakeClient:
    def __init__(self, outs):
        self.outs, self.calls = list(outs), []
        self.messages = SimpleNamespace(parse=self._parse)

    def _parse(self, **kw):
        self.calls.append(kw)
        return SimpleNamespace(stop_reason="end_turn", parsed_output=self.outs.pop(0))


def _out(sql, answerable=True):
    return LLMPlanOut(answerable=answerable, reason_if_unanswerable="" if answerable else "no such data",
                      intent="test", sql=sql, answer_type="scalar", key_columns=["n"], evidence_sql="",
                      terms_used=["open_task", "made_up"], assumptions=["counted all tasks"])


def test_llm_plan_is_checked_and_repaired(db, monkeypatch):
    pytest.importorskip("anthropic")  # optional extra: pip install -e ".[llm]" (CI installs it)
    e = Engine(db, use_llm=False)
    fake = FakeClient([_out("SELECT count(*) AS n FROM pipeline.changes"), _out("SELECT count(*) AS n FROM tasks")])
    e.planner.llm = LLMPlanner(e.d, client=fake)
    monkeypatch.setattr(e.planner.template, "plan", lambda q: None)
    a = e.ask("anything")
    assert a.status == "answered" and a.interpretation.planner == "llm" and a.rows[0]["n"] > 0
    assert len(fake.calls) == 2 and "rejected by the checker" in fake.calls[1]["messages"][0]["content"]
    assert [x.term for x in a.definitions_used] == ["open task"]  # unknown term keys dropped
    assert any("counted all tasks" in w for w in a.warnings)
    assert fake.calls[0]["model"] and "CURRENT_DATE" in fake.calls[0]["system"][0]["text"]


def test_llm_unanswerable(db, monkeypatch):
    pytest.importorskip("anthropic")  # optional extra: pip install -e ".[llm]" (CI installs it)
    e = Engine(db, use_llm=False)
    e.planner.llm = LLMPlanner(e.d, client=FakeClient([_out("", answerable=False)]))
    monkeypatch.setattr(e.planner.template, "plan", lambda q: None)
    assert e.ask("anything").status == "unanswerable"


# ------------------------------------------------------------------ scoring script + citations
def test_grade_rules():
    from crux.score import grade
    assert grade("scalar", ["n"], ["n"], [(42,)], "answered", ["x"], [{"x": 42.004}])[0]
    assert not grade("scalar", ["n"], ["n"], [(42,)], "answered", ["x"], [{"x": 45}])[0]
    assert grade("top1", ["id"], ["id", "v"], [("A", 3), ("B", 2)], "answered", ["k", "n"], [{"k": "A", "n": 9}])[0]
    assert grade("set", ["id"], ["id"], [("A",), ("B",)], "answered", ["k"], [{"k": "B"}, {"k": "A"}])[0]
    assert not grade("set", ["id"], ["id"], [("A",), ("B",)], "answered", ["k"], [{"k": "A"}])[0]
    assert grade("unanswerable", [], [], [], "unanswerable", [], [])[0]
    assert not grade("scalar", ["n"], ["n"], [(1,)], "unanswerable", [], [])[0]


def test_citations_trace_to_original_files(eng, data, db):
    from crux.qa.trace import Tracer
    tr = Tracer(data, db)
    for q in ["How many hours did Bedrock log last quarter?", "How many open tickets are there?",
              "Who is overloaded right now?"]:
        a = eng.ask(q)
        ok, n = tr.verify(a)
        assert n > 0 and ok == n, q
    t = tr.cite(eng.ask("How many hours did Bedrock log last quarter?").citations[0])
    assert t.found and t.raw and any(c["rule"] for c in t.changes)


@pytest.mark.parametrize("name,floor", [("bramblecote_v1.yaml", 0.9), ("bramblecote_v2_holdout.yaml", 0.9)])
def test_benchmark_floor(eng, data, db, tmp_path, name, floor):
    """Regression guard on the (tuned) dev sets; the honest number is v3, scored once (docs/question_answering.md)."""
    from crux.score import score
    path = REPO / "questions" / name
    if not path.exists():
        pytest.skip(f"{name} missing")
    r = score(data, path, db, tmp_path / "out", engine=eng)
    assert r["accuracy"] >= floor, r
    assert (tmp_path / "out" / "per_question.csv").exists()


# ------------------------------------------------------------------ web UI
def test_web_ui_endpoints(data, db):
    import threading
    import urllib.request
    from http.server import ThreadingHTTPServer

    from crux.qa.web import App, make_handler
    app = App(data, db, use_llm=False)
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(app))
    port = httpd.server_address[1]
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{port}"
    try:
        page = urllib.request.urlopen(base + "/").read().decode()
        assert "<title>CruX</title>" in page and "/api/ask" in page
        info = json.loads(urllib.request.urlopen(base + "/api/info").read())
        assert info["as_of"] == "2025-12-31" and info["examples"]
        req = urllib.request.Request(base + "/api/ask", data=json.dumps({"question": "Who manages Riverbed?"}).encode(),
                                     headers={"Content-Type": "application/json"})
        a = json.loads(urllib.request.urlopen(req).read())
        assert a["status"] == "answered" and a["rows"][0]["team_id"] == "DATA" and a["citations"]
        c = a["citations"][0]
        q = f"source={c['source']}&table={c['source_table']}&row={c['source_row_id']}"
        t = json.loads(urllib.request.urlopen(base + "/api/trace?" + q).read())
        assert t["found"] and t["raw"]
        bad = urllib.request.Request(base + "/api/ask", data=b"not json")
        with pytest.raises(urllib.error.HTTPError) as e:
            urllib.request.urlopen(bad)
        assert e.value.code == 400
    finally:
        httpd.shutdown()
        httpd.server_close()


# ------------------------------------------------------------------ no confident wrong answers off-script
@pytest.mark.parametrize("question,status", [
    ("who's the most paying customer", "unanswerable"),      # no revenue data: must not list 450 customers
    ("which project is the most expensive", "unanswerable"),
    ("which employee is the most productive", "unanswerable"),
    ("which customer is the biggest", "failed"),             # 'biggest' by what? say so, don't guess
    ("who is the best engineer", "failed"),
    ("is anyone working on two projects", "failed"),
])
def test_refuses_instead_of_guessing(eng, question, status):
    a = eng.ask(question)
    assert a.status == status and not a.rows, a.answer_text


def test_off_script_questions_answer(eng, db):
    a = eng.ask("which customer complains the most")
    gold = _gold(db, "SELECT customer_id FROM tickets WHERE customer_id IS NOT NULL GROUP BY 1 ORDER BY count(*) DESC, 1 LIMIT 1")
    assert a.rows[0]["customer_id"] == gold[0][0]
    assert eng.ask("what percentage of tasks are bugs").rows[0]["matching"] == \
        _gold(db, "SELECT count(*) FROM tasks WHERE task_type = 'bug'")[0][0]
    assert eng.ask("which day of the week gets the most tickets").rows[0]["weekday"] == \
        _gold(db, "SELECT dayname(created_at) FROM tickets GROUP BY 1 ORDER BY count(*) DESC LIMIT 1")[0][0]
    assert eng.ask("tell me about Riverbed").rows[0]["team_id"] == "DATA"
    assert eng.ask("who joined most recently").rows[0]["hired_on"] == \
        _gold(db, "SELECT max(hire_date) FROM employees WHERE is_active")[0][0]
