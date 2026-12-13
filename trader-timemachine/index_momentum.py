#!/usr/bin/env python3
"""Sleeve A: NSE Index Noise Area + VWAP Intraday Momentum Simulator.
Standard library only (Python 3.8+). CLI entry point and public facade."""

import argparse
import gzip
import json
import os
import re
import sys
import time
import urllib.request

_DIR = os.path.dirname(os.path.abspath(__file__))
if _DIR not in sys.path:
    sys.path.insert(0, _DIR)

from lib.im_data import (  # noqa: E402
    IMError, PAUSE, bind_facade, fetch_yahoo_60d_5m,
    group_into_sessions as _group_into_sessions, load_csv_sessions, load_yahoo_sessions,
)
from lib.im_engine import (  # noqa: E402
    compute_causal_sigma, compute_realized_daily_vol, format_summary_text, run_backtest,
)
from lib.nse_common import (  # noqa: E402
    fmt_inr as _fmt_inr, indian_round_trip_charges, ist_to_utc, normalize_symbol,
    to_ist, to_yahoo, utc_of, write_json_file,
)

_urlopen = urllib.request.urlopen
_sleep = time.sleep
bind_facade(globals())


def cmd_fetch(a):
    os.makedirs(a.out, exist_ok=True)
    syms = [normalize_symbol(s) for s in re.split(r"[,\s]+", a.symbols) if s.strip()]
    if not syms:
        raise IMError("provide --symbols NIFTYBEES,BANKBEES")
    saved = []
    for i, sym in enumerate(syms):
        if i and a.pause:
            _sleep(a.pause)
        doc = fetch_yahoo_60d_5m(sym)
        out_p = os.path.join(a.out, "%s.json.gz" % sym.replace("^", "IDX_"))
        with gzip.open(out_p, "wt", encoding="utf-8") as fh:
            json.dump(doc, fh, separators=(",", ":"))
        _, sess = load_yahoo_sessions(out_p)
        saved.append({"symbol": sym, "path": out_p, "full_sessions": len(sess),
                      "range": [sess[0]["date"], sess[-1]["date"]] if sess else []})
    if a.json:
        print(json.dumps(saved, indent=2))
    else:
        for row in saved:
            print("Saved %-10s -> %s (%d full 5m sessions: %s)" % (
                row["symbol"], row["path"], row["full_sessions"],
                " .. ".join(row["range"]) if row["range"] else "none"))
    return 0


def _load_input(a):
    if a.csv:
        return load_csv_sessions(a.csv, symbol_hint=a.symbol or os.path.basename(a.csv).split(".")[0])
    if a.data:
        sym, sess = load_yahoo_sessions(a.data)
        return (normalize_symbol(a.symbol) if a.symbol else sym), sess
    raise IMError("provide --data <yahoo.json.gz> or --csv <ohlcv.csv>")


def cmd_run(a):
    sym, sessions = _load_input(a)
    res = run_backtest(
        sessions, symbol=sym, capital=a.capital, lookback=a.lookback, vm=a.vm,
        checkpoint_min=a.checkpoint_min, use_vwap=not a.no_vwap, long_only=a.long_only,
        target_vol=a.target_vol, max_leverage=a.max_leverage, instrument=a.instrument,
        slippage_bps=a.slippage_bps, flat_by=a.flat_by, max_trades_day=a.max_trades_day,
        stop_mode=a.stop_mode,
    )
    if a.out:
        write_json_file(a.out, res)
    print(json.dumps(res, indent=2) if a.json else format_summary_text(res))
    return 0


