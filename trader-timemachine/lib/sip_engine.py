"""Causal Stocks-in-Play 5-minute ORB multi-position engine for Sleeve B."""

from lib.nse_common import SESSION_SLOTS, indian_round_trip_charges, parse_hhmm
from lib.sip_data import SIPError
from lib.sip_portfolio import summarize


def indian_mis_charges(entry_price, exit_price, qty, side="LONG"):
    return indian_round_trip_charges(entry_price, exit_price, qty, side=side, instrument="mis")["total"]


def _prior_stats(sym_sessions, all_dates_idx, cur_date, lookback):
    prior_dates = [d for d in all_dates_idx if d < cur_date and d in sym_sessions]
    if len(prior_dates) < lookback:
        return None
    window = [sym_sessions[d] for d in prior_dates[-lookback:]]
    atr14 = sum(s["tr"] for s in window) / float(lookback)
    adv14 = sum(s["volume"] for s in window) / float(lookback)
    min_need = max(5, lookback // 2)
    v0 = [s["bar0_vol"] for s in window if s["bar0_vol"] > 0]
    v1 = [s.get("bar1_vol", 0) for s in window if s.get("bar1_vol", 0) > 0]
    or0 = (sum(v0) / float(len(v0))) if len(v0) >= min_need else 0.0
    or1 = (sum(v1) / float(len(v1))) if len(v1) >= min_need else 0.0
    return atr14, adv14, or0, or1


def _simulate_stock_trade(sym, sess, side, atr14, risk_budget, notional_cap, stop_mode,
                          stop_atr_frac, entry_mode, entry_cutoff_slot, flat_slot, slip_frac,
                          or_bars=1, start_entry_slot=None, target_r=None):
    """Simulate one Stock-in-Play ORB trade on sess with zero look-ahead."""
    bars = sess["bars"]
    or_slice = bars[:or_bars]
    or_high, or_low = max(b["h"] for b in or_slice), min(b["l"] for b in or_slice)
    trig_px = or_high if side == "LONG" else or_low
    first_slot = or_bars if start_entry_slot is None else max(int(or_bars), int(start_entry_slot))

    entered_slot = raw_entry = None
    for k in range(first_slot, min(entry_cutoff_slot, flat_slot) + 1):
        b = bars[k]
        if entry_mode == "breakout":
            if side == "LONG" and b["h"] > trig_px:
                raw_entry, entered_slot = max(b["o"], trig_px), k; break
            if side == "SHORT" and b["l"] < trig_px:
                raw_entry, entered_slot = min(b["o"], trig_px), k; break
        else:
            if side == "LONG" and b["c"] > trig_px:
                raw_entry, entered_slot = b["c"], k; break
            if side == "SHORT" and b["c"] < trig_px:
                raw_entry, entered_slot = b["c"], k; break

    if entered_slot is None or raw_entry is None or raw_entry <= 0:
        return None
    fill_entry = raw_entry * (1.0 + slip_frac) if side == "LONG" else raw_entry * (1.0 - slip_frac)
    if stop_mode == "or5":
        stop_px = or_low if side == "LONG" else or_high
    else:
        dist = float(stop_atr_frac) * atr14
        stop_px = (raw_entry - dist) if side == "LONG" else (raw_entry + dist)

    risk_per_sh = abs(raw_entry - stop_px)
    if risk_per_sh <= 1e-6 or fill_entry <= 0:
        return None
    qty = min(int(float(risk_budget) // risk_per_sh), int(float(notional_cap) // fill_entry))
    if qty <= 0:
        return None

    tgt_px = None
    if target_r is not None and float(target_r) > 0:
        tgt_px = (raw_entry + float(target_r) * risk_per_sh) if side == "LONG" else (raw_entry - float(target_r) * risk_per_sh)

    start_walk = entered_slot if entry_mode == "breakout" else (entered_slot + 1)
    raw_exit, exit_slot, reason = None, flat_slot, "flat_by"
    for k in range(start_walk, flat_slot + 1):
        b = bars[k]
        if k == flat_slot:
            raw_exit, exit_slot, reason = b["c"], k, "flat_by"; break
        if side == "LONG":
            if b["l"] <= stop_px:
                raw_exit = min(b["o"], stop_px) if (k > entered_slot and b["o"] < stop_px) else stop_px
                exit_slot, reason = k, "stop"; break
            if tgt_px is not None and b["h"] >= tgt_px and k > entered_slot:
                raw_exit = max(b["o"], tgt_px) if b["o"] > tgt_px else tgt_px
                exit_slot, reason = k, "target"; break
        else:
            if b["h"] >= stop_px:
                raw_exit = max(b["o"], stop_px) if (k > entered_slot and b["o"] > stop_px) else stop_px
                exit_slot, reason = k, "stop"; break
            if tgt_px is not None and b["l"] <= tgt_px and k > entered_slot:
                raw_exit = min(b["o"], tgt_px) if b["o"] < tgt_px else tgt_px
                exit_slot, reason = k, "target"; break

    if raw_exit is None:
        raw_exit, exit_slot, reason = bars[flat_slot]["c"], flat_slot, "flat_by"
    fill_exit = raw_exit * (1.0 - slip_frac) if side == "LONG" else raw_exit * (1.0 + slip_frac)
    if side == "LONG":
        gross_no_slip, gross_after = (raw_exit - raw_entry) * qty, (fill_exit - fill_entry) * qty
    else:
        gross_no_slip, gross_after = (raw_entry - raw_exit) * qty, (fill_entry - fill_exit) * qty
    charges = indian_mis_charges(fill_entry, fill_exit, qty, side=side)
    return {
        "date": sess["date"], "symbol": sym, "side": side, "qty": qty,
        "entered_at": bars[entered_slot]["end"].strftime("%H:%M"),
        "exited_at": bars[exit_slot]["end"].strftime("%H:%M"),
        "entry_px": round(fill_entry, 2), "stop_px": round(stop_px, 2), "exit_px": round(fill_exit, 2),
        "reason": reason, "gross_r": round(gross_no_slip / (risk_per_sh * qty), 2),
        "gross_pnl_inr": round(gross_no_slip, 2), "slippage_inr": round(gross_no_slip - gross_after, 2),
        "charges_inr": charges, "net_pnl_inr": round(gross_after - charges, 2),
    }


def run_backtest(universe, capital=1000000.0, lookback=14, min_price=100.0, min_adv=300000,
                 min_atr_pct=1.2, min_rvol=1.5, max_positions=5, risk_pct=0.005,
                 max_leverage=3.0, stop_mode="atr", stop_atr_frac=0.20, entry_mode="close",
                 entry_until="11:30", flat_by="15:15", long_only=False, target_r=None,
                 slippage_bps=5.0):
    """Run causal Stocks-in-Play 5m ORB multi-position portfolio simulation across universe."""
    date_counts = {}
    for smap in universe.values():
        for d in smap:
            date_counts[d] = date_counts.get(d, 0) + 1
    all_dates = sorted(d for d, cnt in date_counts.items() if cnt >= max(1, len(universe) // 4))
    if len(all_dates) <= lookback:
        raise SIPError("need > %d trading dates across universe (got %d)" % (lookback, len(all_dates)))

    flat_t, ent_t = parse_hhmm(flat_by, SIPError), parse_hhmm(entry_until, SIPError)
    flat_slot = max(2, min(SESSION_SLOTS - 1, ((flat_t.hour * 60 + flat_t.minute) - (9 * 60 + 15)) // 5 - 1))
    cutoff_slot = max(1, min(flat_slot - 1, ((ent_t.hour * 60 + ent_t.minute) - (9 * 60 + 15)) // 5 - 1))
    slip_frac = float(slippage_bps) / 10000.0

    equity = peak_eq = float(capital)
    max_dd_pct, trades, day_rows, total_cands = 0.0, [], [], 0

    for d_idx in range(lookback, len(all_dates)):
        cur_date, day_start_eq, cands = all_dates[d_idx], equity, []
        for sym, smap in universe.items():
            sess = smap.get(cur_date)
            stats = _prior_stats(smap, all_dates, cur_date, lookback) if sess else None
            if stats is None:
                continue
            atr14, adv14, or0_v, or1_v = stats
            bar0 = sess["bars"][0]
            op = bar0["o"]
            if op < float(min_price) or adv14 < float(min_adv) or (atr14 / op * 100.0) < float(min_atr_pct):
                continue
            if or0_v > 0 and bar0["v"] > 0:
                or_bars, rvol, or_close = 1, float(bar0["v"]) / float(or0_v), bar0["c"]
            elif or1_v > 0 and len(sess["bars"]) > 1 and sess["bars"][1]["v"] > 0:
                or_bars, rvol, or_close = 2, float(sess["bars"][1]["v"]) / float(or1_v), sess["bars"][1]["c"]
            else:
                continue
            if rvol < float(min_rvol):
                continue
            side = "LONG" if or_close > op else ("SHORT" if (or_close < op and not long_only) else None)
            if side:
                cands.append((rvol, sym, sess, side, atr14, or_bars))

        cands.sort(key=lambda x: (-x[0], x[1]))
        # Causal ranking time: if any candidate needed slot 1 RVOL, ranking completes after slot 1 closes
        rank_ready_slot = max((c[5] for c in cands), default=1)
        selected = cands[:int(max_positions)]
        total_cands += len(selected)

        per_pos_cap = (day_start_eq * float(max_leverage)) / float(max(1, int(max_positions)))
        risk_budget = day_start_eq * float(risk_pct)
        day_trades = []
        for rvol, sym, sess, side, atr14, or_bars in selected:
            tr = _simulate_stock_trade(
                sym, sess, side, atr14, risk_budget, per_pos_cap, stop_mode, stop_atr_frac,
                entry_mode, cutoff_slot, flat_slot, slip_frac, or_bars=or_bars,
                start_entry_slot=rank_ready_slot, target_r=target_r,
            )
            if tr is not None:
                tr["rvol"] = round(rvol, 2)
                day_trades.append(tr); trades.append(tr)

        day_net = round(sum(t["net_pnl_inr"] for t in day_trades), 2)
        equity = round(equity + day_net, 2)
        peak_eq = max(peak_eq, equity)
        dd_pct = ((peak_eq - equity) / peak_eq * 100.0) if peak_eq > 0 else 0.0
        max_dd_pct = max(max_dd_pct, dd_pct)
        day_rows.append({
            "date": cur_date, "candidates": len(selected), "trades": len(day_trades),
            "net_pnl_inr": day_net,
            "return_pct": round(((equity / day_start_eq - 1.0) if day_start_eq > 0 else 0.0) * 100.0, 3),
            "equity_inr": equity, "drawdown_pct": round(dd_pct, 2),
        })

    return summarize(len(universe), capital, equity, max_dd_pct, trades, day_rows, total_cands, {
        "lookback": lookback, "min_price": min_price, "min_adv": min_adv, "min_atr_pct": min_atr_pct,
        "min_rvol": min_rvol, "max_positions": max_positions, "risk_pct": risk_pct,
        "max_leverage": max_leverage, "stop_mode": stop_mode, "stop_atr_frac": stop_atr_frac,
        "entry_mode": entry_mode, "entry_until": entry_until, "flat_by": flat_by,
        "long_only": long_only, "target_r": target_r, "slippage_bps": slippage_bps,
    })
