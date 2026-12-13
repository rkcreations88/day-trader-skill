#!/usr/bin/env python3
"""Order tickets, local paper-trading ledger and decision log for trader-broker
(NSE India / Zerodha Kite). Standard library only.

This tool never talks to a broker and never places a live order. It governs the
three-gate safety flow around your explicit yes:

  show      renders each proposed NSE order as a plain-English ticket showing
            INR cost, itemized Indian charges, breakeven price, gross & net max
            loss, and exact Zerodha Kite place_order JSON (plus separate SL and
            target exit leg specs). READY only if trader-risk passed THIS exact
            order today (matched by fingerprint) and nobody decided on it yet.
  approve   records your explicit yes for ONE order, word for word. Refuses
            "yes to all", "sure", "ok", a yes naming another symbol or amount,
            and any order that is not READY.
  decline   records a no.
  result    records what happened after paper fill or Allow once / Deny card:
            placed (with order id), denied, or failed.
  fill      records a fill in trader/portfolio.json (INR cash and NSE shares).
  flatten   builds an NSE MARKET SELL ticket that closes an open position by
            flat_by (default 15:15 IST, ahead of ~15:20 broker MIS square-off).
  log       prints today's decisions.

Paper trading is the default ("paper": true). Because Zerodha Kite has no free
paper sandbox API, paper mode uses a local simulated ledger after your explicit
yes and refuses live broker MCP calls until you set "paper": false.

Everything is written to trader/state/broker.json (append only). Dates are IST;
--now "2026-12-11 10:00" pins the clock. Never run orders from loops or
schedules (SEBI 2026 retail-algo rules).
"""

import argparse
import datetime
import hashlib
import json
import math
import os
import re
import sys

KITE_FIELDS = (
    "variety", "exchange", "tradingsymbol", "transaction_type", "quantity",
    "product", "order_type", "validity", "price", "trigger_price",
    "disclosed_quantity", "tag",
)
PLAN_RISK_FIELDS = ("entry", "stop", "target")
RISK_DEFAULTS = {
    "budget": None, "cash_buffer_pct": 10, "max_position_pct": 75, "max_order_inr": 75000,
    "min_order_inr": 500, "max_loss_per_trade_inr": 1000, "max_daily_loss_inr": 3000,
    "max_trades_per_day": 3, "max_orders_per_day": 10, "min_reward_risk": 1.0,
    "require_stop": True, "no_entries_before": "09:30", "no_entries_after": "15:00",
    "flat_by": "15:15", "exchange": "NSE", "product": "MIS", "fractional": False,
    "broker": "kite", "paper": True, "blocked": [], "allow_options": False,
    "allow_margin": False, "allow_short": False,
}
_FALLBACK_HOLIDAYS = {
    "2026-01-15": "Municipal Corporation Election - Maharashtra",
    "2026-01-26": "Republic Day", "2026-03-03": "Holi", "2026-03-26": "Shri Ram Navami",
    "2026-03-31": "Shri Mahavir Jayanti", "2026-04-03": "Good Friday",
    "2026-04-14": "Dr. Baba Saheb Ambedkar Jayanti", "2026-05-01": "Maharashtra Day",
    "2026-05-28": "Bakri Id", "2026-06-26": "Muharram", "2026-09-14": "Ganesh Chaturthi",
    "2026-10-02": "Mahatma Gandhi Jayanti", "2026-10-20": "Dussehra",
    "2026-11-10": "Diwali Balipratipada", "2026-11-24": "Prakash Gurpurb Sri Guru Nanak Dev",
    "2026-12-25": "Christmas", "2027-01-26": "Republic Day",
    "2027-03-10": "Id-Ul-Fitr (provisional)", "2027-03-22": "Holi",
    "2027-03-26": "Good Friday", "2027-04-14": "Dr. Baba Saheb Ambedkar Jayanti",
    "2027-04-15": "Shri Ram Navami (provisional)", "2027-04-19": "Shri Mahavir Jayanti (provisional)",
    "2027-05-17": "Bakri Id (provisional)", "2027-06-15": "Muharram (provisional)",
    "2027-09-03": "Ganesh Chaturthi (provisional)", "2027-10-11": "Dussehra (provisional)",
    "2027-10-29": "Diwali Laxmi Pujan (Muhurat session only)",
    "2027-11-15": "Prakash Gurpurb Sri Guru Nanak Dev (provisional)",
}
_FALLBACK_SPECIAL_SESSIONS = {
    "2026-02-01": {"name": "Union Budget special live session", "open": "09:15", "close": "15:30"},
}


def _load_nse_calendar():
    p = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "trader-risk", "nse_calendar.json")
    try:
        with open(p, encoding="utf-8") as fh:
            doc = json.load(fh)
        return (
            dict(doc.get("holidays") or _FALLBACK_HOLIDAYS),
            dict(doc.get("special_sessions") or _FALLBACK_SPECIAL_SESSIONS),
        )
    except (OSError, ValueError, TypeError):
        return dict(_FALLBACK_HOLIDAYS), dict(_FALLBACK_SPECIAL_SESSIONS)


NSE_HOLIDAYS, NSE_SPECIAL_SESSIONS = _load_nse_calendar()
TXN_RATE = {"NSE": 0.0000307, "BSE": 0.0000375}
DP_CHARGE_INR = 15.34
RISK_MAX_AGE_MINUTES = 15
HHMM_RE = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")
OPEN_TIME = datetime.time(9, 15)
CLOSE_TIME = datetime.time(15, 30)
VALIDITY_WORDS = {"DAY": "good for today", "IOC": "immediate or cancel", "TTL": "time to live"}
YES_WORDS = ("yes", "y")
BATCH_WORDS = {"all", "every", "everything", "rest", "remaining", "them", "both", "batch", "each"}
DOUBT_WORDS = {"no", "not", "dont", "don't", "wait", "cancel", "stop", "but", "maybe", "later",
               "hold", "unless", "if"}
IST_OFFSET = datetime.timedelta(hours=5, minutes=30)


class TicketError(Exception):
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
        raise TicketError('--now wants an IST time like "2026-12-11 10:00" or ...Z (UTC)')
    if dt.tzinfo is None:
        return ist_to_utc(dt)
    return (dt - dt.utcoffset()).replace(tzinfo=None)


def ist_iso(now_utc):
    """naive UTC -> "2026-12-11T10:00:00+05:30"."""
    return "%s+05:30" % to_ist(now_utc).replace(microsecond=0).isoformat()


# ---------------------------------------------------------------- files

def normalize_symbol(sym):
    s = (sym or "").strip().upper()
    for pfx in ("NSE:", "BSE:", "NFO:", "BFO:"):
        if s.startswith(pfx):
            s = s[len(pfx):]
            break
    if s.endswith(".NS") or s.endswith(".BO"):
        s = s[:-3]
    return s


def read_json(path, what, required=True):
    if not path or not os.path.exists(path):
        if required:
            raise TicketError("no %s at %s" % (what, path))
        return None
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except json.JSONDecodeError as e:
        raise TicketError("%s is not valid JSON: %s" % (path, e))


def write_json(path, data):
    d = os.path.dirname(path)
    if d:
        os.makedirs(d, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2)
        fh.write("\n")
    os.replace(tmp, path)


def rec_day(rec):
    return str(rec.get("date") or str(rec.get("at", ""))[:10])


