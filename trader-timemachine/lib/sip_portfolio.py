"""Metrics, Sleeve A+B portfolio combiner, and summary formatting for stocks_in_play."""

import math
import statistics

from lib.nse_common import fmt_inr
from lib.sip_data import SIPError


def summarize(n_syms, init_cap, final_eq, max_dd_pct, trades, day_rows, total_cands, params):
    n_days = len(day_rows)
    net_pnl = round(final_eq - init_cap, 2)
    rets = [d["return_pct"] / 100.0 for d in day_rows]
    if len(rets) >= 2:
        mean_r, sd_r = sum(rets) / len(rets), statistics.stdev(rets)
        sharpe = round((mean_r / sd_r) * math.sqrt(248.0), 2) if sd_r > 1e-12 else 0.0
        down = [r for r in rets if r < 0]
        ds_sd = math.sqrt(sum(r * r for r in down) / len(rets)) if down else 0.0
        sortino = round((mean_r / ds_sd) * math.sqrt(248.0), 2) if ds_sd > 1e-12 else 0.0
    else:
        sharpe = sortino = 0.0
    ann_ret = round(((final_eq / init_cap) ** (248.0 / max(1, n_days)) - 1.0) * 100.0, 2) if final_eq > 0 else -100.0
    wins = [t["net_pnl_inr"] for t in trades if t["net_pnl_inr"] > 0]
    losses = [-t["net_pnl_inr"] for t in trades if t["net_pnl_inr"] <= 0]
    longs = [t for t in trades if t["side"] == "LONG"]
    shorts = [t for t in trades if t["side"] == "SHORT"]
    mid = n_days // 2
    return {
        "schema": "day-trader-stocks-in-play/v1", "universe_size": n_syms, "params": params,
        "sessions_tested": n_days, "date_range": [day_rows[0]["date"], day_rows[-1]["date"]] if day_rows else [],
        "initial_capital_inr": round(init_cap, 2), "final_equity_inr": round(final_eq, 2),
        "gross_pnl_inr": round(sum(t["gross_pnl_inr"] for t in trades), 2),
        "slippage_inr": round(sum(t["slippage_inr"] for t in trades), 2),
        "charges_inr": round(sum(t["charges_inr"] for t in trades), 2),
        "net_pnl_inr": net_pnl,
        "total_return_pct": round((final_eq / init_cap - 1.0) * 100.0, 2) if init_cap > 0 else 0.0,
        "annualized_return_pct": ann_ret, "avg_daily_net_inr": round(net_pnl / n_days, 2) if n_days else 0.0,
        "sharpe": sharpe, "sortino": sortino, "max_drawdown_pct": round(max_dd_pct, 2),
        "calmar": round(ann_ret / max_dd_pct, 2) if max_dd_pct > 0.01 else 0.0,
        "candidates_selected": total_cands, "trades_count": len(trades),
        "win_rate_pct": round(100.0 * len(wins) / len(trades), 1) if trades else 0.0,
        "profit_factor": round(sum(wins) / sum(losses), 2) if sum(losses) > 0 else (99.0 if wins else 0.0),
        "avg_gross_r": round(sum(t["gross_r"] for t in trades) / len(trades), 3) if trades else 0.0,
        "best_trade_r": round(max((t["gross_r"] for t in trades), default=0.0), 2),
        "long_trades": len(longs), "long_net_inr": round(sum(t["net_pnl_inr"] for t in longs), 2),
        "short_trades": len(shorts), "short_net_inr": round(sum(t["net_pnl_inr"] for t in shorts), 2),
        "half1_net_inr": round(sum(d["net_pnl_inr"] for d in day_rows[:mid]), 2),
        "half2_net_inr": round(sum(d["net_pnl_inr"] for d in day_rows[mid:]), 2),
        "trades": trades, "days": day_rows,
    }


def day_return_frac(row, fallback_capital):
    """Extract true daily fractional return against day-start equity (avoiding double compounding)."""
    pnl = float(row["net_pnl_inr"])
    if row.get("equity_inr") is not None:
        start_eq = float(row["equity_inr"]) - pnl
        if start_eq > 0:
            return pnl / start_eq
    if row.get("return_pct") is not None:
        return float(row["return_pct"]) / 100.0
    return pnl / max(1.0, float(fallback_capital))


def _pearson(xs, ys):
    n = len(xs)
    if n < 2:
        return 0.0
    mx, my = sum(xs) / n, sum(ys) / n
    num = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    dx = math.sqrt(sum((x - mx) ** 2 for x in xs))
    dy = math.sqrt(sum((y - my) ** 2 for y in ys))
    return (num / (dx * dy)) if (dx > 1e-12 and dy > 1e-12) else 0.0


