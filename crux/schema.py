"""Canonical schema of the unified store (the contract shared by the generator, the pipeline and question answering).

The generator's answer key (truth.duckdb) and the ingestion pipeline's output
(crux.duckdb) use exactly these tables, so the same SQL runs on both.

Conventions
- IDs are strings. Employees use the HR system ID (E0001...). When HR holds two
  records for one person, the canonical ID is the LOWEST-numbered one.
- Customers use the CRM AccountId (C0001...); duplicate accounts collapse to the lowest ID.
- Tasks use the project task key (FAL-0001). Tickets use the ID from the system the
  ticket was created in (HD-... old help desk, SUP-... new help desk); a ticket migrated
  between tools keeps its original HD- ID.
- All timestamps are UTC (TIMESTAMP without zone). DATE columns are calendar dates.
- Every table carries provenance: _source (system), _source_table (table or file path
  relative to sources/), _source_row_id (primary key in that system, or 1-based data row
  number for spreadsheets).
- Categorical values use the canonical vocabularies listed in VOCABULARIES.
"""
from __future__ import annotations

PROVENANCE = [
    ("_source", "VARCHAR NOT NULL"),
    ("_source_table", "VARCHAR NOT NULL"),
    ("_source_row_id", "VARCHAR NOT NULL"),
]

TABLES: dict[str, list[tuple[str, str]]] = {
    "departments": [
        ("department_id", "VARCHAR PRIMARY KEY"),
        ("name", "VARCHAR NOT NULL"),
    ],
    "teams": [
        ("team_id", "VARCHAR PRIMARY KEY"),
        ("name", "VARCHAR NOT NULL"),
        ("department_id", "VARCHAR NOT NULL"),
        ("manager_id", "VARCHAR"),
    ],
    "employees": [
        ("employee_id", "VARCHAR PRIMARY KEY"),
        ("first_name", "VARCHAR NOT NULL"),
        ("last_name", "VARCHAR NOT NULL"),
        ("full_name", "VARCHAR NOT NULL"),
        ("email", "VARCHAR"),
        ("department_id", "VARCHAR NOT NULL"),
        ("team_id", "VARCHAR NOT NULL"),
        ("title", "VARCHAR"),
        ("office", "VARCHAR"),
        ("manager_id", "VARCHAR"),
        ("hire_date", "DATE"),
        ("termination_date", "DATE"),
        ("is_active", "BOOLEAN NOT NULL"),
    ],
    "projects": [
        ("project_id", "VARCHAR PRIMARY KEY"),
        ("name", "VARCHAR NOT NULL"),
        ("codename", "VARCHAR"),
        ("department_id", "VARCHAR"),
        ("owner_id", "VARCHAR"),
        ("start_date", "DATE"),
        ("target_end_date", "DATE"),
        ("status", "VARCHAR NOT NULL"),
    ],
    "tasks": [
        ("task_id", "VARCHAR PRIMARY KEY"),
        ("project_id", "VARCHAR NOT NULL"),
        ("assignee_id", "VARCHAR"),
        ("title", "VARCHAR"),
        ("task_type", "VARCHAR"),
        ("priority", "VARCHAR"),
        ("status", "VARCHAR NOT NULL"),
        ("created_at", "TIMESTAMP NOT NULL"),
        ("due_date", "DATE"),
        ("completed_at", "TIMESTAMP"),
        ("estimated_hours", "DOUBLE"),
        ("blocker_category", "VARCHAR"),
    ],
    "time_entries": [  # natural key: (employee_id, week_start, task_id, activity)
        ("employee_id", "VARCHAR NOT NULL"),
        ("week_start", "DATE NOT NULL"),
        ("task_id", "VARCHAR"),
        ("activity", "VARCHAR NOT NULL"),
        ("hours", "DOUBLE NOT NULL"),
    ],
    "customers": [
        ("customer_id", "VARCHAR PRIMARY KEY"),
        ("name", "VARCHAR NOT NULL"),
        ("segment", "VARCHAR"),
        ("region", "VARCHAR"),
        ("account_manager_id", "VARCHAR"),
        ("created_date", "DATE"),
    ],
    "tickets": [
        ("ticket_id", "VARCHAR PRIMARY KEY"),
        ("customer_id", "VARCHAR"),
        ("assignee_id", "VARCHAR"),
        ("created_at", "TIMESTAMP NOT NULL"),
        ("resolved_at", "TIMESTAMP"),
        ("status", "VARCHAR NOT NULL"),
        ("priority", "VARCHAR"),
        ("category", "VARCHAR"),
        ("component", "VARCHAR"),
        ("channel", "VARCHAR"),
        ("subject", "VARCHAR"),
    ],
}

# Foreign keys (documented and checked by the generator's verifier, not enforced by DDL)
FOREIGN_KEYS: list[tuple[str, str, str, str]] = [
    ("teams", "department_id", "departments", "department_id"),
    ("teams", "manager_id", "employees", "employee_id"),
    ("employees", "department_id", "departments", "department_id"),
    ("employees", "team_id", "teams", "team_id"),
    ("employees", "manager_id", "employees", "employee_id"),
    ("projects", "department_id", "departments", "department_id"),
    ("projects", "owner_id", "employees", "employee_id"),
    ("tasks", "project_id", "projects", "project_id"),
    ("tasks", "assignee_id", "employees", "employee_id"),
    ("time_entries", "employee_id", "employees", "employee_id"),
    ("time_entries", "task_id", "tasks", "task_id"),
    ("customers", "account_manager_id", "employees", "employee_id"),
    ("tickets", "customer_id", "customers", "customer_id"),
    ("tickets", "assignee_id", "employees", "employee_id"),
]

# Canonical categorical values. Company-specific lists (task types, ticket categories,
# components, activities) come from the company config and are written to the handbook.
VOCABULARIES: dict[str, list[str]] = {
    "tasks.status": ["todo", "in_progress", "in_review", "blocked", "done", "cancelled"],
    "tasks.priority": ["critical", "high", "medium", "low"],
    "projects.status": ["planned", "active", "on_hold", "completed"],
    "tickets.status": ["new", "open", "pending_customer", "pending_vendor", "resolved", "closed"],
    "tickets.priority": ["critical", "high", "medium", "low"],
    "tickets.channel": ["email", "web", "phone", "chat"],
    "customers.segment": ["smb", "mid_market", "enterprise"],
    "customers.region": ["NA", "EMEA", "APAC", "LATAM"],
}

OPEN_TASK_STATUSES = ("todo", "in_progress", "in_review", "blocked")


def columns(table: str, provenance: bool = True) -> list[str]:
    cols = [name for name, _ in TABLES[table]]
    return cols + [name for name, _ in PROVENANCE] if provenance else cols


def ddl(table: str) -> str:
    cols = TABLES[table] + PROVENANCE
    body = ",\n    ".join(f"{name} {typ}" for name, typ in cols)
    return f"CREATE TABLE {table} (\n    {body}\n);"


def all_ddl() -> str:
    return "\n\n".join(ddl(t) for t in TABLES)
