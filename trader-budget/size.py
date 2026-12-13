#!/usr/bin/env python3
"""Position sizing & exact Indian charges calculator for trader-budget (NSE
India). Standard library only, no network.

Default mode: sizes ONE NSE day trade from trader/plan.json (written by
trader-exit) to your INR budget and max loss per trade, computes exact Indian
MIS round-trip charges (brokerage, STT, NSE txn, SEBI, stamp duty, 18% GST),
breakeven price and net R:R after charges, then writes a Zerodha Kite / NSE
order proposal (plus separate protective stop-loss and target exit leg specs)
to trader/orders.json. It never places anything.

    python3 size.py                                  # trader/plan.json + trader/config.json
    python3 size.py --write                          # write trader/orders.json
    python3 size.py --limit                          # LIMIT order at the plan's entry
    python3 size.py --limit 1285.00 --write          # LIMIT order at ₹1,285.00
    python3 size.py --now "2026-12-11 10:00" --json  # pin the clock (IST)

Whole shares only: NSE cash equities do not support fractional shares.

    shares = floor of the smallest of
      max loss       max_loss_per_trade_inr / risk per share (entry minus stop)
      position cap   budget x max_position_pct / entry
      max order      max_order_inr / entry
      cash           (budget minus the cash buffer) / entry
                     (and no more than cash in trader/portfolio.json, if present)

Indian Equity Intraday (MIS) & Delivery (CNC) Charges (Zerodha 2026 rate card):
  - Brokerage: MIS = min(₹20, 0.03%) per executed order; CNC = ₹0 (Zerodha)
  - STT:       MIS = 0.025% on sell turnover; CNC = 0.1% on both buy & sell
  - Txn fee:   NSE 0.00307% (BSE 0.00375%) on total turnover
  - SEBI fee:  ₹10 per crore (0.0001%) on total turnover
  - Stamp:     MIS = 0.003% on buy turnover; CNC = 0.015% on buy turnover
  - GST:       18% on (brokerage + NSE txn + SEBI fee)
  - DP charge: CNC = ₹15.34 per scrip on the day you sell (Zerodha, incl. GST)

Weights mode (for CNC delivery allocation): split an INR budget across a list
of NSE stocks by weight in whole shares (requires --prices or trader/prices.json).

    python3 size.py --weights RELIANCE=30,HDFCBANK=30,TCS=20,INFY=20 --prices trader/prices.json
"""

import argparse
import datetime
import json
import math
import os
import sys

DEFAULTS = {
    "budget": None,
    "cash_buffer_pct": 10,
    "max_position_pct": 75,
    "max_order_inr": 75000,
    "min_order_inr": 500,
    "max_loss_per_trade_inr": 1000,
    "max_daily_loss_inr": 3000,
    "max_trades_per_day": 3,
    "max_orders_per_day": 10,
    "min_reward_risk": 1.0,
    "require_stop": True,
    "no_entries_before": "09:30",
    "no_entries_after": "15:00",
    "flat_by": "15:15",
    "exchange": "NSE",
    "product": "MIS",
    "fractional": False,
    "broker": "kite",
    "paper": True,
    "blocked": [],
    "allow_options": False,
    "allow_margin": False,
    "allow_short": False,
}
EPS = 1e-9
FRESH_MINUTES = 15
IST_OFFSET = datetime.timedelta(hours=5, minutes=30)
SETUP_WORDS = {"orb": "opening-range breakout", "flag": "flag", "bounce": "oversold bounce"}


class SizeError(Exception):
    pass


# ---------------------------------------------------------------- time (IST, UTC+05:30)

def to_ist(utc):
    return utc.replace(tzinfo=None) + IST_OFFSET


def ist_to_utc(local):
    return local.replace(tzinfo=None) - IST_OFFSET


def parse_now(text):
    """ISO time -> naive UTC. A time without an offset is taken as IST."""
    if not text:
        return datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0, tzinfo=None)
    t = text.strip()
    if t.upper().endswith(" IST"):
        t = t[:-4].strip()
    t = t.replace("Z", "+00:00")
    try:
        dt = datetime.datetime.fromisoformat(t)
    except ValueError:
        raise SizeError('--now wants an IST time like "2026-12-11 10:00" or ...Z (UTC)')
    if dt.tzinfo is None:
        return ist_to_utc(dt)
    return (dt - dt.utcoffset()).replace(tzinfo=None)


