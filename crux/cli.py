"""Command line: crux generate | ingest | evaluate

    crux generate --seed 7                  build a fake company (sources + answer key)
    crux ingest data/bramblecote/seed7      run the pipeline on its sources/ -> pipeline/
    crux evaluate data/bramblecote/seed7    score pipeline/ against ground_truth/ -> evaluation/
    crux ask data/bramblecote/seed7 "..."   answer a question from crux.duckdb (SQL + source rows)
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
    p.add_argument("--ablate", choices=["cleaning", "matching", "both"],
                   help="ablation study: replace cleaning and/or matching with a naive version (see docs/ablation.md)")
    e = sub.add_parser("evaluate", help="score pipeline/ against ground_truth/ -> evaluation/")
    e.add_argument("data", help="a generated folder that has ground_truth/ and pipeline/")
    e.add_argument("--pipeline", help="pipeline output folder (default: <data>/pipeline)")
    e.add_argument("--out", help="output folder (default: <data>/evaluation)")
    e.add_argument("--config", help="pipeline rules used for the run")
    a = sub.add_parser("ask", help="answer a question: crux ask data/bramblecote/seed7 \"Who is overloaded?\"")
    a.add_argument("data", help="a generated folder (uses <data>/pipeline/crux.duckdb) or a .duckdb file")
    a.add_argument("question", nargs="*", help="the question (omit for interactive mode)")
    a.add_argument("--format", choices=["text", "markdown", "json"], default="text")
    a.add_argument("--llm", choices=["auto", "on", "off"], default="auto",
                   help="Claude fallback planner: auto = when credentials exist (default)")
    a.add_argument("--dictionary", help="company dictionary (default: configs/dictionary/bramblecote.yaml)")
    a.add_argument("--sql", action="store_true", help="also print the SQL (text format)")
    a.add_argument("--verify", action="store_true", help="check every citation against the original source files")
    tr = sub.add_parser("trace", help="show one source row as it is in the original file, with its cleaning and matching")
    tr.add_argument("data", help="a generated folder (with sources/ and pipeline/)")
    tr.add_argument("source", help="_source, e.g. supporthub_v2")
    tr.add_argument("source_table", help="_source_table, e.g. tickets/supporthub_v2/page_001.json")
    tr.add_argument("row_id", help="_source_row_id")
    s = sub.add_parser("score", help="grade CruX's answers to a question set against the answer key")
    s.add_argument("data", help="a generated folder with ground_truth/ and pipeline/")
    s.add_argument("--questions", help="question file (default: questions/bramblecote_v1.yaml)")
    s.add_argument("--db", help="database to answer from (default: <data>/pipeline/crux.duckdb)")
    s.add_argument("--out", help="output folder (default: <data>/evaluation/qa_<questions>)")
    s.add_argument("--llm", choices=["auto", "on", "off"], default="off")
    w = sub.add_parser("serve", help="open the web UI: ask questions in the browser")
    w.add_argument("data", help="a generated folder (e.g. data/bramblecote/seed7)")
    w.add_argument("--db", help="database to answer from (default: <data>/pipeline/crux.duckdb)")
    w.add_argument("--port", type=int, default=8765)
    w.add_argument("--llm", choices=["auto", "on", "off"], default="auto")
    w.add_argument("--no-browser", action="store_true", help="don't open a browser tab")
    args = ap.parse_args(argv)

    if args.cmd == "serve":
        from crux.qa.web import serve
        serve(Path(args.data), Path(args.db) if args.db else None, args.port,
              {"auto": None, "on": True, "off": False}[args.llm], not args.no_browser)
        return 0

    if args.cmd == "score":
        from crux.score import score
        r = score(Path(args.data), args.questions, args.db, args.out, {"auto": None, "on": True, "off": False}[args.llm])
        print(f"QA accuracy {r['correct']}/{r['total']} = {r['accuracy']:.1%}  ({r['questions']})")
        for k in ("by_difficulty", "by_answer_type"):
            print(f"  {k[3:]}: " + ", ".join(f"{a} {b}" for a, b in r[k].items()))
        print(f"  with citations {r['answered_with_citations']}; cited rows found in original files "
              f"{r['citations_found_in_original_files']}; wrong due to pipeline data {r['wrong_because_of_pipeline_data']}; "
              f"could not plan {r['failed_to_plan']}")
        print(f"  per-question CSV + README -> {r['out']}")
        return 0

    if args.cmd == "trace":
        from crux.qa.trace import Tracer, show as show_trace
        print(show_trace(Tracer(Path(args.data)).trace(args.source, args.source_table, args.row_id), max_fields=40))
        return 0

    if args.cmd == "ask":
        from crux.qa import Engine
        d = Path(args.data)
        db = d if d.suffix == ".duckdb" else (d.parent if d.name == "sources" else d) / "pipeline" / "crux.duckdb"
        eng = Engine(db, args.dictionary, use_llm={"auto": None, "on": True, "off": False}[args.llm])

        def show(q: str) -> None:
            ans = eng.ask(q)
            if args.format == "json":
                print(ans.to_json())
            elif args.format == "markdown":
                print(ans.to_markdown())
            else:
                print(ans.to_text())
                if args.sql and ans.sql:
                    print("\n" + ans.sql)
            if args.verify and ans.citations:
                from crux.qa.trace import Tracer, show as show_trace
                data_dir = db.parent.parent
                tracer = Tracer(data_dir, db)
                ok, n = tracer.verify(ans)
                print(f"\nCitations: {ok}/{n} found in the original source files. First one:")
                print(show_trace(tracer.cite(ans.citations[0])))

        if args.question:
            show(" ".join(args.question))
            return 0
        print(f"CruX - answering from {db} (as of {eng.d.as_of}). Empty line to quit.")
        while True:
            try:
                q = input("\n? ").strip()
            except EOFError:
                break
            if not q:
                break
            show(q)
        return 0

    if args.cmd == "ingest":
        from crux.pipeline.run import ingest
        s = ingest(_sources(Path(args.data)), args.out, args.config, ablate=args.ablate)
        print(f"Pipeline finished in {s['seconds']} s -> {s['output']}" + (f"  (ablation: {args.ablate} off)" if args.ablate else ""))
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