def cmd_sweep(a):
    sym, sessions = _load_input(a)
    configs = [
        ("MIS 1x  | cp=15m | VM=1.0 | L+S", dict(instrument="mis", max_leverage=1.0, checkpoint_min=15, vm=1.0, long_only=False)),
        ("MIS 1x  | cp=30m | VM=1.0 | L+S", dict(instrument="mis", max_leverage=1.0, checkpoint_min=30, vm=1.0, long_only=False)),
        ("MIS 3x  | cp=15m | VM=1.0 | L+S", dict(instrument="mis", max_leverage=3.0, checkpoint_min=15, vm=1.0, long_only=False)),
        ("MIS 3x  | cp=30m | VM=1.0 | L+S", dict(instrument="mis", max_leverage=3.0, checkpoint_min=30, vm=1.0, long_only=False)),
        ("MIS 3x  | cp=15m | VM=1.2 | L+S", dict(instrument="mis", max_leverage=3.0, checkpoint_min=15, vm=1.2, long_only=False)),
        ("FUT 3x  | cp=15m | VM=1.0 | L+S", dict(instrument="futures", max_leverage=3.0, checkpoint_min=15, vm=1.0, long_only=False, flat_by="15:25")),
        ("FUT 3x  | cp=30m | VM=1.0 | L+S", dict(instrument="futures", max_leverage=3.0, checkpoint_min=30, vm=1.0, long_only=False, flat_by="15:25")),
        ("FUT 3x  | cp=15m | VM=1.0 | L-only", dict(instrument="futures", max_leverage=3.0, checkpoint_min=15, vm=1.0, long_only=True, flat_by="15:25")),
    ]
    rows = [(lb, run_backtest(sessions, symbol=sym, capital=a.capital, lookback=a.lookback,
                              target_vol=a.target_vol, slippage_bps=a.slippage_bps, **kw))
            for lb, kw in configs]
    if a.json:
        print(json.dumps([{"label": lb, "summary": {k: v for k, v in r.items() if k not in ("trades", "days")}}
                          for lb, r in rows], indent=2))
    else:
        print("Sleeve A Robustness Sweep (%s | Capital INR %s | Slippage %.1f bps | %d sessions)" % (
            sym, _fmt_inr(a.capital, 0), a.slippage_bps, rows[0][1]["sessions_tested"]))
        print("%-34s | %3s | %5s | %9s | %8s | %6s | %6s | %5s | %9s | %9s" % (
            "Config", "Tr", "Win%", "Net PnL", "Avg/Day", "Sharpe", "MaxDD", "PF", "H1 Net", "H2 Net"))
        print("-" * 116)
        for lb, r in rows:
            print("%-34s | %3d | %4.1f%% | %+9.0f | %+8.0f | %6.2f | %5.2f%% | %5.2f | %+9.0f | %+9.0f" % (
                lb, r["trades_count"], r["win_rate_pct"], r["net_pnl_inr"], r["avg_daily_net_inr"],
                r["sharpe"], r["max_drawdown_pct"], r["profit_factor"], r["half1_net_inr"], r["half2_net_inr"]))
    return 0


def build_parser():
    ap = argparse.ArgumentParser(description="Sleeve A: NSE Index Noise Area + VWAP Momentum Simulator.")
    sub = ap.add_subparsers(dest="cmd")

    p = sub.add_parser("fetch", help="download 60d 5m Yahoo .NS charts (e.g. NIFTYBEES,BANKBEES)")
    p.add_argument("--symbols", default="NIFTYBEES,BANKBEES")
    p.add_argument("--out", default=os.path.join("trader", "sim", "index"))
    p.add_argument("--pause", type=float, default=PAUSE); p.add_argument("--json", action="store_true")

    for name, htxt in (("run", "run single backtest"), ("sweep", "run robustness matrix")):
        p = sub.add_parser(name, help=htxt)
        p.add_argument("--data"); p.add_argument("--csv"); p.add_argument("--symbol")
        p.add_argument("--capital", type=float, default=1000000.0); p.add_argument("--lookback", type=int, default=14)
        p.add_argument("--target-vol", type=float, default=0.02); p.add_argument("--slippage-bps", type=float, default=3.0)
        p.add_argument("--json", action="store_true")
        if name == "run":
            p.add_argument("--vm", type=float, default=1.0); p.add_argument("--checkpoint-min", type=int, default=15)
            p.add_argument("--no-vwap", action="store_true"); p.add_argument("--long-only", action="store_true")
            p.add_argument("--max-leverage", type=float, default=3.0)
            p.add_argument("--instrument", choices=["mis", "futures"], default="mis")
            p.add_argument("--flat-by", default="15:15"); p.add_argument("--max-trades-day", type=int, default=2)
            p.add_argument("--stop-mode", choices=["checkpoint", "bar"], default="checkpoint"); p.add_argument("--out")
    return ap


def main(argv=None):
    ap = build_parser()
    a = ap.parse_args(argv)
    if not a.cmd:
        ap.print_help()
        return 2
    try:
        return {"fetch": cmd_fetch, "run": cmd_run, "sweep": cmd_sweep}[a.cmd](a)
    except IMError as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