def parse_utc(text):
    if not text:
        return None
    try:
        dt = datetime.datetime.fromisoformat(str(text).strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is not None:
        dt = (dt - dt.utcoffset()).replace(tzinfo=None)
    return dt


def utc_iso(now_utc=None):
    now_utc = now_utc or datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
    return now_utc.replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")


# ---------------------------------------------------------------- inputs

def normalize_symbol(sym):
    s = (sym or "").strip().upper()
    for pfx in ("NSE:", "BSE:", "NFO:", "BFO:"):
        if s.startswith(pfx):
            s = s[len(pfx):]
            break
    if s.endswith(".NS") or s.endswith(".BO"):
        s = s[:-3]
    return s


def read_json(path, what):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except FileNotFoundError:
        raise SizeError("no %s at %s" % (what, path))
    except json.JSONDecodeError as e:
        raise SizeError("%s is not valid JSON: %s" % (path, e))


def load_config(path):
    cfg = dict(DEFAULTS)
    if path and os.path.exists(path):
        cfg.update(read_json(path, "config"))
    return cfg


def _f(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def parse_weights(data):
    if isinstance(data, dict) and "weights" in data:
        data = data["weights"]
    rows = []
    if isinstance(data, dict):
        for t, w in data.items():
            rows.append({"ticker": t, "name": "", "weight": w})
    elif isinstance(data, list):
        for i, r in enumerate(data):
            if not isinstance(r, dict):
                raise SizeError("weights[%d] is not an object" % i)
            t = r.get("ticker") or r.get("symbol") or r.get("tradingsymbol")
            w = r.get("weight", r.get("weight_pct", r.get("pct")))
            if not t or w is None:
                raise SizeError("weights[%d] needs a symbol and a weight" % i)
            rows.append({"ticker": t, "name": r.get("name", ""), "weight": w})
    else:
        raise SizeError("weights must be a list or an object")
    out = []
    for r in rows:
        try:
            w = float(r["weight"])
        except (TypeError, ValueError):
            raise SizeError("weight for %s is not a number: %r" % (r["ticker"], r["weight"]))
        out.append({"ticker": normalize_symbol(str(r["ticker"])), "name": r["name"] or "", "weight": w})
    return out


def weights_from_arg(text):
    out = {}
    for part in text.split(","):
        part = part.strip()
        if not part:
            continue
        if "=" not in part:
            raise SizeError("--weights wants SYMBOL=WEIGHT pairs, got %r" % part)
        t, w = part.split("=", 1)
        out[normalize_symbol(t)] = w.strip()
    return out


def load_prices(path):
    if not path:
        return {}
    data = read_json(path, "prices")
    prices = data.get("prices", data) if isinstance(data, dict) else {}
    out = {}
    for t, p in prices.items():
        try:
            out[normalize_symbol(str(t))] = float(p)
        except (TypeError, ValueError):
            continue
    return out


def price_time(doc, sym):
    det = ((doc or {}).get("detail") or {}).get(sym) or {}
    for key in ("time", "fetched"):
        t = parse_utc(det.get(key))
        if t:
            return t
    return parse_utc((doc or {}).get("as_of"))


def fresh_price(doc, sym, now_utc, minutes=FRESH_MINUTES):
    if not isinstance(doc, dict):
        return None, None, False
    p = _f((doc.get("prices") or {}).get(sym))
    if p is None or p <= 0:
        return None, None, False
    t = price_time(doc, sym)
    if t is None:
        return p, None, False
    age = (now_utc - t).total_seconds()
    return p, t, -60 <= age <= minutes * 60


# ---------------------------------------------------------------- money, NSE ticks & Indian charges

def round_paise(x):
    return math.floor(float(x) * 100 + 0.5 + EPS) / 100.0


# NSE tick bands since 15 Apr 2025 (F&O stocks, cash and F&O segments): (upper bound, tick).
TICK_BANDS = ((1000.0, 0.05), (5000.0, 0.10), (10000.0, 0.50), (20000.0, 1.00), (None, 5.00))


def tick_for(price):
    """NSE tick size: ₹0.01 under ₹250, then ₹0.05 / 0.10 / 0.50 / 1 / 5 by price band."""
    p = float(price)
    if p < 250.0:
        return 0.01
    for upto, tick in TICK_BANDS:
        if upto is None or p <= upto:
            return tick


def round_tick(x, step=None):
    step = step or tick_for(x)
    return round(math.floor(float(x) / step + 0.5 + EPS) * step, 2)


def floor_tick(x, step=None):
    step = step or tick_for(x)
    return round(math.floor(float(x) / step + EPS) * step, 2)


def shares_for(inr, per_share):
    u, p = int(round(float(inr) * 100)), int(round(float(per_share) * 100))
    if p <= 0 or u <= 0:
        return 0
    return u // p


def _price(x):
    return "%.2f" % round_paise(x)


def _num(x):
    x = round(float(x), 2)
    if abs(x - round(x)) < 0.005:
        return str(int(round(x)))
    return "%.2f" % x


def money(x):
    x = float(x)
    if abs(x - round(x)) < 0.005:
        return "\u20b9" + "{:,.0f}".format(round(x))
    return "\u20b9" + "{:,.2f}".format(x)


# Zerodha 2026 equity rate card (zerodha.com/charges): exchange txn fee by exchange, and the
# flat DP charge (₹3.5 CDSL + ₹9.5 Zerodha + ₹2.34 GST) per scrip on a day delivery shares are sold.
TXN_RATE = {"NSE": 0.0000307, "BSE": 0.0000375}
DP_CHARGE_INR = 15.34


def indian_charges(buy_price, sell_price, qty, product="MIS", exchange="NSE"):
    """Round-trip charges in INR on Zerodha's 2026 equity rate card (incl. CNC DP charge)."""
    prod = str(product or "MIS").upper()
    q = int(qty)
    buy_val = round_paise(buy_price * q)
    sell_val = round_paise(sell_price * q)
    turnover = round_paise(buy_val + sell_val)
    if prod == "CNC":
        brokerage = 0.0
        stt = round_paise(0.001 * turnover)          # 0.1% both sides delivery
        stamp = round_paise(0.00015 * buy_val)       # 0.015% buy side
    else:
        b_buy = min(20.0, 0.0003 * buy_val)
        b_sell = min(20.0, 0.0003 * sell_val)
        brokerage = round_paise(b_buy + b_sell)
        stt = round_paise(0.00025 * sell_val)        # 0.025% sell side intraday
        stamp = round_paise(0.00003 * buy_val)       # 0.003% buy side
    exchange_txn = round_paise(TXN_RATE.get(str(exchange or "NSE").upper(), TXN_RATE["NSE"]) * turnover)
    sebi = round_paise(0.000001 * turnover)           # ₹10 / crore
    gst = round_paise(0.18 * (brokerage + exchange_txn + sebi))
    dp = DP_CHARGE_INR if prod == "CNC" and q > 0 else 0.0  # delivery sell debits the demat
    total = round_paise(brokerage + stt + exchange_txn + sebi + stamp + gst + dp)
    breakeven = round_paise(buy_price + (total / q)) if q > 0 else round_paise(buy_price)
    return {
        "product": prod,
        "turnover": turnover,
        "brokerage": brokerage,
        "stt": stt,
        "exchange_txn": exchange_txn,
        "sebi": sebi,
        "stamp": stamp,
        "gst": gst,
        "dp": dp,
        "total": total,
        "breakeven": breakeven,
        "points_to_breakeven": round_paise(total / q) if q > 0 else 0.0,
    }


def sl_limit_price(stop_trigger, tick=None):
    """Protective SL limit price slightly under trigger (0.1% or 2 ticks buffer) rounded to NSE tick."""
    t = tick or tick_for(stop_trigger)
    buf = max(2 * t, float(stop_trigger) * 0.001)
    lim = floor_tick(max(t, float(stop_trigger) - buf), t)
    return lim if lim < stop_trigger else round(stop_trigger - t, 2)


def _portfolio_equity(portfolio, prices=None):
    """Return (cash, values_by_symbol, total_equity) using the same valuation rule as trader-risk/check.py."""
    if not isinstance(portfolio, dict) or _f(portfolio.get("cash")) is None:
        return None, {}, None
    pf_cash = float(_f(portfolio["cash"]))
    shares, values = {}, {}
    pmap = prices or {}
    for p in portfolio.get("positions", []) or []:
        t = normalize_symbol(str(p.get("tradingsymbol") or p.get("ticker") or p.get("symbol") or ""))
        if not t:
            continue
        lots = p.get("lots") or []
        lot_sum = sum(_f(l.get("shares")) or 0.0 for l in lots)
        n = _f(p.get("shares", p.get("qty", p.get("quantity"))))
        if n is None:
            n = lot_sum
        shares[t] = shares.get(t, 0.0) + n
        if pmap.get(t):
            values[t] = shares[t] * float(pmap[t])
        else:
            basis = sum(_f(l.get("cost")) or 0.0 for l in lots)
            values[t] = values.get(t, 0.0) + basis
    return pf_cash, values, round(pf_cash + sum(values.values()), 2)


# ---------------------------------------------------------------- plan mode (default)

def size_trade(plan, cfg, budget=None, limit=None, price=None, cash=None, today=None,
               portfolio=None, prices=None, tick_size=None):
    """Pure function: one NSE/BSE plan + rules -> sizing dict including exact Indian charges."""
    c = dict(DEFAULTS)
    c.update(cfg or {})
    if not isinstance(plan, dict):
        raise SizeError("the plan is not a JSON object")
    sym = normalize_symbol(str(plan.get("symbol") or ""))
    if not sym:
        raise SizeError("the plan has no symbol (run trader-exit)")
    side = str(plan.get("side") or "buy").strip().lower()
    if side != "buy":
        raise SizeError("this pack sizes long (BUY) NSE day trades only; the plan says %r" % side)
    if today and plan.get("date") and str(plan["date"]) != today:
        raise SizeError("the plan is for %s and today is %s IST: make a new plan with trader-exit"
                        % (plan["date"], today))
    entry_plan, stop, target = _f(plan.get("entry")), _f(plan.get("stop")), _f(plan.get("target"))
    for name, v in (("entry", entry_plan), ("stop", stop), ("target", target)):
        if v is None or v <= 0:
            raise SizeError("the plan needs a positive %s (run trader-exit)" % name)
    blocked = {normalize_symbol(str(b)) for b in (c.get("blocked") or [])}
    if sym in blocked:
        raise SizeError("%s is on your blocked list" % sym)

    exchange = str(plan.get("exchange") or c.get("exchange") or "NSE").strip().upper()
    if exchange not in ("NSE", "BSE"):
        raise SizeError("exchange must be NSE or BSE, got %r" % exchange)

    budget_override = budget
    budget = float(budget if budget is not None else (c.get("budget") or 0))
    pf_cash, pf_values, pf_total = _portfolio_equity(portfolio, prices)
    if budget <= 0 and pf_total is not None and pf_total > 0:
        budget = pf_total
    if budget <= 0:
        raise SizeError('no budget: pass --budget or set "budget" in trader/config.json')
    buf_pct = float(c.get("cash_buffer_pct") or 0)
    if not 0 <= buf_pct < 100:
        raise SizeError("cash_buffer_pct must be between 0 and 100")

    cfg_ticks = {normalize_symbol(str(tk)): _f(tv)
                 for tk, tv in ((c.get("tick_sizes") or {}).items()) if _f(tv) and _f(tv) > 0}
    tick = _f(tick_size) or cfg_ticks.get(sym) or _f(plan.get("tick_size")) or tick_for(entry_plan)
    if tick <= 0:
        raise SizeError("tick_size must be above 0")
    tick = round(float(tick), 4)
    if limit is not None:
        ref, ref_from = round_tick(limit, tick), "limit"
    elif price is not None and round_paise(price) > round_paise(entry_plan):
        ref, ref_from = round_paise(price), "price"
    else:
        ref, ref_from = round_tick(entry_plan, tick), "plan"
    stop, target = floor_tick(stop, tick), round_tick(target, tick)
    if stop >= ref:
        raise SizeError("the stop %s is not below the entry %s; a long trade needs its stop underneath"
                        % (_price(stop), _price(ref)))
    if target <= ref:
        raise SizeError("the target %s is not above the entry %s: the move has already happened. "
                        "Skip it or make a new plan with trader-exit" % (_price(target), _price(ref)))
    sl_lim = sl_limit_price(stop, tick)
    risk_p = int(round((ref - stop) * 100))
    worst_risk_p = int(round((ref - sl_lim) * 100))
    reward_p = int(round((target - ref) * 100))
    risk = risk_p / 100.0
    worst_risk = worst_risk_p / 100.0

    held_value = pf_values.get(sym, 0.0)
    if pf_total is not None:
        equity_base = min(budget, pf_total) if budget_override is not None else pf_total
        cash_buffer = round(pf_total * buf_pct / 100.0, 2)
        available = pf_cash - cash_buffer
        cash_note = ("cash %s in trader/portfolio.json minus %s (%s%% of %s account)"
                     % (money(pf_cash), money(cash_buffer), _num(buf_pct), money(pf_total)))
        if budget_override is not None:
            b_buf = round(budget * buf_pct / 100.0, 2)
            if budget - b_buf < available - 0.005:
                cash_buffer = b_buf
                available = budget - b_buf
                cash_note = "budget %s minus %s cash buffer" % (money(budget), money(cash_buffer))
    else:
        equity_base = budget
        cash_buffer = round(budget * buf_pct / 100.0, 2)
        available = budget - cash_buffer
        cash_note = "budget %s minus %s cash buffer" % (money(budget), money(cash_buffer))
        if cash is not None and cash - cash_buffer < available - 0.005:
            available = cash - cash_buffer
            cash_note = "cash %s in trader/portfolio.json minus %s buffer" % (money(cash), money(cash_buffer))
    available = max(round(available, 2), 0.0)

    limits = []
    max_loss = _f(c.get("max_loss_per_trade_inr"))
    if max_loss:
        limits.append({"name": "max loss", "inr": max_loss, "per": worst_risk,
                       "shares": shares_for(max_loss, worst_risk),
                       "how": "%s max loss / %s SL-limit risk a share" % (money(max_loss), money(worst_risk))})
    cap_pct = _f(c.get("max_position_pct"))
    if cap_pct:
        gross_cap = round(equity_base * cap_pct / 100.0, 2)
        cap = max(round(gross_cap - held_value, 2), 0.0)
        cap_how = (("%s%% of %s minus %s held = %s / %s"
                    % (_num(cap_pct), money(equity_base), money(held_value), money(cap), money(ref)))
                   if held_value > 0.005
                   else ("%s%% of %s = %s / %s" % (_num(cap_pct), money(equity_base), money(cap), money(ref))))
        limits.append({"name": "position cap", "inr": cap, "per": ref, "shares": shares_for(cap, ref),
                       "how": cap_how})
    max_order = _f(c.get("max_order_inr"))
    if max_order:
        limits.append({"name": "max order", "inr": max_order, "per": ref, "shares": shares_for(max_order, ref),
                       "how": "%s / %s" % (money(max_order), money(ref))})
    limits.append({"name": "cash", "inr": available, "per": ref, "shares": shares_for(available, ref),
                   "how": "%s = %s / %s" % (cash_note, money(available), money(ref))})

    qty = max(0, min(l["shares"] for l in limits))
    bound = [l["name"] for l in limits if l["shares"] == qty]
    for l in limits:
        l["binds"] = l["name"] == bound[0]
    cost = round(qty * ref, 2)
    trigger_loss = round(qty * risk_p / 100.0, 2)
    loss = round(qty * worst_risk_p / 100.0, 2)
    gross_gain = round(qty * reward_p / 100.0, 2)
    product = str(plan.get("product") or c.get("product") or "MIS").upper()

    charges_at_stop = indian_charges(ref, sl_lim, qty, product, exchange) if qty > 0 else None
    charges_at_target = indian_charges(ref, target, qty, product, exchange) if qty > 0 else None
    charges_flat = indian_charges(ref, ref, qty, product, exchange) if qty > 0 else None
    net_max_loss = round(loss + charges_at_stop["total"], 2) if charges_at_stop else 0.0
    net_target_profit = round(gross_gain - charges_at_target["total"], 2) if charges_at_target else 0.0
    net_rr = round(net_target_profit / net_max_loss, 2) if net_max_loss > 0 else 0.0

    refusal = None
    if qty == 0:
        if bound[0] == "max loss":
            refusal = ("one share risks up to %s if the SL fills at its %s limit (entry %s, trigger %s), "
                       "more than your %s max loss per trade. No order. Skip this trade, or plan a closer "
                       "stop with trader-exit."
                       % (money(worst_risk), money(sl_lim), money(ref), money(stop), money(max_loss)))
        else:
            refusal = ("one share of %s costs %s, more than your %s limit (%s). No order."
                       % (sym, money(ref), bound[0], limits[[l["name"] for l in limits].index(bound[0])]["how"]))
    elif _f(c.get("min_reward_risk")) and reward_p < _f(c["min_reward_risk"]) * risk_p - EPS:
        refusal = ("reward:risk %.2f (target %s, entry %s, stop %s) is under your minimum %s, so trader-risk "
                   "would block it. No order. Skip it, or make a new plan with trader-exit."
                   % (reward_p / float(risk_p), _price(target), _price(ref), _price(stop), _num(c["min_reward_risk"])))
    elif cost < float(c.get("min_order_inr") or 0) - 0.005:
        refusal = ("%d share%s of %s is %s, under your %s minimum order. No order."
                   % (qty, "" if qty == 1 else "s", sym, money(cost), money(c["min_order_inr"])))
    return {
        "exchange": exchange, "product": product,
        "symbol": sym, "side": "BUY", "setup": plan.get("setup", ""), "date": plan.get("date"),
        "entry_time": plan.get("entry_time", ""), "entry_plan": round_tick(entry_plan, tick), "tick_size": tick,
        "entry": ref, "entry_from": ref_from, "stop": stop, "stop_limit": sl_lim, "target": target,
        "risk_per_share": risk, "worst_risk_per_share": worst_risk,
        "reward_risk": round(reward_p / float(risk_p), 2),
        "net_reward_risk": net_rr, "net_max_loss": net_max_loss, "net_target_profit": net_target_profit,
        "charges_at_stop": charges_at_stop, "charges_at_target": charges_at_target, "charges_flat": charges_flat,
        "breakeven": charges_flat["breakeven"] if charges_flat else ref,
        "stop_label": plan.get("stop_label", ""), "target_label": plan.get("target_label", ""),
        "budget": equity_base, "cash_buffer_pct": buf_pct, "cash_buffer": cash_buffer, "cash_available": available,
        "max_loss_per_trade_inr": max_loss, "limits": limits, "qty": qty, "bound_by": bound[0],
        "cost": cost, "trigger_max_loss": trigger_loss, "max_loss": loss,
        "flat_by": plan.get("flat_by") or c.get("flat_by"),
        "order_type": "LIMIT" if limit is not None else "MARKET", "refusal": refusal,
    }


def kite_order(s):
    """Zerodha Kite / NSE entry order plus separate protective exit leg specs & charges."""
    if s["refusal"] or s["qty"] <= 0:
        return None
    qty = int(s["qty"])
    exch = str(s.get("exchange") or "NSE").strip().upper()
    sl_lim = s.get("stop_limit") or sl_limit_price(s["stop"], s.get("tick_size"))
    w_risk = s.get("worst_risk_per_share") or s["risk_per_share"]
    o = {
        "variety": "regular",
        "exchange": exch,
        "tradingsymbol": s["symbol"],
        "transaction_type": "BUY",
        "quantity": qty,
        "product": s["product"],
        "order_type": s["order_type"],
        "validity": "DAY",
    }
    if s["order_type"] == "LIMIT":
        o["price"] = s["entry"]
    setup = SETUP_WORDS.get(s["setup"], s["setup"] or "day trade")
    why = ("%s on %s:%s: %d shares (%s), bound by your %s (%d x %s = %s gross, %s net incl. charges at SL limit)"
           % (setup, exch, s["symbol"], qty, s["product"],
              {"max loss": "%s max loss per trade" % money(s["max_loss_per_trade_inr"] or 0),
               "position cap": "position cap", "max order": "max order",
               "cash": "cash after buffer"}[s["bound_by"]],
              qty, money(w_risk), money(s["max_loss"]), money(s["net_max_loss"])))
    o["stop_loss"] = {
        "variety": "regular",
        "exchange": exch,
        "tradingsymbol": s["symbol"],
        "transaction_type": "SELL",
        "quantity": qty,
        "product": s["product"],
        "order_type": "SL",
        "validity": "DAY",
        "trigger_price": s["stop"],
        "price": sl_lim,
    }
    o["take_profit"] = {
        "variety": "regular",
        "exchange": exch,
        "tradingsymbol": s["symbol"],
        "transaction_type": "SELL",
        "quantity": qty,
        "product": s["product"],
        "order_type": "LIMIT",
        "validity": "DAY",
        "price": s["target"],
    }
    o["charges"] = s["charges_at_target"]
    o["why"] = why
    o["plan"] = {
        "entry": s["entry"], "stop": s["stop"], "stop_limit": sl_lim, "target": s["target"],
        "tick_size": s["tick_size"],
        "risk_per_share": s["risk_per_share"], "worst_risk_per_share": w_risk,
        "max_loss": s["max_loss"], "net_max_loss": s["net_max_loss"],
        "net_reward_risk": s["net_reward_risk"], "breakeven": s["breakeven"],
        "setup": s["setup"], "entry_time": s["entry_time"], "flat_by": s["flat_by"],
    }
    if s.get("date"):
        o["plan"]["date"] = s["date"]
    return o


def plan_report(s, order, notes=()):
    lines = []
    setup = SETUP_WORDS.get(s["setup"], s["setup"] or "setup")
    lines.append("NSE:%s BUY (%s), %s, entry %s%s" % (
        s["symbol"], s["product"], setup, money(s["entry_plan"]),
        (" at " + s["entry_time"] + " IST") if s["entry_time"] else ""))
    lines.append("Stop %s%s (SL limit %s). Target %s%s." % (
        money(s["stop"]), (": " + s["stop_label"]) if s["stop_label"] else "",
        money(s["stop_limit"]),
        money(s["target"]), (": " + s["target_label"]) if s["target_label"] else ""))
    for n in notes:
        lines.append(n)
    src = {"plan": "the plan's entry", "price": "the latest price, above the plan's entry",
           "limit": "your limit price"}[s["entry_from"]]
    lines.append("Sized at %s (%s). Trigger risk %s/share (%s/share at SL limit). Gross R:R %.2f."
                 % (money(s["entry"]), src, money(s["risk_per_share"]),
                    money(s["worst_risk_per_share"]), s["reward_risk"]))
    lines.append("")
    lines.append("Limits (whole NSE shares; the smallest one wins):")
    for l in s["limits"]:
        lines.append("  %-13s %-60s %4d shares%s" % (l["name"], l["how"], l["shares"],
                                                       "  <- binds" if l["binds"] else ""))
    lines.append("")
    if order is None:
        lines.append("No order: " + s["refusal"])
        lines.append("Education and tooling, not financial advice.")
        return "\n".join(lines)
    ch = s["charges_at_target"]
    cs = s["charges_at_stop"]
    lines.append("Size: %d shares of NSE:%s = %s at %s." % (s["qty"], s["symbol"], money(s["cost"]), money(s["entry"])))
    lines.append("Conditional max loss if SL fills at limit %s: %d x %s = %s gross (%s at trigger %s). "
                 "Net max loss incl. charges: %s."
                 % (money(s["stop_limit"]), s["qty"], money(s["worst_risk_per_share"]), money(s["max_loss"]),
                    money(s["trigger_max_loss"]), money(s["stop"]), money(s["net_max_loss"])))
    lines.append("Exact Indian %s round-trip charges (at target): %s "
                 "(brokerage %s, STT %s, NSE txn %s, SEBI %s, stamp %s, GST %s%s)."
                 % (s["product"], money(ch["total"]), money(ch["brokerage"]), money(ch["stt"]),
                    money(ch["exchange_txn"]), money(ch["sebi"]), money(ch["stamp"]), money(ch["gst"]),
                    (", DP %s" % money(ch["dp"])) if ch.get("dp") else ""))
    lines.append("Breakeven price: %s (+%s/share). Net R:R after charges: %.2f (at stop charges %s)."
                 % (money(s["breakeven"]), money(s["charges_flat"]["points_to_breakeven"]),
                    s["net_reward_risk"], money(cs["total"])))
    lines.append("A stop-limit is conditional, not guaranteed: if price gaps or circuit-locks below %s, "
                 "the SL does not fill and loss can exceed %s until you exit."
                 % (money(s["stop_limit"]), money(s["max_loss"])))
    lines.append("")
    lines.append("Proposed NSE / Kite order (nothing has been placed):")
    how = "LIMIT %s" % money(order["price"]) if order["order_type"] == "LIMIT" else "MARKET"
    lines.append("  Entry:      BUY %d NSE:%s, %s, %s, DAY" % (order["quantity"], order["tradingsymbol"],
                                                                how, order["product"]))
    lines.append("  Stop leg:   SELL %d NSE:%s, SL trigger %s / limit %s, %s, DAY"
                 % (order["quantity"], order["tradingsymbol"], money(order["stop_loss"]["trigger_price"]),
                    money(order["stop_loss"]["price"]), order["product"]))
    lines.append("  Target leg: SELL %d NSE:%s, LIMIT %s, %s, DAY"
                 % (order["quantity"], order["tradingsymbol"], money(order["take_profit"]["price"]),
                    order["product"]))
    lines.append("  WARNING: On NSE MIS, SL and Target are separate orders (NOT OCO). Cancel the opposite leg "
                 "immediately when one fills so you do not accidentally go short.")
    if s["flat_by"]:
        lines.append("Flat by %s IST: anything still open gets closed ahead of ~15:20 broker MIS auto-square-off."
                     % s["flat_by"])
    lines.append("")
    lines.append("Next: trader-risk checks it, then trader-broker asks you yes or no.")
    lines.append("Education and tooling, not financial advice.")
    return "\n".join(lines)


# ---------------------------------------------------------------- weights mode (CNC delivery split)

def normalise(rows, blocked=(), top=None):
    blocked = {normalize_symbol(str(b)) for b in (blocked or [])}
    dropped, keep, seen = [], [], set()
    for r in rows:
        if r["ticker"] in seen:
            raise SizeError("%s is listed twice in the weights" % r["ticker"])
        seen.add(r["ticker"])
        if r["ticker"] in blocked:
            dropped.append({"ticker": r["ticker"], "reason": "on your blocked list"})
        elif r["weight"] <= 0:
            dropped.append({"ticker": r["ticker"], "reason": "weight is zero or negative"})
        else:
            keep.append(dict(r))
    keep.sort(key=lambda r: -r["weight"])
    if top:
        for r in keep[top:]:
            dropped.append({"ticker": r["ticker"], "reason": "outside the top %d" % top})
        keep = keep[:top]
    total = sum(r["weight"] for r in keep)
    for r in keep:
        r["source_weight"] = r["weight"]
        r["weight"] = 100.0 * r["weight"] / total if total else 0.0
    return keep, dropped


def allocate(rows, investable, cap):
    alloc, capped = {}, set()
    active = [r for r in rows]
    money_left = investable
    while active:
        wsum = sum(r["weight"] for r in active)
        trial = {r["ticker"]: money_left * r["weight"] / wsum for r in active}
        over = [r for r in active if trial[r["ticker"]] > cap + EPS]
        if not over:
            alloc.update(trial)
            break
        for r in over:
            alloc[r["ticker"]] = cap
            capped.add(r["ticker"])
            money_left -= cap
        active = [r for r in active if r["ticker"] not in capped]
        if money_left <= EPS:
            for r in active:
                alloc[r["ticker"]] = 0.0
            break
    return alloc, capped


def round_to_unit(exact, capped, order, cap, unit):
    def units(x):
        return int(math.floor(x / unit + EPS))

    cap_u = units(cap)
    total_u = units(sum(exact.values()))
    out = {}
    for t, v in exact.items():
        out[t] = cap_u if t in capped else int(math.floor(v / unit + 0.5 + EPS))
    diff = total_u - sum(out.values())
    takers = [t for t in order if t not in capped]
    guard = 0
    while diff != 0 and takers and guard < 100000:
        moved = False
        for t in takers:
            if diff == 0:
                break
            if diff > 0 and out[t] + 1 <= cap_u:
                out[t] += 1
                diff -= 1
                moved = True
            elif diff < 0 and out[t] > 0:
                out[t] -= 1
                diff += 1
                moved = True
        if not moved:
            break
        guard += 1
    return {t: round(u * unit, 2) for t, u in out.items()}


def whole_shares(inr_map, prices, order, cap, cash, per_caps=None):
    shares = {}
    for t in order:
        tc = per_caps.get(t, cap) if per_caps else cap
        lim_inr = min(inr_map[t], tc)
        shares[t] = int(math.floor(lim_inr / prices[t] + EPS)) if lim_inr > 0 else 0
    spent = sum(shares[t] * prices[t] for t in order)
    left = cash - spent
    while True:
        best, gap = None, None
        for t in order:
            p = prices[t]
            tc = per_caps.get(t, cap) if per_caps else cap
            if p > left + EPS or (shares[t] + 1) * p > tc + EPS:
                continue
            g = inr_map[t] - shares[t] * p
            if best is None or g > gap + EPS:
                best, gap = t, g
        if best is None:
            break
        shares[best] += 1
        left -= prices[best]
    return shares


def size(rows, cfg, budget=None, prices=None, whole=True, top=None, portfolio=None):
    """Weights mode (whole NSE/BSE CNC shares only)."""
    exchange = str((cfg or {}).get("exchange") or "NSE").strip().upper()
    if exchange not in ("NSE", "BSE"):
        raise SizeError("exchange must be NSE or BSE, got %r" % exchange)
    budget_override = budget
    budget = float(budget if budget is not None else (cfg.get("budget") or 0))
    prices = prices or {}
    pf_cash, pf_values, pf_total = _portfolio_equity(portfolio, prices)
    if budget <= 0 and pf_total is not None and pf_total > 0:
        budget = pf_total
    if budget <= 0:
        raise SizeError('no budget: pass --budget or set "budget" in trader/config.json')
    buf_pct = float(cfg.get("cash_buffer_pct", 10))
    cap_pct = float(cfg.get("max_position_pct", 25))
    min_order = float(cfg.get("min_order_inr", 500) or 0)
    if not 0 <= buf_pct < 100:
        raise SizeError("cash_buffer_pct must be between 0 and 100")
    if not 0 < cap_pct <= 100:
        raise SizeError("max_position_pct must be above 0 and at most 100")

    keep, dropped = normalise(rows, cfg.get("blocked"), top)
    if not keep:
        raise SizeError("nothing to size: no weights left after the blocked list")

    missing = [r["ticker"] for r in keep if not prices.get(r["ticker"])]
    if missing:
        raise SizeError("NSE whole shares need a price for: %s (add them to trader/prices.json, "
                        "e.g. with trader-alerts: alerts.py quote %s --write)"
                        % (", ".join(missing), " ".join(missing)))

    # Recompute equity with resolved prices
    pf_cash, pf_values, pf_total = _portfolio_equity(portfolio, prices)
    if pf_total is not None:
        equity_base = min(budget, pf_total) if budget_override is not None else pf_total
        cash_buffer = round(pf_total * buf_pct / 100.0, 2)
        investable = max(0.0, round(pf_cash - cash_buffer, 2))
        if budget_override is not None:
            b_buf = round(budget * buf_pct / 100.0, 2)
            if budget - b_buf < investable:
                cash_buffer = b_buf
                investable = max(0.0, round(budget - b_buf, 2))
    else:
        equity_base = budget
        cash_buffer = round(budget * buf_pct / 100.0, 2)
        investable = round(budget - cash_buffer, 2)
    cap = round(equity_base * cap_pct / 100.0, 2)
    per_caps = {r["ticker"]: max(0.0, round(cap - pf_values.get(r["ticker"], 0.0), 2)) for r in keep}

    while True:
        live = [dict(r) for r in keep]
        tot = sum(r["source_weight"] for r in live)
        for r in live:
            r["weight"] = 100.0 * r["source_weight"] / tot
        exact, capped = allocate(live, investable, cap)
        for t in list(exact):
            if exact[t] > per_caps.get(t, cap) + EPS:
                exact[t] = per_caps[t]
                capped.add(t)
        order = [r["ticker"] for r in sorted(live, key=lambda r: -exact[r["ticker"]])]
        inr_map = round_to_unit(exact, capped, order, cap, 0.01)
        shares = whole_shares(inr_map, prices, order, cap, min(investable, sum(inr_map.values())), per_caps)
        inr_map = {t: round(shares[t] * prices[t], 2) for t in order}
        small = [r for r in live if inr_map[r["ticker"]] < min_order - EPS]
        if not small:
            break
        worst = min(small, key=lambda r: (r["source_weight"], r["ticker"]))
        if shares[worst["ticker"]] == 0 and prices.get(worst["ticker"], 0) > 0:
            reason = ("one share costs %s, more than its slice; NSE equities trade in whole shares only"
                      % money(prices[worst["ticker"]]))
        else:
            reason = "its slice (%s) is under your %s minimum order" % (
                money(inr_map[worst["ticker"]]), money(min_order))
        dropped.append({"ticker": worst["ticker"], "reason": reason})
        keep = [r for r in keep if r["ticker"] != worst["ticker"]]
        if not keep:
            raise SizeError("every slice is under your minimum order; raise the budget or hold fewer stocks")

    positions = []
    for r in sorted(live, key=lambda r: -r["weight"]):
        t = r["ticker"]
        positions.append({
            "symbol": t, "name": r["name"], "weight": round(r["weight"], 2),
            "source_weight": r["source_weight"], "inr": inr_map[t],
            "price": prices[t], "shares": shares[t], "capped": t in capped,
        })
    invested = round(sum(p["inr"] for p in positions), 2)
    return {
        "exchange": exchange, "currency": "INR",
        "budget": equity_base, "cash_buffer_pct": buf_pct, "cash_buffer": cash_buffer,
        "investable": investable, "max_position_pct": cap_pct, "cap": cap,
        "min_order_inr": min_order, "whole_shares": True,
        "positions": positions, "invested": invested,
        "idle": round(investable - invested, 2), "dropped": dropped,
    }


def orders_from(result, source=""):
    exch = str(result.get("exchange") or "NSE").strip().upper()
    out = []
    for p in result["positions"]:
        if p["shares"] <= 0:
            continue
        why = "%.2f%% of the CNC split" % p["weight"]
        if source:
            why = "%s, weights from %s" % (why, source)
        if p["capped"]:
            why += "; capped at %s%% of %s budget" % (_num(result["max_position_pct"]), money(result["budget"]))
        out.append({
            "variety": "regular",
            "exchange": exch,
            "tradingsymbol": p["symbol"],
            "transaction_type": "BUY",
            "quantity": int(p["shares"]),
            "product": "CNC",
            "order_type": "MARKET",
            "validity": "DAY",
            "why": why,
        })
    return out


def report(result, orders, source=""):
    r = result
    lines = []
    if source:
        lines.append("Weights from: %s" % source)
    lines.append("NSE CNC Budget %s, cash buffer %s%% = %s, investing %s, cap %s%% = %s per stock"
                 % (money(r["budget"]), _num(r["cash_buffer_pct"]), money(r["cash_buffer"]),
                    money(r["investable"]), _num(r["max_position_pct"]), money(r["cap"])))
    lines.append("")
    lines.append("%-12s %-22s %8s %12s %10s %8s  note" % ("symbol", "name", "weight", "INR", "price", "shares"))
    for p in r["positions"]:
        row = "%-12s %-22s %7.2f%% %12s %10s %8d" % (
            p["symbol"], (p["name"] or "")[:22], p["weight"], money(p["inr"]), money(p["price"]), p["shares"])
        if p["capped"]:
            row += "  capped at %s%%" % _num(r["max_position_pct"])
        lines.append(row)
    lines.append("%-12s %-22s %8s %12s" % ("", "invested", "", money(r["invested"])))
    lines.append("%-12s %-22s %8s %12s" % ("", "cash buffer", "", money(r["cash_buffer"])))
    lines.append("%-12s %-22s %8s %12s" % ("", "left idle", "", money(r["idle"])))
    if r["idle"] >= 1:
        lines.append("")
        lines.append("Left idle %s: NSE equities trade in whole shares only." % money(r["idle"]))
    for d in r["dropped"]:
        lines.append("Dropped %s: %s" % (d["ticker"], d["reason"]))
    lines.append("")
    lines.append("Proposed NSE CNC orders (nothing has been placed):")
    for o in orders:
        lines.append("  %s %d NSE:%s, %s, %s, %s" % (
            o["transaction_type"], o["quantity"], o["tradingsymbol"], o["order_type"], o["product"], o["validity"]))
    lines.append("")
    lines.append("These CNC buys have no stop. trader-risk blocks them while \"require_stop\" is true.")
    lines.append("Next: trader-risk checks every order, then trader-broker asks you yes or no for each one.")
    lines.append("Education and tooling, not financial advice.")
    return "\n".join(lines)


# ---------------------------------------------------------------- orders file

def write_orders(path, orders, cfg, source="", now_utc=None, exchange=None):
    d = os.path.dirname(path)
    if d:
        os.makedirs(d, exist_ok=True)
    exch = str(exchange or (orders[0].get("exchange") if orders else None) or cfg.get("exchange") or "NSE").upper()
    doc = {
        "created_by": "trader-budget",
        "created_at": utc_iso(now_utc),
        "exchange": exch,
        "currency": "INR",
        "status": "proposed",
        "paper": bool(cfg.get("paper", True)),
        "note": ("Proposals only. Nothing is placed until trader-risk passes each order "
                 "and you say yes to it in the chat."),
        "source": source,
        "orders": orders,
    }
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(doc, fh, indent=2)
        fh.write("\n")
    os.replace(tmp, path)


# ---------------------------------------------------------------- main

def run_plan(a, cfg):
    now = parse_now(a.now)
    today = to_ist(now).date().isoformat()
    plan = read_json(a.plan, "plan (run trader-exit first, or use --weights for a CNC split)")
    limit = None
    if a.limit is not None:
        if a.limit == "plan":
            limit = _f((plan or {}).get("entry"))
        else:
            limit = _f(a.limit)
            if limit is None or limit <= 0:
                raise SizeError("--limit wants an INR price, like --limit 1285.00")
    sym = normalize_symbol(str((plan or {}).get("symbol") or ""))
    notes, price = [], None
    all_prices = {}
    ppath = a.prices or ("trader/prices.json" if os.path.exists("trader/prices.json") else None)
    if ppath:
        pdoc = read_json(ppath, "prices")
        all_prices = load_prices(ppath)
        if limit is None and sym:
            p, t, fresh = fresh_price(pdoc, sym, now)
            if p is not None and fresh:
                price = p
                if round_paise(p) > round_paise(_f(plan.get("entry")) or 0):
                    notes.append("%s last %s (as of %s IST) is above the plan's entry %s, so the risk "
                                 "is bigger: sized at %s." % (sym, money(p), to_ist(t).strftime("%H:%M"),
                                                              money(plan.get("entry")), money(p)))
            elif p is not None:
                notes.append("%s in %s is %s: not used (older than %d minutes). Sized at the plan's entry."
                             % (sym, ppath, ("from " + to_ist(t).strftime("%Y-%m-%d %H:%M") + " IST")
                                if t else "undated", FRESH_MINUTES))
    pf, cash = None, None
    if a.portfolio and os.path.exists(a.portfolio):
        pf = read_json(a.portfolio, "portfolio")
        cash = _f(pf.get("cash")) if isinstance(pf, dict) else None
    s = size_trade(plan, cfg, a.budget, limit, price, cash, today, portfolio=pf, prices=all_prices,
                   tick_size=a.tick_size)
    order = kite_order(s)
    if order and a.write:
        src = "trader/plan.json (%s %s %s)" % (s["symbol"], s["setup"] or "plan", s["date"] or today)
        write_orders(a.write, [order], cfg, src, now, s["exchange"])
    if a.json:
        print(json.dumps({"sizing": s, "orders": [order] if order else [], "notes": notes}, indent=2))
    else:
        print(plan_report(s, order, notes))
        if order and a.write:
            print("Wrote 1 proposed %s order to %s" % (s["exchange"], a.write))
    return 0 if order else 1


def run_weights(a, cfg):
    source = ""
    if a.weights:
        rows = parse_weights(weights_from_arg(a.weights))
    else:
        data = read_json(a.targets, "weights file")
        rows = parse_weights(data)
        if isinstance(data, dict):
            source = data.get("source", "")
    prices = load_prices(a.prices)
    if not prices and os.path.exists("trader/prices.json") and not a.prices:
        prices = load_prices("trader/prices.json")
    pf = None
    if a.portfolio and os.path.exists(a.portfolio):
        pf = read_json(a.portfolio, "portfolio")
    result = size(rows, cfg, a.budget, prices, whole=True, top=a.top, portfolio=pf)
    orders = orders_from(result, source)
    if a.write:
        write_orders(a.write, orders, cfg, source, parse_now(a.now), result["exchange"])
    if a.json:
        print(json.dumps({"result": result, "orders": orders}, indent=2))
    else:
        print(report(result, orders, source))
        if a.write:
            print("Wrote %d proposed %s CNC orders to %s" % (len(orders), result["exchange"], a.write))
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description="NSE Position Sizing & Indian Charges Calculator (trader-budget).")
    ap.add_argument("--plan", default="trader/plan.json", help="the trade plan (default trader/plan.json)")
    ap.add_argument("--config", default="trader/config.json", help="rules (default trader/config.json)")
    ap.add_argument("--budget", type=float, help="override the INR budget in the config")
    ap.add_argument("--limit", nargs="?", const="plan", metavar="PRICE",
                    help="a LIMIT order instead of MARKET, at the plan's entry or at PRICE")
    ap.add_argument("--tick-size", type=float, help="override NSE monthly tick size (e.g. 0.05 or 0.10)")
    ap.add_argument("--prices", help="prices JSON (default trader/prices.json if it exists)")
    ap.add_argument("--portfolio", default="trader/portfolio.json",
                    help="your account; its cash and holdings cap the size if it exists")
    ap.add_argument("--now", help='pretend it is this IST time, e.g. "2026-12-11 10:00"')
    ap.add_argument("--write", nargs="?", const="trader/orders.json", metavar="PATH",
                    help="write the proposed order (default trader/orders.json)")
    ap.add_argument("--json", action="store_true", help="print JSON instead of the report")
    g = ap.add_argument_group("weights mode (CNC delivery split)")
    g.add_argument("--weights", help="inline weights: RELIANCE=30,TCS=30,INFY=40")
    g.add_argument("--targets", help='a weights file: {"weights": [{"ticker", "weight"}]}')
    g.add_argument("--top", type=int, help="keep only the N biggest weights")
    a = ap.parse_args(argv)
    try:
        cfg = load_config(a.config)
        if a.weights or a.targets:
            return run_weights(a, cfg)
        if a.top:
            raise SizeError("--top works with --weights or --targets")
        return run_plan(a, cfg)
    except SizeError as e:
        print("size.py: %s" % e, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
