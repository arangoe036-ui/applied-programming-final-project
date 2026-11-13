"""Local web UI: `crux serve data/bramblecote/seed7` -> http://127.0.0.1:8765

Standard library only (http.server). Endpoints:
  GET  /                       the page (crux/qa/static/index.html)
  POST /api/ask   {"question"} -> Answer JSON (docs/contracts/answer_format.md)
  GET  /api/trace?source=&table=&row=  -> one cited row as it is in the original file
  GET  /api/info               -> company, as-of date, example questions
Binds to 127.0.0.1 only: it is a demo tool, not a server for a network.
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
EXAMPLES = [
    "Who is the most overloaded person on Lighthouse?",
    "What's holding Riverbed up the most?",
    "Which team has the worst delay rate, and what's the leading blocker behind its delayed tasks?",
    "Which customers keep reporting the same problem?",
    "When was the incident spike on Conduit?",
    "Is Falcon on track?",
    "How many hours did Bedrock log last quarter?",
    "Who are our five biggest ticket filers this year?",
    "What share of tickets created last quarter were resolved within 24 hours?",
    "What is the average salary on Riverbed?",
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
        out["llm_available"] = self.engine.planner.llm is not None
        return out

    def trace(self, source: str, table: str, row: str) -> dict:
        if self.tracer is None:
            return {"found": False, "error": "sources/ folder not found next to the database"}
        with self._lock:
            t = self.tracer.trace(source, table, row)
        return json.loads(json.dumps(asdict(t), default=str))

    def info(self) -> dict:
        d = self.engine.d
        return {"company": d.handbook.get("company", {}).get("name", d.company), "as_of": d.as_of,
                "examples": EXAMPLES, "database": str(self.db), "llm_available": self.engine.planner.llm is not None}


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


def serve(data: Path, db: Path | None = None, port: int = 8765, use_llm: bool | None = None, open_browser: bool = True):
    app = App(data, db, use_llm)
    httpd = ThreadingHTTPServer(("127.0.0.1", port), make_handler(app))
    url = f"http://127.0.0.1:{port}"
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
