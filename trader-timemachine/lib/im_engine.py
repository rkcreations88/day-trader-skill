"""Causal Noise Area + intraday VWAP momentum engine and metrics for Sleeve A."""

import math
import statistics

from lib.im_data import IMError
from lib.nse_common import SESSION_SLOTS, fmt_inr, indian_round_trip_charges, parse_hhmm


def compute_causal_sigma(prior_sessions):
    """Return 75-slot mean(abs(Close(s, k) / Open(s) - 1)) strictly over prior completed sessions."""
    n = len(prior_sessions)
    if n == 0:
        return [0.0] * SESSION_SLOTS
    return [
        sum(abs(s["bars"][k]["c"] / s["open"] - 1.0) for s in prior_sessions if s["open"] > 0) / float(n)
        for k in range(SESSION_SLOTS)
    ]


def compute_realized_daily_vol(prior_sessions):
    """Causal realized daily close-to-close return std dev over prior_sessions."""
    rets = [s["close"] / s["prev_close"] - 1.0 for s in prior_sessions if s["prev_close"] and s["prev_close"] > 0]
    return max(0.002, statistics.stdev(rets)) if len(rets) >= 2 else 0.01


def _close_pos(pos, raw_exit_px, end_dt, reason, slip_frac, instrument, equity):
    side, qty = pos["side"], pos["qty"]
    fill_exit = raw_exit_px * (1.0 - slip_frac) if side == "LONG" else raw_exit_px * (1.0 + slip_frac)
    if side == "LONG":
        gross_no_slip = (raw_exit_px - pos["raw_entry_px"]) * qty
        gross_after_slip = (fill_exit - pos["entry_px"]) * qty
    else:
        gross_no_slip = (pos["raw_entry_px"] - raw_exit_px) * qty
        gross_after_slip = (pos["entry_px"] - fill_exit) * qty
    ch = indian_round_trip_charges(pos["entry_px"], fill_exit, qty, side=side, instrument=instrument)
    net_pnl = round(gross_after_slip - ch["total"], 2)
    return {
        "date": pos["date"], "symbol": pos["symbol"], "side": side, "qty": qty,
        "leverage": pos["leverage"], "entered_at": pos["entered_at"], "exited_at": end_dt.strftime("%H:%M"),
        "entry_px": round(pos["entry_px"], 2), "exit_px": round(fill_exit, 2), "reason": reason,
        "gross_pnl_inr": round(gross_no_slip, 2), "slippage_inr": round(gross_no_slip - gross_after_slip, 2),
        "charges_inr": ch["total"], "net_pnl_inr": net_pnl,
    }, round(equity + net_pnl, 2)


