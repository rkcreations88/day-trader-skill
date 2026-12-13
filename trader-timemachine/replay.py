#!/usr/bin/env python3
"""1-Week Real-Time Historical Replay Simulator for day-trader-skill (NSE India).
Standard library only (Python 3.8+). CLI entry point and public facade."""

import argparse
import datetime
import json
import os
import sys
import time
import urllib.request

_DIR = os.path.dirname(os.path.abspath(__file__))
if _DIR not in sys.path:
    sys.path.insert(0, _DIR)

from lib.nse_common import ist_to_utc, normalize_symbol, to_ist, to_yahoo, utc_of  # noqa: E402
from lib.replay_audit import IssueAuditor, SEVERITY_ORDER, format_report_md  # noqa: E402
from lib.replay_bundle import (  # noqa: E402
    analyze_symbol_quality, bind_facade as _bind_bundle, build_bundle, fetch_yahoo_chart,
    load_symbols_from_args as _load_symbols_from_args,
)
from lib.replay_entry import evaluate_and_enter_candidate as _evaluate_and_enter_candidate  # noqa: E402
from lib.replay_exit import execute_paper_flatten as _execute_paper_flatten  # noqa: E402
from lib.replay_feed import SnapshotFeed  # noqa: E402
from lib.replay_loop import bind_facade as _bind_loop, run_replay  # noqa: E402
from lib.replay_util import (  # noqa: E402
    NSE_HOLIDAYS, PAUSE, PULSE_SYMBOLS, SPECIAL_SESSIONS, STEP_SECONDS, ReplayError,
    bar_exit_check as _bar_exit_check, call_skill, fmt_ist, fmt_utc,
    is_trading_day, load_skill, parse_now, parse_v8_bars,
    read_json_maybe_gz as _read_json_maybe_gz, read_json_safe as _read_json_safe,
    safe_fname, ts_of, write_json as _write_json,
)

_sleep = time.sleep
_urlopen = urllib.request.urlopen
_bind_bundle(globals())
_bind_loop(globals())


def cmd_fetch(a):
    syms = _load_symbols_from_args(a)
    manifest = build_bundle(syms, a.out, days=a.days, with_1m=a.with_1m, pause=a.pause,
                            offline_dir=a.offline, now_utc=parse_now(a.now))
    if a.json:
        print(json.dumps(manifest, indent=2))
    else:
        print("Fetched 1-week replay bundle -> %s" % a.out)
        print("Symbols (%d): %s" % (len(manifest["symbols"]), ", ".join(manifest["symbols"])))
        print("Sessions (%d): %s" % (len(manifest["sessions"]), ", ".join(manifest["sessions"])))
        if manifest["has_1m"]:
            print("1m charts: %d symbol(s)" % len(manifest["has_1m"]))
        if manifest["pulse_symbols"]:
            print("Pulse indices: %s" % ", ".join(manifest["pulse_symbols"]))
        if manifest["errors"]:
            print("Warnings (%d): %s" % (len(manifest["errors"]), json.dumps(manifest["errors"])))
    return 0


def cmd_run(a):
    run_id = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    run_dir = a.out or os.path.join("trader", "sim", "runs", run_id)
    dates = [d.strip() for d in a.dates.split(",") if d.strip()] if a.dates else None
    summary = run_replay(
        bundle_dir=a.bundle, run_dir=run_dir, config_path=a.config, days=a.days, dates=dates,
        interval=a.interval, speed=a.speed, mode=a.mode, or_minutes=a.or_minutes,
        stop_rule=a.stop, target_rule=a.target, min_price=a.min_price, min_volume=a.min_volume,
        skip_timemachine=a.skip_timemachine, tm_replays=a.tm_replays,
        no_entries_after=a.no_entries_after, max_trades_per_day=a.max_trades_per_day,
        min_volume_x=a.min_volume_x, min_stop_pct=a.min_stop_pct, min_net_rr=a.min_net_rr,
        gate_timemachine=a.gate_timemachine, max_vix=a.max_vix, min_nifty_pct=a.min_nifty_pct,
        require_daily_hit=a.require_daily_hit, max_trigger_age=a.max_trigger_age,
        rank_by=a.rank_by, require_nifty_green=a.require_nifty_green, breakeven_at=a.breakeven_at,
        quiet=a.json or a.quiet,
    )
    if a.json:
        print(json.dumps(summary, indent=2))
    else:
        ic = summary["issue_counts"]
        print("\nReplay complete -> %s" % run_dir)
        print("Report: %s" % os.path.join(run_dir, "report.md"))
        print("Net P&L: %+.2f INR (charges %.2f INR) | Trades: %d entered / %d exited" % (
            summary["net_pnl_inr"], summary["total_charges_inr"],
            summary["metrics"]["trades_entered"], summary["metrics"]["trades_exited"]))
        print("Issues: %d total (CRITICAL=%d, HIGH=%d, WARN=%d, INFO=%d)" % (
            summary["total_issues"], ic.get("CRITICAL", 0), ic.get("HIGH", 0), ic.get("WARN", 0), ic.get("INFO", 0)))
    return 0 if summary["issue_counts"].get("CRITICAL", 0) == 0 else 1


