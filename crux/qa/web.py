"""Local web UI: `crux serve data/bramblecote/seed7` -> http://127.0.0.1:8765

Standard library only (http.server). Endpoints:
  GET  /                       the page (crux/qa/static/index.html)
  POST /api/ask   {"question"} -> Answer JSON (docs/contracts/answer_format.md)
  GET  /api/trace?source=&table=&row=  -> one cited row as it is in the original file
  GET  /api/info               -> company, as-of date, example questions
Binds to 127.0.0.1 by default: it is a demo tool, not a server for a network. Inside Docker,
pass --host 0.0.0.0 so the published port can reach it.
"""
from __future__ import annotations

import json
import threading
from dataclasses import asdict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from .engine import Engine

STATIC = Path(__file__).parent / "static"
# Shown on the home page (each one checked to give a good answer; the salary one shows an honest refusal)
EXAMPLES = [
    ("Workload", "Who is overloaded right now?"), ("Workload", "Who is the most overloaded person on Lighthouse?"),
    ("Delays", "Why are tasks running late?"), ("Teams", "Which team is understaffed?"),
    ("Projects", "Is Falcon on track?"), ("Projects", "Which project is most behind schedule?"),
    ("Customers", "Which customers keep reporting the same problem?"), ("Support", "When was the incident spike on Conduit?"),
    ("Teams", "Tell me about Riverbed"), ("Projects", "How is Falcon doing?"),
    ("Customers", "Which customer complains the most?"), ("Support", "What is the most common ticket category?"),
    ("Support", "Which day of the week gets the most tickets?"), ("Support", "How long does it take to close a ticket, in days?"),
    ("Support", "Who resolved tickets the fastest?"), ("Time", "How many hours did Bedrock log last quarter?"),
    ("People", "Who manages the most people?"), ("People", "Who joined most recently?"),
    ("Support", "What's the oldest open ticket?"), ("People", "How many people left the company this year?"),
    ("Delays", "What's holding Riverbed up the most?"), ("Workload", "Which team has the most open tasks?"),
    ("Delivery", "What percentage of tasks are bugs?"), ("Delivery", "How many tasks are due next week?"),
    ("Projects", "Who owns Osprey?"), ("Customers", "Which region has the most customers?"),
    ("Support", "What share of this quarter's tickets came in over chat?"), ("Support", "Who handles the most tickets?"),
    ("Support", "Which product area has the most bugs?"), ("Honesty", "What's the average salary on Riverbed?"),
]


