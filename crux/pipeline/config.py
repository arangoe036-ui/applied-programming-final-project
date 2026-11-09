"""Pipeline settings (configs/pipeline/<company>.yaml) and the vocabulary built from the handbook."""
from __future__ import annotations

import csv
import re
from datetime import date
from pathlib import Path

import yaml
from pydantic import BaseModel

from .textnorm import label_key

RESOURCES = Path(__file__).parent / "resources"


class HrDb(BaseModel):
    path: str
    day_hours: float = 8
    slash_date_order: str = "month_first"


class TimesheetSource(BaseModel):
    office: str
    glob: str
    format: str
    columns: dict[str, str]
    name_order: str
    slash_date_order: str
    hours_unit: str


class Crm(BaseModel):
    path: str


class TicketsV1(BaseModel):
    path: str
    agents: str
    timezone: str
    customer_id_prefix: str = "C"
    customer_id_digits: int = 4


class TicketsV2(BaseModel):
    glob: str
    cutover: date


class Tickets(BaseModel):
    v1: TicketsV1
    v2: TicketsV2


class BlockerRule(BaseModel):
    category: str
    pattern: str


class Matching(BaseModel):
    fuzzy_min: float = 88
    fuzzy_margin: float = 4
    context_ratio: float = 5
    review_below: float = 0.85
    ticket_time_tolerance_s: float = 2


class PipelineConfig(BaseModel):
    company: str
    handbook: str
    hr_db: HrDb
    timesheets: list[TimesheetSource]
    crm: Crm
    tickets: Tickets
    handbook_labels: dict[str, str]
    extra_labels: dict[str, dict[str, str]]
    blocker_rules: list[BlockerRule]
    matching: Matching = Matching()


def load_config(path: str | Path) -> PipelineConfig:
    with open(path, encoding="utf-8") as f:
        return PipelineConfig.model_validate(yaml.safe_load(f))


def load_nicknames() -> dict[str, set[str]]:
    """Generic formal-name -> nicknames list (not company specific)."""
    out: dict[str, set[str]] = {}
    with open(RESOURCES / "nicknames.csv", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            out[row["name"]] = set(row["nicknames"].split("|"))
    return out


class Vocabulary:
    """Raw label -> canonical code, per column. Built from the handbook plus `extra_labels`.

    Every lookup ignores case and repeated spaces. `rule` tells where a mapping came from.
    """

    def __init__(self, cfg: PipelineConfig, sources: Path):
        hb = yaml.safe_load((sources / cfg.handbook).read_text(encoding="utf-8"))
        self.handbook = hb
        self.maps: dict[str, dict[str, tuple[str, str]]] = {}
        meanings = hb.get("status_meanings", {})
        for name, key in cfg.handbook_labels.items():
            section = meanings.get(key, {})
            if name == "tickets.priority":
                self._add("tickets_v1.priority", {v["old"]: k for k, v in section.items()}, "handbook_label")
                self._add("tickets_v2.priority", {v["new"]: k for k, v in section.items()}, "handbook_label")
            else:
                self._add(name, {v: k for k, v in section.items()}, "handbook_label")
                self._add(name, {k: k for k in section}, "handbook_label")  # the canonical code itself
        cats = hb.get("ticket_categories", [])
        for c in cats:
            v1 = next((v for k, v in c.items() if k.endswith(" category")), None)
            v2 = next((v for k, v in c.items() if k.endswith(" type")), None)
            self._add("tickets_v1.category", {v1: c["code"], c["code"]: c["code"]}, "handbook_label")
            self._add("tickets_v2.category", {v2: c["code"], c["code"]: c["code"]}, "handbook_label")
        comps = hb.get("product_components", [])
        self._add("tickets_v1.component", {c["name"]: c["code"] for c in comps}, "handbook_label")
        self._add("tickets_v2.component", {c["codename"]: c["code"] for c in comps}, "handbook_label")
        for col in ("tickets_v1.component", "tickets_v2.component"):
            self._add(col, {c["code"]: c["code"] for c in comps}, "handbook_label")
        self._add("tasks.task_type", {t: t for t in hb.get("task_types", [])}, "handbook_label")
        acts = [a for a in hb.get("timesheet_activities", []) if a != "task"]
        self._add("timesheet.activity", {a: a for a in acts}, "handbook_label")
        for name, mapping in cfg.extra_labels.items():
            targets = ["tickets_v1.channel", "tickets_v2.channel"] if name == "tickets.channel" else [name]
            for t in targets:
                self._add(t, mapping, "profiled_label")

        self.blocker_rules = [(r.category, re.compile(r.pattern, re.I)) for r in cfg.blocker_rules]
        self.blocker_codes = {b["code"] for b in hb.get("blocker_categories", [])}
        self.project_keys = {p["key"] for p in hb.get("projects", [])}
        self.codename_to_project = {p["codename"].lower(): p["key"] for p in hb.get("projects", [])}

    def _add(self, column: str, mapping: dict, rule: str) -> None:
        m = self.maps.setdefault(column, {})
        for raw, code in mapping.items():
            if raw is None:
                continue
            m.setdefault(label_key(raw), (code, rule))

    def lookup(self, column: str, raw) -> tuple[str | None, str | None]:
        """-> (canonical code or None, rule or None)."""
        if raw is None:
            return None, None
        hit = self.maps.get(column, {}).get(label_key(raw))
        return hit if hit else (None, None)

    def blocker_category(self, note: str | None) -> str | None:
        if not note:
            return None
        for code, rx in self.blocker_rules:
            if rx.search(note):
                return code
        return None
