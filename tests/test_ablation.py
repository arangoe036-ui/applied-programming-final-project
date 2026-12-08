"""Week 7: ablation study - the pipeline with cleaning and/or matching replaced by naive versions."""
from __future__ import annotations

from pathlib import Path

import pytest

from crux.generator.config import load_config as load_company
from crux.generator.generate import generate
from crux.pipeline.evaluate import entity_scores
from crux.pipeline.config import load_config
from crux.pipeline.run import DEFAULT_CONFIG, check_schema, ingest

REPO = Path(__file__).resolve().parents[1]
COMPANY = REPO / "configs" / "companies" / "bramblecote.yaml"


@pytest.fixture(scope="module")
def runs(tmp_path_factory):
    data = tmp_path_factory.mktemp("ablation") / "seed7_small"
    generate(load_company(COMPANY, scale=0.2), 7, data)
    out = {}
    for ablate in (None, "cleaning", "matching", "both"):
        pl = data / f"pipeline_{ablate or 'full'}"
        out[ablate] = (pl, ingest(data / "sources", pl, ablate=ablate))
    return data, out


@pytest.mark.parametrize("ablate", [None, "cleaning", "matching", "both"])
def test_ablation_builds_contract_database(runs, ablate):
    _, out = runs
    pl, summary = out[ablate]
    assert check_schema(pl / "crux.duckdb") == []
    assert summary.get("ablate") == ablate
    assert all(n > 0 for n in summary["unified_rows"].values())


def test_naive_matching_scores_lower(runs):
    data, out = runs
    cfg = load_config(DEFAULT_CONFIG)

    def f1(ablate):
        ent, _, _ = entity_scores(data / "ground_truth", out[ablate][0], cfg)
        return float(ent[ent.entity_type == "ALL"].iloc[0].f1)

    assert f1("matching") < f1(None)
    assert out["matching"][1]["merges"] == {}  # no duplicate merging of any kind


def test_unknown_ablation_rejected(runs, tmp_path):
    data, _ = runs
    with pytest.raises(ValueError):
        ingest(data / "sources", tmp_path / "x", ablate="everything")
