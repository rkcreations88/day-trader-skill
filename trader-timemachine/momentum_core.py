#!/usr/bin/env python3
"""Core Sleeve: 10-Year NSE Cross-Sectional Momentum (CNC Delivery, INR 0 Brokerage).
Standard library only (Python 3.8+). CLI entry point and public facade."""

import argparse
import json
import os
import sys
import time
import urllib.request

_DIR = os.path.dirname(os.path.abspath(__file__))
if _DIR not in sys.path:
    sys.path.insert(0, _DIR)

from lib.mom_config import (  # noqa: E402
    MODES, MomError, build_cnc_rebalance_config, default_cache_root,
    extract_cnc_holdings as _extract_cnc_holdings, pick as _pick,
    read_portfolio_symbols, resolve_mode_defaults,
)
from lib.mom_data import (  # noqa: E402
    PAUSE, bind_facade, fetch_universe_charts, fetch_yahoo_daily, load_daily_dir,
    merge_yahoo_daily_docs, parse_yahoo_daily,
)
from lib.mom_engine import (  # noqa: E402
    evaluate_regime_band, prepare_arrays as _prepare_arrays, run_backtest, score_universe_at,
)
from lib.mom_rebalance import (  # noqa: E402
    build_rebalance_orders, execute_rebalance_pipeline, format_rebalance_text, run_live_rebalance,
)
from lib.mom_report import (  # noqa: E402
    build_today_doc, format_report_text, format_today_text, sweep_configs,
)
from lib.mom_sim import run_rebalance_simulation  # noqa: E402
from lib.nse_common import (  # noqa: E402
    fmt_inr as _fmt_inr, indian_cnc_leg_charges, normalize_symbol, to_ist, to_yahoo,
    utc_of, write_json_file as _write_json_file,
)

_urlopen = urllib.request.urlopen
_sleep = time.sleep
bind_facade(globals())


def cmd_fetch(a):
    rep = fetch_universe_charts(
        mode=a.mode, symbols=a.symbols, universe=a.universe, limit=a.limit, rng=a.range,
        pause=a.pause, resume=a.resume, update=a.update, update_range=a.update_range,
        portfolio=a.portfolio, seed_dir=a.seed_dir, out=a.out, quiet=a.json,
    )
    if a.json:
        print(json.dumps(rep, indent=2))
    else:
        print("Mode [%s]: %d/%d daily charts -> %s (%d seeded, %d updated, %d split-refreshed, %d failed)." % (
            rep["mode"], rep["saved"], rep["requested"], rep["out"], rep["seeded"],
            rep["updated"], rep["split_refreshed"], len(rep["failed"])))
    return 0 if rep["saved"] > 1 else 1


def cmd_run(a):
    mode_key, mcfg = resolve_mode_defaults(a.mode)
    stocks, bench = load_daily_dir(a.dir or mcfg["default_dir"])
    res = run_backtest(
        stocks, bench, capital=a.capital, top_n=_pick(a.top_n, mcfg["top_n"]),
        keep_rank=_pick(a.keep_rank, mcfg["keep_rank"]), rebalance_days=a.rebalance_days,
        lookback_long=a.lookback_long, lookback_short=a.lookback_short, skip_days=a.skip_days,
        score_mode=a.score_mode, weighting=a.weighting, stock_sma=a.stock_sma,
        regime_sma=a.regime_sma, bear_exposure=a.bear_exposure, cash_yield_pct=a.cash_yield,
        target_vol=a.target_vol, min_price=a.min_price, min_adv_cr=_pick(a.min_adv_cr, mcfg["min_adv_cr"]),
        max_ann_vol=_pick(a.max_ann_vol, mcfg["max_ann_vol"]),
        slippage_bps=_pick(a.slippage_bps, mcfg["slippage_bps"]),
        start_date=a.start_date, end_date=a.end_date, mode=mode_key,
    )
    if a.out:
        _write_json_file(a.out, res)
    print(json.dumps({k: v for k, v in res.items() if k != "days"}, indent=2) if a.json else format_report_text(res))
    return 0


