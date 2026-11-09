"""Command line: crux generate | ingest | evaluate

    crux generate --seed 7                  build a fake company (sources + answer key)
    crux ingest data/bramblecote/seed7      run the pipeline on its sources/ -> pipeline/
    crux evaluate data/bramblecote/seed7    score pipeline/ against ground_truth/ -> evaluation/
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path


def _sources(path: Path) -> Path:
    path = Path(path)
    return path / "sources" if (path / "sources").is_dir() else path


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if argv and argv[0] == "generate":
        from crux.generator.__main__ import main as gen
        return gen(argv[1:])

    ap = argparse.ArgumentParser(prog="crux")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("generate", help="build a fake company (see: crux generate --help)")
    p = sub.add_parser("ingest", help="run the pipeline: sources/ -> pipeline/ (raw, clean, matched, crux.duckdb)")
    p.add_argument("data", help="a generated folder (e.g. data/bramblecote/seed7) or its sources/ folder")
    p.add_argument("--out", help="output folder (default: <data>/pipeline)")
    p.add_argument("--config", help="pipeline rules (default: configs/pipeline/bramblecote.yaml)")
    e = sub.add_parser("evaluate", help="score pipeline/ against ground_truth/ -> evaluation/")
    e.add_argument("data", help="a generated folder that has ground_truth/ and pipeline/")
    e.add_argument("--pipeline", help="pipeline output folder (default: <data>/pipeline)")
    e.add_argument("--out", help="output folder (default: <data>/evaluation)")
    e.add_argument("--config", help="pipeline rules used for the run")
    args = ap.parse_args(argv)

    if args.cmd == "ingest":
        from crux.pipeline.run import ingest
        s = ingest(_sources(Path(args.data)), args.out, args.config)
        print(f"Pipeline finished in {s['seconds']} s -> {s['output']}")
        print(f"  originals unchanged: {s['originals_unchanged']} ({s['source_files']} files)")
        print(f"  raw rows read: {sum(s['raw_rows'].values()):,}; values changed by cleaning: {s['changes']:,}")
        print(f"  mentions linked: {s['entity_links'] - s['unlinked_mentions']:,}/{s['entity_links']:,}; "
              f"review queue: {s['review_queue']}; data-quality issues: {s['dq_issues']}")
        print("  merged: " + ", ".join(f"{k}={v}" for k, v in s["merges"].items()))
        print("  final rows: " + ", ".join(f"{k}={v}" for k, v in s["unified_rows"].items()))
        print(f"  see {Path(s['output']) / 'README.md'}")
        return 0
    if args.cmd == "evaluate":
        from crux.pipeline.evaluate import evaluate
        d = Path(args.data)
        d = d.parent if d.name == "sources" else d
        s = evaluate(d, args.pipeline, args.out, args.config)
        print(f"Evaluation -> {Path(args.out or d / 'evaluation')}")
        print(f"  entity matching F1 {s['entity_f1']:.4f} (precision {s['entity_precision']:.4f}, recall {s['entity_recall']:.4f}; "
              f"{s['entity_wrong']} wrong, {s['entity_missed']} unlinked of {s['entity_mentions']:,})")
        print("  duplicates: " + ", ".join(f"{d['entity_type']} P={d['precision']} R={d['recall']}" for d in s["duplicates"]))
        print(f"  cells equal to truth: {s['cells_equal']:.2%}")
        print(f"  planted-fact checks on crux.duckdb: {s['planted_checks_passed']}; "
              f"business answers identical: {s['answers_identical']}")
        return 0
    return 1


if __name__ == "__main__":
    sys.exit(main())
