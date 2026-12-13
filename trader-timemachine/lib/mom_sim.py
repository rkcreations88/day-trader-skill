"""Whole-share CNC rebalance simulation through real trader-budget -> trader-risk -> trader-broker."""

import math
import os
import statistics
import tempfile

from lib.mom_config import (
    MomError, build_cnc_rebalance_config, extract_cnc_holdings, pick, resolve_mode_defaults,
)
from lib.mom_engine import (
    evaluate_regime_band, prepare_arrays, resolve_window, score_universe_at, select_target_weights,
)
from lib.mom_rebalance import build_rebalance_orders
from lib.mom_report import summarize_backtest
from lib.nse_common import indian_cnc_leg_charges, load_skill_mod, write_json_file


def run_rebalance_simulation(stocks, bench, capital=1000000.0, mode="core150",
                             top_n=None, keep_rank=None, rebalance_days=21,
                             lookback_long=126, lookback_short=63, skip_days=5,
                             score_mode="sharpe", weighting="inv-vol", stock_sma=100,
                             regime_sma=200, bear_exposure=0.0, cash_yield_pct=6.0,
                             target_vol=0.0, min_price=50.0, min_adv_cr=None,
                             max_ann_vol=None, slippage_bps=None, deadband_pct=1.5,
                             cash_buffer_pct=1.0, park_liquidbees=True,
                             regime_check_days=0, regime_band_pct=0.0,
                             start_date=None, end_date=None):
    """Run a 9+ year whole-share CNC portfolio simulation through real trader-risk + trader-broker."""
    mode_key, mcfg = resolve_mode_defaults(mode)
    top_n, keep_rank = pick(top_n, mcfg["top_n"]), pick(keep_rank, mcfg["keep_rank"])
    min_adv_cr, max_ann_vol = pick(min_adv_cr, mcfg["min_adv_cr"]), pick(max_ann_vol, mcfg["max_ann_vol"])
    slippage_bps = pick(slippage_bps, mcfg["slippage_bps"])
    haircut_pct = float(mcfg["survivorship_haircut_pct"])
    if int(lookback_long) <= 0 or int(lookback_short) <= 0 or int(skip_days) < 0:
        raise MomError("lookback_long/lookback_short must be > 0 and skip_days >= 0")

    check_mod = load_skill_mod("trader-risk", "check", MomError)
    ticket_mod = load_skill_mod("trader-broker", "ticket", MomError)
    size_mod = load_skill_mod("trader-budget", "size", MomError)

    dates, bench_c, mat = prepare_arrays(stocks, bench)
    warmup = max(int(lookback_long) + int(skip_days), int(lookback_short) + int(skip_days),
                 int(stock_sma), int(regime_sma), 60) + 5
    s_idx, e_idx = resolve_window(dates, warmup, start_date, end_date)
    slip_frac = float(slippage_bps) / 10000.0
    daily_cash_rate = (1.0 + float(cash_yield_pct) / 100.0) ** (1.0 / 248.0) - 1.0
    lb_nav, last_px = 1000.0, {}
    tot_ch = tot_slip = tot_turn = max_dd = 0.0
    tot_prop = tot_pass = tot_blk = tot_fills = reb_cnt = shield_triggers = bear_days = 0
    peak_eq, day_rows, pending = float(capital), [], None
    days_since_reb, days_since_shield, in_bear = int(rebalance_days), 0, False

    with tempfile.TemporaryDirectory() as tmpd:
        pf_path = os.path.join(tmpd, "portfolio.json")
        pf_doc = {"exchange": "NSE", "currency": "INR", "cash": round(float(capital), 2),
                  "positions": [], "charges_paid": 0.0}
        write_json_file(pf_path, pf_doc)

        for i in range(s_idx, e_idx + 1):
            d_iso = dates[i]
            if daily_cash_rate > 0:
                lb_nav *= (1.0 + daily_cash_rate)
                if not park_liquidbees and pf_doc["cash"] > 0:
                    pf_doc["cash"] = round(pf_doc["cash"] * (1.0 + daily_cash_rate), 2)
                    write_json_file(pf_path, pf_doc)

            if pending is not None:
                held_syms = extract_cnc_holdings(pf_doc, exchange="NSE")
                open_px = {}
                for sym in set(held_syms) | set(pending):
                    if sym == "LIQUIDBEES":
                        open_px[sym] = size_mod.round_tick(lb_nav, size_mod.tick_for(lb_nav))
                        continue
                    cs, os_, _, _ = mat[sym]
                    px = os_[i] if os_[i] is not None else (cs[i] if cs[i] is not None else last_px.get(sym))
                    if px and px > 0:
                        open_px[sym] = size_mod.round_tick(px, size_mod.tick_for(px))
                        last_px[sym] = px
                cur_eq = pf_doc["cash"] + sum(sh * open_px.get(s, last_px.get(s, 0.0)) for s, sh in held_syms.items())
                cfg_day = build_cnc_rebalance_config(max(float(capital), cur_eq), cash_buffer_pct=cash_buffer_pct,
                                                     park_liquidbees=park_liquidbees)
                orders, _ = build_rebalance_orders(
                    pf_doc, pending, open_px, cash_buffer_pct, deadband_pct,
                    park_liquidbees, lb_nav, "LIMIT", "NSE")
                if orders:
                    tot_prop += len(orders)
                    rres = check_mod.check(orders, cfg_day, portfolio=pf_doc, prices=open_px,
                                           state={"orders": []}, today=d_iso,
                                           now=check_mod.parse_now("%s 09:20" % d_iso), price_times=None)
                    for o, rr in zip(orders, rres["results"]):
                        if rr["verdict"] != "PASS":
                            tot_blk += 1
                            continue
                        tot_pass += 1
                        sym, side, qty, raw_px = o["tradingsymbol"], o["transaction_type"], int(o["quantity"]), float(o["price"])
                        s_frac = 0.0001 if sym == "LIQUIDBEES" else slip_frac
                        fill_px = round(raw_px * (1.0 + s_frac if side == "BUY" else 1.0 - s_frac), 2)
                        if side == "BUY":
                            while qty > 0 and (qty * fill_px + indian_cnc_leg_charges("BUY", qty * fill_px)) > pf_doc["cash"] + 1e-6:
                                qty -= 1
                        if qty <= 0:
                            continue
                        ch_b = float(pf_doc.get("charges_paid", 0.0))
                        pf_doc = ticket_mod.apply_fill(pf_path, cfg_day, sym, side, qty, fill_px, d_iso, product="CNC", exchange="NSE")
                        tot_ch += round(float(pf_doc.get("charges_paid", ch_b)) - ch_b, 2)
                        tot_slip += qty * raw_px * s_frac
                        tot_turn += qty * fill_px
                        tot_fills += 1
                pending = None; reb_cnt += 1

            held_close = extract_cnc_holdings(pf_doc, exchange="NSE")
            eq_val = lb_val = 0.0
            for sym, sh in held_close.items():
                if sym == "LIQUIDBEES":
                    lb_val += sh * lb_nav
                else:
                    px = mat[sym][0][i] if mat[sym][0][i] is not None else last_px.get(sym, 0.0)
                    if px and px > 0:
                        last_px[sym] = px; eq_val += sh * px
            total_eq = pf_doc["cash"] + eq_val + lb_val
            peak_eq = max(peak_eq, total_eq)
            dd = ((peak_eq - total_eq) / peak_eq * 100.0) if peak_eq > 0 else 0.0
            max_dd = max(max_dd, dd)

            in_bear, _, _ = evaluate_regime_band(bench_c, i, regime_sma, regime_band_pct, prev_in_bear=in_bear)
            bear_days += int(in_bear)
            cur_eq_syms = [s for s in held_close if s != "LIQUIDBEES"]
            day_rows.append({
                "date": d_iso, "equity_inr": round(total_eq, 2), "cash_inr": round(pf_doc["cash"] + lb_val, 2),
                "equity_exposure_pct": round((eq_val / total_eq * 100.0) if total_eq > 0 else 0.0, 1),
                "positions": len(cur_eq_syms), "drawdown_pct": round(dd, 2),
                "bear_regime": in_bear, "bench_c": bench_c[i],
            })

            def _targets():
                exp = float(bear_exposure) if in_bear else 1.0
                if target_vol > 0 and len(day_rows) >= 22:
                    p_rets = [day_rows[k]["equity_inr"] / day_rows[k - 1]["equity_inr"] - 1.0
                              for k in range(len(day_rows) - 20, len(day_rows))]
                    p_vol = statistics.stdev(p_rets) * math.sqrt(248.0) if len(p_rets) >= 2 else 0.0
                    if p_vol > float(target_vol):
                        exp *= (float(target_vol) / p_vol)
                ranked = score_universe_at(i, mat, lookback_long, lookback_short, skip_days,
                                           score_mode, stock_sma, min_price, min_adv_cr, max_ann_vol) if exp > 0.01 else []
                return select_target_weights(ranked, cur_eq_syms, top_n, keep_rank, weighting, exp)

            days_since_reb += 1
            days_since_shield += 1
            if i < e_idx:
                if days_since_reb >= int(rebalance_days):
                    days_since_reb = days_since_shield = 0
                    pending = _targets()
                elif int(regime_check_days or 0) > 0 and days_since_shield >= int(regime_check_days):
                    days_since_shield = 0
                    if in_bear and cur_eq_syms and float(bear_exposure) <= 0.01:
                        pending = {}; shield_triggers += 1
                    elif (not in_bear) and not cur_eq_syms:
                        pending = _targets(); days_since_reb = 0; shield_triggers += 1

    summary = summarize_backtest(len(stocks), capital, day_rows, max_dd, tot_ch, tot_slip,
                                 tot_turn, tot_fills, reb_cnt, bear_days, {
                                     "mode": mode_key, "engine": "whole-share-pipeline",
                                     "top_n": top_n, "keep_rank": keep_rank, "rebalance_days": rebalance_days,
                                     "regime_check_days": int(regime_check_days or 0),
                                     "regime_band_pct": float(regime_band_pct or 0.0),
                                     "lookback_long": lookback_long, "lookback_short": lookback_short,
                                     "skip_days": skip_days, "score_mode": score_mode, "weighting": weighting,
                                     "stock_sma": stock_sma, "regime_sma": regime_sma,
                                     "bear_exposure": bear_exposure, "cash_yield_pct": cash_yield_pct,
                                     "target_vol": target_vol, "min_adv_cr": min_adv_cr,
                                     "max_ann_vol": max_ann_vol, "slippage_bps": slippage_bps,
                                     "park_liquidbees": bool(park_liquidbees),
                                     "survivorship_haircut_pct": haircut_pct,
                                 })
    summary["pipeline_audit"] = {
        "orders_proposed": tot_prop, "risk_pass": tot_pass, "risk_block": tot_blk,
        "fills_executed": tot_fills, "shield_triggers": shield_triggers, "whole_share_cnc": True,
    }
    return summary