def cmd_sweep(a):
    mode_key, mcfg = resolve_mode_defaults(a.mode)
    slip_bps, min_adv, max_vol = _pick(a.slippage_bps, mcfg["slippage_bps"]), _pick(a.min_adv_cr, mcfg["min_adv_cr"]), _pick(a.max_ann_vol, mcfg["max_ann_vol"])
    stocks, bench = load_daily_dir(a.dir or mcfg["default_dir"])
    rows = [(lb, run_backtest(stocks, bench, capital=a.capital, cash_yield_pct=a.cash_yield,
                              min_adv_cr=min_adv, max_ann_vol=max_vol, slippage_bps=slip_bps, mode=mode_key, **kw))
            for lb, kw in sweep_configs(mode_key)]
    if a.json:
        print(json.dumps([{"mode": mode_key, "label": lb, "cagr": r["cagr_pct"], "sharpe": r["sharpe"],
                           "max_dd": r["max_drawdown_pct"], "calmar": r["calmar"],
                           "oos_cagr": r["out_of_sample"]["cagr_pct"], "oos_sharpe": r["out_of_sample"]["sharpe"],
                           "oos_dd": r["out_of_sample"]["max_drawdown_pct"]} for lb, r in rows], indent=2))
    else:
        b = rows[0][1].get("benchmark_nsei") or {}
        print("10-Year CNC Momentum Sweep [%s] (%d stocks | INR %s | ADV>=%.0fCr | slip=%.0fbps | cash=%.1f%% | ^NSEI CAGR=%+.1f%% Sh=%.2f DD=%.1f%%)" % (
            mode_key.upper(), len(stocks), _fmt_inr(a.capital, 0), min_adv, slip_bps, a.cash_yield,
            b.get("cagr_pct", 0.0), b.get("sharpe", 0.0), b.get("max_drawdown_pct", 0.0)))
        print("%-38s | %6s | %5s | %6s | %5s | %7s | %6s | %6s | %5s" % ("Config", "CAGR", "Shrp", "MaxDD", "Calm", "OOS%", "OOSSh", "OOSDD", "Turn"))
        print("-" * 108)
        for lb, r in rows:
            oos = r["out_of_sample"]
            print("%-38s | %+5.1f%% | %5.2f | %5.1f%% | %5.2f | %+6.1f%% | %6.2f | %5.1f%% | %4.1fx" % (
                lb, r["cagr_pct"], r["sharpe"], r["max_drawdown_pct"], r["calmar"],
                oos["cagr_pct"], oos["sharpe"], oos["max_drawdown_pct"], r["annual_turnover_x"]))
    return 0


def cmd_today(a):
    _, mcfg = resolve_mode_defaults(a.mode)
    stocks, bench = load_daily_dir(a.dir or mcfg["default_dir"])
    doc = build_today_doc(stocks, bench, _prepare_arrays, score_universe_at, evaluate_regime_band, a)
    print(json.dumps(doc, indent=2) if a.json else format_today_text(doc))
    return 0


def cmd_rebalance(a):
    _, mcfg = resolve_mode_defaults(a.mode)
    stocks, bench = load_daily_dir(a.dir or mcfg["default_dir"])
    res = run_live_rebalance(stocks, bench, a)
    print(json.dumps(res, indent=2) if a.json else format_rebalance_text(res, a.weighting, a.execute_paper))
    return 0 if res["risk_block"] == 0 else 1


def cmd_rebalance_sim(a):
    mode_key, mcfg = resolve_mode_defaults(a.mode)
    stocks, bench = load_daily_dir(a.dir or mcfg["default_dir"])
    rcd = int(a.regime_check_days) if a.regime_check_days is not None else (5 if a.hybrid else 0)
    rbp = float(a.regime_band_pct) if a.regime_band_pct is not None else (1.0 if a.hybrid else 0.0)
    res = run_rebalance_simulation(
        stocks, bench, capital=a.capital, mode=mode_key, top_n=a.top_n, keep_rank=a.keep_rank,
        rebalance_days=a.rebalance_days, lookback_long=a.lookback_long, lookback_short=a.lookback_short,
        skip_days=a.skip_days, score_mode=a.score_mode, weighting=a.weighting, stock_sma=a.stock_sma,
        regime_sma=a.regime_sma, bear_exposure=a.bear_exposure, cash_yield_pct=a.cash_yield,
        target_vol=a.target_vol, min_price=a.min_price, min_adv_cr=a.min_adv_cr,
        max_ann_vol=a.max_ann_vol, slippage_bps=a.slippage_bps, deadband_pct=a.deadband_pct,
        cash_buffer_pct=a.cash_buffer_pct, park_liquidbees=not a.no_liquidbees,
        regime_check_days=rcd, regime_band_pct=rbp, start_date=a.start_date, end_date=a.end_date,
    )
    if a.out:
        _write_json_file(a.out, res)
    if a.json:
        print(json.dumps({k: v for k, v in res.items() if k != "days"}, indent=2))
    else:
        pa = res["pipeline_audit"]
        print(format_report_text(res))
        print("Pipeline   : Whole-share CNC ledger | Proposed=%d | Risk PASS=%d | Risk BLOCK=%d | Filled=%d | ShieldSwitches=%d" % (
            pa["orders_proposed"], pa["risk_pass"], pa["risk_block"], pa["fills_executed"], pa.get("shield_triggers", 0)))
    return 0


