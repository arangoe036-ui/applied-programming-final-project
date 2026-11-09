"""Company configuration.

Everything industry- or organization-specific lives in YAML (configs/companies/*.yaml).
The generator code only knows generic concepts: people, teams, projects, tasks,
time entries, customers and tickets.
"""
from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, model_validator


class Company(BaseModel):
    name: str
    slug: str
    description: str = ""
    email_domain: str


class Period(BaseModel):
    start: date
    end: date  # snapshot ("as-of") date for every question

    @model_validator(mode="after")
    def _ordered(self) -> "Period":
        if self.end <= self.start:
            raise ValueError("period.end must be after period.start")
        return self


class Size(BaseModel):
    employees: int = 300
    tasks: int = 2000
    tickets: int = 10000
    customers: int = 450


class Dynamics(BaseModel):
    new_hire_rate: float = 0.12
    turnover_rate: float = 0.07
    task_growth: float = 0.8
    ticket_growth: float = 0.3
    cancel_rate: float = 0.04
    base_block_prob: float = 0.22
    blocker_days: tuple[int, int] = (5, 20)
    backlog_share: float = 0.30
    backlog_wait_days_mean: float = 40
    backlog_due_date_share: float = 0.4
    task_focus_hours_per_day: float = 1.5
    lateness_mu: float = -0.15
    lateness_sigma: float = 0.35
    weekly_hours_mean: float = 40
    weekly_hours_sd: float = 2.5
    pto_weeks: tuple[int, int] = (3, 5)
    weekend_ticket_share: float = 0.08
    assignment_candidates: int = 5
    customer_activity_sigma: float = 0.6


class TimesheetLayout(BaseModel):
    tool: str
    file_format: Literal["xlsx", "csv"]
    file_suffix: str
    columns: dict[str, str]  # logical field (person, week, project, task, hours, notes) -> header
    name_style: Literal["last_first", "first_last"]
    date_format: str  # strftime pattern, or "excel" for native date cells
    hours_unit: Literal["hours", "minutes"]
    strips_accents: float = 0.0


class Office(BaseModel):
    name: str
    share: float
    name_locales: list[str]
    timesheet: TimesheetLayout


class Activity(BaseModel):
    code: str
    timesheet_codes: list[str]


class Team(BaseModel):
    id: str
    name: str
    nickname: str
    manager_title: str
    titles: list[str]
    weight: float = 1.0
    cycle_titles: bool = False


class Department(BaseModel):
    id: str
    name: str
    share: float
    head_title: str
    does_tasks: bool = False
    handles_tickets: bool = False
    account_managers: bool = False
    activities: dict[str, float]
    teams: list[Team]


class Project(BaseModel):
    key: str
    name: str
    codename: str
    department: str
    teams: list[str]
    start: date
    target_end: date
    status: str
    task_share: float
    nouns: list[str]


class TaskType(BaseModel):
    code: str
    weight: float
    est_hours_median: float
    templates: list[str]


class BlockerCause(BaseModel):
    code: str
    label: str
    weight: float
    note_variants: list[str]


class Component(BaseModel):
    code: str
    name: str
    codename: str


class TicketCategory(BaseModel):
    code: str
    label: str
    weight: float
    v1_label: str
    v2_type: str
    components: list[str]  # component codes, or ["*"] for any component
    resolution_hours_median: float
    high_priority_bias: float = 1.0
    subjects: list[str]


class Ticketing(BaseModel):
    v1_tool: str
    v2_tool: str
    migration_date: date
    v1_timezone: str
    v2_page_size: int = 500
    auto_close_days: int = 7


class LabelVariants(BaseModel):
    primary: str
    legacy: list[str] = []


class TicketLabel(BaseModel):
    v1: str
    v2: str


class Labels(BaseModel):
    task_status: dict[str, LabelVariants]
    task_priority: dict[str, LabelVariants]
    project_status: dict[str, LabelVariants]
    ticket_status: dict[str, TicketLabel]
    ticket_priority: dict[str, TicketLabel]
    ticket_channel: dict[str, TicketLabel]
    segment: dict[str, LabelVariants]
    region: dict[str, LabelVariants]


class Planted(BaseModel):
    overloaded_count: int = 8
    overloaded_window_days: int = 90
    overloaded_task_share: float = 0.15
    overloaded_slowdown: float = 2.5
    overloaded_weekly_hours: float = 56
    late_project: str
    late_project_block_boost: float = 2.5
    late_project_cause: str
    late_project_cause_share: float = 0.7
    vendors: list[str]
    understaffed_team: str
    understaffed_slowdown: float = 1.6
    understaffed_block_boost: float = 1.5
    understaffed_cause: str = "resourcing"
    cluster_count: int = 8
    cluster_tickets: tuple[int, int] = (8, 14)
    cluster_gap_days: tuple[int, int] = (5, 16)
    cluster_categories: list[str]
    spike_component: str
    spike_category: str
    spike_start: date
    spike_days: int = 21
    spike_tickets: int = 420
    spike_subjects: list[str]
    name_collisions: int = 3


