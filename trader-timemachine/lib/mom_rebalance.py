"""Monthly / Hybrid-C CNC rebalance execution pipeline (trader-risk -> trader-broker)."""

import json
import os

from lib.mom_config import (
    MomError, build_cnc_rebalance_config, extract_cnc_holdings, pick, resolve_mode_defaults,
)
from lib.mom_engine import evaluate_regime_band, prepare_arrays, score_universe_at, select_target_weights
from lib.mom_orders import build_rebalance_orders
from lib.nse_common import fmt_inr, load_skill_mod, normalize_symbol, write_json_file


def _read_json_opt(path, default=None):
    if not path or not os.path.isfile(path):
        return default
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def _run_risk_check_to_file(orders, cfg, pf_path, prices_doc, broker_path, risk_path, now_utc):
    check_mod = load_skill_mod("trader-risk", "check", MomError)
    pf = check_mod.read_json(pf_path, "portfolio", required=False)
    state = check_mod.read_json(broker_path, "broker state", required=False) or {"orders": []}
    pmap, ptimes = check_mod.load_prices(prices_doc)
    res = check_mod.check(orders, cfg, portfolio=pf, prices=pmap, state=state,
                          today=check_mod.to_ist(now_utc).date().isoformat(), now=now_utc, price_times=ptimes)
    risk_doc = dict(res)
    risk_doc["checked_at"] = now_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
    write_json_file(risk_path, risk_doc)
    return risk_doc


