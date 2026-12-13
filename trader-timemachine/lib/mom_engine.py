"""Causal cross-sectional momentum scoring, 200-DMA hysteresis regime, and research backtest."""

import math
import statistics

from lib.mom_config import MomError, resolve_mode_defaults
from lib.mom_report import summarize_backtest
from lib.nse_common import indian_cnc_leg_charges


def prepare_arrays(stocks, bench):
    """Align all symbols onto a master sorted NSE trading-date calendar."""
    if bench:
        dates = sorted(bench.keys())
    else:
        dc = {}
        for ser in stocks.values():
            for d in ser:
                dc[d] = dc.get(d, 0) + 1
        thresh = max(1, len(stocks) // 4)
        dates = sorted(d for d, cnt in dc.items() if cnt >= thresh)
    n = len(dates)
    idx_map = {d: i for i, d in enumerate(dates)}

    bench_c = [None] * n
    for d, b in bench.items():
        if d in idx_map:
            bench_c[idx_map[d]] = b["c"]
    last_b = None
    for i in range(n):
        if bench_c[i] is not None:
            last_b = bench_c[i]
        elif last_b is not None:
            bench_c[i] = last_b

    mat = {}
    for sym, ser in stocks.items():
        cs, os_, rcs, vs = [None] * n, [None] * n, [None] * n, [0] * n
        for d, b in ser.items():
            if d in idx_map:
                ix = idx_map[d]
                cs[ix], os_[ix], rcs[ix], vs[ix] = b["c"], b["o"], b["raw_c"], b["v"]
        mat[sym] = (cs, os_, rcs, vs)
    return dates, bench_c, mat


def evaluate_regime_band(bench_c, idx, regime_sma=200, band_pct=0.0, prev_in_bear=False):
    """Causal Nifty 200-DMA regime check with optional +-band_pct hysteresis (e.g. 1.0 = +-1%).
    Returns (in_bear, bench_close, sma_val)."""
    px = bench_c[idx] if (0 <= idx < len(bench_c)) else None
    if not regime_sma or regime_sma <= 0 or px is None or idx < int(regime_sma):
        return False, px, None
    win = [bench_c[j] for j in range(idx - int(regime_sma) + 1, idx + 1) if bench_c[j] is not None]
    if len(win) < int(regime_sma * 0.9):
        return bool(prev_in_bear), px, None
    sma = sum(win) / float(len(win))
    bf = float(band_pct or 0.0) / 100.0
    if bf > 0.0:
        if not prev_in_bear and px < sma * (1.0 - bf):
            return True, px, sma
        if prev_in_bear and px > sma * (1.0 + bf):
            return False, px, sma
        return bool(prev_in_bear), px, sma
    return (px < sma), px, sma


def score_universe_at(idx, mat, lookback_long=126, lookback_short=63, skip_days=5,
                      score_mode="sharpe", stock_sma=100, min_price=50.0,
                      min_adv_cr=5.0, max_ann_vol=0.75):
    """Strictly causal ranking using ONLY data at index <= idx."""
    if int(lookback_long) <= 0 or int(lookback_short) <= 0 or int(skip_days) < 0:
        return []
    need = max(int(lookback_long) + int(skip_days), int(lookback_short) + int(skip_days), int(stock_sma), 60) + 2
    if idx < need:
        return []
    out = []
    for sym, (cs, _os, rcs, vs) in mat.items():
        c_now, rc_now = cs[idx], rcs[idx]
        if c_now is None or rc_now is None or rc_now < float(min_price):
            continue
        turnovers = [rcs[j] * vs[j] for j in range(idx - 19, idx + 1) if rcs[j] is not None and vs[j] > 0]
        if len(turnovers) < 15:
            continue
        adv_cr = (sum(turnovers) / len(turnovers)) / 1e7
        if adv_cr < float(min_adv_cr):
            continue
        if stock_sma > 0:
            s_vals = [cs[j] for j in range(idx - stock_sma + 1, idx + 1) if cs[j] is not None]
            if len(s_vals) < int(stock_sma * 0.9) or c_now < (sum(s_vals) / len(s_vals)):
                continue
        i_end = idx - int(skip_days)
        i_long, i_short = i_end - int(lookback_long), i_end - int(lookback_short)
        if i_end < 0 or i_long < 0 or i_short < 0 or cs[i_end] is None or cs[i_long] is None or cs[i_short] is None:
            continue
        if cs[i_long] <= 0 or cs[i_short] <= 0:
            continue
        ret_l, ret_s = cs[i_end] / cs[i_long] - 1.0, cs[i_end] / cs[i_short] - 1.0
        if ret_l <= 0.0:
            continue
        rets = [cs[j] / cs[j - 1] - 1.0 for j in range(idx - 59, idx + 1)
                if cs[j] is not None and cs[j - 1] is not None and cs[j - 1] > 0]
        if len(rets) < 40:
            continue
        ann_vol = max(0.08, statistics.stdev(rets) * math.sqrt(248.0))
        if max_ann_vol > 0 and ann_vol > float(max_ann_vol):
            continue
        blend_ret = 0.5 * ret_l + 0.5 * ret_s
        score = (blend_ret / ann_vol) if score_mode == "sharpe" else blend_ret
        out.append({
            "symbol": sym, "score": round(score, 4), "ret_long_pct": round(ret_l * 100.0, 2),
            "ret_short_pct": round(ret_s * 100.0, 2), "ann_vol_pct": round(ann_vol * 100.0, 1),
            "adv_cr": round(adv_cr, 1), "price": round(rc_now, 2), "adj_price": c_now,
        })
    out.sort(key=lambda r: (-r["score"], r["symbol"]))
    return out


def select_target_weights(ranked, current_syms, top_n, keep_rank, weighting, exposure):
    """Apply keep_rank hysteresis and weighting (inv-vol or equal) capped at 12% per equity."""
    if exposure <= 0.01:
        return {}
    rank_idx = {r["symbol"]: rk + 1 for rk, r in enumerate(ranked)}
    by_sym = {r["symbol"]: r for r in ranked}
    chosen = []
    for sym in sorted(current_syms, key=lambda s: rank_idx.get(s, 99999)):
        if sym in rank_idx and rank_idx[sym] <= int(keep_rank) and len(chosen) < int(top_n):
            chosen.append(by_sym[sym])
    chosen_set = {r["symbol"] for r in chosen}
    for r in ranked:
        if len(chosen) >= int(top_n):
            break
        if r["symbol"] not in chosen_set:
            chosen.append(r)
            chosen_set.add(r["symbol"])
    if not chosen:
        return {}
    raw_w = [1.0 / max(10.0, r["ann_vol_pct"]) for r in chosen] if weighting == "inv-vol" else [1.0 for _ in chosen]
    sw = sum(raw_w)
    return {r["symbol"]: min(0.12, exposure * (w / sw)) for r, w in zip(chosen, raw_w)}


def resolve_window(dates, warmup, start_date, end_date):
    if len(dates) <= warmup + 20:
        raise MomError("need > %d daily trading dates (got %d)" % (warmup + 20, len(dates)))
    s_idx = warmup
    if start_date:
        found = next((i for i, d in enumerate(dates) if d >= start_date), None)
        if found is None:
            raise MomError("--start-date %s is after last available date %s" % (start_date, dates[-1]))
        s_idx = max(warmup, found)
    e_idx = len(dates) - 1
    if end_date:
        found_e = [i for i, d in enumerate(dates) if d <= end_date]
        if not found_e:
            raise MomError("--end-date %s is before first available date" % end_date)
        e_idx = found_e[-1]
    if e_idx <= s_idx + 10:
        raise MomError("date window too short (%s .. %s)" % (dates[s_idx], dates[e_idx]))
    return s_idx, e_idx


def run_backtest(stocks, bench, capital=1000000.0, top_n=15, keep_rank=25,
                 rebalance_days=21, lookback_long=126, lookback_short=63, skip_days=5,
                 score_mode="sharpe", weighting="inv-vol", stock_sma=100,
                 regime_sma=200, bear_exposure=0.0, cash_yield_pct=6.0,
                 target_vol=0.0, min_price=50.0, min_adv_cr=5.0, max_ann_vol=0.75,
                 slippage_bps=10.0, start_date=None, end_date=None,
                 mode="core150", survivorship_haircut_pct=None):
    """Strictly causal multi-year CNC cross-sectional momentum backtest (signals close[t], fills open[t+1])."""
    mode_key, mode_cfg = resolve_mode_defaults(mode)
    if survivorship_haircut_pct is None:
        survivorship_haircut_pct = mode_cfg["survivorship_haircut_pct"]
    if int(lookback_long) <= 0 or int(lookback_short) <= 0 or int(skip_days) < 0:
        raise MomError("lookback_long/lookback_short must be > 0 and skip_days >= 0")
    dates, bench_c, mat = prepare_arrays(stocks, bench)
    warmup = max(int(lookback_long) + int(skip_days), int(lookback_short) + int(skip_days),
                 int(stock_sma), int(regime_sma), 60) + 5
    s_idx, e_idx = resolve_window(dates, warmup, start_date, end_date)
    slip_frac = float(slippage_bps) / 10000.0
    daily_cash_rate = (1.0 + float(cash_yield_pct) / 100.0) ** (1.0 / 248.0) - 1.0

    cash, holdings, last_px = float(capital), {}, {}
    tot_ch = tot_slip = tot_turn = max_dd = 0.0
    tot_tr = reb_cnt = bear_days = 0
    peak_eq, day_rows, pending = float(capital), [], None
    days_since = rebalance_days

    for i in range(s_idx, e_idx + 1):
        if cash > 0 and daily_cash_rate > 0:
            cash += cash * daily_cash_rate
        if pending is not None:
            open_px = {}
            for sym in set(holdings) | set(pending):
                cs, os_, _, _ = mat[sym]
                px = os_[i] if os_[i] is not None else (cs[i] if cs[i] is not None else last_px.get(sym))
                if px and px > 0:
                    open_px[sym] = last_px[sym] = px
            eq_open = cash + sum(holdings[s] * open_px.get(s, last_px.get(s, 0.0)) for s in holdings)
            for sym in list(holdings):
                cur_sh, px = holdings[sym], open_px.get(sym, last_px.get(sym, 0.0))
                if px <= 0:
                    continue
                tw, cv = pending.get(sym, 0.0), cur_sh * px
                if tw == 0.0 or (cv - eq_open * tw) > eq_open * 0.015:
                    s_sh = cur_sh if tw == 0.0 else ((cv - eq_open * tw) / px)
                    proc = s_sh * px * (1.0 - slip_frac)
                    ch = indian_cnc_leg_charges("SELL", proc)
                    cash += proc - ch
                    tot_ch += ch; tot_slip += s_sh * px * slip_frac; tot_turn += proc; tot_tr += 1
                    if cur_sh - s_sh <= 1e-6:
                        del holdings[sym]
                    else:
                        holdings[sym] = cur_sh - s_sh
            for sym, tw in sorted(pending.items(), key=lambda kv: -kv[1]):
                px = open_px.get(sym) if tw > 0 else None
                if not px or px <= 0:
                    continue
                cur_sh = holdings.get(sym, 0.0)
                need_v = eq_open * tw - cur_sh * px
                if need_v <= eq_open * 0.015:
                    continue
                spend = min(need_v, max(0.0, cash * 0.998))
                if spend < 500.0:
                    continue
                fpx = px * (1.0 + slip_frac)
                ch = indian_cnc_leg_charges("BUY", spend)
                if spend + ch > cash:
                    spend = max(0.0, cash - ch - 1.0)
                    ch = indian_cnc_leg_charges("BUY", spend)
                b_sh = spend / fpx
                if b_sh > 0 and spend + ch <= cash + 1e-6:
                    cash -= (spend + ch); holdings[sym] = cur_sh + b_sh
                    tot_ch += ch; tot_slip += b_sh * px * slip_frac; tot_turn += spend; tot_tr += 1
            pending = None; reb_cnt += 1

        eq_val = 0.0
        for sym, sh in holdings.items():
            px = mat[sym][0][i] if mat[sym][0][i] is not None else last_px.get(sym, 0.0)
            if px and px > 0:
                last_px[sym] = px; eq_val += sh * px
        total_eq = cash + eq_val
        peak_eq = max(peak_eq, total_eq)
        dd = ((peak_eq - total_eq) / peak_eq * 100.0) if peak_eq > 0 else 0.0
        max_dd = max(max_dd, dd)
        in_bear, _, _ = evaluate_regime_band(bench_c, i, regime_sma=regime_sma, band_pct=0.0)
        bear_days += int(in_bear)
        day_rows.append({
            "date": dates[i], "equity_inr": round(total_eq, 2), "cash_inr": round(cash, 2),
            "equity_exposure_pct": round((eq_val / total_eq * 100.0) if total_eq > 0 else 0.0, 1),
            "positions": len(holdings), "drawdown_pct": round(dd, 2),
            "bear_regime": in_bear, "bench_c": bench_c[i],
        })
        days_since += 1
        if days_since >= int(rebalance_days) and i < e_idx:
            days_since = 0
            exp = float(bear_exposure) if in_bear else 1.0
            if target_vol > 0 and len(day_rows) >= 22:
                p_rets = [day_rows[k]["equity_inr"] / day_rows[k - 1]["equity_inr"] - 1.0
                          for k in range(len(day_rows) - 20, len(day_rows))]
                p_vol = statistics.stdev(p_rets) * math.sqrt(248.0) if len(p_rets) >= 2 else 0.0
                if p_vol > float(target_vol):
                    exp *= (float(target_vol) / p_vol)
            ranked = score_universe_at(i, mat, lookback_long, lookback_short, skip_days,
                                       score_mode, stock_sma, min_price, min_adv_cr, max_ann_vol) if exp > 0.01 else []
            pending = select_target_weights(ranked, holdings.keys(), top_n, keep_rank, weighting, exp)

    return summarize_backtest(len(stocks), capital, day_rows, max_dd, tot_ch, tot_slip, tot_turn,
                              tot_tr, reb_cnt, bear_days, {
                                  "mode": mode_key, "top_n": top_n, "keep_rank": keep_rank,
                                  "rebalance_days": rebalance_days, "lookback_long": lookback_long,
                                  "lookback_short": lookback_short, "skip_days": skip_days,
                                  "score_mode": score_mode, "weighting": weighting, "stock_sma": stock_sma,
                                  "regime_sma": regime_sma, "bear_exposure": bear_exposure,
                                  "cash_yield_pct": cash_yield_pct, "target_vol": target_vol,
                                  "min_adv_cr": min_adv_cr, "max_ann_vol": max_ann_vol,
                                  "slippage_bps": slippage_bps,
                                  "survivorship_haircut_pct": float(survivorship_haircut_pct),
                              })
