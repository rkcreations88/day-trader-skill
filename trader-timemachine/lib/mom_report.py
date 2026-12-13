"""Metrics, yearly reporting, sweep matrix, and today allocation formatting for momentum_core."""

import collections
import math
import statistics

from lib.mom_config import pick, read_portfolio_symbols, resolve_mode_defaults
from lib.nse_common import fmt_inr


def metrics_for_slice(rows):
    """Compute CAGR, Sharpe, Sortino, MaxDD, Calmar for a slice of day_rows."""
    if len(rows) < 2:
        return {"sessions": len(rows), "cagr_pct": 0.0, "sharpe": 0.0, "sortino": 0.0,
                "max_drawdown_pct": 0.0, "calmar": 0.0, "net_pnl_inr": 0.0, "total_return_pct": 0.0}
    start_e, end_e, n = rows[0]["equity_inr"], rows[-1]["equity_inr"], len(rows) - 1
    rets = [rows[k]["equity_inr"] / rows[k - 1]["equity_inr"] - 1.0 for k in range(1, len(rows))]
    mean_r = sum(rets) / len(rets)
    sd_r = statistics.stdev(rets) if len(rets) >= 2 else 0.0
    sharpe = (mean_r / sd_r) * math.sqrt(248.0) if sd_r > 1e-12 else 0.0
    down = [r for r in rets if r < 0]
    ds = math.sqrt(sum(r * r for r in down) / len(rets)) if down else 0.0
    sortino = (mean_r / ds) * math.sqrt(248.0) if ds > 1e-12 else 0.0
    peak, mdd = start_e, 0.0
    for r in rows:
        e = r["equity_inr"]
        if e > peak:
            peak = e
        dd = (peak - e) / peak * 100.0 if peak > 0 else 0.0
        if dd > mdd:
            mdd = dd
    cagr = ((end_e / start_e) ** (248.0 / max(1, n)) - 1.0) * 100.0 if (start_e > 0 and end_e > 0) else -100.0
    calmar = (cagr / mdd) if mdd > 0.01 else 0.0
    return {
        "date_range": [rows[0]["date"], rows[-1]["date"]], "sessions": len(rows),
        "net_pnl_inr": round(end_e - start_e, 2),
        "total_return_pct": round((end_e / start_e - 1.0) * 100.0, 2) if start_e > 0 else 0.0,
        "cagr_pct": round(cagr, 2), "sharpe": round(sharpe, 2), "sortino": round(sortino, 2),
        "max_drawdown_pct": round(mdd, 2), "calmar": round(calmar, 2),
    }