def execute_rebalance_pipeline(workspace_dir, orders, prices, cfg, now_str,
                               execute_paper=False, approve_fn=None, slippage_bps=0.0):
    """Run proposed CNC orders through real trader-risk/check.py & trader-broker/ticket.py."""
    ticket_mod = load_skill_mod("trader-broker", "ticket", MomError)
    os.makedirs(workspace_dir, exist_ok=True)
    cfg_path = os.path.join(workspace_dir, "config.json")
    pf_path = os.path.join(workspace_dir, "portfolio.json")
    prices_path = os.path.join(workspace_dir, "prices.json")
    orders_path = os.path.join(workspace_dir, "orders.json")
    risk_path = os.path.join(workspace_dir, "state", "risk.json")
    broker_path = os.path.join(workspace_dir, "state", "broker.json")

    now_utc = ticket_mod.parse_now(now_str)
    today = ticket_mod.to_ist(now_utc).date().isoformat()
    utc_stamp = now_utc.strftime("%Y-%m-%dT%H:%M:%SZ")

    if not os.path.isfile(cfg_path):
        write_json_file(cfg_path, cfg)
    else:
        with open(cfg_path, encoding="utf-8") as fh:
            cfg = json.load(fh)
    if not os.path.isfile(pf_path):
        write_json_file(pf_path, {"exchange": str(cfg.get("exchange") or "NSE").upper(), "currency": "INR",
                                  "cash": round(float(cfg.get("budget") or 1000000.0), 2),
                                  "positions": [], "charges_paid": 0.0})

    prices_doc = {"fetched_at": utc_stamp, "prices": {normalize_symbol(k): {"price": float(v), "fetched_at": utc_stamp}
                                                      for k, v in (prices or {}).items() if v is not None and float(v) > 0}}
    write_json_file(prices_path, prices_doc)
    write_json_file(orders_path, {"generated_at": utc_stamp, "orders": orders})

    init_risk = _run_risk_check_to_file(orders, cfg, pf_path, prices_doc, broker_path, risk_path, now_utc)
    pf_cur = ticket_mod.read_json(pf_path, "portfolio", required=False)
    st_cur = ticket_mod.load_state(broker_path)
    tickets = [ticket_mod.ticket_json(o, i + 1, cfg, init_risk, st_cur, today, now=now_utc,
                                      portfolio=(pf_cur,), full_cfg_match=True) for i, o in enumerate(orders)]
    executed, declined, blocked_list = [], [], []

    if execute_paper:
        if not bool(cfg.get("paper", True)):
            raise MomError('refusing --execute-paper because config has "paper": false (live orders require manual Kite approval)')
        if approve_fn is None:
            def _prompt(od, txt):
                print(txt)
                try:
                    return input("Approve order (%s %d %s)? [yes/no]: " % (od["transaction_type"], od["quantity"], od["tradingsymbol"]))
                except EOFError:
                    return "no"
            approve_fn = _prompt

        slip_frac = float(slippage_bps) / 10000.0
        batch_syms = [o["tradingsymbol"] for o in orders]
        for idx, o in enumerate(orders, 1):
            step_risk = _run_risk_check_to_file(orders, cfg, pf_path, prices_doc, broker_path, risk_path, now_utc)
            pf_cur = ticket_mod.read_json(pf_path, "portfolio", required=False)
            st_cur = ticket_mod.load_state(broker_path)
            rendered, ready = ticket_mod.render(o, idx, len(orders), cfg, step_risk, st_cur, today,
                                                now=now_utc, portfolio=(pf_cur,), full_cfg_match=True)
            if not ready:
                blocked_list.append({"index": idx, "symbol": o["tradingsymbol"], "side": o["transaction_type"]})
                continue
            reply = str(approve_fn(o, rendered) or "").strip()
            ok_yes, _ = ticket_mod.parse_yes(reply, o, batch_symbols=batch_syms)
            fp = ticket_mod.fingerprint(o)
            rv = next((r for r in step_risk["results"] if r.get("fingerprint") == fp), {})
            kind, sym, side, qty = ticket_mod.kind_of(o, rv), o["tradingsymbol"], o["transaction_type"], int(o["quantity"])
            if not ok_yes:
                st_cur.setdefault("orders", []).append({
                    "at": ticket_mod.ist_iso(now_utc), "date": today, "index": idx, "symbol": sym,
                    "side": side, "qty": qty, "product": "CNC", "fingerprint": fp,
                    "status": "declined", "reply": reply, "paper": True,
                })
                write_json_file(broker_path, st_cur)
                declined.append({"index": idx, "symbol": sym, "side": side, "reply": reply})
                continue
            ref_px = float(o.get("price") or prices.get(sym) or 0.0)
            fill_px = round(ref_px * (1.0 + slip_frac if side == "BUY" else 1.0 - slip_frac), 2)
            oid = "PAPER-CNC-%s-%02d" % (today.replace("-", ""), idx)
            for st_name, extra in (("approved", {"reply": reply}), ("placed", {"order_id": oid})):
                rec = {"at": ticket_mod.ist_iso(now_utc), "date": today, "index": idx, "symbol": sym,
                       "side": side, "qty": qty, "product": "CNC", "price": fill_px, "kind": kind,
                       "fingerprint": fp, "status": st_name, "paper": True}
                rec.update(extra)
                st_cur.setdefault("orders", []).append(rec)
            write_json_file(broker_path, st_cur)
            ch_b = float((pf_cur or {}).get("charges_paid", 0.0))
            pf_after = ticket_mod.apply_fill(pf_path, cfg, sym, side, qty, fill_px, today, product="CNC", exchange=o["exchange"])
            fill_ch = round(float(pf_after.get("charges_paid", ch_b)) - ch_b, 2)
            ticket_mod.log_fill(broker_path, now_utc, today, sym, side, qty, fill_px, product="CNC", exchange=o["exchange"], charges=fill_ch)
            executed.append({"index": idx, "order_id": oid, "symbol": sym, "side": side, "qty": qty, "fill_price": fill_px, "charges_inr": fill_ch})

    return {
        "schema": "day-trader-cnc-rebalance/v1", "workspace": workspace_dir, "date": today,
        "paper": bool(cfg.get("paper", True)), "orders_proposed": len(orders),
        "risk_pass": init_risk["pass"], "risk_block": init_risk["block"], "risk_warnings": init_risk["warnings"],
        "tickets": tickets, "executed": executed, "declined": declined, "blocked": blocked_list,
        "portfolio": ticket_mod.read_json(pf_path, "portfolio", required=False),
    }