class Noise(BaseModel):
    """Recoverable corruption applied to the sources only. Every rate is multiplied by `level`."""

    level: float = 1.0
    hr_duplicate_employee: float = 0.02
    hr_assignee_id_format: float = 0.15
    hr_legacy_row_format: float = 0.10
    ts_nickname_occasional: float = 0.03
    ts_typo: float = 0.04
    ts_case: float = 0.05
    ts_task_ref_format: float = 0.20
    ts_duplicate_row: float = 0.01
    ts_text_date: float = 0.10
    crm_duplicate_account: float = 0.03
    crm_duplicate_ref: float = 0.40
    crm_label_variant: float = 0.25
    ticket_customer_name_variant: float = 0.20
    ticket_missing_org_id: float = 0.30
    ticket_missing_legacy_id: float = 0.25
    ticket_page_overlap: float = 0.02
    agent_display_name: float = 0.50

    def rate(self, name: str) -> float:
        return min(0.95, getattr(self, name) * self.level)


class Missing(BaseModel):
    """Values never recorded at all: NULL in the truth database too."""

    task_due_date: float = 0.04
    task_estimated_hours: float = 0.12
    task_blocker_note: float = 0.30
    customer_region: float = 0.05
    ticket_component: float = 0.06
    ticket_assignee: float = 0.02
    ticket_resolved_at: float = 0.015


class CompanyConfig(BaseModel):
    company: Company
    period: Period
    size: Size
    dynamics: Dynamics = Dynamics()
    offices: list[Office]
    activities: list[Activity]
    departments: list[Department]
    projects: list[Project]
    task_types: list[TaskType]
    blocker_causes: list[BlockerCause]
    components: list[Component]
    ticket_categories: list[TicketCategory]
    ticketing: Ticketing
    labels: Labels
    distributions: dict[str, dict[str, float | str]]
    planted: Planted
    noise: Noise = Noise()
    missing: Missing = Missing()

    @model_validator(mode="after")
    def _cross_references(self) -> "CompanyConfig":
        team_ids = {t.id for d in self.departments for t in d.teams}
        dept_ids = {d.id for d in self.departments}
        comp_codes = {c.code for c in self.components}
        cat_codes = {c.code for c in self.ticket_categories}
        cause_codes = {c.code for c in self.blocker_causes}
        activity_codes = {a.code for a in self.activities}
        problems: list[str] = []
        for p in self.projects:
            if p.department not in dept_ids:
                problems.append(f"project {p.key}: unknown department {p.department}")
            problems += [f"project {p.key}: unknown team {t}" for t in p.teams if t not in team_ids]
            if p.status not in self.labels.project_status:
                problems.append(f"project {p.key}: unknown status {p.status}")
        for d in self.departments:
            problems += [f"department {d.id}: unknown activity {a}" for a in d.activities if a not in activity_codes]
        for c in self.ticket_categories:
            problems += [f"category {c.code}: unknown component {x}" for x in c.components if x != "*" and x not in comp_codes]
        pl = self.planted
        if pl.late_project not in {p.key for p in self.projects}:
            problems.append(f"planted.late_project {pl.late_project} is not a project")
        if pl.late_project_cause not in cause_codes or pl.understaffed_cause not in cause_codes:
            problems.append("planted causes must be blocker_causes codes")
        if pl.understaffed_team not in team_ids:
            problems.append(f"planted.understaffed_team {pl.understaffed_team} is not a team")
        if pl.spike_component not in comp_codes or pl.spike_category not in cat_codes:
            problems.append("planted spike component/category unknown")
        problems += [f"planted cluster category {c} unknown" for c in pl.cluster_categories if c not in cat_codes]
        if abs(sum(d.share for d in self.departments) - 1) > 0.01:
            problems.append("department shares must sum to 1")
        if problems:
            raise ValueError("; ".join(problems))
        return self

    @property
    def as_of(self) -> date:
        return self.period.end

    def scaled(self, scale: float) -> "CompanyConfig":
        """Copy with every size multiplied by `scale` (for quick test runs)."""
        if scale == 1:
            return self
        s = self.size
        size = Size(
            employees=max(60, round(s.employees * scale)),
            tasks=max(200, round(s.tasks * scale)),
            tickets=max(800, round(s.tickets * scale)),
            customers=max(60, round(s.customers * scale)),
        )
        planted = self.planted.model_copy(update={"spike_tickets": max(40, round(self.planted.spike_tickets * scale))})
        return self.model_copy(update={"size": size, "planted": planted})


def load_config(path: str | Path, noise_level: float | None = None, scale: float = 1.0) -> CompanyConfig:
    with open(path, encoding="utf-8") as f:
        cfg = CompanyConfig.model_validate(yaml.safe_load(f))
    if noise_level is not None:
        cfg = cfg.model_copy(update={"noise": cfg.noise.model_copy(update={"level": noise_level})})
    return cfg.scaled(scale)