def cmd_report(a):
    s_path, i_path = os.path.join(a.run, "summary.json"), os.path.join(a.run, "issues.json")
    if not os.path.isfile(s_path) or not os.path.isfile(i_path):
        raise ReplayError("no summary.json / issues.json in %s" % a.run)
    summary, issues = _read_json_maybe_gz(s_path), (_read_json_maybe_gz(i_path).get("issues") or [])
    if a.min_severity:
        cutoff = SEVERITY_ORDER[a.min_severity]
        issues = [it for it in issues if SEVERITY_ORDER.get(it["severity"], 9) <= cutoff]
    print(json.dumps({"summary": summary, "issues": issues}, indent=2) if a.json else format_report_md(summary, issues))
    return 0


def build_parser():
    ap = argparse.ArgumentParser(description="1-Week Real-Time Historical Replay Simulator (NSE India, paper-only).")
    sub = ap.add_subparsers(dest="cmd")

    p = sub.add_parser("fetch", help="download a reproducible 1-week Yahoo .NS replay bundle")
    p.add_argument("--symbols"); p.add_argument("--watchlist"); p.add_argument("--universe")
    p.add_argument("--limit", type=int); p.add_argument("--days", type=int, default=5)
    p.add_argument("--with-1m", action="store_true"); p.add_argument("--pause", type=float, default=PAUSE)
    p.add_argument("--offline", metavar="DIR"); p.add_argument("--now")
    p.add_argument("--out", default=os.path.join("trader", "sim", "bundle")); p.add_argument("--json", action="store_true")

    p = sub.add_parser("run", help="replay a fetched bundle bar-by-bar against all production skills")
    p.add_argument("--bundle", required=True); p.add_argument("--out"); p.add_argument("--config")
    p.add_argument("--days", type=int); p.add_argument("--dates")
    p.add_argument("--interval", choices=["5m", "1m"], default="5m")
    p.add_argument("--speed", type=float, default=0.0)
    p.add_argument("--mode", choices=["auto", "interactive"], default="auto")
    p.add_argument("--or-minutes", type=int, default=15)
    p.add_argument("--stop", default="or-mid"); p.add_argument("--target", default="2R")
    p.add_argument("--min-price", type=float, default=20.0); p.add_argument("--min-volume", type=int, default=0)
    p.add_argument("--skip-timemachine", action="store_true"); p.add_argument("--tm-replays", type=int, default=1000)
    p.add_argument("--no-entries-after"); p.add_argument("--max-trades-per-day", type=int)
    p.add_argument("--min-volume-x", type=float); p.add_argument("--min-stop-pct", type=float)
    p.add_argument("--min-net-rr", type=float); p.add_argument("--gate-timemachine", action="store_true")
    p.add_argument("--max-vix", type=float); p.add_argument("--min-nifty-pct", type=float)
    p.add_argument("--require-daily-hit", action="store_true"); p.add_argument("--max-trigger-age", type=int, default=0)
    p.add_argument("--rank-by", choices=["turnover", "pct-over", "alpha"], default="turnover")
    p.add_argument("--require-nifty-green", action="store_true"); p.add_argument("--breakeven-at", type=float)
    p.add_argument("--quiet", action="store_true"); p.add_argument("--json", action="store_true")

    p = sub.add_parser("report", help="render or filter report.md from a completed replay run")
    p.add_argument("--run", required=True)
    p.add_argument("--min-severity", choices=["CRITICAL", "HIGH", "WARN", "INFO"])
    p.add_argument("--json", action="store_true")
    return ap


def main(argv=None):
    ap = build_parser()
    a = ap.parse_args(argv)
    if not a.cmd:
        ap.print_help()
        return 2
    try:
        return {"fetch": cmd_fetch, "run": cmd_run, "report": cmd_report}[a.cmd](a)
    except ReplayError as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
