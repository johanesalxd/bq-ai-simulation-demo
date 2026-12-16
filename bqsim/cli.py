"""Turnkey CLI for bq-ai-simulation-demo."""

from __future__ import annotations

import argparse
import importlib.util
import json
import sys
from pathlib import Path
from typing import Any

import yaml

from bqsim.config import DemoConfig
from bqsim.ops import cmd_down, cmd_preflight, cmd_run, cmd_up, cmd_verify

REPO_ROOT = Path(__file__).resolve().parent.parent


def _discover_packs(repo_root: Path) -> list[dict[str, Any]]:
    packs: list[dict[str, Any]] = []
    for mf in sorted((repo_root / "packs").glob("*/pack.yaml")):
        data = yaml.safe_load(mf.read_text(encoding="utf-8"))
        packs.append(
            {
                "pack": mf.parent.name,
                "status": data.get("status", "ready"),
                "description": data.get("description", ""),
            }
        )
    return packs


def _run_pack_generator(
    repo_root: Path, pack: str, *, out_dir: Path, seed: int, end_date: str
) -> dict[str, Any]:
    gen_path = repo_root / "packs" / pack / "generator.py"
    if not gen_path.is_file():
        raise FileNotFoundError(f"Pack generator not found: {gen_path}")
    spec = importlib.util.spec_from_file_location(f"bqsim_pack_{pack}_gen", gen_path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Could not load generator module: {gen_path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.generate(out_dir=out_dir, seed=seed, end_date=end_date)


def _add_common_flags(p: argparse.ArgumentParser) -> None:
    p.add_argument("--project", help="GCP project ID (overrides BQSIM_PROJECT)")
    p.add_argument("--region", help="Single-region GCP location (default: asia-southeast1)")
    p.add_argument("--pack", help="Domain pack name (default: resort_campaigns)")
    p.add_argument("--dataset-prefix", help="BigQuery dataset prefix (default: bqsim)")
    p.add_argument("--gemini-model", help="Regional Gemini model ID or full endpoint URL")
    p.add_argument("--embedding-model", help="Regional embedding model ID or full endpoint URL")
    p.add_argument("--allow-bare-endpoint", action="store_true", default=None)
    p.add_argument("--ai-row-limit", type=int, help="Max rows for Gemini SQL acts (default: 250)")
    p.add_argument("--max-bytes-billed", type=int, help="Per-job BigQuery bytes cap")
    p.add_argument("--embed-timeout", type=int, help="Seconds to wait for async embeddings")
    p.add_argument("--with-reservation", action="store_true", help="Opt-in 0->50 Enterprise slots")
    p.add_argument("--with-colab-runtime", action="store_true", help="Opt-in Colab RuntimeTemplate")
    p.add_argument(
        "--with-knowledge-catalog",
        action="store_true",
        help="Opt-in Knowledge Catalog Data Profiling scan in asia-southeast1 (Singapore GA)",
    )
    p.add_argument(
        "--with-data-insights",
        action="store_true",
        help="Opt-in BigQuery Data Insights (global Gemini outside US/EU today)",
    )
    p.add_argument(
        "--with-bq-ca",
        action="store_true",
        help="Check/enable BigQuery Conversational Analytics API in preflight (used via Console)",
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="demo_cli.py",
        description="Turnkey BigQuery AI analysis, simulation, and prediction demo CLI.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("packs", help="List available domain packs")

    p_pre = sub.add_parser("preflight", help="Check ADC, project, APIs, and residency posture")
    _add_common_flags(p_pre)

    p_gen = sub.add_parser("generate", help="Generate deterministic synthetic CSVs and PDFs")
    p_gen.add_argument("--pack", default="resort_campaigns")
    p_gen.add_argument("--seed", type=int, default=42)
    p_gen.add_argument("--end-date", default="2026-11-30")
    p_gen.add_argument(
        "--out-dir", type=Path, help="Output directory (default: data/generated/<pack>)"
    )

    p_up = sub.add_parser("up", help="Provision resources, upload data, and create stg_* views")
    _add_common_flags(p_up)
    p_up.add_argument("--data-dir", type=Path, help="Synthetic or customer CSV/Parquet folder")
    p_up.add_argument("--schema-map", type=Path, help="Custom schema_map.yaml for data swap")
    p_up.add_argument("--dry-run", action="store_true")

    p_run = sub.add_parser("run", help="Run BigQuery AI/ML/Geo SQL acts")
    _add_common_flags(p_run)
    p_run.add_argument(
        "--acts",
        help="Comma-separated act IDs (e.g. 00_setup,01_forecast) or 'none' for scan/agent refresh",
    )
    p_run.add_argument("--schema-map", type=Path, help="Schema map if extra_regressors were used")
    p_run.add_argument("--dry-run", action="store_true")

    p_ver = sub.add_parser("verify", help="Verify pack assertions or post-teardown zero-cost state")
    _add_common_flags(p_ver)
    p_ver.add_argument("--zero-cost", action="store_true", help="Confirm zero residual resources")

    p_down = sub.add_parser("down", help="1:1 label-guarded teardown to $0/hr idle")
    _add_common_flags(p_down)
    p_down.add_argument("--confirm", help="Must equal exact GCP project ID")
    p_down.add_argument("--dry-run", action="store_true")

    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.command == "packs":
        print(json.dumps({"packs": _discover_packs(REPO_ROOT)}, indent=2))
        return 0
    if args.command == "generate":
        out_dir = args.out_dir or (REPO_ROOT / "data" / "generated" / args.pack)
        res = _run_pack_generator(
            REPO_ROOT, args.pack, out_dir=out_dir, seed=args.seed, end_date=args.end_date
        )
        print(json.dumps(res, indent=2))
        return 0

    cfg = DemoConfig.resolve(repo_root=REPO_ROOT, overrides=vars(args))
    if args.command == "preflight":
        res = cmd_preflight(cfg)
    elif args.command == "up":
        res = cmd_up(
            cfg, data_dir=args.data_dir, schema_map_path=args.schema_map, dry_run=args.dry_run
        )
    elif args.command == "run":
        raw_acts = [a.strip() for a in args.acts.split(",") if a.strip()] if args.acts else None
        act_list = raw_acts if raw_acts else None
        res = cmd_run(cfg, acts=act_list, schema_map_path=args.schema_map, dry_run=args.dry_run)
    elif args.command == "verify":
        res = cmd_verify(cfg, zero_cost=args.zero_cost)
    elif args.command == "down":
        res = cmd_down(cfg, confirm=args.confirm, dry_run=args.dry_run)
    else:
        raise ValueError(f"Unknown command: {args.command}")

    print(json.dumps(res, indent=2, default=str))
    return 0 if res.get("ok", True) else 1


if __name__ == "__main__":
    sys.exit(main())