class App:
    def __init__(self, data: Path, db: Path | None = None, use_llm: bool | None = None):
        self.data = Path(data)
        self.db = Path(db or self.data / "pipeline" / "crux.duckdb")
        self.engine = Engine(self.db, use_llm=use_llm, handbook=self.data / "sources" / "docs" / "org_handbook.yaml")
        self._tracer = None
        self._lock = threading.Lock()

    @property
    def tracer(self):
        if self._tracer is None and (self.data / "sources").exists():
            from .trace import Tracer
            self._tracer = Tracer(self.data, self.db)
        return self._tracer

    def ask(self, question: str) -> dict:
        with self._lock:
            ans = self.engine.ask(question)
        out = ans.model_dump(mode="json")
        out["read_as"] = self.read_as(question, ans)
        return out

    def read_as(self, question: str, ans) -> list[str]:
        """How the question was understood, in plain words: '"Lighthouse" = Applications team (APPS)'."""
        from .templates import parse
        d = self.engine.d
        kind_names = {"team": "team", "department": "department", "project": "project", "component": "product component",
                      "category": "ticket category", "customer": "customer", "employee": "employee", "blocker": "blocker",
                      "value:priority": "priority", "value:ticket_status": "ticket status", "value:task_status": "task status",
                      "value:channel": "channel", "value:segment": "segment", "value:region": "region", "value:office": "office",
                      "value:activity": "timesheet activity", "value:project_status": "project status"}
        out, seen = [], set()
        for m in parse(question, d).mentions:
            if (m.kind, m.value) in seen or m.kind not in kind_names:
                continue
            seen.add((m.kind, m.value))
            label = d.label(m.kind, m.value) if not m.kind.startswith("value:") else str(m.value).replace("_", " ")
            name = kind_names[m.kind]
            what = f"{label} ({m.value})" if label != m.value and not m.kind.startswith("value:") else label
            out.append(f"“{m.text}” = {name} {what}" if m.text.lower() != str(label).lower() else f"{name}: {what}")
        if ans.interpretation.time_window:
            out.append(f"time period: {ans.interpretation.time_window}")
        return out

    def trace(self, source: str, table: str, row: str) -> dict:
        if self.tracer is None:
            return {"found": False, "error": "sources/ folder not found next to the database"}
        with self._lock:
            t = self.tracer.trace(source, table, row)
        return json.loads(json.dumps(asdict(t), default=str))

    def stats(self) -> list[dict]:
        """Live numbers for the home page, read from the database once."""
        if getattr(self, "_stats", None) is None:
            from .checker import connect
            con = connect(self.db)
            try:
                q = lambda sql: con.execute(sql).fetchone()[0]
                systems = q("SELECT count(DISTINCT _source) FROM (SELECT _source FROM employees UNION ALL SELECT _source FROM time_entries "
                            "UNION ALL SELECT _source FROM customers UNION ALL SELECT _source FROM tickets)")
                out = [("source systems", systems), ("people", q("SELECT count(*) FROM employees")),
                       ("timesheet rows", q("SELECT count(*) FROM time_entries")),
                       ("support tickets", q("SELECT count(*) FROM tickets")), ("customers", q("SELECT count(*) FROM customers"))]
                try:  # mentions of people, customers, tasks and tickets linked across systems by the pipeline
                    out.append(("records matched", q("SELECT count(*) FROM pipeline.entity_links WHERE canonical_id IS NOT NULL")))
                except Exception:
                    out.append(("tasks", q("SELECT count(*) FROM tasks")))
            finally:
                con.close()
            self._stats = [{"label": k, "value": int(v)} for k, v in out]
        return self._stats

    def info(self) -> dict:
        d = self.engine.d
        return {"company": d.handbook.get("company", {}).get("name", d.company), "as_of": d.as_of,
                "examples": [{"topic": t, "q": q} for t, q in EXAMPLES], "stats": self.stats(),
                "llm_available": self.engine.planner.llm is not None}


def make_handler(app: App):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):  # quiet
            pass

        def _send(self, code: int, body: bytes, ctype: str) -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, obj, code: int = 200) -> None:
            self._send(code, json.dumps(obj, default=str).encode("utf-8"), "application/json; charset=utf-8")

        def do_GET(self):
            u = urlparse(self.path)
            if u.path in ("/", "/index.html"):
                return self._send(200, (STATIC / "index.html").read_bytes(), "text/html; charset=utf-8")
            if u.path == "/api/info":
                return self._json(app.info())
            if u.path == "/api/trace":
                q = {k: v[0] for k, v in parse_qs(u.query).items()}
                if not all(k in q for k in ("source", "table", "row")):
                    return self._json({"error": "need source, table and row"}, 400)
                return self._json(app.trace(q["source"], q["table"], q["row"]))
            return self._json({"error": "not found"}, 404)

        def do_POST(self):
            if urlparse(self.path).path != "/api/ask":
                return self._json({"error": "not found"}, 404)
            n = int(self.headers.get("Content-Length") or 0)
            if n > 10_000:
                return self._json({"error": "question too long"}, 413)
            try:
                body = json.loads(self.rfile.read(n) or b"{}")
                question = str(body.get("question", "")).strip()[:500]
            except (ValueError, AttributeError):
                return self._json({"error": "bad JSON"}, 400)
            if not question:
                return self._json({"error": "empty question"}, 400)
            try:
                return self._json(app.ask(question))
            except Exception as e:  # never kill the server on one bad question
                return self._json({"error": f"{type(e).__name__}: {e}"}, 500)

    return Handler


def serve(data: Path, db: Path | None = None, port: int = 8765, use_llm: bool | None = None, open_browser: bool = True,
          host: str = "127.0.0.1"):
    app = App(data, db, use_llm)
    httpd = ThreadingHTTPServer((host, port), make_handler(app))
    url = f"http://{'127.0.0.1' if host == '0.0.0.0' else host}:{port}"
    print(f"CruX UI on {url}  (answering from {app.db}; Ctrl+C to stop)")
    if open_browser:
        import webbrowser
        threading.Timer(0.5, webbrowser.open, [url]).start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