def run_live_rebalance(stocks, bench, a):
    mode_key, mcfg = resolve_mode_defaults(a.mode)
    top_n, keep_rank = pick(a.top_n, mcfg["top_n"]), pick(a.keep_rank, mcfg["keep_rank"])
    min_adv, max_vol = pick(a.min_adv_cr, mcfg["min_adv_cr"]), pick(a.max_ann_vol, mcfg["max_ann_vol"])
    slip_bps, ws = pick(a.slippage_bps, mcfg["slippage_bps"]), a.workspace
    hybrid = bool(getattr(a, "hybrid", False))
    band_pct = float(a.regime_band_pct) if a.regime_band_pct is not None else (1.0 if hybrid else 0.0)
    reb_days = int(getattr(a, "rebalance_days", 21) or 21)

    dates, bench_c, mat = prepare_arrays(stocks, bench)
    idx = len(dates) - 1
    state_path = os.path.join(ws, "state", "rebalance_state.json")
    reb_state = {}
    if os.path.isfile(state_path):
        try:
            with open(state_path, encoding="utf-8") as fh:
                reb_state = json.load(fh) or {}
        except (OSError, ValueError):
            pass

    in_bear, nifty_px, nifty_sma = evaluate_regime_band(
        bench_c, idx, regime_sma=a.regime_sma, band_pct=band_pct,
        prev_in_bear=(str(reb_state.get("regime") or "").upper() == "BEAR"))
    last_full = reb_state.get("last_full_rebalance_date")
    sessions_since = sum(1 for d in dates if d > last_full) if last_full else None

    cfg_path, pf_path = os.path.join(ws, "config.json"), os.path.join(ws, "portfolio.json")
    user_cfg = _read_json_opt(cfg_path, None)
    cfg = build_cnc_rebalance_config(a.capital, user_cfg, a.cash_buffer_pct, not a.no_liquidbees)
    pf_doc = _read_json_opt(pf_path, {"exchange": "NSE", "currency": "INR", "cash": float(cfg["budget"]),
                                      "positions": [], "charges_paid": 0.0})
    held = [s for s in extract_cnc_holdings(pf_doc, exchange="NSE") if s != "LIQUIDBEES"]

    if not hybrid or sessions_since is None or sessions_since >= reb_days:
        action_type = "MONTHLY_REBALANCE"
    elif in_bear and len(held) > 0:
        action_type = "SHIELD_EXIT"
    elif (not in_bear) and len(held) == 0:
        action_type = "SHIELD_REENTRY"
    else:
        action_type = "HOLD_NO_ACTION"

    exp = float(a.exposure) if a.exposure is not None else (float(a.bear_exposure) if in_bear else 1.0)
    if action_type == "HOLD_NO_ACTION":
        target_weights = {}
    else:
        ranked = score_universe_at(idx, mat, stock_sma=a.stock_sma, min_price=a.min_price,
                                   min_adv_cr=min_adv, max_ann_vol=max_vol)
        target_weights = select_target_weights(ranked, held, top_n, keep_rank, a.weighting, exp)

    prices = {}
    for sym in set(held) | set(target_weights):
        if sym in mat:
            rcs = mat[sym][2]
            px = rcs[idx] if rcs[idx] is not None else next((rcs[j] for j in range(idx - 1, -1, -1) if rcs[j] is not None), None)
            if px and px > 0:
                prices[sym] = round(float(px), 2)

    if action_type == "HOLD_NO_ACTION":
        held_all = extract_cnc_holdings(pf_doc, exchange="NSE")
        tot_eq = round(float(pf_doc.get("cash", 0.0)) + sum(
            sh * (a.liquidbees_price if s == "LIQUIDBEES" else prices.get(s, 0.0)) for s, sh in held_all.items()), 2)
        orders, meta = [], {"total_equity_inr": tot_eq, "cash_before_inr": round(float(pf_doc.get("cash", 0.0)), 2),
                            "projected_cash_after_inr": round(float(pf_doc.get("cash", 0.0)), 2), "sells": 0, "buys": 0}
    else:
        orders, meta = build_rebalance_orders(
            pf_doc, target_weights, prices, a.cash_buffer_pct, a.deadband_pct,
            not a.no_liquidbees, a.liquidbees_price, a.order_type, "NSE")

    res = execute_rebalance_pipeline(ws, orders, prices, cfg, a.now or ("%s 09:20" % dates[idx]),
                                     execute_paper=a.execute_paper, slippage_bps=slip_bps)
    res.update({
        "mode": mode_key, "as_of": dates[idx], "regime": "BEAR" if in_bear else "BULL",
        "hybrid": hybrid, "action_type": action_type, "regime_band_pct": band_pct,
        "nifty_close": round(nifty_px, 2) if nifty_px is not None else None,
        "nifty_200dma": round(nifty_sma, 2) if nifty_sma is not None else None,
        "sessions_since_last_full": sessions_since,
        "sessions_until_next_full": max(0, reb_days - sessions_since) if sessions_since is not None else 0,
        "summary": meta,
    })
    if a.execute_paper and action_type != "HOLD_NO_ACTION":
        new_st = dict(reb_state, regime=res["regime"], last_checked_date=dates[idx])
        if action_type in ("MONTHLY_REBALANCE", "SHIELD_REENTRY") and (res["executed"] or not orders):
            new_st["last_full_rebalance_date"] = dates[idx]
        write_json_file(state_path, new_st)
    return res


