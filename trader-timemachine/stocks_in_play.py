#!/usr/bin/env python3
"""Sleeve B: NSE "Stocks in Play" 5-Minute ORB Portfolio Simulator.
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

from lib.nse_common import (  # noqa: E402
    fmt_inr as _fmt_inr, normalize_symbol, to_ist, to_yahoo, utc_of, write_json_file,
)
from lib.sip_data import (  # noqa: E402
    PAUSE, SIPError, bind_facade, fetch_yahoo_60d_5m,
    group_sessions as _group_sessions, load_csv_file, load_universe_dir, load_yahoo_file,
)
from lib.sip_engine import indian_mis_charges, run_backtest  # noqa: E402
from lib.sip_portfolio import combine_sleeves, format_summary_text  # noqa: E402

_urlopen = urllib.request.urlopen
_sleep = time.sleep
bind_facade(globals())


def _read_symbol_list(a):
    syms = []
    if a.symbols:
        for tok in re.split(r"[,\s]+", a.symbols):
            if tok.strip():
                syms.append(normalize_symbol(tok))
    elif a.universe:
        if not os.path.isfile(a.universe):
            raise SIPError("universe file not found: %s" % a.universe)
        with open(a.universe, encoding="utf-8") as fh:
            for ln in fh:
                ln = ln.strip()
                if ln and not ln.startswith("#"):
                    syms.append(normalize_symbol(ln.split("|")[0]))
    out = []
    for s in syms:
        if s and not s.startswith("^") and s not in out:
            out.append(s)
    if a.limit:
        out = out[:a.limit]
    if not out:
        raise SIPError("provide --symbols ... or --universe PATH")
    return out


def cmd_fetch(a):
    os.makedirs(a.out, exist_ok=True)
    syms = _read_symbol_list(a)
    ok, failed = 0, {}
    for i, sym in enumerate(syms):
        out_p = os.path.join(a.out, "%s.json.gz" % sym)
        if a.resume and os.path.isfile(out_p):
            ok += 1
            continue
        if i and a.pause:
            _sleep(a.pause)
        try:
            doc = fetch_yahoo_60d_5m(sym)
            with gzip.open(out_p, "wt", encoding="utf-8") as fh:
                json.dump(doc, fh, separators=(",", ":"))
            ok += 1
        except SIPError as exc:
            failed[sym] = str(exc)
        if not a.json and (i + 1) % 25 == 0:
            print("  fetched %d/%d (%d ok, %d failed)..." % (i + 1, len(syms), ok, len(failed)), file=sys.stderr)
    summary = {"out": a.out, "requested": len(syms), "saved": ok, "failed_count": len(failed), "failed": failed}
    print(json.dumps(summary, indent=2) if a.json else "Fetched %d/%d symbols -> %s (%d failed)." % (ok, len(syms), a.out, len(failed)))
    return 0 if ok > 0 else 1


def cmd_run(a):
    res = run_backtest(
        load_universe_dir(a.dir), capital=a.capital, lookback=a.lookback, min_price=a.min_price,
        min_adv=a.min_adv, min_atr_pct=a.min_atr_pct, min_rvol=a.min_rvol, max_positions=a.max_positions,
        risk_pct=a.risk_pct, max_leverage=a.max_leverage, stop_mode=a.stop_mode,
        stop_atr_frac=a.stop_atr_frac, entry_mode=a.entry_mode, entry_until=a.entry_until,
        flat_by=a.flat_by, long_only=a.long_only, target_r=a.target_r, slippage_bps=a.slippage_bps,
    )
    if a.out:
        write_json_file(a.out, res)
    print(json.dumps(res, indent=2) if a.json else format_summary_text(res))
    return 0


def cmd_sweep(a):
    univ = load_universe_dir(a.dir)
    configs = [
        ("RVOL>=1.5 | stop=10%ATR | brk | L+S", dict(min_rvol=1.5, stop_mode="atr", stop_atr_frac=0.10, entry_mode="breakout", long_only=False)),
        ("RVOL>=1.5 | stop=15%ATR | brk | L+S", dict(min_rvol=1.5, stop_mode="atr", stop_atr_frac=0.15, entry_mode="breakout", long_only=False)),
        ("RVOL>=1.5 | stop=20%ATR | brk | L+S", dict(min_rvol=1.5, stop_mode="atr", stop_atr_frac=0.20, entry_mode="breakout", long_only=False)),
        ("RVOL>=2.0 | stop=15%ATR | brk | L+S", dict(min_rvol=2.0, stop_mode="atr", stop_atr_frac=0.15, entry_mode="breakout", long_only=False)),
        ("RVOL>=2.0 | stop=20%ATR | brk | L+S", dict(min_rvol=2.0, stop_mode="atr", stop_atr_frac=0.20, entry_mode="breakout", long_only=False)),
        ("RVOL>=1.5 | stop=OR5    | brk | L+S", dict(min_rvol=1.5, stop_mode="or5", stop_atr_frac=0.15, entry_mode="breakout", long_only=False)),
        ("RVOL>=1.5 | stop=15%ATR | cls | L+S", dict(min_rvol=1.5, stop_mode="atr", stop_atr_frac=0.15, entry_mode="close", long_only=False)),
        ("RVOL>=2.0 | stop=15%ATR | brk | L-only", dict(min_rvol=2.0, stop_mode="atr", stop_atr_frac=0.15, entry_mode="breakout", long_only=True)),
        ("RVOL>=2.0 | stop=15%ATR | 3R  | L+S", dict(min_rvol=2.0, stop_mode="atr", stop_atr_frac=0.15, entry_mode="breakout", long_only=False, target_r=3.0)),
    ]
    rows = [(lb, run_backtest(univ, capital=a.capital, lookback=a.lookback, min_price=a.min_price,
                              min_adv=a.min_adv, min_atr_pct=a.min_atr_pct, max_positions=a.max_positions,
                              risk_pct=a.risk_pct, max_leverage=a.max_leverage, slippage_bps=a.slippage_bps, **kw))
            for lb, kw in configs]
    if a.json:
        print(json.dumps([{"label": lb, "summary": {k: v for k, v in r.items() if k not in ("trades", "days")}}
                          for lb, r in rows], indent=2))
    else:
        print("Sleeve B Robustness Sweep (%d stocks | Capital INR %s | max_lev=%.1fx | slip=%.1f bps | %d sessions)" % (
            len(univ), _fmt_inr(a.capital, 0), a.max_leverage, a.slippage_bps, rows[0][1]["sessions_tested"]))
        print("%-38s | %3s | %5s | %9s | %8s | %6s | %6s | %5s | %9s | %9s" % (
            "Config", "Tr", "Win%", "Net PnL", "Avg/Day", "Sharpe", "MaxDD", "PF", "H1 Net", "H2 Net"))
        print("-" * 120)
        for lb, r in rows:
            print("%-38s | %3d | %4.1f%% | %+9.0f | %+8.0f | %6.2f | %5.2f%% | %5.2f | %+9.0f | %+9.0f" % (
                lb, r["trades_count"], r["win_rate_pct"], r["net_pnl_inr"], r["avg_daily_net_inr"],
                r["sharpe"], r["max_drawdown_pct"], r["profit_factor"], r["half1_net_inr"], r["half2_net_inr"]))
    return 0


def cmd_combine(a):
    with open(a.a, encoding="utf-8") as fh:
        doc_a = json.load(fh)
    with open(a.b, encoding="utf-8") as fh:
        doc_b = json.load(fh)
    res = combine_sleeves(doc_a, doc_b, weight_a=a.weight_a, weight_b=a.weight_b, capital=a.capital)
    if a.json:
        print(json.dumps(res, indent=2))
    else:
        print("=== Combined 2-Sleeve Portfolio (A=%.0f%% / B=%.0f%%) ===" % (a.weight_a * 100, a.weight_b * 100))
        print("Overlap     : %s .. %s (%d sessions) | Daily Correlation: %+.3f" % (
            res["date_range"][0], res["date_range"][1], res["sessions_overlapping"], res["daily_correlation"]))
        print("Net P&L     : INR %s (%+.2f%%) | Avg/session: INR %s" % (
            _fmt_inr(res["net_pnl_inr"], 2, True), res["total_return_pct"], _fmt_inr(res["avg_daily_net_inr"], 2, True)))
        print("Risk Metrics: Sharpe=%.2f | MaxDD=%.2f%% | Calmar=%.2f | AnnRet=%+.1f%%" % (
            res["sharpe"], res["max_drawdown_pct"], res["calmar"], res["annualized_return_pct"]))
    return 0


def build_parser():
    ap = argparse.ArgumentParser(description="Sleeve B: NSE Stocks-in-Play 5-Minute ORB Simulator.")
    sub = ap.add_subparsers(dest="cmd")

    p = sub.add_parser("fetch", help="download 60d 5m Yahoo .NS charts for a stock universe")
    p.add_argument("--symbols"); p.add_argument("--universe"); p.add_argument("--limit", type=int, default=80)
    p.add_argument("--pause", type=float, default=PAUSE); p.add_argument("--resume", action="store_true")
    p.add_argument("--out", default=os.path.join("trader", "sim", "sip")); p.add_argument("--json", action="store_true")

    for name, htxt in (("run", "run single multi-position backtest"), ("sweep", "run robustness matrix")):
        p = sub.add_parser(name, help=htxt)
        p.add_argument("--dir", required=True); p.add_argument("--capital", type=float, default=1000000.0)
        p.add_argument("--lookback", type=int, default=14); p.add_argument("--min-price", type=float, default=100.0)
        p.add_argument("--min-adv", type=int, default=300000); p.add_argument("--min-atr-pct", type=float, default=1.2)
        p.add_argument("--max-positions", type=int, default=5); p.add_argument("--risk-pct", type=float, default=0.005)
        p.add_argument("--max-leverage", type=float, default=3.0); p.add_argument("--slippage-bps", type=float, default=5.0)
        p.add_argument("--json", action="store_true")
        if name == "run":
            p.add_argument("--min-rvol", type=float, default=1.5); p.add_argument("--stop-mode", choices=["atr", "or5"], default="atr")
            p.add_argument("--stop-atr-frac", type=float, default=0.20); p.add_argument("--entry-mode", choices=["close", "breakout"], default="close")
            p.add_argument("--entry-until", default="11:30"); p.add_argument("--flat-by", default="15:15")
            p.add_argument("--long-only", action="store_true"); p.add_argument("--target-r", type=float); p.add_argument("--out")

    p = sub.add_parser("combine", help="combine Sleeve A and Sleeve B daily JSON outputs")
    p.add_argument("--a", required=True); p.add_argument("--b", required=True)
    p.add_argument("--weight-a", type=float, default=0.5); p.add_argument("--weight-b", type=float, default=0.5)
    p.add_argument("--capital", type=float, default=1000000.0); p.add_argument("--json", action="store_true")
    return ap


def main(argv=None):
    ap = build_parser()
    a = ap.parse_args(argv)
    if not a.cmd:
        ap.print_help()
        return 2
    try:
        return {"fetch": cmd_fetch, "run": cmd_run, "sweep": cmd_sweep, "combine": cmd_combine}[a.cmd](a)
    except SIPError as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
