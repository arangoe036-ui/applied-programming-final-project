"""CLI: python -m crux.generator --config configs/companies/bramblecote.yaml --seed 7"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .config import load_config
from .generate import generate
from .verify import verify_dir

REPO = Path(__file__).resolve().parents[2]
DEFAULT_CONFIG = "configs/companies/bramblecote.yaml"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m crux.generator",
                                 description="Generate a synthetic company: messy sources + hidden answer key.")
    ap.add_argument("--config", default=None, help=f"company definition (default: {DEFAULT_CONFIG})")
    ap.add_argument("--seed", type=int, default=7)
    ap.add_argument("--noise", type=float, default=None,
                    help="noise level: 0 = no random corruption, 1 = default, 2 = very messy")
    ap.add_argument("--scale", type=float, default=1.0, help="multiply all sizes (e.g. 0.2 for a quick run)")
    ap.add_argument("--out", default=None, help="output folder (default data/<company>/seed<N>[_noise<L>])")
    ap.add_argument("--no-verify", action="store_true")
    args = ap.parse_args(argv)
    if args.config is None:  # works from any folder, not only the repository root
        args.config = DEFAULT_CONFIG if Path(DEFAULT_CONFIG).exists() else str(REPO / DEFAULT_CONFIG)
    if not Path(args.config).exists():
        print(f"error: company config not found: {args.config}", file=sys.stderr)
        return 2

    cfg = load_config(args.config, noise_level=args.noise, scale=args.scale)
    suffix = (f"_noise{args.noise:g}" if args.noise is not None else "") + (f"_scale{args.scale:g}" if args.scale != 1 else "")
    out = Path(args.out or f"data/{cfg.company.slug}/seed{args.seed}{suffix}")
    print(f"Generating {cfg.company.name} (seed {args.seed}, noise {cfg.noise.level:g}) -> {out}")
    generate(cfg, args.seed, out, config_path=args.config)
    manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
    print("  truth rows:", ", ".join(f"{k}={v}" for k, v in manifest["truth_rows"].items()))
    print(f"  source files: {len(manifest['source_files'])}, entity mentions: {manifest['entity_mentions']}, "
          f"corruptions: {sum(manifest['corruptions'].values())}, {manifest['seconds']}s")
    if args.no_verify:
        return 0
    if args.scale != 1:
        print("Planted-fact checks are tuned for full size; skipping (scale != 1).")
        return 0
    print("Planted-fact checks:")
    return 0 if verify_dir(out) else 1


if __name__ == "__main__":
    sys.exit(main())