def summarize_backtest(n_syms, init_cap, day_rows, max_dd, tot_charges, tot_slip, tot_turnover,
                       tot_trades, reb_cnt, bear_days, params):
    full = metrics_for_slice(day_rows)
    n_days = len(day_rows)
    years = n_days / 248.0
    final_eq = day_rows[-1]["equity_inr"]
    avg_eq = sum(d["equity_inr"] for d in day_rows) / n_days
    ann_turnover = round((tot_turnover / max(1.0, avg_eq)) / max(0.1, years), 2)
    avg_exp = round(sum(d["equity_exposure_pct"] for d in day_rows) / n_days, 1)

    b_rows = [{"date": d["date"], "equity_inr": d["bench_c"]} for d in day_rows if d.get("bench_c")]
    bench_m = metrics_for_slice(b_rows) if len(b_rows) >= 2 else None

    by_yr = collections.OrderedDict()
    for d in day_rows:
        by_yr.setdefault(d["date"][:4], []).append(d)
    yearly, prev_e, prev_b = [], float(init_cap), day_rows[0].get("bench_c")
    for yr, arr in by_yr.items():
        end_e, end_b = arr[-1]["equity_inr"], arr[-1].get("bench_c")
        ret_y = (end_e / prev_e - 1.0) * 100.0 if prev_e > 0 else 0.0
        bret = ((end_b / prev_b - 1.0) * 100.0) if (prev_b and end_b) else None
        peak_y, mdd_y = prev_e, 0.0
        for row in arr:
            if row["equity_inr"] > peak_y:
                peak_y = row["equity_inr"]
            dd_y = (peak_y - row["equity_inr"]) / peak_y * 100.0 if peak_y > 0 else 0.0
            if dd_y > mdd_y:
                mdd_y = dd_y
        yearly.append({
            "year": yr, "sessions": len(arr), "return_pct": round(ret_y, 2),
            "net_pnl_inr": round(end_e - prev_e, 2), "max_dd_pct": round(mdd_y, 2),
            "bench_return_pct": round(bret, 2) if bret is not None else None,
            "bear_days": sum(1 for r in arr if r["bear_regime"]),
        })
        prev_e = end_e
        if end_b:
            prev_b = end_b

    split_i = next((i for i, r in enumerate(day_rows) if r["date"] >= "2022-01-01"), n_days // 2)
    if split_i < 20 or split_i > n_days - 20:
        split_i = n_days // 2
    haircut_pct = float(params.get("survivorship_haircut_pct", 5.0))
    return {
        "schema": "day-trader-momentum-core/v1", "mode": params.get("mode", "core150"),
        "universe_size": n_syms, "params": params, "date_range": full["date_range"],
        "sessions": n_days, "years": round(years, 2),
        "initial_capital_inr": round(init_cap, 2), "final_equity_inr": final_eq,
        "net_pnl_inr": round(final_eq - init_cap, 2),
        "avg_daily_net_inr": round((final_eq - init_cap) / n_days, 2),
        "total_return_pct": round((final_eq / init_cap - 1.0) * 100.0, 2),
        "cagr_pct": full["cagr_pct"],
        "survivorship_adjusted_cagr_pct": round(full["cagr_pct"] - haircut_pct, 2),
        "sharpe": full["sharpe"], "sortino": full["sortino"],
        "max_drawdown_pct": round(max_dd, 2), "calmar": full["calmar"],
        "avg_equity_exposure_pct": avg_exp, "bear_regime_days": bear_days,
        "rebalances": reb_cnt, "trades_count": tot_trades, "annual_turnover_x": ann_turnover,
        "charges_inr": round(tot_charges, 2), "slippage_inr": round(tot_slip, 2),
        "benchmark_nsei": bench_m, "in_sample": metrics_for_slice(day_rows[:split_i]),
        "out_of_sample": metrics_for_slice(day_rows[split_i:]),
        "yearly": yearly, "days": day_rows,
    }


def format_report_text(res):
    p = res["params"]
    b, is_m, oos_m = res.get("benchmark_nsei") or {}, res["in_sample"], res["out_of_sample"]
    haircut_pct = float(p.get("survivorship_haircut_pct", 5.0))
    mode_tag = str(res.get("mode") or p.get("mode") or "core150").upper()
    lines = [
        "=== Core Sleeve [%s]: 10-Year NSE Cross-Sectional Momentum (CNC, INR 0 Brokerage) ===" % mode_tag,
        "Window     : %s .. %s (%d sessions / %.1f yrs | %d stocks)" % (
            res["date_range"][0], res["date_range"][1], res["sessions"], res["years"], res["universe_size"]),
        "Config     : top=%d (keep=%d) | reb=%dd | %s | %s | stockSMA=%d | regimeSMA=%d (bear=%.0f%%) | ADV>=%.0fCr | cash=%.1f%% | slip=%.0fbps" % (
            p["top_n"], p["keep_rank"], p["rebalance_days"], p["score_mode"], p["weighting"],
            p["stock_sma"], p["regime_sma"], p["bear_exposure"] * 100,
            float(p.get("min_adv_cr", 5.0)), p["cash_yield_pct"], p["slippage_bps"]),
        "Equity     : INR %s -> INR %s (Net INR %s, %+.1f%%)" % (
            fmt_inr(res["initial_capital_inr"], 0), fmt_inr(res["final_equity_inr"], 0),
            fmt_inr(res["net_pnl_inr"], 0, True), res["total_return_pct"]),
        "Returns    : CAGR=%+.2f%% (Survivorship-adjusted -%.0f%% haircut: %+.2f%%) | Avg/session: INR %s" % (
            res["cagr_pct"], haircut_pct, res["survivorship_adjusted_cagr_pct"], fmt_inr(res["avg_daily_net_inr"], 0, True)),
        "Risk       : Sharpe=%.2f | Sortino=%.2f | MaxDD=%.2f%% | Calmar=%.2f | AvgExposure=%.1f%% | BearDays=%d" % (
            res["sharpe"], res["sortino"], res["max_drawdown_pct"], res["calmar"],
            res["avg_equity_exposure_pct"], res["bear_regime_days"]),
        "Costs      : Trades=%d (%d rebalances, %.1fx/yr turnover) | CNC Charges=INR %s | Slippage=INR %s" % (
            res["trades_count"], res["rebalances"], res["annual_turnover_x"],
            fmt_inr(res["charges_inr"], 0), fmt_inr(res["slippage_inr"], 0)),
    ]
    if b:
        lines.append("Benchmark  : ^NSEI Buy & Hold -> CAGR=%+.2f%% | Sharpe=%.2f | MaxDD=%.2f%% | Calmar=%.2f" % (
            b["cagr_pct"], b["sharpe"], b["max_drawdown_pct"], b["calmar"]))
    lines.append("IS vs OOS  : IS (%s..%s): CAGR=%+.1f%% Sh=%.2f DD=%.1f%% | OOS (%s..%s): CAGR=%+.1f%% Sh=%.2f DD=%.1f%%" % (
        is_m["date_range"][0][:4], is_m["date_range"][1][:4], is_m["cagr_pct"], is_m["sharpe"], is_m["max_drawdown_pct"],
        oos_m["date_range"][0][:4], oos_m["date_range"][1][:4], oos_m["cagr_pct"], oos_m["sharpe"], oos_m["max_drawdown_pct"]))
    lines.extend(["", "Year | Sessions | Strategy % |  Net P&L (INR) | Max DD |  ^NSEI % | Bear Days",
                  "-----+----------+------------+----------------+--------+----------+----------"])
    for y in res["yearly"]:
        bs = ("%+7.1f%%" % y["bench_return_pct"]) if y["bench_return_pct"] is not None else "    n/a"
        lines.append("%s | %8d | %+9.1f%% | %14s | %5.1f%% | %s | %9d" % (
            y["year"], y["sessions"], y["return_pct"], fmt_inr(y["net_pnl_inr"], 0, True),
            y["max_dd_pct"], bs, y["bear_days"]))
    return "\n".join(lines)


def sweep_configs(mode_key):
    if mode_key == "nifty500":
        return [
            ("Top 20 | inv-vol | 200DMA->cash | 21d", dict(top_n=20, keep_rank=35, weighting="inv-vol", regime_sma=200, bear_exposure=0.0, rebalance_days=21)),
            ("Top 20 | inv-vol | VolTgt 15%   | 21d", dict(top_n=20, keep_rank=35, weighting="inv-vol", regime_sma=200, bear_exposure=0.0, rebalance_days=21, target_vol=0.15)),
            ("Top 20 | inv-vol | 200DMA->half | 21d", dict(top_n=20, keep_rank=35, weighting="inv-vol", regime_sma=200, bear_exposure=0.5, rebalance_days=21)),
            ("Top 20 | equal   | 200DMA->cash | 21d", dict(top_n=20, keep_rank=35, weighting="equal", regime_sma=200, bear_exposure=0.0, rebalance_days=21)),
            ("Top 20 | inv-vol | NO regime    | 21d", dict(top_n=20, keep_rank=35, weighting="inv-vol", regime_sma=0, bear_exposure=1.0, rebalance_days=21)),
            ("Top 15 | inv-vol | 200DMA->cash | 21d", dict(top_n=15, keep_rank=25, weighting="inv-vol", regime_sma=200, bear_exposure=0.0, rebalance_days=21)),
            ("Top 15 | inv-vol | VolTgt 15%   | 21d", dict(top_n=15, keep_rank=25, weighting="inv-vol", regime_sma=200, bear_exposure=0.0, rebalance_days=21, target_vol=0.15)),
            ("Top 25 | inv-vol | 200DMA->cash | 21d", dict(top_n=25, keep_rank=40, weighting="inv-vol", regime_sma=200, bear_exposure=0.0, rebalance_days=21)),
            ("Top 30 | inv-vol | 200DMA->cash | 21d", dict(top_n=30, keep_rank=45, weighting="inv-vol", regime_sma=200, bear_exposure=0.0, rebalance_days=21)),
        ]
    return [
        ("Top 15 | inv-vol | 200DMA->cash | 21d", dict(top_n=15, keep_rank=25, weighting="inv-vol", regime_sma=200, bear_exposure=0.0, rebalance_days=21)),
        ("Top 15 | inv-vol | 200DMA->half | 21d", dict(top_n=15, keep_rank=25, weighting="inv-vol", regime_sma=200, bear_exposure=0.5, rebalance_days=21)),
        ("Top 15 | equal   | 200DMA->cash | 21d", dict(top_n=15, keep_rank=25, weighting="equal", regime_sma=200, bear_exposure=0.0, rebalance_days=21)),
        ("Top 15 | inv-vol | NO regime    | 21d", dict(top_n=15, keep_rank=25, weighting="inv-vol", regime_sma=0, bear_exposure=1.0, rebalance_days=21)),
        ("Top 10 | inv-vol | 200DMA->cash | 21d", dict(top_n=10, keep_rank=18, weighting="inv-vol", regime_sma=200, bear_exposure=0.0, rebalance_days=21)),
        ("Top 20 | inv-vol | 200DMA->cash | 21d", dict(top_n=20, keep_rank=30, weighting="inv-vol", regime_sma=200, bear_exposure=0.0, rebalance_days=21)),
        ("Top 15 | inv-vol | 200DMA->cash | 10d", dict(top_n=15, keep_rank=25, weighting="inv-vol", regime_sma=200, bear_exposure=0.0, rebalance_days=10)),
        ("Top 15 | inv-vol | VolTgt 15%   | 21d", dict(top_n=15, keep_rank=25, weighting="inv-vol", regime_sma=200, bear_exposure=0.0, rebalance_days=21, target_vol=0.15)),
    ]


def build_today_doc(stocks, bench, prepare_fn, score_fn, regime_fn, a):
    mode_key, mcfg = resolve_mode_defaults(a.mode)
    top_n, keep_rank = pick(a.top_n, mcfg["top_n"]), pick(a.keep_rank, mcfg["keep_rank"])
    min_adv, max_vol = pick(a.min_adv_cr, mcfg["min_adv_cr"]), pick(a.max_ann_vol, mcfg["max_ann_vol"])
    held = read_portfolio_symbols(getattr(a, "portfolio", None))
    dates, bench_c, mat = prepare_fn(stocks, bench)
    idx = len(dates) - 1
    in_bear, nifty_px, b_sma = regime_fn(bench_c, idx, regime_sma=a.regime_sma, band_pct=0.0)
    ranked = score_fn(idx, mat, stock_sma=a.stock_sma, min_price=a.min_price,
                      min_adv_cr=min_adv, max_ann_vol=max_vol)
    rank_idx = {r["symbol"]: rk + 1 for rk, r in enumerate(ranked)}
    by_sym = {r["symbol"]: r for r in ranked}
    exposure = float(a.bear_exposure) if in_bear else 1.0
    chosen = []
    if exposure > 0.01:
        for sym in sorted(held, key=lambda s: rank_idx.get(s, 99999)):
            if sym in rank_idx and rank_idx[sym] <= int(keep_rank) and len(chosen) < int(top_n):
                chosen.append((by_sym[sym], "KEEP", rank_idx[sym]))
        cset = {r["symbol"] for r, _, _ in chosen}
        for r in ranked:
            if len(chosen) >= int(top_n):
                break
            if r["symbol"] not in cset:
                chosen.append((r, "NEW", rank_idx[r["symbol"]]))
                cset.add(r["symbol"])
    exits = [sym for sym in held if sym not in {r["symbol"] for r, _, _ in chosen}]
    raw_w = [1.0 for _ in chosen] if a.weighting == "equal" else [1.0 / max(10.0, r["ann_vol_pct"]) for r, _, _ in chosen]
    sw = sum(raw_w) or 1.0
    allocs, used = [], 0.0
    for (r, status, rk), w in zip(chosen, raw_w):
        wt = min(0.12, exposure * (w / sw))
        sh = int((a.capital * wt) // r["price"]) if r["price"] > 0 else 0
        actual = round(sh * r["price"], 2)
        used += actual
        allocs.append(dict(r, rank=rk, status=status, weight_pct=round(wt * 100.0, 2), shares=sh, amount_inr=actual))
    return {
        "mode": mode_key, "universe_size": len(stocks), "weighting": a.weighting, "keep_rank": keep_rank,
        "as_of": dates[idx], "regime": "BEAR (Nifty < 200-DMA)" if in_bear else "BULL (Nifty >= 200-DMA)",
        "nifty_close": round(nifty_px, 2) if nifty_px else None,
        "nifty_200dma": round(b_sma, 2) if b_sma else None,
        "capital_inr": a.capital, "equity_allocated_inr": round(used, 2),
        "liquidbees_cash_inr": round(max(0.0, a.capital - used), 2), "exits": exits, "picks": allocs,
    }


def format_today_text(doc):
    lines = [
        "NSE Momentum Core [%s | %d stocks | %s] as of %s | Regime: %s (Nifty %s vs 200-DMA %s)" % (
            doc["mode"].upper(), doc["universe_size"], doc["weighting"], doc["as_of"],
            doc["regime"], doc["nifty_close"], doc["nifty_200dma"]),
        "Capital: INR %s | Equity: INR %s | LiquidBees Cash: INR %s" % (
            fmt_inr(doc["capital_inr"], 0), fmt_inr(doc["equity_allocated_inr"], 0),
            fmt_inr(doc["liquidbees_cash_inr"], 0)),
    ]
    if doc["exits"]:
        lines.append("Exits (dropped out of keep_rank=%d / filters): %s" % (doc["keep_rank"], ", ".join(doc["exits"])))
    lines.append("%-4s | %-12s | %-4s | %6s | %7s | %7s | %6s | %8s | %5s | %10s" % (
        "Rk", "Symbol", "Act", "Score", "6mRet%", "3mRet%", "Vol%", "Price", "Qty", "Amount INR"))
    lines.append("-" * 96)
    for p in doc["picks"]:
        lines.append("%4d | %-12s | %-4s | %6.2f | %+6.1f%% | %+6.1f%% | %5.1f%% | %8.2f | %5d | %10s" % (
            p["rank"], p["symbol"], p["status"], p["score"], p["ret_long_pct"], p["ret_short_pct"],
            p["ann_vol_pct"], p["price"], p["shares"], fmt_inr(p["amount_inr"], 0)))
    return "\n".join(lines)
