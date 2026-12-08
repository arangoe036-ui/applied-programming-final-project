"""Company dictionary: business terms, value words, and the names people use for things.

Three inputs, merged into one object the planners share:
1. configs/dictionary/<company>.yaml - business terms (definition + SQL), value words, not-in-data words.
2. sources/docs/org_handbook.yaml   - team nicknames, project/component codenames, status labels.
3. the database itself              - team/project/customer/employee names and IDs.

`Dictionary.find(question)` returns every entity mentioned in a question (team, project, ...),
each with the exact text that matched, so the answer can say how the question was read.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

import duckdb
import yaml

REPO = Path(__file__).resolve().parents[2]
DEFAULT_DICTIONARY = REPO / "configs" / "dictionary" / "bramblecote.yaml"

# Single words that are also ordinary English: they only count as a name when written with a capital.
COMMON_WORDS = {
    "pocket", "studio", "compass", "summit", "harbor", "hearth", "sieve", "swift", "kite", "robin",
    "finch", "wren", "canvas", "atlas", "pulse", "beacon", "relay", "tally", "design", "security",
    "finance", "marketing", "mobile", "platform", "applications", "leadership", "sales", "people",
    "engineering", "support", "executive", "product", "billing", "performance", "bug", "integrations",
    "notifications", "reporting", "dashboards", "escalations", "egret", "heron", "ibis", "puffin",
    "plover", "osprey", "falcon", "keystone", "conduit", "front desk", "engine room",
}
# Words that never start a name match (avoid "the Platform" style partial overlaps being dropped).
STOP = {"the", "a", "an", "of", "for", "in", "on", "at", "to", "and", "or"}


def norm(text: str) -> str:
    """Lower case, straight quotes, single spaces."""
    text = text.replace("’", "'").replace("‘", "'").replace("“", '"').replace("”", '"')
    return re.sub(r"\s+", " ", text.strip().lower())


@dataclass
class Term:
    key: str
    definition: str
    synonyms: list[str] = field(default_factory=list)
    sql: str | None = None
    params: dict = field(default_factory=dict)


@dataclass
class Mention:
    kind: str          # team | department | project | component | category | customer | employee | value:<name>
    value: str         # canonical ID / code
    text: str          # the words in the question that matched
    start: int
    end: int
    label: str = ""    # readable name

    def __repr__(self) -> str:
        return f"{self.kind}={self.value} ('{self.text}')"


class Dictionary:
    def __init__(self, path: Path | None = None, db: Path | None = None, handbook: Path | None = None):
        self.path = Path(path or DEFAULT_DICTIONARY)
        cfg = yaml.safe_load(self.path.read_text(encoding="utf-8"))
        self.company = cfg["company"]
        self.as_of = str(cfg["as_of"])
        self.cutover = str(cfg.get("help_desk_cutover") or "")
        self.terms: dict[str, Term] = {}
        for key, t in cfg["terms"].items():
            extra = {k: v for k, v in t.items() if k not in ("definition", "synonyms", "sql")}
            sql = t.get("sql")
            self.terms[key] = Term(key, " ".join(t["definition"].split()), t.get("synonyms", []),
                                   sql.replace("{as_of}", self.as_of) if sql else None, extra)
        self.not_in_data: dict[str, list[str]] = cfg.get("not_in_data", {})
        self.values: dict[str, dict[str, list[str]]] = cfg.get("values", {})
        self.handbook: dict = {}
        self.warnings: list[str] = []
        hb = Path(handbook) if handbook else (self._guess_handbook(Path(db), cfg.get("handbook")) if db else None)
        if hb and hb.exists():
            self.handbook = yaml.safe_load(hb.read_text(encoding="utf-8")) or {}
            hb_date = str(self.handbook.get("data_snapshot_date") or "")
            if hb_date and hb_date != self.as_of:
                self.warnings.append(f"handbook snapshot date {hb_date} differs from dictionary as_of {self.as_of}")
        elif db:
            self.warnings.append("org handbook not found: team nicknames and codenames are not available")
        # entity tables, filled by load_db / load_handbook
        self.labels: dict[str, dict[str, str]] = {}      # kind -> id -> readable name
        self._aliases: list[tuple[str, str, str, bool]] = []  # (alias, kind, id, case_sensitive)
        self._load_handbook()
        if db:
            self.load_db(Path(db))
        self._add_values()
        self._compile()

    # ------------------------------------------------------------------ loading
    @staticmethod
    def _guess_handbook(db: Path, rel: str | None) -> Path | None:
        if not rel:
            return None
        # <data>/pipeline/crux.duckdb or <data>/ground_truth/truth.duckdb -> <data>/sources/<rel>
        for base in (db.parent.parent, db.parent):
            p = base / "sources" / rel
            if p.exists():
                return p
        return None

    def _alias(self, alias: str | None, kind: str, value: str, case_sensitive: bool = False) -> None:
        if alias and str(alias).strip():
            self._aliases.append((str(alias).strip(), kind, value, case_sensitive))

    def _label(self, kind: str, value: str, label: str) -> None:
        self.labels.setdefault(kind, {})[value] = label

    def _load_handbook(self) -> None:
        hb = self.handbook
        for d in hb.get("departments", []):
            self._label("department", d["id"], d["name"])
            self._alias(d["name"], "department", d["id"])
            self._alias(d["id"], "department", d["id"], True)
            for t in d.get("teams", []):
                self._label("team", t["id"], t["name"])
                self._alias(t["name"], "team", t["id"])
                self._alias(t.get("nickname"), "team", t["id"])
                self._alias(t["id"], "team", t["id"], True)
        for p in hb.get("projects", []):
            self._label("project", p["key"], f"{p['name']} ({p.get('codename', p['key'])})")
            self._alias(p["name"], "project", p["key"])
            self._alias(p.get("codename"), "project", p["key"])
            self._alias(p["key"], "project", p["key"], True)
        for c in hb.get("product_components", []):
            self._label("component", c["code"], f"{c['name']} ({c.get('codename', c['code'])})")
            self._alias(c["name"], "component", c["code"])
            self._alias(c.get("codename"), "component", c["code"])
            self._alias(c["code"], "component", c["code"])
        for c in hb.get("ticket_categories", []):
            self._label("category", c["code"], c["label"])
            self._alias(c["label"], "category", c["code"])
            self._alias(c["code"].replace("_", " "), "category", c["code"])
            for k, v in c.items():
                if k not in ("code", "label") and isinstance(v, str):
                    self._alias(v, "category", c["code"])
        for b in hb.get("blocker_categories", []):
            self._label("blocker", b["code"], b["label"])
            self._alias(b["label"], "blocker", b["code"])
            self._alias(b["code"].replace("_", " "), "blocker", b["code"])
        for t in hb.get("task_types", []):
            self._label("task_type", t, t)
        # status labels from each system ("Won't Do", "Solved", "WAITING_ON_CUSTOMER", "P1" ...)
        for group, labels in (hb.get("status_meanings") or {}).items():
            kind = ("value:task_status" if group.startswith("tasks") else
                    "value:ticket_status" if group.startswith("tickets") else
                    "value:priority" if "priority" in group else
                    "value:project_status" if group == "projects" else
                    "value:segment" if "segment" in group else
                    "value:region" if "region" in group else None)
            if not kind:
                continue
            for code, lab in labels.items():
                for lab_ in (lab.values() if isinstance(lab, dict) else [lab]):
                    if kind == "value:priority" and str(lab_).lower() in ("high", "low", "normal"):
                        continue  # bare "high"/"low" are too common; handled by the values section
                    self._alias(str(lab_).replace("_", " "), kind, code)

    def load_db(self, db: Path) -> None:
        con = duckdb.connect(str(db), read_only=True)
        try:
            for tid, name in con.execute("SELECT team_id, name FROM teams").fetchall():
                self.labels.setdefault("team", {}).setdefault(tid, name)
                self._alias(name, "team", tid)
                self._alias(tid, "team", tid, True)
            for did, name in con.execute("SELECT department_id, name FROM departments").fetchall():
                self.labels.setdefault("department", {}).setdefault(did, name)
                self._alias(name, "department", did)
            for pid, name, code in con.execute("SELECT project_id, name, codename FROM projects").fetchall():
                self.labels.setdefault("project", {}).setdefault(pid, f"{name} ({code or pid})")
                self._alias(name, "project", pid)
                self._alias(code, "project", pid)
                self._alias(pid, "project", pid, True)
            for cid, name in con.execute("SELECT customer_id, name FROM customers").fetchall():
                self._label("customer", cid, name)
                self._alias(name, "customer", cid)
                self._alias(cid, "customer", cid, True)
                short = re.sub(r",? (inc\.?|llc|ltd|plc|group|s\.a\.( de c\.v\.)?|corp\.?|gmbh|and sons)$", "", name, flags=re.I)
                if short != name and len(short) > 3:
                    self._alias(short, "customer", cid)
            for eid, full, first, last in con.execute(
                    "SELECT employee_id, full_name, first_name, last_name FROM employees").fetchall():
                self._label("employee", eid, full)
                self._alias(full, "employee", eid)
                self._alias(f"{first} {last}", "employee", eid)
                self._alias(eid, "employee", eid, True)
            self.tables = {t: [r[0] for r in con.execute(
                "SELECT column_name FROM information_schema.columns WHERE table_schema='main' AND table_name=? "
                "ORDER BY ordinal_position", [t]).fetchall()] for (t,) in con.execute(
                "SELECT table_name FROM information_schema.tables WHERE table_schema='main'").fetchall()}
        finally:
            con.close()

    def _add_values(self) -> None:
        for vname, mapping in self.values.items():
            for code, words in mapping.items():
                for w in words:
                    self._alias(w, f"value:{vname}", str(code))

    def _compile(self) -> None:
        # longest alias first so "Data Engineering" beats "Data", "Support Tier 1" beats "Support"
        seen, out = set(), []
        for a, k, v, cs in sorted(self._aliases, key=lambda x: -len(x[0])):
            key = (a if cs else a.lower(), k, v)
            if key in seen:
                continue
            seen.add(key)
            plural = "s?" if not cs and a[-1:].isalpha() and not a.lower().endswith("s") else ""
            pat = r"(?<![\w-])" + re.escape(a if cs else a.lower()).replace(r"\ ", r"[\s_-]+") + plural + r"(?![\w-])"
            out.append((re.compile(pat), a, k, v, cs))
        self._patterns = out

    # ------------------------------------------------------------------ lookups
    def find(self, question: str) -> list[Mention]:
        """All entity / value mentions, longest-first, without overlaps."""
        text = question.replace("’", "'")
        low = text.lower()
        taken = [False] * len(text)
        spans: dict[tuple[int, int], tuple[str, str]] = {}
        found: list[Mention] = []
        for pat, alias, kind, value, cs in self._patterns:
            hay = text if cs else low
            for m in pat.finditer(hay):
                s, e = m.span()
                if any(taken[s:e]):
                    # same words, same kind, different entity: an ambiguous name ("Dom Sousa" x2) -> keep both
                    if spans.get((s, e)) == (alias.lower(), kind) and not any(
                            f.kind == kind and f.value == value for f in found):
                        found.append(Mention(kind, value, text[s:e], s, e, self.labels.get(kind, {}).get(value, value)))
                    continue
                original = text[s:e]
                if not cs and alias.lower() in COMMON_WORDS and not original[:1].isupper():
                    if kind != "category":
                        continue
                for i in range(s, e):
                    taken[i] = True
                spans[(s, e)] = (alias.lower(), kind)
                found.append(Mention(kind, value, original, s, e, self.labels.get(kind, {}).get(value, value)))
        return sorted(found, key=lambda m: m.start)

    def term(self, key: str) -> Term:
        return self.terms[key]

    def has_term(self, question: str, key: str) -> str | None:
        """The synonym of `key` that appears in the question (or None)."""
        q = norm(question)
        for s in sorted(self.terms[key].synonyms, key=len, reverse=True):
            if re.search(r"(?<![\w-])" + re.escape(s.lower()) + r"(?![\w-])", q):
                return s
        return None

    def missing_data(self, question: str) -> tuple[str, str] | None:
        q = norm(question)
        for topic, words in self.not_in_data.items():
            for w in sorted(words, key=len, reverse=True):
                if re.search(r"(?<![\w-])" + re.escape(w.lower()) + r"(?![\w-])", q):
                    return topic, w
        return None

    def label(self, kind: str, value) -> str:
        return self.labels.get(kind, {}).get(value, str(value))

    def describe(self) -> str:
        """Compact text version for an LLM prompt."""
        lines = [f"As-of date: {self.as_of} (use DATE '{self.as_of}', never CURRENT_DATE)."]
        if self.cutover:
            lines.append(f"Help desk cutover (old HelpDeskly -> new SupportHub): {self.cutover}.")
        lines.append("\nBusiness terms:")
        for t in self.terms.values():
            lines.append(f"- {t.key}: {t.definition}" + (f" SQL: {t.sql}" if t.sql else "")
                         + (f" Params: {t.params}" if t.params else ""))
        for kind in ("team", "department", "project", "component", "category", "blocker"):
            if kind in self.labels:
                vals = "; ".join(f"{k} = {v}" for k, v in self.labels[kind].items())
                lines.append(f"\n{kind} codes: {vals}")
        nick = [f"{t['nickname']} = {t['id']}" for d in self.handbook.get("departments", [])
                for t in d.get("teams", []) if t.get("nickname")]
        if nick:
            lines.append("\nTeam nicknames: " + "; ".join(nick))
        lines.append("\nData that does NOT exist (answer 'not in the data'): " + ", ".join(self.not_in_data))
        return "\n".join(lines)
