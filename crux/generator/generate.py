"""Generate one synthetic company: messy sources + answer key."""
from __future__ import annotations

import json
import shutil
import time
from pathlib import Path

from .config import CompanyConfig
from .sources import SourceWriter
from .truth import write_truth
from .world import build_world

MARKER = ".crux_generated"


def _prepare(out: Path) -> None:
    if out.exists() and any(out.iterdir()):
        if not (out / MARKER).exists():
            raise FileExistsError(f"{out} is not empty and was not created by the generator; refusing to overwrite")
        for sub in ("sources", "ground_truth"):
            if (out / sub).exists():
                shutil.rmtree(out / sub)
    out.mkdir(parents=True, exist_ok=True)
    (out / MARKER).write_text("created by crux.generator; safe to delete and regenerate\n", encoding="utf-8")


def generate(cfg: CompanyConfig, seed: int, out: str | Path, config_path: str | None = None) -> Path:
    out = Path(out)
    _prepare(out)
    t0 = time.time()
    world = build_world(cfg, seed)
    writer = SourceWriter(world, out)
    writer.write_all()
    entity_truth, corruption_log = writer.entity_truth(), writer.corruption_log()
    write_truth(world, writer.provenance(), entity_truth, corruption_log, out)
    manifest = {
        "company": cfg.company.name,
        "config": config_path,
        "seed": seed,
        "noise_level": cfg.noise.level,
        "as_of": cfg.as_of.isoformat(),
        "truth_rows": {t: len(getattr(world, t)) for t in
                       ["departments", "teams", "employees", "projects", "tasks", "time_entries", "customers", "tickets"]},
        "source_files": sorted(str(p.relative_to(out / "sources")).replace("\\", "/")
                               for p in (out / "sources").rglob("*") if p.is_file()),
        "entity_mentions": len(entity_truth),
        "corruptions": corruption_log.kind.value_counts().to_dict(),
        "seconds": round(time.time() - t0, 1),
    }
    (out / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return out
