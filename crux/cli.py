"""The `crux` command.

    crux run --seed 7                       everything below in one go: generate, ingest, evaluate, score
    crux generate --seed 7                  build a fake company (sources + answer key)
    crux ingest data/bramblecote/seed7      run the pipeline on its sources/ -> pipeline/
    crux evaluate data/bramblecote/seed7    score pipeline/ against ground_truth/ -> evaluation/
    crux ask data/bramblecote/seed7 "..."   answer a question from crux.duckdb (SQL + source rows)
    crux score data/bramblecote/seed7       grade a question set end to end
    crux serve data/bramblecote/seed7       web UI on http://127.0.0.1:8765

Errors are printed as one line. Set CRUX_DEBUG=1 to see the full traceback.
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path


class CruxError(Exception):
    """A problem with the user's input (missing folder, wrong step order). Printed without a traceback."""


def _sources(path: Path) -> Path:
    path = Path(path)
    return path / "sources" if (path / "sources").is_dir() else path


def _data_dir(path: Path) -> Path:
    path = Path(path)
    return path.parent if path.name in ("sources", "pipeline", "ground_truth") else path


def _need(path: Path, what: str, hint: str) -> Path:
    if not Path(path).exists():
        raise CruxError(f"{what} not found: {path}\n  {hint}")
    return Path(path)


def main(argv: list[str] | None = None) -> int:
    try:
        return _main(sys.argv[1:] if argv is None else argv)
    except KeyboardInterrupt:
        print("\ncrux: interrupted", file=sys.stderr)
        return 130
    except Exception as e:  # one readable line instead of a traceback; CRUX_DEBUG=1 shows everything
        if os.environ.get("CRUX_DEBUG"):
            raise
        msg = str(e) if isinstance(e, CruxError) else f"{type(e).__name__}: {e}"
        print(f"crux: error: {msg}", file=sys.stderr)
        if not isinstance(e, CruxError):
            print("  (set CRUX_DEBUG=1 for the full traceback)", file=sys.stderr)
        return 1


def _run(args) -> int:
    """Generate a company, run the pipeline, score it against the answer key, then grade a question set."""
    from crux.generator.__main__ import main as gen
    from crux.pipeline.evaluate import evaluate
    from crux.pipeline.run import ingest
    from crux.score import REPO, score

    questions = Path(args.questions)
    if not questions.exists() and (REPO / questions).exists():
        questions = REPO / questions
    _need(questions, "question set", "pass --questions with a YAML file from questions/")
    suffix = (f"_noise{args.noise:g}" if args.noise is not None else "") + (f"_scale{args.scale:g}" if args.scale != 1 else "")
    out = Path(args.out or f"data/bramblecote/seed{args.seed}{suffix}")
    gen_args = ["--seed", str(args.seed), "--out", str(out), "--scale", str(args.scale)]
    if args.noise is not None:
        gen_args += ["--noise", str(args.noise)]
    print("[1/4] generate")
    if gen(gen_args) != 0:
        raise CruxError("the generated data failed its planted-fact checks (see above)")
    print("\n[2/4] ingest")
    s = ingest(out / "sources")
    print(f"  {s['changes']:,} values cleaned, {s['entity_links'] - s['unlinked_mentions']:,}/{s['entity_links']:,} "
          f"mentions linked, originals unchanged: {s['originals_unchanged']} ({s['seconds']} s)")
    print("\n[3/4] evaluate")
    e = evaluate(out)
    print(f"  entity matching F1 {e['entity_f1']:.4f}, cells equal to truth {e['cells_equal']:.2%}, "
          f"planted-fact checks {e['planted_checks_passed']}")
    if args.no_score:
        print(f"\nDone. Results in {out}")
        return 0
    print("\n[4/4] score")
    r = score(out, questions, None, None, False)
    print(f"  QA accuracy {r['correct']}/{r['total']} = {r['accuracy']:.1%} ({r['questions']}); "
          f"cited rows found in original files {r['citations_found_in_original_files']}")
    print(f"\nDone. Results in {out}. Try: crux ask {out} \"Who is overloaded?\"  or  crux serve {out}")
    return 0


def _main(argv: list[str]) -> int:
    if argv and argv[0] == "generate":
        from crux.generator.__main__ import main as gen
        return gen(argv[1:])

    from crux import __version__
    ap = argparse.ArgumentParser(prog="crux", description="Answer business questions over messy company data, with proof.")
    ap.add_argument("--version", action="version", version=f"crux {__version__}")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("generate", help="build a fake company (see: crux generate --help)")
    r = sub.add_parser("run", help="end to end in one command: generate, ingest, evaluate and score")
    r.add_argument("--seed", type=int, default=7)
    r.add_argument("--noise", type=float, default=None, help="0 = clean, 1 = default, 2 = very messy")
    r.add_argument("--scale", type=float, default=1.0, help="multiply all sizes (e.g. 0.2 for a quick run)")
    r.add_argument("--out", help="output folder (default: data/bramblecote/seed<N>)")
    r.add_argument("--questions", default="questions/bramblecote_v3_final.yaml", help="question set to grade")
    r.add_argument("--no-score", action="store_true", help="stop after the pipeline evaluation")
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
    w.add_argument("--host", default="127.0.0.1", help="address to listen on (use 0.0.0.0 inside Docker)")
    w.add_argument("--llm", choices=["auto", "on", "off"], default="auto")
    w.add_argument("--no-browser", action="store_true", help="don't open a browser tab")
    args = ap.parse_args(argv)

    # Check the inputs each step needs before doing any work, so a wrong path or step order
    # gives a clear message instead of a traceback halfway through.
    if args.cmd == "run":
        return _run(args)
    if args.cmd == "ingest":
        _need(args.data, "data folder", "run `crux generate --seed 7` first, or pass a folder that has sources/")
    if args.cmd in ("evaluate", "score", "trace"):
        d = _data_dir(args.data)
        _need(d, "data folder", "run `crux generate --seed 7` first")
        if args.cmd in ("evaluate", "score"):
            _need(d / "ground_truth", "answer key folder", "this command needs a folder made by `crux generate`")
        if args.cmd == "trace":
            _need(d / "sources", "sources folder", "this command needs a folder made by `crux generate`")
        pipe = Path(getattr(args, "pipeline", None) or d / "pipeline")
        if not getattr(args, "db", None):
            _need(pipe / "crux.duckdb", "pipeline database", f"run `crux ingest {d}` first")
    if args.cmd in ("ask", "serve"):
        d = Path(args.data)
        if not getattr(args, "db", None) and d.suffix != ".duckdb":
            _need(_data_dir(d) / "pipeline" / "crux.duckdb", "pipeline database", f"run `crux ingest {_data_dir(d)}` first")

    if args.cmd == "serve":
        from crux.qa.web import serve
        serve(Path(args.data), Path(args.db) if args.db else None, args.port,
              {"auto": None, "on": True, "off": False}[args.llm], not args.no_browser, args.host)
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