def run_backtest(sessions, symbol="INDEX", capital=1000000.0, lookback=14, vm=1.0,
                 checkpoint_min=15, use_vwap=True, long_only=False, target_vol=0.02,
                 max_leverage=3.0, instrument="mis", slippage_bps=3.0, flat_by="15:15",
                 min_slot=3, max_trades_day=2, stop_mode="checkpoint"):
    """Strictly causal Noise Area + VWAP Momentum backtest across ordered NSE sessions."""
    if len(sessions) <= lookback:
        raise IMError("need > %d full sessions (got %d)" % (lookback, len(sessions)))
    if checkpoint_min <= 0 or checkpoint_min % 5 != 0:
        raise IMError("--checkpoint-min must be a positive multiple of 5 (e.g. 5, 15, 30)")
    flat_t = parse_hhmm(flat_by, IMError)
    flat_slot = max(min_slot, min(SESSION_SLOTS - 1, ((flat_t.hour * 60 + flat_t.minute) - (9 * 60 + 15)) // 5 - 1))
    cp_step, slip_frac = checkpoint_min // 5, float(slippage_bps) / 10000.0

    equity = peak_equity = float(capital)
    max_dd_pct, trades, day_rows, vol_days = 0.0, [], [], 0

    for idx in range(lookback, len(sessions)):
        prior, sess = sessions[idx - lookback:idx], sessions[idx]
        sigma = compute_causal_sigma(prior)
        realized_vol = compute_realized_daily_vol(prior)
        lev = max(0.25, min(float(max_leverage), float(target_vol) / realized_vol) if target_vol > 0 else float(max_leverage))
        hi_anchor, lo_anchor = max(sess["open"], sess["prev_close"]), min(sess["open"], sess["prev_close"])

        bars = sess["bars"]
        cum_pv = cum_v = cum_tp = 0.0
        pos, day_trades, day_start_eq = None, 0, equity

        for k in range(flat_slot + 1):
            b = bars[k]
            tp = (b["h"] + b["l"] + b["c"]) / 3.0
            cum_pv += tp * b["v"]; cum_v += b["v"]; cum_tp += tp
            vwap = (cum_pv / cum_v) if cum_v > 0 else (cum_tp / float(k + 1))

            upper, lower = hi_anchor * (1.0 + float(vm) * sigma[k]), lo_anchor * (1.0 - float(vm) * sigma[k])
            trail_long = max(upper, vwap) if use_vwap else upper
            trail_short = min(lower, vwap) if use_vwap else lower

            if k == flat_slot:
                if pos is not None:
                    tr, equity = _close_pos(pos, b["c"], b["end"], "flat_by", slip_frac, instrument, equity)
                    trades.append(tr); pos = None
                break
            if k < min_slot:
                continue
            is_cp = ((k + 1) % cp_step == 0)
            if pos is not None and (stop_mode == "bar" or is_cp):
                if (pos["side"] == "LONG" and b["c"] < trail_long) or (pos["side"] == "SHORT" and b["c"] > trail_short):
                    tr, equity = _close_pos(pos, b["c"], b["end"], "trail", slip_frac, instrument, equity)
                    trades.append(tr); pos = None
            if pos is None and is_cp and day_trades < max_trades_day:
                long_sig = (b["c"] > upper) and (not use_vwap or b["c"] > vwap)
                short_sig = (not long_only) and (b["c"] < lower) and (not use_vwap or b["c"] < vwap)
                if long_sig or short_sig:
                    side, raw_px = ("LONG" if long_sig else "SHORT"), b["c"]
                    fill_px = raw_px * (1.0 + slip_frac) if side == "LONG" else raw_px * (1.0 - slip_frac)
                    qty = int((equity * lev) // fill_px)
                    if qty > 0:
                        pos = {"date": sess["date"], "symbol": symbol, "side": side, "entry_px": round(fill_px, 4),
                               "raw_entry_px": round(raw_px, 4), "qty": qty, "leverage": round(lev, 2),
                               "entered_at": b["end"].strftime("%H:%M"), "entered_slot": k}
                        day_trades += 1

        if cum_v > 0:
            vol_days += 1
        peak_equity = max(peak_equity, equity)
        dd_pct = ((peak_equity - equity) / peak_equity * 100.0) if peak_equity > 0 else 0.0
        max_dd_pct = max(max_dd_pct, dd_pct)
        day_rows.append({
            "date": sess["date"], "trades": day_trades, "net_pnl_inr": round(equity - day_start_eq, 2),
            "return_pct": round(((equity / day_start_eq - 1.0) if day_start_eq > 0 else 0.0) * 100.0, 3),
            "equity_inr": round(equity, 2), "drawdown_pct": round(dd_pct, 2), "leverage_cap": round(lev, 2),
        })

    return summarize(symbol, capital, equity, max_dd_pct, trades, day_rows, vol_days, {
        "lookback": lookback, "vm": vm, "checkpoint_min": checkpoint_min, "use_vwap": use_vwap,
        "long_only": long_only, "target_vol": target_vol, "max_leverage": max_leverage,
        "instrument": instrument, "slippage_bps": slippage_bps, "flat_by": flat_by,
        "max_trades_day": max_trades_day,
    })


def summarize(symbol, initial_cap, final_eq, max_dd_pct, trades, day_rows, vol_days, params):
    n_days = len(day_rows)
    net_pnl = round(final_eq - initial_cap, 2)
    rets = [d["return_pct"] / 100.0 for d in day_rows]
    if len(rets) >= 2:
        mean_r, sd_r = sum(rets) / len(rets), statistics.stdev(rets)
        sharpe = round((mean_r / sd_r) * math.sqrt(248.0), 2) if sd_r > 1e-12 else 0.0
        down = [r for r in rets if r < 0]
        ds_sd = math.sqrt(sum(r * r for r in down) / len(rets)) if down else 0.0
        sortino = round((mean_r / ds_sd) * math.sqrt(248.0), 2) if ds_sd > 1e-12 else 0.0
    else:
        sharpe = sortino = 0.0
    ann_ret = round(((final_eq / initial_cap) ** (248.0 / max(1, n_days)) - 1.0) * 100.0, 2) if final_eq > 0 else -100.0
    wins = [t["net_pnl_inr"] for t in trades if t["net_pnl_inr"] > 0]
    losses = [-t["net_pnl_inr"] for t in trades if t["net_pnl_inr"] <= 0]
    longs = [t for t in trades if t["side"] == "LONG"]
    shorts = [t for t in trades if t["side"] == "SHORT"]
    mid = n_days // 2
    return {
        "schema": "day-trader-index-momentum/v1", "symbol": symbol, "params": params,
        "sessions_tested": n_days, "date_range": [day_rows[0]["date"], day_rows[-1]["date"]] if day_rows else [],
        "real_volume_vwap_days": vol_days, "initial_capital_inr": round(initial_cap, 2),
        "final_equity_inr": round(final_eq, 2),
        "gross_pnl_inr": round(sum(t["gross_pnl_inr"] for t in trades), 2),
        "slippage_inr": round(sum(t["slippage_inr"] for t in trades), 2),
        "charges_inr": round(sum(t["charges_inr"] for t in trades), 2),
        "net_pnl_inr": net_pnl,
        "total_return_pct": round((final_eq / initial_cap - 1.0) * 100.0, 2) if initial_cap > 0 else 0.0,
        "annualized_return_pct": ann_ret, "avg_daily_net_inr": round(net_pnl / n_days, 2) if n_days else 0.0,
        "sharpe": sharpe, "sortino": sortino, "max_drawdown_pct": round(max_dd_pct, 2),
        "calmar": round(ann_ret / max_dd_pct, 2) if max_dd_pct > 0.01 else 0.0,
        "trades_count": len(trades), "win_rate_pct": round(100.0 * len(wins) / len(trades), 1) if trades else 0.0,
        "profit_factor": round(sum(wins) / sum(losses), 2) if sum(losses) > 0 else (99.0 if wins else 0.0),
        "long_trades": len(longs), "long_net_inr": round(sum(t["net_pnl_inr"] for t in longs), 2),
        "short_trades": len(shorts), "short_net_inr": round(sum(t["net_pnl_inr"] for t in shorts), 2),
        "half1_net_inr": round(sum(d["net_pnl_inr"] for d in day_rows[:mid]), 2),
        "half2_net_inr": round(sum(d["net_pnl_inr"] for d in day_rows[mid:]), 2),
        "trades": trades, "days": day_rows,
    }


def format_summary_text(res):
    p = res["params"]
    dr = "%s .. %s" % (res["date_range"][0], res["date_range"][1]) if res["date_range"] else "n/a"
    return "\n".join([
        "=== Sleeve A: Index Noise Area + VWAP Momentum (%s) ===" % res["symbol"],
        "Window      : %s (%d sessions | real-volume VWAP: %d/%d days)" % (
            dr, res["sessions_tested"], res["real_volume_vwap_days"], res["sessions_tested"]),
        "Config      : capital=INR %s | %s | max_lev=%.1fx | VM=%.2f | cp=%dm | vwap=%s | %s | slip=%.1fbps" % (
            fmt_inr(res["initial_capital_inr"], 0), p["instrument"].upper(), p["max_leverage"], p["vm"],
            p["checkpoint_min"], "on" if p["use_vwap"] else "off",
            "long-only" if p["long_only"] else "long+short", p["slippage_bps"]),
        "Net P&L     : INR %s (%+.2f%%) | Avg/session: INR %s" % (
            fmt_inr(res["net_pnl_inr"], 2, True), res["total_return_pct"], fmt_inr(res["avg_daily_net_inr"], 2, True)),
        "Breakdown   : Gross INR %s | Charges INR %s | Slippage INR %s" % (
            fmt_inr(res["gross_pnl_inr"], 2, True), fmt_inr(res["charges_inr"]), fmt_inr(res["slippage_inr"])),
        "Risk Metrics: Sharpe=%.2f | Sortino=%.2f | MaxDD=%.2f%% | Calmar=%.2f | PF=%.2f | Win=%.1f%% (%d trades)" % (
            res["sharpe"], res["sortino"], res["max_drawdown_pct"], res["calmar"],
            res["profit_factor"], res["win_rate_pct"], res["trades_count"]),
        "Sides/Split : Long %d (INR %s) | Short %d (INR %s) | H1 INR %s | H2 INR %s" % (
            res["long_trades"], fmt_inr(res["long_net_inr"], 2, True),
            res["short_trades"], fmt_inr(res["short_net_inr"], 2, True),
            fmt_inr(res["half1_net_inr"], 2, True), fmt_inr(res["half2_net_inr"], 2, True)),
    ])
