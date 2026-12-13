"""Whole-share Zerodha Kite CNC rebalance order diffing (SELL exits/trims -> BUY -> LIQUIDBEES)."""

import math

from lib.mom_config import MomError, extract_cnc_holdings
from lib.nse_common import indian_cnc_leg_charges, load_skill_mod, normalize_symbol


def build_rebalance_orders(portfolio, target_weights, prices, cash_buffer_pct=1.0,
                           deadband_pct=1.5, park_liquidbees=True, liquidbees_px=1000.0,
                           order_type="LIMIT", exchange="NSE", min_order_inr=500.0):
    """Diff target_weights against portfolio.json -> whole-share Zerodha Kite CNC orders."""
    size_mod = load_skill_mod("trader-budget", "size", MomError)
    exch = str(exchange or "NSE").strip().upper()
    otype = str(order_type or "LIMIT").strip().upper()
    if otype not in ("LIMIT", "MARKET"):
        raise MomError("--order-type must be LIMIT or MARKET")

    def _tick_px(raw_p):
        return size_mod.round_tick(raw_p, size_mod.tick_for(raw_p))

    pmap = {normalize_symbol(k): _tick_px(float(v)) for k, v in (prices or {}).items()
            if v is not None and float(v) > 0}
    if park_liquidbees and "LIQUIDBEES" not in pmap and liquidbees_px and float(liquidbees_px) > 0:
        pmap["LIQUIDBEES"] = _tick_px(float(liquidbees_px))

    pf_cash = float((portfolio or {}).get("cash", 0.0))
    held = extract_cnc_holdings(portfolio, exchange=exch)
    total_eq = round(pf_cash + sum(sh * pmap.get(s, 0.0) for s, sh in held.items()), 2)
    if total_eq <= 0:
        return [], {"total_equity_inr": 0.0, "cash_before_inr": pf_cash,
                    "projected_cash_after_inr": pf_cash, "sells": 0, "buys": 0}

    deadband_inr = total_eq * (float(deadband_pct) / 100.0)
    buffer_inr = total_eq * (float(cash_buffer_pct) / 100.0)
    targets = {normalize_symbol(k): float(v) for k, v in (target_weights or {}).items()
               if float(v) > 0 and normalize_symbol(k) != "LIQUIDBEES"}

    def _make_order(sym, side, qty, px, why_txt):
        o = {
            "variety": "regular", "exchange": exch, "tradingsymbol": sym,
            "transaction_type": side, "quantity": int(qty), "product": "CNC",
            "order_type": otype, "validity": "DAY", "tag": "mom-core",
            "charges": size_mod.indian_charges(px, px, qty, product="CNC", exchange=exch),
            "why": why_txt,
        }
        if otype == "LIMIT":
            o["price"] = px
        return o

    orders, proj_cash, proj_held = [], pf_cash, dict(held)

    # Phase 1: SELL equity exits and over-weight trims first to free cash
    for sym in sorted(held):
        if sym == "LIQUIDBEES":
            continue
        cur_sh, px = held[sym], pmap.get(sym)
        if not px or px <= 0 or cur_sh <= 0:
            continue
        cur_val, tgt_w = cur_sh * px, targets.get(sym, 0.0)
        tgt_val = total_eq * tgt_w
        if tgt_w <= 0.0:
            sell_sh = cur_sh
            why = "Core Momentum exit: %s dropped out of keep_rank/regime (sell all %d CNC shares)" % (sym, sell_sh)
        elif (cur_val - tgt_val) > deadband_inr:
            sell_sh = int((cur_val - tgt_val) // px)
            if sell_sh <= 0 or (sell_sh * px) < float(min_order_inr):
                continue
            why = "Core Momentum trim: %s over target %.1f%% (trim %d of %d CNC shares)" % (sym, tgt_w * 100.0, sell_sh, cur_sh)
        else:
            continue
        orders.append(_make_order(sym, "SELL", sell_sh, px, why))
        proj_cash += sell_sh * px - indian_cnc_leg_charges("SELL", sell_sh * px)
        proj_held[sym] = cur_sh - sell_sh

    # Redeem LIQUIDBEES if needed to fund equity buys + cash buffer
    eq_buy_need = sum(
        (total_eq * tw - proj_held.get(s, 0) * pmap[s])
        for s, tw in targets.items()
        if s in pmap and pmap[s] > 0
        and (total_eq * tw - proj_held.get(s, 0) * pmap[s]) > max(deadband_inr, float(min_order_inr))
    )
    lb_sh, lb_px = held.get("LIQUIDBEES", 0), pmap.get("LIQUIDBEES", 0.0)
    if lb_sh > 0 and lb_px > 0:
        shortfall = (eq_buy_need * 1.003 + buffer_inr) - proj_cash
        if shortfall > float(min_order_inr):
            need_sh = min(lb_sh, int(math.ceil(shortfall / (lb_px * 0.9985))))
            if need_sh > 0 and (need_sh * lb_px) >= float(min_order_inr):
                orders.append(_make_order("LIQUIDBEES", "SELL", need_sh, lb_px,
                                          "Redeem %d LIQUIDBEES CNC shares to fund equity rebalance buys" % need_sh))
                proj_cash += need_sh * lb_px - indian_cnc_leg_charges("SELL", need_sh * lb_px)
                proj_held["LIQUIDBEES"] = lb_sh - need_sh

    # Phase 2: BUY new additions and under-weight top-ups
    for sym, tgt_w in sorted(targets.items(), key=lambda kv: (-kv[1], kv[0])):
        px = pmap.get(sym)
        if not px or px <= 0:
            continue
        cur_sh = proj_held.get(sym, 0)
        need_val = total_eq * tgt_w - cur_sh * px
        if need_val <= deadband_inr or need_val < float(min_order_inr):
            continue
        avail = max(0.0, proj_cash - buffer_inr)
        buy_sh = int(min(need_val, avail / 1.0015) // px)
        while buy_sh > 0 and (proj_cash - (buy_sh * px + indian_cnc_leg_charges("BUY", buy_sh * px))) < buffer_inr - 1e-6:
            buy_sh -= 1
        if buy_sh <= 0 or (buy_sh * px) < float(min_order_inr):
            continue
        act = "new entry" if cur_sh == 0 else "top-up"
        orders.append(_make_order(sym, "BUY", buy_sh, px,
                                  "Core Momentum %s: %s target %.1f%% (buy %d CNC shares)" % (act, sym, tgt_w * 100.0, buy_sh)))
        proj_cash -= (buy_sh * px + indian_cnc_leg_charges("BUY", buy_sh * px))
        proj_held[sym] = cur_sh + buy_sh

    # Phase 3: Park excess idle cash into LIQUIDBEES
    if park_liquidbees and lb_px > 0:
        idle = max(0.0, proj_cash - buffer_inr)
        if idle >= max(5000.0, lb_px * 2.0, float(min_order_inr)):
            lb_buy = int((idle / 1.0015) // lb_px)
            while lb_buy > 0 and (proj_cash - (lb_buy * lb_px + indian_cnc_leg_charges("BUY", lb_buy * lb_px))) < buffer_inr - 1e-6:
                lb_buy -= 1
            if lb_buy > 0 and (lb_buy * lb_px) >= float(min_order_inr):
                orders.append(_make_order("LIQUIDBEES", "BUY", lb_buy, lb_px,
                                          "Park idle cash in %d LIQUIDBEES CNC shares (~6%%/yr T-bill yield)" % lb_buy))
                proj_cash -= (lb_buy * lb_px + indian_cnc_leg_charges("BUY", lb_buy * lb_px))

    return orders, {
        "total_equity_inr": total_eq, "cash_before_inr": round(pf_cash, 2),
        "projected_cash_after_inr": round(proj_cash, 2),
        "sells": sum(1 for o in orders if o["transaction_type"] == "SELL"),
        "buys": sum(1 for o in orders if o["transaction_type"] == "BUY"),
    }