def build_parser():
    ap = argparse.ArgumentParser(description="10-Year NSE Cross-Sectional Momentum (CNC Delivery, INR 0 Brokerage).")
    sub = ap.add_subparsers(dest="cmd")

    p = sub.add_parser("fetch", help="download or incrementally update 10y daily Yahoo .NS charts + ^NSEI benchmark")
    p.add_argument("--mode", choices=sorted(MODES), default="core150")
    p.add_argument("--symbols"); p.add_argument("--universe"); p.add_argument("--limit", type=int, default=None)
    p.add_argument("--range", default="10y"); p.add_argument("--pause", type=float, default=PAUSE)
    p.add_argument("--resume", action="store_true"); p.add_argument("--update", action="store_true")
    p.add_argument("--update-range", default="1mo"); p.add_argument("--portfolio")
    p.add_argument("--seed-dir"); p.add_argument("--out", default=None); p.add_argument("--json", action="store_true")

    for name, htxt in (("run", "run 10-year CNC momentum backtest"), ("sweep", "run robustness matrix"),
                       ("today", "show current ranked top-N allocation"),
                       ("rebalance", "diff portfolio.json -> whole-share CNC orders -> trader-risk -> trader-broker"),
                       ("rebalance-sim", "run 9+ yr whole-share CNC simulation through real trader-risk + trader-broker")):
        p = sub.add_parser(name, help=htxt)
        p.add_argument("--mode", choices=sorted(MODES), default="core150")
        p.add_argument("--dir", default=None); p.add_argument("--capital", type=float, default=1000000.0)
        p.add_argument("--min-adv-cr", type=float, default=None); p.add_argument("--max-ann-vol", type=float, default=None)
        p.add_argument("--json", action="store_true")
        if name in ("run", "today", "rebalance", "rebalance-sim"):
            p.add_argument("--top-n", type=int, default=None); p.add_argument("--keep-rank", type=int, default=None)
            p.add_argument("--weighting", choices=["inv-vol", "equal"], default="inv-vol")
            p.add_argument("--stock-sma", type=int, default=100); p.add_argument("--regime-sma", type=int, default=200)
            p.add_argument("--bear-exposure", type=float, default=0.0); p.add_argument("--min-price", type=float, default=50.0)
        if name == "today":
            p.add_argument("--portfolio")
        if name in ("run", "sweep", "rebalance", "rebalance-sim"):
            p.add_argument("--slippage-bps", type=float, default=None)
        if name in ("run", "sweep", "rebalance-sim"):
            p.add_argument("--cash-yield", type=float, default=6.0)
        if name in ("run", "rebalance-sim"):
            p.add_argument("--rebalance-days", type=int, default=21); p.add_argument("--lookback-long", type=int, default=126)
            p.add_argument("--lookback-short", type=int, default=63); p.add_argument("--skip-days", type=int, default=5)
            p.add_argument("--score-mode", choices=["sharpe", "raw"], default="sharpe")
            p.add_argument("--target-vol", type=float, default=0.0); p.add_argument("--start-date"); p.add_argument("--end-date"); p.add_argument("--out")
        if name in ("rebalance", "rebalance-sim"):
            p.add_argument("--hybrid", action="store_true"); p.add_argument("--regime-band-pct", type=float, default=None)
            p.add_argument("--deadband-pct", type=float, default=1.5); p.add_argument("--cash-buffer-pct", type=float, default=1.0)
            p.add_argument("--no-liquidbees", action="store_true")
        if name == "rebalance-sim":
            p.add_argument("--regime-check-days", type=int, default=None)
        if name == "rebalance":
            p.add_argument("--rebalance-days", type=int, default=21)
            p.add_argument("--workspace", default=os.path.join(default_cache_root(), "paper-core"))
            p.add_argument("--order-type", choices=["LIMIT", "MARKET"], default="LIMIT")
            p.add_argument("--liquidbees-price", type=float, default=1000.0)
            p.add_argument("--exposure", type=float, default=None); p.add_argument("--now")
            p.add_argument("--execute-paper", action="store_true")
    return ap


def main(argv=None):
    ap = build_parser()
    a = ap.parse_args(argv)
    if not a.cmd:
        ap.print_help()
        return 2
    try:
        return {"fetch": cmd_fetch, "run": cmd_run, "sweep": cmd_sweep, "today": cmd_today,
                "rebalance": cmd_rebalance, "rebalance-sim": cmd_rebalance_sim}[a.cmd](a)
    except MomError as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