def combine_sleeves(doc_a, doc_b, weight_a=0.5, weight_b=0.5, capital=1000000.0):
    """Combine daily return series of Sleeve A and Sleeve B on overlapping NSE dates."""
    cap_a = float(doc_a.get("initial_capital_inr", 1.0))
    cap_b = float(doc_b.get("initial_capital_inr", 1.0))
    map_a = {d["date"]: day_return_frac(d, cap_a) for d in (doc_a.get("days") or [])}
    map_b = {d["date"]: day_return_frac(d, cap_b) for d in (doc_b.get("days") or [])}
    dates = sorted(set(map_a) & set(map_b))
    if not dates:
        raise SIPError("no overlapping dates between Sleeve A and Sleeve B")

    corr = _pearson([map_a[d] for d in dates], [map_b[d] for d in dates])
    eq = peak = float(capital)
    max_dd, comb_rets, comb_days = 0.0, [], []
    for d in dates:
        r_c = float(weight_a) * map_a[d] + float(weight_b) * map_b[d]
        pnl = round(eq * r_c, 2)
        eq = round(eq + pnl, 2)
        peak = max(peak, eq)
        dd = ((peak - eq) / peak * 100.0) if peak > 0 else 0.0
        max_dd = max(max_dd, dd)
        comb_rets.append(r_c)
        comb_days.append({"date": d, "net_pnl_inr": pnl, "equity_inr": eq, "drawdown_pct": round(dd, 2)})

    mean_r = sum(comb_rets) / len(comb_rets)
    sd_r = statistics.stdev(comb_rets) if len(comb_rets) >= 2 else 0.0
    sharpe = round((mean_r / sd_r) * math.sqrt(248.0), 2) if sd_r > 1e-12 else 0.0
    net_pnl = round(eq - capital, 2)
    ann_ret = round(((eq / capital) ** (248.0 / len(dates)) - 1.0) * 100.0, 2) if eq > 0 else -100.0
    return {
        "schema": "day-trader-combined-portfolio/v1", "sessions_overlapping": len(dates),
        "date_range": [dates[0], dates[-1]], "weights": {"sleeve_a": weight_a, "sleeve_b": weight_b},
        "daily_correlation": round(corr, 3), "initial_capital_inr": round(capital, 2),
        "final_equity_inr": eq, "net_pnl_inr": net_pnl, "avg_daily_net_inr": round(net_pnl / len(dates), 2),
        "total_return_pct": round((eq / capital - 1.0) * 100.0, 2),
        "annualized_return_pct": ann_ret, "sharpe": sharpe,
        "max_drawdown_pct": round(max_dd, 2),
        "calmar": round(ann_ret / max_dd, 2) if max_dd > 0.01 else 0.0, "days": comb_days,
    }


def format_summary_text(res):
    p = res["params"]
    dr = "%s .. %s" % (res["date_range"][0], res["date_range"][1]) if res["date_range"] else "n/a"
    return "\n".join([
        "=== Sleeve B: NSE Stocks-in-Play 5m ORB (%d stocks) ===" % res["universe_size"],
        "Window      : %s (%d sessions)" % (dr, res["sessions_tested"]),
        "Config      : capital=INR %s | RVOL>=%.1fx | top=%d | stop=%s(%.2f) | entry=%s | %s | slip=%.1fbps" % (
            fmt_inr(res["initial_capital_inr"], 0), p["min_rvol"], p["max_positions"],
            p["stop_mode"], p["stop_atr_frac"], p["entry_mode"],
            "long-only" if p["long_only"] else "long+short", p["slippage_bps"]),
        "Net P&L     : INR %s (%+.2f%%) | Avg/session: INR %s" % (
            fmt_inr(res["net_pnl_inr"], 2, True), res["total_return_pct"], fmt_inr(res["avg_daily_net_inr"], 2, True)),
        "Breakdown   : Gross INR %s | Charges INR %s | Slippage INR %s" % (
            fmt_inr(res["gross_pnl_inr"], 2, True), fmt_inr(res["charges_inr"]), fmt_inr(res["slippage_inr"])),
        "Risk Metrics: Sharpe=%.2f | Sortino=%.2f | MaxDD=%.2f%% | Calmar=%.2f | PF=%.2f | Win=%.1f%% (%d trades, avg %+.2fR, best +%.1fR)" % (
            res["sharpe"], res["sortino"], res["max_drawdown_pct"], res["calmar"],
            res["profit_factor"], res["win_rate_pct"], res["trades_count"],
            res["avg_gross_r"], res["best_trade_r"]),
        "Sides/Split : Long %d (INR %s) | Short %d (INR %s) | H1 INR %s | H2 INR %s" % (
            res["long_trades"], fmt_inr(res["long_net_inr"], 2, True),
            res["short_trades"], fmt_inr(res["short_net_inr"], 2, True),
            fmt_inr(res["half1_net_inr"], 2, True), fmt_inr(res["half2_net_inr"], 2, True)),
    ])
