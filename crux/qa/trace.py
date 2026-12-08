"""Citations you can check: follow an answer's source rows back to the original files.

For every citation (`_source`, `_source_table`, `_source_row_id`) the tracer
1. re-reads the ORIGINAL source files (sources/, untouched by the pipeline) with the pipeline's raw readers,
2. finds that exact record and returns it as it was in the file (before any cleaning),
3. lists what cleaning changed on it (pipeline.changes) and how its names/IDs were matched (pipeline.entity_links).

    crux ask data/bramblecote/seed7 "Who manages Riverbed?" --verify
    crux trace data/bramblecote/seed7 supporthub_v2 tickets/supporthub_v2/page_001.json SUP-200121
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

import duckdb

from .answer import Answer, Citation

_RAW_CACHE: dict[str, tuple] = {}


@dataclass
class Trace:
    source: str
    source_table: str
    source_row_id: str
    found: bool
    file: str | None = None                       # path under sources/ (or the SQLite table)
    raw: dict = field(default_factory=dict)        # the record exactly as read from the original file
    changes: list[dict] = field(default_factory=list)   # cleaning applied to this record
    links: list[dict] = field(default_factory=list)     # entity matching decisions for this record


class Tracer:
    def __init__(self, data: Path, db: Path | None = None, config: Path | None = None):
        from crux.pipeline import readers
        from crux.pipeline.config import load_config
        from crux.pipeline.run import DEFAULT_CONFIG

        self.data = Path(data)
        self.sources = self.data / "sources"
        self.db = Path(db or self.data / "pipeline" / "crux.duckdb")
        key = str(self.sources.resolve())
        if key not in _RAW_CACHE:
            raw = readers.read_all(self.sources, load_config(config or DEFAULT_CONFIG))
            index = {}
            for name, df in raw.items():
                cols = [c for c in df.columns if not c.startswith("_")]
                recs = df[cols].to_dict("records")
                for (src, tbl, rid), rec in zip(df[["_source", "_source_table", "_source_row_id"]].itertuples(index=False), recs):
                    index.setdefault((str(src), str(tbl), str(rid)), (name, rec))
            _RAW_CACHE[key] = index
        self.index = _RAW_CACHE[key]

    def trace(self, source: str, source_table: str, source_row_id: str, details: bool = True) -> Trace:
        hit = self.index.get((str(source), str(source_table), str(source_row_id)))
        t = Trace(source, source_table, str(source_row_id), hit is not None)
        if not hit:
            return t
        name, rec = hit
        f = self.sources / source_table
        t.file = source_table if f.exists() else f"{name} (table in {self._db_file(source)})"
        t.raw = {k: v for k, v in rec.items() if v is not None and v == v}
        if details and self.db.exists():
            con = duckdb.connect(str(self.db), read_only=True)
            try:
                args = [source, source_table, str(source_row_id)]
                t.changes = [dict(zip(("raw_column", "raw_value", "clean_value", "rule"), r)) for r in con.execute(
                    "SELECT raw_column, raw_value, clean_value, rule FROM pipeline.changes "
                    "WHERE source = ? AND source_table = ? AND source_row_id = ?", args).fetchall()]
                t.links = [dict(zip(("entity_type", "field", "raw_value", "canonical_id", "method", "confidence"), r))
                           for r in con.execute(
                    "SELECT entity_type, field, raw_value, canonical_id, method, confidence FROM pipeline.entity_links "
                    "WHERE source = ? AND source_table = ? AND source_row_id = ?", args).fetchall()]
            except duckdb.Error:
                pass
            finally:
                con.close()
        return t

    def _db_file(self, source: str) -> str:
        return "hr_projects.db" if source == "hr_db" else source

    def cite(self, c: Citation, details: bool = True) -> Trace:
        return self.trace(c.source, c.source_table, c.source_row_id, details)

    def verify(self, answer: Answer) -> tuple[int, int]:
        """(citations found in the original files, citations checked)."""
        ok = sum(self.cite(c, details=False).found for c in answer.citations)
        return ok, len(answer.citations)


def show(t: Trace, max_fields: int = 12) -> str:
    if not t.found:
        return f"NOT FOUND in the original files: {t.source} / {t.source_table} / {t.source_row_id}"
    lines = [f"{t.source} / {t.file} / row {t.source_row_id}  (original record, before cleaning)"]
    for k, v in list(t.raw.items())[:max_fields]:
        lines.append(f"    {k}: {v}")
    for c in t.changes:
        lines.append(f"    cleaned {c['raw_column']}: {c['raw_value']!r} -> {c['clean_value']!r} ({c['rule']})")
    for link in t.links:
        lines.append(f"    matched {link['field']} {link['raw_value']!r} -> {link['canonical_id']} "
                     f"({link['method']}, confidence {link['confidence']})")
    return "\n".join(lines)
