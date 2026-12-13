"""Walk-forward IS/OOS validation, regime breakdowns, and Go-Live promotion gates for validate.py."""

import statistics

from lib.nse_common import fmt_inr
from lib.val_csv import ValError

_FACADE = None


def bind_facade(d):
    global _FACADE
    _FACADE = d


def _load_sib(name):
    return _FACADE["_load_sibling"](name)


def _regime_breakdown(day_rows, sessions_ref=None):
    by_period = {}
    for d in day_rows:
        dt = d["date"]
        qtr = "%s-Q%d" % (dt[:4], (int(dt[5:7]) - 1) // 3 + 1)
        by_period.setdefault(qtr, []).append(d["net_pnl_inr"])
    quarters = [{
        "period": q, "sessions": len(by_period[q]), "net_pnl_inr": round(sum(by_period[q]), 2),
        "win_days_pct": round(100.0 * sum(1 for x in by_period[q] if x > 0) / len(by_period[q]), 1),
    } for q in sorted(by_period)]

    vol_split = {}
    if sessions_ref:
        rng_map = {}
        for s in sessions_ref:
            hi, lo, op = max(b["h"] for b in s["bars"]), min(b["l"] for b in s["bars"]), s["open"]
            rng_map[s["date"]] = ((hi - lo) / op * 100.0) if op > 0 else 0.0
        vals = [rng_map[d["date"]] for d in day_rows if d["date"] in rng_map]
        if len(vals) >= 4:
            med = statistics.median(vals)
            hi_v = [d["net_pnl_inr"] for d in day_rows if rng_map.get(d["date"], 0.0) >= med]
            lo_v = [d["net_pnl_inr"] for d in day_rows if rng_map.get(d["date"], 0.0) < med]
            vol_split = {"median_intraday_range_pct": round(med, 2), "high_vol_days": len(hi_v),
                         "high_vol_net_inr": round(sum(hi_v), 2), "low_vol_days": len(lo_v),
                         "low_vol_net_inr": round(sum(lo_v), 2)}
    return {"quarters": quarters, "volatility_regimes": vol_split}


def evaluate_promotion_gates(oos_summary, min_oos_sessions=60, min_oos_trades=40,
                             min_sharpe=1.2, min_pf=1.3, max_dd=15.0):
    """Apply hard Go-Live Promotion Gates strictly to untouched Out-of-Sample metrics."""
    n_sess = int(oos_summary.get("sessions_tested", oos_summary.get("sessions_overlapping", 0)))
    n_tr, pf = oos_summary.get("trades_count"), oos_summary.get("profit_factor")
    sharpe, dd = float(oos_summary.get("sharpe", 0.0)), float(oos_summary.get("max_drawdown_pct", 100.0))
    h1, h2 = oos_summary.get("half1_net_inr"), oos_summary.get("half2_net_inr")
    if h1 is None or h2 is None:
        days = oos_summary.get("days") or []
        mid = len(days) // 2
        h1 = round(sum(d["net_pnl_inr"] for d in days[:mid]), 2)
        h2 = round(sum(d["net_pnl_inr"] for d in days[mid:]), 2)

    checks = [
        {"gate": "oos_sessions", "required": ">= %d" % min_oos_sessions, "actual": n_sess, "passed": n_sess >= min_oos_sessions, "sample_gate": True},
        {"gate": "oos_sharpe", "required": ">= %.2f" % min_sharpe, "actual": sharpe, "passed": sharpe >= min_sharpe, "sample_gate": False},
        {"gate": "oos_max_dd_pct", "required": "<= %.1f%%" % max_dd, "actual": dd, "passed": dd <= max_dd, "sample_gate": False},
        {"gate": "oos_both_halves_positive", "required": "H1 > 0 and H2 > 0", "actual": "H1=%+.0f, H2=%+.0f" % (h1, h2),
         "passed": (h1 > 0 and h2 > 0), "sample_gate": False},
    ]
    if n_tr is not None:
        checks.insert(1, {"gate": "oos_trades", "required": ">= %d" % min_oos_trades, "actual": int(n_tr), "passed": int(n_tr) >= min_oos_trades, "sample_gate": True})
    if pf is not None:
        checks.append({"gate": "oos_profit_factor", "required": ">= %.2f" % min_pf, "actual": float(pf), "passed": float(pf) >= min_pf, "sample_gate": False})

    perf_ok = all(c["passed"] for c in checks if not c["sample_gate"])
    sample_ok = all(c["passed"] for c in checks if c["sample_gate"])
    if perf_ok and sample_ok:
        verdict, reason = "PROMOTE", "All out-of-sample performance, risk, stability, and sample-size gates passed."
    elif perf_ok:
        verdict = "HOLD"
        reason = "Out-of-sample performance/risk gates passed, but sample size is too small; validate on 2-3 years of CSV data before live capital."
    else:
        failed = [c["gate"] for c in checks if not c["passed"] and not c["sample_gate"]]
        verdict, reason = "REJECT", "Failed out-of-sample gate(s): %s." % ", ".join(failed)
    return {"verdict": verdict, "reason": reason, "checks": checks}


def _split_index(dates_list, lookback, train_frac, split_date):
    usable_n = len(dates_list) - lookback
    if usable_n < 10:
        raise ValError("need at least %d sessions for walk-forward (got %d)" % (lookback + 10, len(dates_list)))
    if split_date:
        idx = next((i for i, d in enumerate(dates_list) if d >= split_date), None)
        if idx is None or idx <= lookback + 2 or idx >= len(dates_list) - 2:
            raise ValError("--split-date %s does not split sessions cleanly" % split_date)
        return idx
    return min(lookback + max(5, int(round(usable_n * float(train_frac)))), len(dates_list) - 4)


def _filter_universe_dates(universe, allowed_dates):
    allow = set(allowed_dates)
    return {sym: sub for sym, smap in universe.items()
            for sub in ({d: s for d, s in smap.items() if d in allow},) if sub}


def run_walkforward_sleeve_a(sessions, symbol, lookback=14, train_frac=0.65, split_date=None,
                             folds=3, min_oos_sessions=60, min_oos_trades=40, **bt_kwargs):
    im = _load_sib("index_momentum")
    split_idx = _split_index([s["date"] for s in sessions], lookback, train_frac, split_date)
    is_res = im.run_backtest(sessions[:split_idx], symbol=symbol, lookback=lookback, **bt_kwargs)
    oos_res = im.run_backtest(sessions[max(0, split_idx - lookback):], symbol=symbol, lookback=lookback, **bt_kwargs)

    fold_results, usable_n = [], len(sessions) - lookback
    if folds and folds >= 2 and usable_n >= folds * 4:
        step = usable_n // folds
        for f in range(folds):
            fs = lookback + f * step
            fe = len(sessions) if f == folds - 1 else (lookback + (f + 1) * step)
            fr = im.run_backtest(sessions[max(0, fs - lookback):fe], symbol=symbol, lookback=lookback, **bt_kwargs)
            fold_results.append({"fold": f + 1, "date_range": fr["date_range"], "sessions": fr["sessions_tested"],
                                 "trades": fr["trades_count"], "net_pnl_inr": fr["net_pnl_inr"],
                                 "sharpe": fr["sharpe"], "max_drawdown_pct": fr["max_drawdown_pct"],
                                 "profit_factor": fr["profit_factor"]})
    return {
        "schema": "day-trader-walkforward/v1", "sleeve": "A", "symbol": symbol,
        "total_sessions": len(sessions), "split_date": sessions[split_idx]["date"],
        "in_sample": {k: v for k, v in is_res.items() if k not in ("trades", "days")},
        "out_of_sample": {k: v for k, v in oos_res.items() if k not in ("trades", "days")},
        "rolling_folds": fold_results,
        "oos_regimes": _regime_breakdown(oos_res["days"], sessions_ref=sessions[split_idx:]),
        "gates": evaluate_promotion_gates(oos_res, min_oos_sessions=min_oos_sessions, min_oos_trades=min_oos_trades),
    }


def run_walkforward_sleeve_b(universe, lookback=14, train_frac=0.65, split_date=None,
                             folds=3, min_oos_sessions=60, min_oos_trades=40, **bt_kwargs):
    sip = _load_sib("stocks_in_play")
    dc = {}
    for smap in universe.values():
        for d in smap:
            dc[d] = dc.get(d, 0) + 1
    all_dates = sorted(d for d, cnt in dc.items() if cnt >= max(1, len(universe) // 4))
    split_idx = _split_index(all_dates, lookback, train_frac, split_date)
    is_res = sip.run_backtest(_filter_universe_dates(universe, all_dates[:split_idx]), lookback=lookback, **bt_kwargs)
    oos_res = sip.run_backtest(_filter_universe_dates(universe, all_dates[max(0, split_idx - lookback):]), lookback=lookback, **bt_kwargs)

    fold_results, usable_n = [], len(all_dates) - lookback
    if folds and folds >= 2 and usable_n >= folds * 4:
        step = usable_n // folds
        for f in range(folds):
            fs = lookback + f * step
            fe = len(all_dates) if f == folds - 1 else (lookback + (f + 1) * step)
            fr = sip.run_backtest(_filter_universe_dates(universe, all_dates[max(0, fs - lookback):fe]), lookback=lookback, **bt_kwargs)
            fold_results.append({"fold": f + 1, "date_range": fr["date_range"], "sessions": fr["sessions_tested"],
                                 "trades": fr["trades_count"], "net_pnl_inr": fr["net_pnl_inr"],
                                 "sharpe": fr["sharpe"], "max_drawdown_pct": fr["max_drawdown_pct"],
                                 "profit_factor": fr["profit_factor"]})
    return {
        "schema": "day-trader-walkforward/v1", "sleeve": "B", "symbol": "%d-stock universe" % len(universe),
        "total_sessions": len(all_dates), "split_date": all_dates[split_idx],
        "in_sample": {k: v for k, v in is_res.items() if k not in ("trades", "days")},
        "out_of_sample": {k: v for k, v in oos_res.items() if k not in ("trades", "days")},
        "rolling_folds": fold_results, "oos_regimes": _regime_breakdown(oos_res["days"]),
        "gates": evaluate_promotion_gates(oos_res, min_oos_sessions=min_oos_sessions, min_oos_trades=min_oos_trades),
    }


def run_walkforward_combined(sessions_a, sym_a, universe_b, capital=1000000.0, lookback=14,
                             train_frac=0.65, split_date=None, weight_a=0.65, weight_b=0.35,
                             min_oos_sessions=60, a_kwargs=None, b_kwargs=None):
    im, sip = _load_sib("index_momentum"), _load_sib("stocks_in_play")
    a_kw, b_kw = dict(a_kwargs or {}), dict(b_kwargs or {})
    dates_a = {s["date"] for s in sessions_a}
    dc_b = {}
    for smap in universe_b.values():
        for d in smap:
            dc_b[d] = dc_b.get(d, 0) + 1
    common = sorted(dates_a & {d for d, cnt in dc_b.items() if cnt >= max(1, len(universe_b) // 4)})
    split_idx = _split_index(common, lookback, train_frac, split_date)
    split_d = common[split_idx]
    a_oos_start = max(0, next((i for i, s in enumerate(sessions_a) if s["date"] >= split_d), 0) - lookback)

    comb_is = sip.combine_sleeves(
        im.run_backtest([s for s in sessions_a if s["date"] < split_d], symbol=sym_a, capital=capital, lookback=lookback, **a_kw),
        sip.run_backtest(_filter_universe_dates(universe_b, common[:split_idx]), capital=capital, lookback=lookback, **b_kw),
        weight_a=weight_a, weight_b=weight_b, capital=capital)
    comb_oos = sip.combine_sleeves(
        im.run_backtest(sessions_a[a_oos_start:], symbol=sym_a, capital=capital, lookback=lookback, **a_kw),
        sip.run_backtest(_filter_universe_dates(universe_b, common[max(0, split_idx - lookback):]), capital=capital, lookback=lookback, **b_kw),
        weight_a=weight_a, weight_b=weight_b, capital=capital)
    return {
        "schema": "day-trader-walkforward/v1",
        "sleeve": "COMBINED (%.0f%% A / %.0f%% B)" % (weight_a * 100, weight_b * 100),
        "symbol": "%s + %d-stock SIP" % (sym_a, len(universe_b)),
        "total_sessions": len(common), "split_date": split_d,
        "in_sample": {k: v for k, v in comb_is.items() if k != "days"},
        "out_of_sample": {k: v for k, v in comb_oos.items() if k != "days"},
        "rolling_folds": [], "oos_regimes": _regime_breakdown(comb_oos["days"]),
        "gates": evaluate_promotion_gates(comb_oos, min_oos_sessions=min_oos_sessions),
    }


def format_walkforward_md(doc):
    is_s, oos, g = doc["in_sample"], doc["out_of_sample"], doc["gates"]
    lines = [
        "# Phase 3 Walk-Forward Validation Report (Sleeve %s: %s)" % (doc["sleeve"], doc["symbol"]), "",
        "- **Verdict**: **`%s`** - %s" % (g["verdict"], g["reason"]),
        "- **Total Sessions**: %d | **OOS Split Date**: `%s`" % (doc["total_sessions"], doc["split_date"]), "",
        "## In-Sample vs Untouched Out-of-Sample", "",
        "| Window | Range | Sessions | Net P&L (INR) | Avg/Day (INR) | Sharpe | Max DD | Calmar |",
        "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for label, s in (("In-Sample (Train)", is_s), ("Out-of-Sample (Test)", oos)):
        dr = "%s .. %s" % (s["date_range"][0], s["date_range"][1]) if s.get("date_range") else "n/a"
        lines.append("| %s | %s | %d | %s | %s | %.2f | %.2f%% | %.2f |" % (
            label, dr, s.get("sessions_tested", s.get("sessions_overlapping", 0)),
            fmt_inr(s["net_pnl_inr"], 0, True), fmt_inr(s["avg_daily_net_inr"], 0, True),
            s["sharpe"], s["max_drawdown_pct"], s["calmar"]))
    lines.extend(["", "## Hard Go-Live Promotion Gates (Evaluated on OOS Only)", "",
                  "| Gate | Required | Actual | Status |", "| --- | --- | --- | --- |"])
    for c in g["checks"]:
        lines.append("| `%s` | %s | %s | **%s** |" % (c["gate"], c["required"], c["actual"], "PASS" if c["passed"] else "FAIL"))
    if doc.get("rolling_folds"):
        lines.extend(["", "## Rolling Walk-Forward Folds", "",
                      "| Fold | Range | Sessions | Trades | Net P&L (INR) | Sharpe | Max DD | PF |",
                      "| ---: | --- | ---: | ---: | ---: | ---: | ---: | ---: |"])
        for f in doc["rolling_folds"]:
            dr = "%s .. %s" % (f["date_range"][0], f["date_range"][1]) if f.get("date_range") else "n/a"
            lines.append("| %d | %s | %d | %d | %s | %.2f | %.2f%% | %.2f |" % (
                f["fold"], dr, f["sessions"], f["trades"], fmt_inr(f["net_pnl_inr"], 0, True),
                f["sharpe"], f["max_drawdown_pct"], f["profit_factor"]))
    reg = doc.get("oos_regimes") or {}
    if reg.get("quarters"):
        lines.extend(["", "## OOS Quarterly Breakdown", "",
                      "| Quarter | Sessions | Net P&L (INR) | Green Days % |", "| --- | ---: | ---: | ---: |"])
        for q in reg["quarters"]:
            lines.append("| %s | %d | %s | %.1f%% |" % (q["period"], q["sessions"], fmt_inr(q["net_pnl_inr"], 0, True), q["win_days_pct"]))
    vs = reg.get("volatility_regimes") or {}
    if vs:
        lines.extend(["", "- **OOS Volatility Split** (median daily range %.2f%%): High-Vol (%d days) = INR %s | Low-Vol (%d days) = INR %s" % (
            vs["median_intraday_range_pct"], vs["high_vol_days"], fmt_inr(vs["high_vol_net_inr"], 0, True),
            vs["low_vol_days"], fmt_inr(vs["low_vol_net_inr"], 0, True))])
    lines.extend(["", "Education and research tooling, not financial advice."])
    return "\n".join(lines) + "\n"