# ---------------------------------------------------------------- the order

def _norm_fp_val(k, v):
    if isinstance(v, bool):
        return v
    if k in ("quantity", "disclosed_quantity"):
        f = _f(v)
        return int(round(f)) if f is not None and abs(f - round(f)) <= 1e-9 else v
    if k in ("price", "trigger_price", "entry", "stop", "target"):
        f = _f(v)
        return round(f, 4) if f is not None else v
    if k in ("exchange", "transaction_type", "product", "order_type", "validity"):
        return str(v).strip().upper()
    if k == "variety":
        return str(v).strip().lower()
    if k == "tradingsymbol":
        return normalize_symbol(str(v))
    return v


def fingerprint(order):
    """Same function as trader-risk/check.py: identifies the exact NSE/Kite order + risk plan."""
    core = {k: _norm_fp_val(k, order[k]) for k in KITE_FIELDS if k in order and order[k] is not None}
    for extra in ("stop_loss", "take_profit"):
        if isinstance(order.get(extra), dict):
            core[extra] = {k: _norm_fp_val(k, order[extra][k]) for k in KITE_FIELDS
                           if k in order[extra] and order[extra][k] is not None}
    if isinstance(order.get("plan"), dict):
        p = {k: _norm_fp_val(k, order["plan"][k]) for k in PLAN_RISK_FIELDS
             if k in order["plan"] and order["plan"][k] is not None}
        if p:
            core["plan"] = p
    blob = json.dumps(core, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]


def _str_num(v):
    if isinstance(v, bool):
        return v
    if isinstance(v, (int, float)):
        f = float(v)
        return str(int(f)) if f == int(f) else repr(f)
    return str(v)