def format_rebalance_text(res, weighting, execute_paper=False):
    meta, band_pct = res["summary"], res["regime_band_pct"]
    band_note = (" | Band +-%.1f%%" % band_pct) if band_pct > 0 else ""
    lines = [
        "=== CNC Core Rebalance [%s | %s | %s] as of %s (Regime: %s%s | Mode: %s) ===" % (
            res["mode"].upper(), weighting, res["action_type"], res["as_of"], res["regime"],
            band_note, "PAPER" if res["paper"] else "LIVE"),
    ]
    if res["nifty_close"] is not None and res["nifty_200dma"] is not None:
        sma = res["nifty_200dma"]
        lines.append("Shield    : Nifty %.2f vs 200-DMA %.2f (exit < %.2f | re-enter > %.2f) | Next full rotation in %d sessions" % (
            res["nifty_close"], sma, sma * (1.0 - band_pct / 100.0), sma * (1.0 + band_pct / 100.0),
            res["sessions_until_next_full"]))
    lines.append("Workspace : %s | Equity: INR %s | Cash before: INR %s -> projected after: INR %s" % (
        res["workspace"], fmt_inr(meta["total_equity_inr"], 0), fmt_inr(meta["cash_before_inr"], 0),
        fmt_inr(meta["projected_cash_after_inr"], 0)))
    if res["action_type"] == "HOLD_NO_ACTION":
        lines.append("Action    : HOLD (off-week crash-shield check passed; 0 orders proposed).")
    else:
        lines.append("Risk Gate : %d proposed (%d SELL, %d BUY) -> %d PASS / %d BLOCK" % (
            res["orders_proposed"], meta["sells"], meta["buys"], res["risk_pass"], res["risk_block"]))
        for t in res["tickets"]:
            lines.append("  #%02d [%s] %s" % (t["index"], "READY" if t["ready"] else t["status"], t["plain"]))
        if execute_paper:
            lines.append("Paper Run : %d filled, %d declined, %d blocked | Final cash: INR %s" % (
                len(res["executed"]), len(res["declined"]), len(res["blocked"]),
                fmt_inr((res["portfolio"] or {}).get("cash", 0.0), 2)))
        else:
            lines.append("Propose-only mode: no orders filled. Re-run with --execute-paper to step through per-order 'yes' approvals.")
    return "\n".join(lines)
