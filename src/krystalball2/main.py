# src/krystalball2/main.py
"""
KrystalBall2 CLI entrypoint.

Commands:
- init-db: create schema + bootstrap default paper account
- run: decision/recap/backfill cycle
- backfill: placeholder hook (historical news backfill comes later)
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
from typing import Optional

from krystalball2.config import AppConfig, RunType, load_config
from krystalball2.db.engine import init_db
from krystalball2.scheduler.runner import run_cycle


@dataclass(frozen=True)
class CliArgs:
    command: str
    run_type: Optional[str] = None
    days: Optional[int] = None
    dry_run: bool = False


def _parse_args(argv: Optional[list[str]] = None) -> CliArgs:
    p = argparse.ArgumentParser(prog="krystalball2", description="KrystalBall2 paper-trading X bot (simulated).")
    sub = p.add_subparsers(dest="command", required=True)

    sub.add_parser("init-db", help="Create SQLite tables and bootstrap the default paper account.")

    p_run = sub.add_parser("run", help="Run one cycle (decision/recap/backfill).")
    p_run.add_argument("--type", choices=[t.value for t in RunType], required=True, help="Run type.")
    p_run.add_argument("--dry-run", action="store_true", help="Do not post to X; print draft thread instead.")

    p_back = sub.add_parser("backfill", help="Simulate the last N days (no X posting).")
    p_back.add_argument("--days", type=int, required=True, help="Number of days to backfill.")
    p_back.add_argument("--dry-run", action="store_true", help="Print drafts; do not post to X.")

    ns = p.parse_args(argv)
    return CliArgs(
        command=ns.command,
        run_type=getattr(ns, "type", None),
        days=getattr(ns, "days", None),
        dry_run=getattr(ns, "dry_run", False),
    )


def cmd_init_db(cfg: AppConfig) -> int:
    init_db(cfg)
    cfg.ensure_dirs()
    print(f"[ok] DB initialized at: {cfg.paths.db_path}")
    print(f"[ok] Default account: paper (initial_capital={cfg.initial_capital:.2f} USD)")
    return 0


def cmd_run(cfg: AppConfig, run_type: str, dry_run: bool) -> int:
    rt = RunType(run_type)
    res = run_cycle(cfg, rt, dry_run=dry_run)
    print(f"[ok] run_id={res.run_id} type={res.run_type} asof={res.asof_date.isoformat()} status={res.status}")
    if res.notes:
        print(f"[note] {res.notes}")
    return 0 if res.status in ("ok", "warning") else 1


def cmd_backfill(cfg: AppConfig, days: int, dry_run: bool) -> int:
    # NOTE: Real historical news backfill is a later deliverable.
    # For now this just runs BACKFILL as a stub so the CLI is stable.
    res = run_cycle(cfg, RunType.BACKFILL, dry_run=dry_run, backfill_days=days)
    print(f"[ok] run_id={res.run_id} type={res.run_type} asof={res.asof_date.isoformat()} status={res.status}")
    if res.notes:
        print(f"[note] {res.notes}")
    return 0 if res.status in ("ok", "warning") else 1


def main(argv: Optional[list[str]] = None) -> int:
    cfg = load_config()
    args = _parse_args(argv)

    if args.command == "init-db":
        return cmd_init_db(cfg)

    if args.command == "run":
        assert args.run_type is not None
        return cmd_run(cfg, args.run_type, args.dry_run)

    if args.command == "backfill":
        assert args.days is not None
        return cmd_backfill(cfg, args.days, args.dry_run)

    raise RuntimeError(f"Unhandled command: {args.command}")