def _f(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def tool_input(order):
    """Exact Zerodha Kite place_order arguments for the primary leg."""
    out = {}
    for k in KITE_FIELDS:
        if k in order and order[k] is not None:
            out[k] = int(round(float(order[k]))) if k == "quantity" else order[k]
    return out


def exit_leg_inputs(order):
    """Separate Kite place_order arguments for stop_loss and take_profit legs, if any."""
    legs = {}
    for key in ("stop_loss", "take_profit"):
        if isinstance(order.get(key), dict):
            legs[key] = tool_input(order[key])
    return legs


def _money(v):
    f = float(v)
    s = "{:,.2f}".format(f)
    return "\u20b9" + (s[:-3] if s.endswith(".00") else s)


def _p(v):
    return "%.2f" % float(v)


def order_symbol(order):
    return normalize_symbol(str(order.get("tradingsymbol") or order.get("symbol") or ""))


def order_side(order):
    return str(order.get("transaction_type") or order.get("side") or "").strip().upper()


def order_qty(order):
    return _f(order.get("quantity") if order.get("quantity") is not None else order.get("qty"))


def has_exit_legs(order):
    return isinstance(order.get("stop_loss"), dict) or isinstance(order.get("take_profit"), dict)


def stop_prices(order):
    """(trigger, worst fill) of the protective stop. An SL (stop-limit) leg can fill anywhere
    down to its limit price, so that limit is the worst case; SL-M or a plan stop fill near the trigger."""
    sl = order.get("stop_loss") if isinstance(order.get("stop_loss"), dict) else {}
    plan = order.get("plan") if isinstance(order.get("plan"), dict) else {}
    trigger = _f(sl.get("trigger_price")) or _f(plan.get("stop"))
    worst = trigger
    if trigger and str(sl.get("order_type") or "SL").upper() == "SL" and _f(sl.get("price")):
        worst = _f(sl["price"])
    return trigger, worst


def max_loss(order):
    """(gross_inr, net_inr, stop trigger) lost if the stop leg fills at its worst price (the SL limit)."""
    plan = order.get("plan") if isinstance(order.get("plan"), dict) else {}
    stop, worst = stop_prices(order)
    q = order_qty(order)
    if not stop or not q:
        return None, None, stop
    otype = str(order.get("order_type") or "MARKET").upper()
    if otype == "LIMIT" and _f(order.get("price")):
        entry = _f(order["price"])
    else:
        entry = _f(plan.get("entry"))
    if not entry:
        if _f(plan.get("max_loss")) is None:
            return None, None, stop
        gross = round(_f(plan["max_loss"]), 2)
        net = round(_f(plan["net_max_loss"]), 2) if _f(plan.get("net_max_loss")) is not None else gross
        return gross, net, stop
    gross = round(q * int(round(abs(entry - worst) * 100)) / 100.0, 2)
    if _f(plan.get("max_loss")) is not None and _f(plan.get("net_max_loss")) is not None:
        ch = _f(plan["net_max_loss"]) - _f(plan["max_loss"])  # charges at the stop, from trader-budget
    else:
        ch = _f((order.get("charges") or {}).get("total")) or 0.0
    return gross, round(gross + ch, 2), stop


def plain_parts(order):
    """The NSE ticket in plain words, one part per line."""
    side = order_side(order)
    exch = str(order.get("exchange") or "NSE").upper()
    sym = order_symbol(order) or "?"
    prod = str(order.get("product") or "MIS").upper()
    otype = str(order.get("order_type") or "MARKET").upper()
    val = VALIDITY_WORDS.get(str(order.get("validity") or "DAY").upper(), str(order.get("validity") or "DAY"))
    q = _str_num(int(round(order_qty(order)))) if order_qty(order) is not None else "?"
    if otype == "LIMIT" and order.get("price") is not None:
        how = "LIMIT %s" % _money(order["price"])
    elif otype == "SL":
        how = "SL trigger %s / limit %s" % (_money(order.get("trigger_price") or 0), _money(order.get("price") or 0))
    elif otype == "SL-M":
        how = "SL-M trigger %s" % _money(order.get("trigger_price") or 0)
    else:
        how = otype
    parts = ["%s %s %s:%s (%s), %s, %s" % (side, q, exch, sym, prod, how, val)]
    sl = order.get("stop_loss") if isinstance(order.get("stop_loss"), dict) else {}
    tp = order.get("take_profit") if isinstance(order.get("take_profit"), dict) else {}
    if sl.get("trigger_price") is not None:
        leg = "stop-loss leg: SELL SL trigger %s" % _money(sl["trigger_price"])
        if sl.get("price") is not None:
            leg += " (limit %s)" % _money(sl["price"])
        parts.append(leg)
    if tp.get("price") is not None:
        parts.append("target leg: SELL LIMIT %s" % _money(tp["price"]))
    gross, net, stop = max_loss(order)
    ch = order.get("charges") if isinstance(order.get("charges"), dict) else {}
    plan = order.get("plan") if isinstance(order.get("plan"), dict) else {}
    if gross is not None:
        _, worst = stop_prices(order)
        if worst is not None and stop is not None and abs(worst - stop) > 0.004:
            parts.append("max loss up to %s gross (%s net incl. Indian charges) if the SL fills at its %s limit "
                         "(trigger %s); if price gaps or locks past the limit the SL does not fill and you "
                         "must exit by hand" % (_money(gross), _money(net), _money(worst), _money(stop)))
        else:
            parts.append("max loss about %s gross (%s net incl. Indian charges) if stop fills at %s "
                         "(can fill worse on a gap or circuit lock)" % (_money(gross), _money(net), _money(stop)))
    if ch.get("total") is not None:
        be = plan.get("breakeven") or ch.get("breakeven")
        be_s = (", breakeven %s" % _money(be)) if be else ""
        parts.append("est. round-trip charges %s (STT %s, brokerage %s, GST %s)%s"
                     % (_money(ch["total"]), _money(ch.get("stt", 0)), _money(ch.get("brokerage", 0)),
                        _money(ch.get("gst", 0)), be_s))
    return parts


def plain(order):
    return " / ".join(plain_parts(order))


def amount_numbers(order):
    nums = []
    for k in ("quantity", "price", "trigger_price"):
        if order.get(k) is not None:
            v = _f(order[k])
            if v is not None:
                nums.append(v)
    for leg_key in ("stop_loss", "take_profit"):
        leg = order.get(leg_key)
        if isinstance(leg, dict):
            for k in ("price", "trigger_price"):
                if leg.get(k) is not None and _f(leg[k]) is not None:
                    nums.append(_f(leg[k]))
    gross, net, _ = max_loss(order)
    for v in (gross, net):
        if v is not None:
            nums.append(v)
    return nums


def parse_yes(reply, order, batch_symbols=()):
    """Is this reply an explicit yes for THIS one NSE order? Returns (ok, why)."""
    raw = (reply or "").strip()
    if not raw:
        return False, "the reply is empty"
    if "?" in raw:
        return False, "the reply is a question, not a yes"
    words = re.findall(r"[a-z']+", raw.lower())
    if not words or words[0] not in YES_WORDS:
        return False, 'only a reply that starts with "yes" counts (not ok, sure, go, do it)'
    if BATCH_WORDS & set(words):
        return False, "a yes covers one order at a time, not a batch"
    if DOUBT_WORDS & set(words[1:]):
        return False, "the reply has a condition or a doubt in it; ask again"
    sym = order_symbol(order)
    tokens = set(re.findall(r"[A-Z0-9][A-Z0-9&-]{0,19}", raw.upper()))
    others = {normalize_symbol(s) for s in batch_symbols} - {sym}
    named = tokens & others
    if named:
        return False, "the reply names %s, but this order is for %s" % (", ".join(sorted(named)), sym)
    nums = [float(n.replace(",", "")) for n in re.findall(r"\d[\d,]*(?:\.\d+)?", raw)]
    if nums:
        want = amount_numbers(order)
        if not any(abs(n - w) < 0.01 for n in nums for w in want):
            return False, "the reply says %s, but this order is %s" % (
                ", ".join(_str_num(n) for n in nums), plain(order))
    return True, "explicit yes for %s" % plain(order)


# ---------------------------------------------------------------- state

def _parse_utc_stamp(text):
    if not text:
        return None
    try:
        dt = datetime.datetime.fromisoformat(str(text).strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is not None:
        dt = (dt - dt.utcoffset()).replace(tzinfo=None)
    return dt


def _norm_cfg_value(k, v):
    if k == "blocked":
        return sorted({normalize_symbol(str(x)) for x in (v or []) if normalize_symbol(str(x))})
    if k in ("paper", "require_stop", "fractional", "allow_options", "allow_margin", "allow_short"):
        return bool(v)
    if k in ("exchange", "product"):
        return str(v or "").strip().upper()
    if k == "broker":
        return str(v or "").strip().lower()
    if k in ("no_entries_before", "no_entries_after", "flat_by"):
        return str(v).strip() if v not in (None, "", False) else None
    if v is not None:
        f = _f(v)
        return round(f, 4) if f is not None else v
    return None


def _cfg_holidays(cfg):
    raw = (cfg or {}).get("extra_holidays")
    if isinstance(raw, dict):
        return {str(k).strip(): str(v or "custom holiday") for k, v in raw.items() if str(k).strip()}
    if isinstance(raw, list):
        return {str(x).strip(): "custom holiday" for x in raw if str(x).strip()}
    return {}


def _cfg_special_sessions(cfg):
    out = dict(NSE_SPECIAL_SESSIONS)
    raw = (cfg or {}).get("special_sessions")
    if isinstance(raw, dict):
        for k, v in raw.items():
            if str(k).strip():
                out[str(k).strip()] = v if isinstance(v, dict) else {"name": str(v or "special session")}
    elif isinstance(raw, list):
        for x in raw:
            if str(x).strip():
                out[str(x).strip()] = {"name": "special session"}
    return out


def trading_day(d, cfg=None):
    iso_d = d.isoformat()
    specials = _cfg_special_sessions(cfg)
    if iso_d in specials:
        sp = specials[iso_d]
        return True, (sp.get("name") or "") if isinstance(sp, dict) else str(sp)
    extra = _cfg_holidays(cfg)
    if iso_d in extra:
        return False, extra[iso_d]
    if d.weekday() >= 5:
        return False, "weekend"
    hol = NSE_HOLIDAYS.get(iso_d)
    if hol:
        return False, hol
    return True, ""


def config_fingerprint(cfg):
    c = dict(RISK_DEFAULTS)
    c.update(cfg or {})
    snap = {k: _norm_cfg_value(k, c.get(k)) for k in sorted(RISK_DEFAULTS)}
    if c.get("extra_holidays"):
        snap["extra_holidays"] = sorted(_cfg_holidays(c).items())
    if c.get("special_sessions"):
        sp = _cfg_special_sessions(c)
        snap["special_sessions"] = sorted((k, sp[k]) for k in sp if k not in NSE_SPECIAL_SESSIONS)
    if isinstance(c.get("tick_sizes"), dict) and c["tick_sizes"]:
        snap["tick_sizes"] = {normalize_symbol(str(k)): round(float(_f(v)), 4)
                              for k, v in sorted(c["tick_sizes"].items()) if _f(v) and _f(v) > 0}
    blob = json.dumps(snap, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]


def portfolio_fingerprint(portfolio, default_exch="NSE"):
    if portfolio is None:
        return "none"
    cash = round(_f(portfolio.get("cash")) or 0.0, 2)
    rows = []
    for p in portfolio.get("positions", []) or []:
        t = normalize_symbol(str(p.get("tradingsymbol") or p.get("ticker") or p.get("symbol") or ""))
        if not t:
            continue
        ex = str(p.get("exchange") or default_exch or "NSE").strip().upper()
        lots = p.get("lots") or []
        if lots:
            for l in lots:
                pr = str(l.get("product") or p.get("product") or "").strip().upper() or None
                rows.append((ex, t, pr, round(_f(l.get("shares")) or 0.0, 6), round(_f(l.get("cost")) or 0.0, 2)))
        else:
            pr = str(p.get("product") or "").strip().upper() or None
            sh = _f(p.get("shares", p.get("qty", p.get("quantity")))) or 0.0
            rows.append((ex, t, pr, round(sh, 6), 0.0))
    rows.sort(key=lambda r: (r[0], r[1], r[2] or "", r[3], r[4]))
    blob = json.dumps({"cash": cash, "rows": rows}, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]


def executions_fingerprint(state, today):
    rows = []
    for rec in (state or {}).get("orders", []) or []:
        if rec.get("status") in ("placed", "filled", "cancelled") and rec_day(rec) == today:
            rows.append((
                str(rec.get("status") or ""),
                normalize_symbol(str(rec.get("symbol") or rec.get("tradingsymbol") or "")),
                str(rec.get("side") or rec.get("transaction_type") or "").strip().upper(),
                round(_f(rec.get("qty") if rec.get("qty") is not None else rec.get("quantity")) or 0.0, 6),
                round(_f(rec.get("price")) or 0.0, 4),
                str(rec.get("fingerprint") or ""),
                str(rec.get("at") or ""),
            ))
    blob = json.dumps(rows, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]


def _hhmm_time(val):
    if val in (None, "", False):
        return None
    m = HHMM_RE.match(str(val).strip())
    return datetime.time(int(m.group(1)), int(m.group(2))) if m else None


def _entry_window_error(now_utc, cfg):
    c = dict(RISK_DEFAULTS)
    c.update(cfg or {})
    before = _hhmm_time(c.get("no_entries_before"))
    after = _hhmm_time(c.get("no_entries_after"))
    if before is None and after is None:
        return None
    now_ist = to_ist(now_utc)
    d = now_ist.date()
    t = now_ist.time().replace(second=0, microsecond=0)
    ok, why = trading_day(d, c)
    if not ok:
        if why == "weekend":
            return "NSE is closed (weekend)"
        return "NSE holiday (%s)" % why
    open_t, close_t = OPEN_TIME, CLOSE_TIME
    sp = _cfg_special_sessions(c).get(d.isoformat())
    if isinstance(sp, dict) and sp.get("open") and sp.get("close"):
        open_t = _hhmm_time(sp["open"]) or OPEN_TIME
        close_t = _hhmm_time(sp["close"]) or CLOSE_TIME
    if t < open_t or now_ist.time() >= close_t:
        return "NSE is closed (%s IST)" % t.strftime("%H:%M")
    if before is not None and t < before:
        return "before no_entries_before %s IST (it is %s)" % (before.strftime("%H:%M"), t.strftime("%H:%M"))
    if after is not None and t > after:
        return "past no_entries_after %s IST (it is %s)" % (after.strftime("%H:%M"), t.strftime("%H:%M"))
    flat = _hhmm_time(c.get("flat_by"))
    if flat is not None and t >= flat:
        return "at or past flat_by %s IST (it is %s)" % (flat.strftime("%H:%M"), t.strftime("%H:%M"))
    return None


def load_state(path):
    return read_json(path, "broker state", required=False) or {"orders": []}


def latest(state, fp, today):
    """The latest decision recorded today for this fingerprint, or None."""
    found = None
    for rec in state.get("orders", []):
        if rec.get("fingerprint") == fp and rec_day(rec) == today:
            found = rec
    return found


def risk_verdict(risk, fp, today, cfg=None, now=None, state=None, portfolio=None, full_cfg_match=False):
    if not risk:
        return None, "trader-risk has not checked these orders (run check.py)"
    if risk.get("date") != today:
        return None, "the risk check is from %s, not today; run check.py again" % risk.get("date")
    if cfg is not None:
        risk_paper = bool(risk.get("paper", True))
        cur_paper = bool(cfg.get("paper", True))
        if risk_paper != cur_paper:
            return None, ("the risk check ran in %s mode, but config is now %s; run check.py again"
                          % ("paper" if risk_paper else "LIVE", "paper" if cur_paper else "LIVE"))
        if full_cfg_match and risk.get("config_fingerprint"):
            if config_fingerprint(cfg) != risk["config_fingerprint"]:
                return None, "config changed since the last risk check; run check.py again"
        elif isinstance(risk.get("config"), dict):
            for k, v in cfg.items():
                if k in RISK_DEFAULTS and _norm_cfg_value(k, v) != risk["config"].get(k):
                    return None, "config (%s) changed since the last risk check; run check.py again" % k
    if now is not None:
        checked_at = _parse_utc_stamp(risk.get("checked_at"))
        if checked_at is None and risk.get("now_ist"):
            try:
                checked_at = ist_to_utc(datetime.datetime.fromisoformat(str(risk["now_ist"]).strip()))
            except ValueError:
                checked_at = None
        if checked_at is not None:
            age_s = (now - checked_at).total_seconds()
            if age_s < -60:
                return None, "the risk check timestamp is ahead of --now; run check.py again"
            if age_s > RISK_MAX_AGE_MINUTES * 60:
                return None, ("the risk check is %d minutes old (over %d min); run check.py again"
                              % (int(age_s // 60), RISK_MAX_AGE_MINUTES))
    if state is not None and risk.get("executions_fingerprint"):
        if executions_fingerprint(state, today) != risk["executions_fingerprint"]:
            return None, "broker fills/placements changed since the last risk check; run check.py again"
    if portfolio is not False and risk.get("portfolio_fingerprint") is not None and portfolio is not None:
        exch = str((cfg or {}).get("exchange") or "NSE")
        if portfolio_fingerprint(portfolio[0], exch) != risk["portfolio_fingerprint"]:
            return None, "portfolio state changed since the last risk check; run check.py again"
    rv = None
    for r in risk.get("results", []):
        if r.get("fingerprint") == fp:
            rv = r
            break
    if rv is None:
        return None, "this exact order was not in the last risk check (it changed or is new); run check.py again"
    if now is not None and rv.get("verdict") == "PASS" and rv.get("kind") == "entry":
        win_err = _entry_window_error(now, cfg or risk.get("config") or {})
        if win_err:
            return None, "entry window closed since the risk check (%s); run check.py again" % win_err
    return rv, None


def status_of(order, risk, state, today, cfg=None, now=None, portfolio=None, full_cfg_match=False):
    """(ready, label, risk_result)"""
    fp = fingerprint(order)
    rv, why = risk_verdict(risk, fp, today, cfg=cfg, now=now, state=state, portfolio=portfolio,
                           full_cfg_match=full_cfg_match)
    if rv is None:
        return False, "NOT READY: " + why, None
    if rv.get("verdict") != "PASS":
        return False, "BLOCKED by trader-risk: " + "; ".join(rv.get("reasons", [])), rv
    rec = latest(state, fp, today)
    if rec:
        st = rec.get("status")
        if st == "approved":
            return False, "APPROVED by you at %s, waiting for paper fill or place_order call" % rec.get("at"), rv
        return False, "DONE: %s at %s" % (st, rec.get("at")), rv
    return True, "READY: trader-risk PASS, waiting for your yes", rv


def kind_of(order, rv):
    if rv and rv.get("kind"):
        return rv["kind"]
    return "entry" if order_side(order) == "BUY" else "exit"


# ---------------------------------------------------------------- rendering

def render(order, idx, total, cfg, risk, state, today, now=None, portfolio=None, full_cfg_match=False):
    ready, label, rv = status_of(order, risk, state, today, cfg=cfg, now=now, portfolio=portfolio,
                                 full_cfg_match=full_cfg_match)
    broker = str(cfg.get("broker", "kite")).lower()
    paper = bool(cfg.get("paper", True))
    acct = "LOCAL PAPER LEDGER (simulated)" if paper else "LIVE ACCOUNT, REAL MONEY"
    bname = "Zerodha Kite" if broker == "kite" else broker.upper()
    lines = ["ORDER %d of %d, %s, %s" % (idx, total, acct, bname)]
    for part in plain_parts(order):
        lines.append("  " + part)
    if order.get("why"):
        lines.append("  why: " + order["why"])
    lines.append("  " + label)
    for w in (rv or {}).get("warnings", []):
        lines.append("  note: " + w)
    if paper:
        lines.append("  Paper mode is ON (\"paper\": true): live Kite MCP tools will NOT be called.")
        lines.append("  After your yes, record the simulated fill with: ticket.py result --index %d "
                     "--status placed --filled-qty Q --filled-price P" % idx)
    else:
        lines.append("  Claude will call Kite place_order (self-hosted kite-mcp-server) with:")
        for l in json.dumps(tool_input(order), indent=2).splitlines():
            lines.append("    " + l)
        legs = exit_leg_inputs(order)
        if legs:
            lines.append("  Separate protective exit legs (NSE MIS is NOT OCO; cancel opposite leg on fill):")
            for k, leg in legs.items():
                lines.append("    %s: %s" % (k, json.dumps(leg)))
    if ready:
        lines.append('  Reply "yes" to approve this one order, or "no" to skip it.')
        if not paper:
            lines.append("  Claude's own card then asks again: Allow once places it, Deny stops it.")
    return "\n".join(lines), ready


def ticket_json(order, idx, cfg, risk, state, today, now=None, portfolio=None, full_cfg_match=False):
    ready, label, rv = status_of(order, risk, state, today, cfg=cfg, now=now, portfolio=portfolio,
                                 full_cfg_match=full_cfg_match)
    gross, net, stop = max_loss(order)
    return {
        "index": idx, "ready": ready, "status": label, "plain": plain(order),
        "fingerprint": fingerprint(order), "paper": bool(cfg.get("paper", True)),
        "broker": cfg.get("broker", "kite"), "exchange": order.get("exchange", "NSE"),
        "tool": "place_order", "tool_input": tool_input(order),
        "exit_legs": exit_leg_inputs(order), "why": order.get("why", ""),
        "max_loss": gross, "net_max_loss": net, "stop": stop,
        "charges": order.get("charges"),
    }


# ---------------------------------------------------------------- fills -> portfolio

def _paise(x):
    return math.floor(float(x) * 100 + 0.5 + 1e-9) / 100.0


def leg_charges(side, price, qty, product="MIS", exchange="NSE", closing_cnc=False):
    """Single-leg Indian statutory & brokerage charges in INR (Zerodha 2026 equity rate card)."""
    side_u = str(side or "BUY").strip().upper()
    prod = str(product or "MIS").strip().upper()
    exch = str(exchange or "NSE").strip().upper()
    q = int(round(float(qty)))
    val = _paise(float(price) * q)
    if prod == "CNC":
        brokerage = 0.0
        stt = _paise(0.001 * val)
        stamp = _paise(0.00015 * val) if side_u == "BUY" else 0.0
        dp = DP_CHARGE_INR if (side_u == "SELL" and closing_cnc and q > 0) else 0.0
    else:
        brokerage = _paise(min(20.0, 0.0003 * val))
        stt = _paise(0.00025 * val) if side_u == "SELL" else 0.0
        stamp = _paise(0.00003 * val) if side_u == "BUY" else 0.0
        dp = 0.0
    exchange_txn = _paise(TXN_RATE.get(exch, TXN_RATE["NSE"]) * val)
    sebi = _paise(0.000001 * val)
    gst = _paise(0.18 * (brokerage + exchange_txn + sebi))
    total = _paise(brokerage + stt + exchange_txn + sebi + stamp + gst + dp)
    return {"brokerage": brokerage, "stt": stt, "exchange_txn": exchange_txn, "sebi": sebi,
            "stamp": stamp, "gst": gst, "dp": dp, "total": total}


def apply_fill(portfolio_path, cfg, symbol, side, qty, price, date, product=None, exchange=None):
    """Record a filled NSE/BSE order in trader/portfolio.json (INR cash net of charges & MIS/CNC lots)."""
    cfg = cfg or {}
    exch = str(exchange or cfg.get("exchange") or "NSE").strip().upper()
    pf = read_json(portfolio_path, "portfolio", required=False)
    if pf is None:
        budget = cfg.get("budget")
        if not budget:
            raise TicketError("no %s yet and no budget in config to start it from" % portfolio_path)
        pf = {"exchange": exch, "currency": "INR", "cash": float(budget), "positions": []}
    symbol = normalize_symbol(symbol)
    side_u = str(side).strip().upper()
    qty, price = float(qty), float(price)
    if qty <= 0 or price <= 0:
        raise TicketError("a fill needs a positive qty and price")
    if abs(qty - round(qty)) > 1e-9:
        raise TicketError("NSE cash equities fill in whole shares only, got %s" % qty)
    qty = int(round(qty))
    cost = round(qty * price, 2)
    prod = str(product).strip().upper() if product else None
    eff_prod = prod or str(cfg.get("product") or "MIS").strip().upper()
    pos = None
    for p in pf.setdefault("positions", []):
        p_sym = normalize_symbol(str(p.get("tradingsymbol") or p.get("ticker") or p.get("symbol") or ""))
        p_ex = str(p.get("exchange") or "NSE").strip().upper()
        if p_sym == symbol and p_ex == exch:
            pos = p
            break
    if side_u == "BUY":
        if pos is None:
            pos = {"tradingsymbol": symbol, "ticker": symbol, "exchange": exch, "shares": 0, "lots": []}
            pf["positions"].append(pos)
        lots = pos.setdefault("lots", [])
        rem = float(qty)
        # Cover matching short lots first (MIS before untagged when prod is set)
        short_lots = [l for l in lots if float(l.get("shares", 0)) < -1e-9
                      and (prod is None or l.get("product") in (prod, None))]
        short_lots.sort(key=lambda l: (0 if l.get("product") == prod else 1, l.get("date", "")))
        for lot in short_lots:
            if rem <= 1e-9:
                break
            sh_abs = -float(lot["shares"])
            take = min(rem, sh_abs)
            per = float(lot["cost"]) / sh_abs if sh_abs else 0.0
            lot["cost"] = round(float(lot["cost"]) - per * take, 2)
            lot["shares"] = -int(round(sh_abs - take))
            rem -= take
        if rem > 1e-9:
            rem_i = int(round(rem))
            lot = {"id": "%s-%d" % (symbol, len(lots) + 1), "date": date,
                   "shares": rem_i, "cost": round(rem_i * price, 2)}
            if prod:
                lot["product"] = prod
            lots.append(lot)
        pos["lots"] = [l for l in lots if abs(float(l["shares"])) > 1e-9]
        pos["shares"] = int(round(sum(float(l["shares"]) for l in pos["lots"])))
        if not pos["lots"] and pos["shares"] == 0:
            pf["positions"].remove(pos)
        ch = leg_charges("BUY", price, qty, eff_prod, exch, closing_cnc=False)
        pf["cash"] = round(float(pf.get("cash", 0)) - cost - ch["total"], 2)
        pf["charges_paid"] = round(float(pf.get("charges_paid", 0)) + ch["total"], 2)
    else:
        lots = list(pos.get("lots", [])) if pos else []
        # Never touch another product's lots (an MIS sell never liquidates CNC demat holdings)
        if prod:
            elig = [l for l in lots if float(l.get("shares", 0)) > 1e-9 and l.get("product") in (prod, None)]
            other_sh = sum(float(l.get("shares", 0)) for l in lots
                           if float(l.get("shares", 0)) > 1e-9 and l.get("product") not in (prod, None))
            elig.sort(key=lambda l: (0 if l.get("product") == prod else 1, l.get("date", "")))
        else:
            elig = [l for l in lots if float(l.get("shares", 0)) > 1e-9]
            other_sh = 0.0
            elig.sort(key=lambda l: l.get("date", ""))
        avail_long = sum(float(l["shares"]) for l in elig)
        if not lots and pos is not None and (prod is None or pos.get("product") in (prod, None)):
            avail_long = max(float(pos.get("shares", 0)), 0.0)
        short_rem = qty - avail_long
        if short_rem > 1e-9:
            can_short = bool(cfg.get("allow_short", False)) and eff_prod == "MIS"
            if not can_short:
                other_note = (" (%s shares held in another product, untouched)" % _str_num(other_sh)) if other_sh > 0 else ""
                raise TicketError("cannot record selling %d %s (%s): portfolio holds %s %s shares%s"
                                  % (qty, symbol, eff_prod, _str_num(avail_long), eff_prod, other_note))
        left = min(float(qty), avail_long)
        closed_cnc = False
        for lot in elig:
            if left <= 1e-9:
                break
            take = min(left, float(lot["shares"]))
            if (lot.get("product") or eff_prod) == "CNC" and take > 1e-9:
                closed_cnc = True
            per = float(lot["cost"]) / float(lot["shares"]) if float(lot["shares"]) else 0.0
            lot["cost"] = round(float(lot["cost"]) - per * take, 2)
            lot["shares"] = int(round(float(lot["shares"]) - take))
            left -= take
        if pos is None:
            pos = {"tradingsymbol": symbol, "ticker": symbol, "exchange": exch, "shares": 0, "lots": []}
            pf["positions"].append(pos)
            lots = pos["lots"]
        if short_rem > 1e-9:
            sh_i = int(round(short_rem))
            lots.append({"id": "%s-%d" % (symbol, len(lots) + 1), "date": date,
                         "shares": -sh_i, "cost": round(sh_i * price, 2), "product": "MIS"})
        if lots:
            pos["lots"] = [l for l in lots if abs(float(l["shares"])) > 1e-9]
            pos["shares"] = int(round(sum(float(l["shares"]) for l in pos["lots"])))
        else:
            pos["shares"] = int(round(float(pos.get("shares", 0)) - qty))
            if eff_prod == "CNC" and avail_long > 1e-9:
                closed_cnc = True
        if not pos.get("lots") and pos["shares"] == 0:
            pf["positions"].remove(pos)
        ch = leg_charges("SELL", price, qty, eff_prod, exch, closing_cnc=closed_cnc)
        pf["cash"] = round(float(pf.get("cash", 0)) + cost - ch["total"], 2)
        pf["charges_paid"] = round(float(pf.get("charges_paid", 0)) + ch["total"], 2)
    write_json(portfolio_path, pf)
    return pf


def held_by_product(pf, sym):
    """{product: shares} for one symbol in trader/portfolio.json; None = lots recorded without a product."""
    out = {}
    for p in (pf or {}).get("positions", []):
        if normalize_symbol(str(p.get("tradingsymbol") or p.get("ticker") or p.get("symbol") or "")) != sym:
            continue
        lots = p.get("lots") or []
        if lots:
            for lot in lots:
                k = str(lot["product"]).upper() if lot.get("product") else None
                out[k] = out.get(k, 0) + (_f(lot.get("shares")) or 0)
        else:
            k = str(p["product"]).upper() if p.get("product") else None
            out[k] = out.get(k, 0) + (_f(p.get("shares", p.get("qty", p.get("quantity")))) or 0)
    return out


def log_fill(state_path, now, today, symbol, side, qty, price, product=None, exchange="NSE", charges=None):
    state = load_state(state_path)
    sym = normalize_symbol(symbol)
    side_u = str(side).strip().upper()
    exch = str(exchange or "NSE").strip().upper()
    prod = str(product or "MIS").strip().upper()
    ch_val = charges
    if ch_val is None:
        ch_val = leg_charges(side_u, price, qty, prod, exch, closing_cnc=(prod == "CNC" and side_u == "SELL"))["total"]
    rec = {
        "at": ist_iso(now), "date": today, "status": "filled", "exchange": exch, "product": prod,
        "symbol": sym, "tradingsymbol": sym, "side": side_u,
        "qty": int(round(float(qty))), "price": float(price), "charges": round(float(ch_val), 2),
        "plain": "%s %s %s:%s (%s) at %s" % (side_u, _str_num(float(qty)), exch, sym, prod, _money(price)),
    }
    state.setdefault("orders", []).append(rec)
    write_json(state_path, state)


# ---------------------------------------------------------------- commands

def _clock(a):
    now = parse_now(getattr(a, "now", None))
    today = getattr(a, "today", None) or to_ist(now).date().isoformat()
    if not re.match(r"^\d{4}-\d{2}-\d{2}$", today):
        raise TicketError("--today wants a date like 2026-12-11")
    return now, today


def _load(a):
    doc = read_json(a.orders, "orders file (run trader-budget, or ticket.py flatten, first)")
    orders = doc.get("orders", doc) if isinstance(doc, dict) else doc
    if not isinstance(orders, list) or not orders:
        raise TicketError("no orders in %s" % a.orders)
    cfg = read_json(a.config, "config", required=False) or {}
    risk = read_json(a.risk, "risk check", required=False)
    state = load_state(a.state)
    now, today = _clock(a)
    pf_box = None
    pf_arg = getattr(a, "portfolio", None)
    pf_path = pf_arg or ((risk or {}).get("portfolio_path") if isinstance(risk, dict) else None)
    if pf_path:
        pf_box = (read_json(pf_path, "portfolio", required=False),)
    return orders, cfg, risk, state, today, now, pf_box


def _pick(orders, index):
    if index is None:
        raise TicketError("say which order: --index N")
    if not 1 <= index <= len(orders):
        raise TicketError("there is no order %d (there are %d)" % (index, len(orders)))
    return orders[index - 1]


def cmd_show(a):
    orders, cfg, risk, state, today, now, pf_box = _load(a)
    picks = [(a.index, _pick(orders, a.index))] if a.index else list(enumerate(orders, 1))
    if a.json:
        out = [ticket_json(o, i, cfg, risk, state, today, now=now, portfolio=pf_box, full_cfg_match=True)
               for i, o in picks]
        print(json.dumps(out[0] if a.index else out, indent=2))
        return 0 if any(t["ready"] for t in out) else 1
    blocks, any_ready = [], False
    for i, o in picks:
        text, ready = render(o, i, len(orders), cfg, risk, state, today, now=now, portfolio=pf_box,
                             full_cfg_match=True)
        blocks.append(text)
        any_ready = any_ready or ready
    print("\n\n".join(blocks))
    print("\nOne order at a time: a yes covers one ticket, never the batch. Never place orders from "
          "loops or schedules (SEBI 2026 retail-algo rules). Education and tooling, not financial advice.")
    return 0 if any_ready else 1


def cmd_approve(a):
    orders, cfg, risk, state, today, now, pf_box = _load(a)
    order = _pick(orders, a.index)
    ready, label, rv = status_of(order, risk, state, today, cfg=cfg, now=now, portfolio=pf_box,
                                 full_cfg_match=True)
    if not ready:
        raise TicketError("order %d is not ready: %s" % (a.index, label))
    ok, why = parse_yes(a.reply, order, [order_symbol(o) for o in orders])
    if not ok:
        print("Not recorded: %s. Ask the user again with the ticket for order %d." % (why, a.index))
        return 1
    gross, net, stop = max_loss(order)
    paper = bool(cfg.get("paper", True))
    sym = order_symbol(order)
    side = order_side(order)
    rec = {
        "at": ist_iso(now), "date": today, "index": a.index, "fingerprint": fingerprint(order),
        "exchange": order.get("exchange", "NSE"), "symbol": sym, "tradingsymbol": sym,
        "side": side, "qty": int(round(order_qty(order) or 0)), "kind": kind_of(order, rv),
        "max_loss": gross, "net_max_loss": net, "stop": stop,
        "plain": plain(order), "status": "approved", "reply": a.reply,
        "paper": paper, "broker": cfg.get("broker", "kite"),
    }
    state.setdefault("orders", []).append(rec)
    write_json(a.state, state)
    print("Recorded your yes for order %d: %s." % (a.index, plain(order)))
    if paper:
        print('Paper mode ("paper": true): DO NOT call live Kite MCP order tools.')
        print("Record the local paper fill with:")
        print("  ticket.py result --index %d --status placed --broker-id PAPER-%s-%d "
              "--filled-qty %d --filled-price <ENTRY_INR>" % (a.index, today.replace("-", ""), a.index, rec["qty"]))
    else:
        print("Now call Kite place_order (self-hosted kite-mcp-server) with exactly:")
        print(json.dumps(tool_input(order), indent=2))
        print("Claude's card shows Allow once / Deny. Then: ticket.py result --index %d --status "
              "placed|denied|failed" % a.index)
        legs = exit_leg_inputs(order)
        if legs:
            print("After entry fills, place the protective SL leg (and optional Target leg), and remember "
                  "to cancel the opposite MIS leg immediately when either fills.")
    return 0


def cmd_decline(a):
    orders, cfg, risk, state, today, now, _ = _load(a)
    order = _pick(orders, a.index)
    sym = order_symbol(order)
    rec = {"at": ist_iso(now), "date": today, "index": a.index, "fingerprint": fingerprint(order),
           "exchange": order.get("exchange", "NSE"), "symbol": sym, "tradingsymbol": sym,
           "side": order_side(order), "plain": plain(order), "status": "declined", "reply": a.reply or "no"}
    state.setdefault("orders", []).append(rec)
    write_json(a.state, state)
    print("Recorded: you said no to order %d (%s). Nothing was sent." % (a.index, plain(order)))
    return 0


def cmd_result(a):
    orders, cfg, risk, state, today, now, _ = _load(a)
    order = _pick(orders, a.index)
    fp = fingerprint(order)
    rec = latest(state, fp, today)
    allowed_prev = ("approved", "placed") if a.status == "cancelled" else ("approved",)
    if not rec or rec.get("status") not in allowed_prev:
        if a.status == "cancelled":
            raise TicketError("order %d has no approval or open placement recorded today to cancel" % a.index)
        raise TicketError("order %d has no yes recorded today; a result can only follow an approval" % a.index)
    ord_prod = str(order.get("product") or cfg.get("product") or "MIS").strip().upper()
    ord_exch = str(order.get("exchange") or rec.get("exchange") or cfg.get("exchange") or "NSE").strip().upper()
    new = {"at": ist_iso(now), "date": today, "index": a.index, "fingerprint": fp,
           "exchange": ord_exch, "product": ord_prod,
           "symbol": rec["symbol"], "tradingsymbol": rec["symbol"],
           "side": rec["side"], "plain": rec["plain"], "status": a.status, "paper": rec.get("paper", True)}
    for k in ("qty", "kind", "max_loss", "net_max_loss", "stop"):
        if rec.get(k) is not None:
            new[k] = rec[k]
    if a.broker_id:
        new["broker_order_id"] = a.broker_id
    elif rec.get("paper", True) and a.status == "placed":
        new["broker_order_id"] = "PAPER-%s-%d" % (today.replace("-", ""), a.index)
    if a.note:
        new["note"] = a.note
    filled = a.status == "placed" and a.filled_qty and a.filled_price
    if filled:
        pf_before = read_json(a.portfolio, "portfolio", required=False) or {}
        paid_before = float(pf_before.get("charges_paid", 0.0))
        pf_after = apply_fill(a.portfolio, cfg, rec["symbol"], rec["side"], a.filled_qty, a.filled_price, today,
                              ord_prod, ord_exch)
        ch_paid = round(float(pf_after.get("charges_paid", 0.0)) - paid_before, 2)
    state["orders"].append(new)
    write_json(a.state, state)
    print("Recorded order %d as %s." % (a.index, a.status))
    if filled:
        log_fill(a.state, now, today, rec["symbol"], rec["side"], a.filled_qty, a.filled_price,
                 ord_prod, ord_exch, charges=ch_paid)
        print("Added the fill to %s." % a.portfolio)
    elif a.status == "placed":
        print("When it fills, record it: ticket.py fill --symbol %s --side %s --product %s --qty Q --price P"
              % (rec["symbol"], rec["side"].lower(), ord_prod))
        if rec.get("kind") == "entry" and has_exit_legs(order):
            print("When the SL or Target leg fills later, cancel the opposite MIS leg immediately and "
                  "record that sell with ticket.py fill --product %s." % ord_prod)
    return 0


def cmd_fill(a):
    cfg = read_json(a.config, "config", required=False) or {}
    now = parse_now(a.now)
    date = a.date or to_ist(now).date().isoformat()
    if not re.match(r"^\d{4}-\d{2}-\d{2}$", date):
        raise TicketError("--date wants a date like 2026-12-11")
    sym = normalize_symbol(a.symbol)
    prod = (a.product or str(cfg.get("product") or "MIS")).upper()
    exch = str(cfg.get("exchange") or "NSE").strip().upper()
    pf_before = read_json(a.portfolio, "portfolio", required=False) or {}
    paid_before = float(pf_before.get("charges_paid", 0.0))
    pf = apply_fill(a.portfolio, cfg, sym, a.side, a.qty, a.price, date, prod, exch)
    ch_paid = round(float(pf.get("charges_paid", 0.0)) - paid_before, 2)
    log_fill(a.state, now, date, sym, a.side, a.qty, a.price, prod, exch, charges=ch_paid)
    print("Recorded %s %s %s:%s (%s) at %s on %s in %s. Cash now %s." % (
        a.side.upper(), a.qty, exch, sym, prod, _money(a.price), date, a.portfolio, _money(pf["cash"])))
    return 0


def cmd_flatten(a):
    cfg = read_json(a.config, "config", required=False) or {}
    sym = normalize_symbol(a.symbol)
    now, today = _clock(a)
    source = "broker positions (get_positions)"
    plan = read_json(a.plan, "plan", required=False) or {}
    plan_ok = normalize_symbol(str(plan.get("symbol", ""))) == sym
    flat_by = (plan.get("flat_by") if plan_ok else None) or cfg.get("flat_by") or "15:15"
    pf = read_json(a.portfolio, "portfolio", required=False) or {}
    held = held_by_product(pf, sym)
    tagged = {k: v for k, v in held.items() if k}
    if a.product:
        prod = a.product.upper()
    elif plan_ok and plan.get("product"):
        prod = str(plan["product"]).upper()
    elif len(tagged) == 1 and not held.get(None):
        prod = next(iter(tagged))
    else:
        prod = str(cfg.get("product") or "MIS").upper()
    other = {k: v for k, v in tagged.items() if k != prod and v > 0}
    if a.qty is not None:
        qty = _f(a.qty)
        if qty is None or qty <= 0 or abs(qty - round(qty)) > 1e-9:
            raise TicketError("--qty wants whole NSE shares held, like --qty 50")
        qty = int(round(qty))
    else:
        qty_f = held.get(prod, 0) + held.get(None, 0)
        source = a.portfolio
        if qty_f <= 1e-9:
            raise TicketError("nothing to flatten: no %s %s shares in %s. Check get_positions and pass --qty "
                              "(and --product) if held" % (sym, prod, a.portfolio))
        qty = int(round(qty_f))
    order = {
        "variety": "regular",
        "exchange": "NSE",
        "tradingsymbol": sym,
        "transaction_type": "SELL",
        "quantity": qty,
        "product": prod,
        "order_type": "MARKET",
        "validity": "DAY",
        "why": "flat by %s IST: closes NSE:%s %s trade ahead of ~15:20 broker auto-square-off (qty from %s)"
               % (flat_by, sym, prod, source),
    }
    old = read_json(a.orders, "orders", required=False)
    replaced = len(old.get("orders", [])) if isinstance(old, dict) else 0
    doc = {
        "created_by": "trader-broker",
        "created_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "exchange": "NSE",
        "currency": "INR",
        "status": "proposed",
        "paper": bool(cfg.get("paper", True)),
        "note": "Flatten ticket. Nothing is placed until trader-risk passes it and you say yes in the chat.",
        "source": "ticket.py flatten %s on %s" % (sym, today),
        "orders": [order],
    }
    write_json(a.orders, doc)
    print("Flatten NSE:%s: %s (flat by %s IST)." % (sym, plain(order), flat_by))
    print("Wrote it to %s%s." % (a.orders, (" (replaced %d earlier proposal%s)"
                                            % (replaced, "" if replaced == 1 else "s")) if replaced else ""))
    if a.qty is None:
        print("The qty comes from %s. Verify open qty in Kite before confirming live." % source)
    if other:
        print("Leaves %s untouched (a different product; flatten it separately with --product)."
              % ", ".join("%s %s shares" % (_str_num(v), k) for k, v in sorted(other.items())))
    print("Next:")
    print("  1. Cancel any open SL or Target SELL orders for NSE:%s first so you do not accidentally go short." % sym)
    print("  2. trader-risk: check.py (exits are never blocked by daily limits or the entry window).")
    print("  3. ticket.py show, then the user's explicit yes for this one order.")
    return 0


def cmd_log(a):
    state = load_state(a.state)
    now, today = _clock(a)
    rows = [r for r in state.get("orders", []) if a.all or rec_day(r) == today]
    if not rows:
        print("No decisions recorded%s." % ("" if a.all else " today"))
        return 1
    for r in rows:
        extra = (" id " + r["broker_order_id"]) if r.get("broker_order_id") else ""
        reply = (' reply "%s"' % r["reply"]) if r.get("reply") and r["status"] in ("approved", "declined") else ""
        loss = (" max loss %s" % _money(r["max_loss"])) if r.get("max_loss") is not None and r["status"] == "placed" else ""
        idx = ("#%s" % r["index"]) if r.get("index") is not None else "  "
        print("%s  %s %-9s %s%s%s%s" % (r.get("at"), idx, r.get("status"), r.get("plain"), reply, loss, extra))
    placed = sum(1 for r in rows if r.get("status") == "placed")
    print("%d placed%s." % (placed, "" if a.all else " today"))
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description="NSE order tickets, paper ledger and your yes (trader-broker).")
    sub = ap.add_subparsers(dest="cmd")

    def clock(p):
        p.add_argument("--now", help='pretend it is this IST time, e.g. "2026-12-11 10:00"')
        p.add_argument("--today", help="YYYY-MM-DD (default: today IST)")

    def common(p):
        p.add_argument("--orders", default="trader/orders.json")
        p.add_argument("--config", default="trader/config.json")
        p.add_argument("--risk", default="trader/state/risk.json")
        p.add_argument("--state", default="trader/state/broker.json")
        clock(p)

    p = sub.add_parser("show", help="render the NSE order tickets")
    common(p)
    p.add_argument("--portfolio", help="portfolio file to verify unchanged since risk check")
    p.add_argument("--index", type=int)
    p.add_argument("--json", action="store_true")
    p = sub.add_parser("approve", help="record the user's explicit yes for one order")
    common(p)
    p.add_argument("--portfolio", help="portfolio file to verify unchanged since risk check")
    p.add_argument("--index", type=int, required=True)
    p.add_argument("--reply", required=True, help="the user's reply, word for word")
    p = sub.add_parser("decline", help="record a no")
    common(p)
    p.add_argument("--index", type=int, required=True)
    p.add_argument("--reply")
    p = sub.add_parser("result", help="record paper fill or broker Allow once / Deny / Cancel outcome")
    common(p)
    p.add_argument("--index", type=int, required=True)
    p.add_argument("--status", required=True, choices=["placed", "denied", "failed", "cancelled"])
    p.add_argument("--broker-id")
    p.add_argument("--note")
    p.add_argument("--filled-qty")
    p.add_argument("--filled-price")
    p.add_argument("--portfolio", default="trader/portfolio.json")
    p = sub.add_parser("fill", help="record a fill in trader/portfolio.json")
    p.add_argument("--symbol", required=True)
    p.add_argument("--side", required=True, choices=["buy", "sell", "BUY", "SELL"])
    p.add_argument("--qty", required=True)
    p.add_argument("--price", required=True)
    p.add_argument("--date", help="YYYY-MM-DD (default: today IST)")
    p.add_argument("--product", choices=["MIS", "CNC"], help="tag the lot (flatten sells only matching lots)")
    p.add_argument("--now")
    p.add_argument("--portfolio", default="trader/portfolio.json")
    p.add_argument("--config", default="trader/config.json")
    p.add_argument("--state", default="trader/state/broker.json")
    p = sub.add_parser("flatten", help="an NSE SELL ticket that closes an open position by flat_by")
    p.add_argument("--symbol", required=True)
    p.add_argument("--qty", help="whole shares held (default: trader/portfolio.json)")
    p.add_argument("--product", choices=["MIS", "CNC"])
    p.add_argument("--orders", default="trader/orders.json")
    p.add_argument("--portfolio", default="trader/portfolio.json")
    p.add_argument("--plan", default="trader/plan.json")
    p.add_argument("--config", default="trader/config.json")
    clock(p)
    p = sub.add_parser("log", help="today's decisions")
    p.add_argument("--state", default="trader/state/broker.json")
    clock(p)
    p.add_argument("--all", action="store_true")
    a = ap.parse_args(argv)
    if not a.cmd:
        ap.print_help()
        return 1
    try:
        return {"show": cmd_show, "approve": cmd_approve, "decline": cmd_decline, "result": cmd_result,
                "fill": cmd_fill, "flatten": cmd_flatten, "log": cmd_log}[a.cmd](a)
    except TicketError as e:
        print("ticket.py: %s" % e, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
