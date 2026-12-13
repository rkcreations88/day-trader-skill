#!/usr/bin/env python3
"""Pre-trade risk check for trader-risk (NSE India). Standard library only, no network.

Reads proposed NSE / Zerodha Kite orders (trader/orders.json) and checks every
one against your INR rules (trader/config.json), account (trader/portfolio.json),
prices (trader/prices.json) and what was placed today (trader/state/broker.json).
Each order gets PASS or BLOCK with reasons. Orders are checked in file order as
if each PASS had filled, so combined limit breaches are caught.

    python3 check.py                                 # writes trader/state/risk.json
    python3 check.py --now "2026-12-11 10:00"        # pin the clock (IST)
    python3 check.py --orders trader/orders.json --json
    python3 check.py --no-write                      # check without recording

Entries and exits. An ENTRY opens or adds to a position (a BUY, or a SELL that
would go short). An EXIT only reduces what you already hold. Getting out must
always be possible: exits are checked for format, asset and short sales only;
all other rules become warnings.

What blocks an order (every order):
  format        missing tradingsymbol or transaction_type, non-integer or <= 0
                quantity (NSE cash equities trade in whole shares only), bad
                exchange/product/order_type/validity, LIMIT without price, SL
                without trigger_price & price
  asset         NSE F&O contracts (e.g. NIFTY26DEC25000CE, RELIANCE26DECFUT)
                unless "allow_options": true; invalid NSE symbol
  short         selling more than held unless "allow_short": true; a CNC
                (delivery) short is always blocked, only MIS can short

What blocks an entry (on top):
  blocked       symbol on your "blocked" list
  size          under min_order_inr or over max_order_inr
  position      position would exceed max_position_pct of the account
  cash          buy would dip into cash_buffer_pct or need margin
  duplicate     same symbol + side twice in batch or already placed today
  daily limit   max_orders_per_day orders already placed today
  stop          no stop while "require_stop": true (stop_loss.trigger_price or
                plan.stop); stop on the wrong side of entry
  loss          qty x (entry - worst_stop) over max_loss_per_trade_inr, using
                the SL limit price on stop-limit legs (conditional on fill; a
                gap or circuit lock past the SL limit leaves the stop unfilled)
  price         MARKET entry with only a stale (>15m) or missing quote and no
                same-day plan entry (stale quotes are allowed on exits only)
  reward:risk   gross (target - entry) / (entry - stop) under min_reward_risk
  daily loss    sum of today's entry max losses + this one over max_daily_loss_inr
  trades        max_trades_per_day entries already placed today
  window        before no_entries_before (09:30) or after no_entries_after
                (15:00) IST, at or after flat_by (15:15 IST), or NSE closed
                (weekend, NSE holiday, outside 09:15-15:30 IST)

Warnings include: Indian MIS/CNC charges dragging net R:R under min_reward_risk
or net max loss over max_loss_per_trade_inr, entries within 15 minutes of
flat_by (15:15 IST, ahead of the broker's ~15:20 MIS square-off), closing VWAP
window (15:00-15:30), live account mode, and NSE MIS non-OCO SL/target reminder.

Exit code 0 when every order passes, 1 when any order is blocked.
"""

import argparse
import datetime
import hashlib
import json
import math
import os
import re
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

KITE_FIELDS = (
    "variety", "exchange", "tradingsymbol", "transaction_type", "quantity",
    "product", "order_type", "validity", "price", "trigger_price",
    "disclosed_quantity", "tag",
)
PLAN_RISK_FIELDS = ("entry", "stop", "target")
EXCHANGES = {"NSE", "BSE"}
FNO_EXCHANGES = {"NFO", "BFO"}
PRODUCTS = {"MIS", "CNC", "NRML"}
ORDER_TYPES = {"MARKET", "LIMIT", "SL", "SL-M"}
VALIDITIES = {"DAY", "IOC", "TTL"}
VARIETIES = {"regular", "amo", "iceberg", "auction"}

NSE_FNO_RE = re.compile(
    r"^[A-Z0-9&-]{1,20}\d{2}"
    r"(?:(?:JAN|FEB|MAR|APR|MAY|JUN|JUL|AUG|SEP|OCT|NOV|DEC)(?:FUT|\d+(?:\.\d+)?(?:CE|PE))"
    r"|[1-9OND](?:0[1-9]|[12]\d|3[01])\d+(?:\.\d+)?(?:CE|PE))$"
)
NSE_SYMBOL_RE = re.compile(r"^[A-Z0-9][A-Z0-9&-]{0,19}$")
HHMM = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")
CLOCK_RE = re.compile(r"^\s*(\d{1,2}):(\d{2})\s*([AaPp][Mm])?\s*$")
PAISA_EPS = 0.005
FRESH_MINUTES = 15
IST_OFFSET = datetime.timedelta(hours=5, minutes=30)
TICK_BANDS = ((1000.0, 0.05), (5000.0, 0.10), (10000.0, 0.50), (20000.0, 1.00), (None, 5.00))

REF_WORDS = {
    "plan": "the plan's entry",
    "price": "the latest price",
    "limit": "the limit price",
    "trigger": "the trigger price",
    "stale price": "an old price",
}

_FALLBACK_HOLIDAYS = {
    "2026-01-15": "Municipal Corporation Election - Maharashtra",
    "2026-01-26": "Republic Day",
    "2026-03-03": "Holi",
    "2026-03-26": "Shri Ram Navami",
    "2026-03-31": "Shri Mahavir Jayanti",
    "2026-04-03": "Good Friday",
    "2026-04-14": "Dr. Baba Saheb Ambedkar Jayanti",
    "2026-05-01": "Maharashtra Day",
    "2026-05-28": "Bakri Id",
    "2026-06-26": "Muharram",
    "2026-09-14": "Ganesh Chaturthi",
    "2026-10-02": "Mahatma Gandhi Jayanti",
    "2026-10-20": "Dussehra",
    "2026-11-10": "Diwali Balipratipada",
    "2026-11-24": "Prakash Gurpurb Sri Guru Nanak Dev",
    "2026-12-25": "Christmas",
    "2027-01-26": "Republic Day",
    "2027-03-10": "Id-Ul-Fitr (provisional)",
    "2027-03-22": "Holi",
    "2027-03-26": "Good Friday",
    "2027-04-14": "Dr. Baba Saheb Ambedkar Jayanti",
    "2027-04-15": "Shri Ram Navami (provisional)",
    "2027-04-19": "Shri Mahavir Jayanti (provisional)",
    "2027-05-17": "Bakri Id (provisional)",
    "2027-06-15": "Muharram (provisional)",
    "2027-09-03": "Ganesh Chaturthi (provisional)",
    "2027-10-11": "Dussehra (provisional)",
    "2027-10-29": "Diwali Laxmi Pujan (Muhurat session only)",
    "2027-11-15": "Prakash Gurpurb Sri Guru Nanak Dev (provisional)",
}
_FALLBACK_SPECIAL_SESSIONS = {
    "2026-02-01": {"name": "Union Budget special live session", "open": "09:15", "close": "15:30"},
}


def _load_nse_calendar():
    p = os.path.join(os.path.dirname(os.path.abspath(__file__)), "nse_calendar.json")
    try:
        with open(p, encoding="utf-8") as fh:
            doc = json.load(fh)
        return (
            tuple(doc.get("years") or (2026, 2027)),
            dict(doc.get("holidays") or _FALLBACK_HOLIDAYS),
            dict(doc.get("special_sessions") or _FALLBACK_SPECIAL_SESSIONS),
        )
    except (OSError, ValueError, TypeError):
        return (2026, 2027), dict(_FALLBACK_HOLIDAYS), dict(_FALLBACK_SPECIAL_SESSIONS)


CALENDAR_YEARS, NSE_HOLIDAYS, NSE_SPECIAL_SESSIONS = _load_nse_calendar()
OPEN = datetime.time(9, 15)
CLOSE = datetime.time(15, 30)
VWAP_START = datetime.time(15, 0)
FLAT_WARN = datetime.timedelta(minutes=15)


class RiskError(Exception):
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
        raise RiskError('--now wants an IST time like "2026-12-11 10:00" or ...Z (UTC)')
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
        return False, "NSE holiday: " + extra[iso_d]
    if d.weekday() >= 5:
        return False, "weekend"
    name = NSE_HOLIDAYS.get(iso_d)
    if name:
        return False, "NSE holiday: " + name
    return True, ""


def session_hours(d, cfg=None):
    ok, _ = trading_day(d, cfg)
    if not ok:
        return None
    sp = _cfg_special_sessions(cfg).get(d.isoformat())
    if isinstance(sp, dict) and sp.get("open") and sp.get("close"):
        o_t = hhmm(sp["open"], "special_sessions.open")
        c_t = hhmm(sp["close"], "special_sessions.close")
        if o_t and c_t:
            return o_t, c_t
    return OPEN, CLOSE


def hhmm(value, key):
    if value in (None, "", False):
        return None
    m = HHMM.match(str(value).strip())
    if not m:
        raise RiskError('%s must be an IST time like "09:30", got %r' % (key, value))
    return datetime.time(int(m.group(1)), int(m.group(2)))


def window_check(now_ist, c):
    before = hhmm(c.get("no_entries_before"), "no_entries_before")
    after = hhmm(c.get("no_entries_after"), "no_entries_after")
    if before is None and after is None:
        return [], []
    warns = []
    d = now_ist.date()
    t = now_ist.time().replace(second=0, microsecond=0)
    if d.year not in CALENDAR_YEARS:
        warns.append("the NSE holiday list covers %s only: check nseindia.com for %s"
                     % (" and ".join(map(str, CALENDAR_YEARS)), d.isoformat()))
    ok, why = trading_day(d, c)
    stamp = now_ist.strftime("%a %Y-%m-%d %H:%M")
    if not ok:
        return ["window: NSE is closed today (%s, %s IST)" % (why, stamp)], warns
    sess = session_hours(d, c) or (OPEN, CLOSE)
    open_t, close_t = sess
    if t < open_t or now_ist.time() >= close_t:
        return ["window: NSE is closed (%s IST; regular session is %s to %s)"
                % (stamp, open_t.strftime("%H:%M"), close_t.strftime("%H:%M"))], warns
    if before is not None and t < before:
        return ["window: no new entries before %s IST (it is %s)" % (before.strftime("%H:%M"),
                                                                     t.strftime("%H:%M"))], warns
    if after is not None and t > after:
        return ["window: no new entries after %s IST (it is %s)" % (after.strftime("%H:%M"),
                                                                    t.strftime("%H:%M"))], warns
    flat = hhmm(c.get("flat_by"), "flat_by")
    if flat is not None:
        flat_dt = datetime.datetime.combine(d, flat)
        if t >= flat:
            return ["window: it is %s IST, at or past your flat_by %s: an entry now would have to be closed "
                    "at once" % (t.strftime("%H:%M"), flat.strftime("%H:%M"))], warns
        if datetime.datetime.combine(d, t) >= flat_dt - FLAT_WARN:
            warns.append("%s IST is within %d minutes of your flat_by %s: little time for the trade to work "
                         "before you close it" % (t.strftime("%H:%M"), FLAT_WARN.seconds // 60,
                                                  flat.strftime("%H:%M")))
    if t >= VWAP_START:
        warns.append("15:00-15:30 IST is NSE's closing VWAP window and near ~15:20 broker MIS auto-square-off")
    return [], warns


# ---------------------------------------------------------------- helpers & Indian charges

def normalize_symbol(sym):
    s = (sym or "").strip().upper()
    for pfx in ("NSE:", "BSE:", "NFO:", "BFO:"):
        if s.startswith(pfx):
            s = s[len(pfx):]
            break
    if s.endswith(".NS") or s.endswith(".BO"):
        s = s[:-3]
    return s


def tick_for(price):
    """NSE tick size: ₹0.01 under ₹250, then ₹0.05 / 0.10 / 0.50 / 1 / 5 by price band."""
    p = float(price)
    if p < 250.0:
        return 0.01
    for upto, tick in TICK_BANDS:
        if upto is None or p <= upto:
            return tick


def _on_tick(price, step):
    if step is None or step <= 0:
        return True
    units = round(float(price) / float(step))
    return abs(float(price) - round(units * float(step), 4)) <= 1e-6


def _parse_plan_clock_ist(day, text):
    if not text:
        return None
    m = CLOCK_RE.match(str(text).strip())
    if not m:
        return None
    h, mi = int(m.group(1)), int(m.group(2))
    ap = (m.group(3) or "").upper()
    if ap:
        if not 1 <= h <= 12:
            return None
        h = h % 12 + (12 if ap == "PM" else 0)
    if h > 23 or mi > 59:
        return None
    return datetime.datetime.combine(day, datetime.time(h, mi))


def read_json(path, what, required=True):
    if not path or not os.path.exists(path):
        if required:
            raise RiskError("no %s at %s" % (what, path))
        return None
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except json.JSONDecodeError as e:
        raise RiskError("%s is not valid JSON: %s" % (path, e))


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
    """Exact fingerprint shared with trader-broker/ticket.py (incl. risk-relevant plan fields)."""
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


def _norm_cfg_snapshot(cfg):
    c = dict(DEFAULTS)
    c.update(cfg or {})
    out = {}
    for k in sorted(DEFAULTS):
        v = c.get(k)
        if k == "blocked":
            out[k] = sorted({normalize_symbol(str(x)) for x in (v or []) if normalize_symbol(str(x))})
        elif k in ("paper", "require_stop", "fractional", "allow_options", "allow_margin", "allow_short"):
            out[k] = bool(v)
        elif k in ("exchange", "product"):
            out[k] = str(v or "").strip().upper()
        elif k == "broker":
            out[k] = str(v or "").strip().lower()
        elif k in ("no_entries_before", "no_entries_after", "flat_by"):
            out[k] = str(v).strip() if v not in (None, "", False) else None
        elif v is not None:
            f = _f(v)
            out[k] = round(f, 4) if f is not None else v
        else:
            out[k] = None
    if c.get("extra_holidays"):
        out["extra_holidays"] = sorted(_cfg_holidays(c).items())
    if c.get("special_sessions"):
        sp = _cfg_special_sessions(c)
        out["special_sessions"] = sorted((k, sp[k]) for k in sp if k not in NSE_SPECIAL_SESSIONS)
    if isinstance(c.get("tick_sizes"), dict) and c["tick_sizes"]:
        out["tick_sizes"] = {normalize_symbol(str(k)): round(float(_f(v)), 4)
                             for k, v in sorted(c["tick_sizes"].items()) if _f(v) and _f(v) > 0}
    return out


def config_fingerprint(cfg):
    blob = json.dumps(_norm_cfg_snapshot(cfg), sort_keys=True, separators=(",", ":"))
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


def _f(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def _paise(x):
    return math.floor(float(x) * 100 + 0.5 + 1e-9) / 100.0


def money(x):
    s = "{:,.2f}".format(float(x))
    return "\u20b9" + (s[:-3] if s.endswith(".00") else s)


def _p(x):
    return "%.2f" % float(x)


# Zerodha 2026 equity rate card (zerodha.com/charges): exchange txn fee by exchange, and the
# flat DP charge (₹3.5 CDSL + ₹9.5 Zerodha + ₹2.34 GST) per scrip on a day delivery shares are sold.
TXN_RATE = {"NSE": 0.0000307, "BSE": 0.0000375}
DP_CHARGE_INR = 15.34


def indian_charges(buy_price, sell_price, qty, product="MIS", exchange="NSE"):
    """Round-trip charges in INR on Zerodha's 2026 equity rate card (incl. CNC DP charge)."""
    prod = str(product or "MIS").upper()
    q = int(round(qty))
    buy_val = _paise(buy_price * q)
    sell_val = _paise(sell_price * q)
    turnover = _paise(buy_val + sell_val)
    if prod == "CNC":
        brokerage = 0.0
        stt = _paise(0.001 * turnover)
        stamp = _paise(0.00015 * buy_val)
    else:
        brokerage = _paise(min(20.0, 0.0003 * buy_val) + min(20.0, 0.0003 * sell_val))
        stt = _paise(0.00025 * sell_val)
        stamp = _paise(0.00003 * buy_val)
    exchange_txn = _paise(TXN_RATE.get(str(exchange or "NSE").upper(), TXN_RATE["NSE"]) * turnover)
    sebi = _paise(0.000001 * turnover)
    gst = _paise(0.18 * (brokerage + exchange_txn + sebi))
    dp = DP_CHARGE_INR if prod == "CNC" and q > 0 else 0.0
    total = _paise(brokerage + stt + exchange_txn + sebi + stamp + gst + dp)
    return {"brokerage": brokerage, "stt": stt, "exchange_txn": exchange_txn, "sebi": sebi,
            "stamp": stamp, "gst": gst, "dp": dp, "total": total}


def account(cfg, portfolio, prices):
    warnings = []
    default_exch = str(cfg.get("exchange") or "NSE").strip().upper()
    if portfolio is None:
        budget = _f(cfg.get("budget"))
        if not budget:
            raise RiskError("no trader/portfolio.json and no budget in config: nothing to check against")
        return {"cash": budget, "shares": {}, "holdings": {}, "values": {}}, warnings
    cash = _f(portfolio.get("cash"))
    if cash is None:
        raise RiskError('portfolio.json needs a "cash" number')
    shares, holdings, values = {}, {}, {}
    for p in portfolio.get("positions", []):
        t = normalize_symbol(str(p.get("tradingsymbol") or p.get("ticker") or p.get("symbol") or ""))
        if not t:
            continue
        ex = str(p.get("exchange") or default_exch).strip().upper()
        pos_prod = str(p["product"]).strip().upper() if p.get("product") else None
        buckets = holdings.setdefault((ex, t), {})
        lots = p.get("lots") or []
        lot_sum = 0.0
        for l in lots:
            ls = _f(l.get("shares")) or 0.0
            lp = str(l["product"]).strip().upper() if l.get("product") else pos_prod
            buckets[lp] = buckets.get(lp, 0.0) + ls
            lot_sum += ls
        n = _f(p.get("shares", p.get("qty", p.get("quantity"))))
        if n is None:
            n = lot_sum
        elif not lots or abs(n - lot_sum) > 1e-9:
            rem = n - lot_sum
            buckets[pos_prod] = buckets.get(pos_prod, 0.0) + rem
        shares[t] = shares.get(t, 0.0) + n
        if prices.get(t):
            values[t] = shares[t] * prices[t]
        else:
            basis = sum(_f(l.get("cost")) or 0 for l in lots)
            values[t] = values.get(t, 0.0) + basis
            warnings.append("no price for %s: valued at cost basis %s" % (t, money(basis)))
    return {"cash": cash, "shares": shares, "holdings": holdings, "values": values}, warnings


def _avail_long(holdings, exch, sym, prod):
    b = holdings.get((exch, sym), {})
    return max(b.get(prod, 0.0), 0.0) + max(b.get(None, 0.0), 0.0)


def _avail_short(holdings, exch, sym, prod):
    b = holdings.get((exch, sym), {})
    return max(-b.get(prod, 0.0), 0.0) + max(-b.get(None, 0.0), 0.0)


def _other_holdings_note(holdings, exch, sym, prod):
    parts = []
    for (e, s), b in sorted(holdings.items()):
        if s != sym:
            continue
        for pr, sh in sorted(b.items(), key=lambda kv: kv[0] or ""):
            if sh <= 1e-9:
                continue
            if e == exch and (pr == prod or pr is None):
                continue
            parts.append("%s %s:%s" % (_num(sh), e, pr or "untagged"))
    return (", ".join(parts)) if parts else ""


def _apply_batch_shares(holdings, shares_tot, exch, sym, prod, side, q):
    b = holdings.setdefault((exch, sym), {})
    if side == "BUY":
        rem = q
        if b.get(prod, 0.0) < -1e-9:
            cover = min(rem, -b[prod])
            b[prod] += cover
            rem -= cover
        if rem > 1e-9 and b.get(None, 0.0) < -1e-9:
            cover_u = min(rem, -b[None])
            b[None] += cover_u
            rem -= cover_u
        if rem > 1e-9:
            b[prod] = b.get(prod, 0.0) + rem
        shares_tot[sym] = shares_tot.get(sym, 0.0) + q
    elif side == "SELL":
        rem = q
        if b.get(prod, 0.0) > 1e-9:
            take = min(rem, b[prod])
            b[prod] -= take
            rem -= take
        if rem > 1e-9 and b.get(None, 0.0) > 1e-9:
            take_u = min(rem, b[None])
            b[None] -= take_u
            rem -= take_u
        if rem > 1e-9:
            b[prod] = b.get(prod, 0.0) - rem
        shares_tot[sym] = shares_tot.get(sym, 0.0) - q


def rec_day(rec):
    return str(rec.get("date") or str(rec.get("at", ""))[:10])


def rec_is_entry(rec):
    k = rec.get("kind")
    if k:
        return k == "entry"
    return str(rec.get("side") or rec.get("transaction_type") or "").upper() == "BUY"


def placed_today(state, today):
    recs = [r for r in ((state or {}).get("orders") or []) if rec_day(r) == today]
    cancelled_keys = set()
    for r in recs:
        if r.get("status") == "cancelled":
            cancelled_keys.add((r.get("fingerprint"), r.get("index")))
            if r.get("fingerprint"):
                cancelled_keys.add((r.get("fingerprint"), None))
    out = []
    for r in recs:
        if r.get("status") == "placed":
            if (r.get("fingerprint"), r.get("index")) in cancelled_keys:
                continue
            if r.get("fingerprint") and (r.get("fingerprint"), None) in cancelled_keys and r.get("index") is None:
                continue
            out.append(r)
    return out


def _daily_loss_summary(state, today, entries_today, default_exch="NSE", default_prod="MIS"):
    """Compute today's risk usage = remaining planned risk on open intraday entries + net realized intraday loss."""
    warns = []
    fills = [r for r in ((state or {}).get("orders") or [])
             if r.get("status") == "filled" and rec_day(r) == today]
    open_lots = {}
    filled_entry_qty = {}
    realized_pnl = 0.0
    for f in fills:
        sym = normalize_symbol(str(f.get("symbol") or f.get("tradingsymbol") or ""))
        side = str(f.get("side") or f.get("transaction_type") or "").strip().upper()
        ex = str(f.get("exchange") or default_exch or "NSE").strip().upper()
        pr = str(f.get("product") or default_prod or "MIS").strip().upper()
        q = _f(f.get("qty") if f.get("qty") is not None else f.get("quantity")) or 0.0
        px = _f(f.get("price")) or 0.0
        ch = _f(f.get("charges")) or 0.0
        realized_pnl -= ch
        if not sym or q <= 0 or px <= 0 or side not in ("BUY", "SELL"):
            continue
        key = (ex, sym, pr)
        lots = open_lots.setdefault(key, [])
        rem = q
        if side == "BUY":
            while rem > 1e-9 and lots and lots[0][0] < -1e-9:
                take = min(rem, -lots[0][0])
                realized_pnl += (lots[0][1] - px) * take
                lots[0][0] += take
                rem -= take
                if abs(lots[0][0]) <= 1e-9:
                    lots.pop(0)
            if rem > 1e-9:
                lots.append([rem, px])
                filled_entry_qty[key] = filled_entry_qty.get(key, 0.0) + rem
        else:
            while rem > 1e-9 and lots and lots[0][0] > 1e-9:
                take = min(rem, lots[0][0])
                realized_pnl += (px - lots[0][1]) * take
                lots[0][0] -= take
                rem -= take
                if abs(lots[0][0]) <= 1e-9:
                    lots.pop(0)
            if rem > 1e-9:
                lots.append([-rem, px])
                filled_entry_qty[key] = filled_entry_qty.get(key, 0.0) + rem

    # Match placed entries against intraday open vs closed fills per symbol
    fills_by_sym = {}
    open_by_sym = {}
    for (ex, sym, pr), tot_q in filled_entry_qty.items():
        fills_by_sym[sym] = fills_by_sym.get(sym, 0.0) + tot_q
    for (ex, sym, pr), lots in open_lots.items():
        open_by_sym[sym] = open_by_sym.get(sym, 0.0) + sum(abs(l[0]) for l in lots)

    open_risk = 0.0
    for r in entries_today:
        sym = normalize_symbol(str(r.get("symbol") or r.get("tradingsymbol") or ""))
        ml = _f(r.get("max_loss"))
        if sym in fills_by_sym:
            tot_f = fills_by_sym[sym]
            rem_f = open_by_sym.get(sym, 0.0)
            frac = min(1.0, max(0.0, rem_f / tot_f)) if tot_f > 1e-9 else 0.0
            if ml is not None:
                open_risk += ml * frac
            elif frac > 1e-9:
                warns.append("an entry placed today (%s %s) has no max loss in the log; not counted in daily loss"
                             % (r.get("side"), r.get("symbol")))
        else:
            if ml is None:
                warns.append("an entry placed today (%s %s) has no max loss in the log; not counted in daily loss"
                             % (r.get("side"), r.get("symbol")))
            else:
                open_risk += ml
    realized_loss = max(0.0, -realized_pnl)
    return round(open_risk + realized_loss, 2), round(realized_pnl, 2), warns


# ---------------------------------------------------------------- the check

def check(orders, cfg, portfolio=None, prices=None, state=None, today=None, now=None, price_times=None):
    """Pure function. Returns {"results": [...], "pass": n, "block": n, "warnings": [...]}."""
    c = dict(DEFAULTS)
    c.update(cfg or {})
    prices = {normalize_symbol(str(k)): float(v) for k, v in (prices or {}).items() if _f(v)}
    now_utc = now or parse_now(None)
    now_ist = to_ist(now_utc)
    today = today or now_ist.date().isoformat()
    acct, top_warn = account(c, portfolio, prices)
    blocked = {normalize_symbol(str(b)) for b in (c.get("blocked") or [])}
    done_today = placed_today(state, today)
    count_today = len(done_today)
    entries_today = [r for r in done_today if rec_is_entry(r)]
    loss_today, realized_pnl_today, loss_warns = _daily_loss_summary(
        state, today, entries_today, str(c.get("exchange") or "NSE"), str(c.get("product") or "MIS"))
    top_warn.extend(loss_warns)
    placed_keys = {(normalize_symbol(str(r.get("symbol") or r.get("tradingsymbol") or "")),
                    str(r.get("side") or r.get("transaction_type") or "").upper()) for r in done_today}
    win_reasons, win_warns = window_check(now_ist, c)
    seen = set()
    results = []
    batch_entries, batch_loss = 0, 0.0
    if not c.get("paper", True):
        top_warn.append('LIVE account ("paper": false): real money on NSE. Ensure static IP for self-hosted Kite API (SEBI 2026 rule).')
    top_warn.extend(win_warns)

    def fresh(sym):
        if sym not in prices:
            return None
        if price_times is None:
            return prices[sym]
        t = price_times.get(sym)
        if t is None:
            return None
        age = (now_utc - t).total_seconds()
        return prices[sym] if -60 <= age <= FRESH_MINUTES * 60 else None

    for i, o in enumerate(orders, 1):
        reasons, warns, info = [], [], []
        later = []
        sym = normalize_symbol(str(o.get("tradingsymbol") or o.get("symbol") or ""))
        side = str(o.get("transaction_type") or o.get("side") or "").strip().upper()
        exch = str(o.get("exchange") or "NSE").strip().upper()
        prod = str(o.get("product") or c.get("product") or "MIS").strip().upper()
        otype = str(o.get("order_type") or o.get("type") or "MARKET").strip().upper()
        val = str(o.get("validity") or "DAY").strip().upper()
        var = str(o.get("variety") or "regular").strip().lower()
        qty_raw = o.get("quantity") if o.get("quantity") is not None else o.get("qty")
        q = _f(qty_raw)
        plan = o.get("plan") if isinstance(o.get("plan"), dict) else {}
        sl_leg = o.get("stop_loss") if isinstance(o.get("stop_loss"), dict) else {}
        tp_leg = o.get("take_profit") if isinstance(o.get("take_profit"), dict) else {}
        value = None

        is_fno = bool(sym and NSE_FNO_RE.match(sym))
        # format
        if not sym:
            reasons.append("format: no tradingsymbol")
        if side not in ("BUY", "SELL"):
            reasons.append("format: transaction_type must be BUY or SELL, got %r" % side)
        if q is None or q <= 0:
            reasons.append("format: quantity must be a positive integer, got %r" % qty_raw)
        elif abs(q - round(q)) > 1e-9:
            reasons.append("format: NSE cash equities trade in whole shares only, got quantity %r" % qty_raw)
        if exch in FNO_EXCHANGES:
            if not c.get("allow_options"):
                reasons.append('asset: exchange %s is for F&O derivatives; derivatives are off ("allow_options": false)'
                               % exch)
            elif sym and not is_fno:
                reasons.append("format: %s is a cash equity; use NSE or BSE instead of %s" % (sym, exch))
        elif exch not in EXCHANGES:
            reasons.append("format: exchange must be NSE or BSE, got %r" % exch)
        if prod not in PRODUCTS:
            reasons.append("format: product must be MIS, CNC or NRML, got %r" % prod)
        elif prod == "NRML" and not c.get("allow_options"):
            reasons.append("format: NRML is for F&O derivatives; use MIS or CNC for NSE cash equities")
        if otype not in ORDER_TYPES:
            reasons.append("format: unknown order_type %r" % otype)
        if val not in VALIDITIES:
            reasons.append("format: unknown validity %r" % val)
        if var not in VARIETIES:
            reasons.append("format: unknown variety %r" % var)
        if otype in ("LIMIT", "SL") and (_f(o.get("price")) is None or _f(o.get("price")) <= 0):
            reasons.append("format: a %s order needs a positive price" % otype)
        if otype in ("SL", "SL-M") and (_f(o.get("trigger_price")) is None or _f(o.get("trigger_price")) <= 0):
            reasons.append("format: a %s order needs a positive trigger_price" % otype)

        # asset: block NSE F&O contracts unless allow_options is true
        if is_fno:
            if not c.get("allow_options"):
                reasons.append('asset: %s is an NSE F&O contract; derivatives are off ("allow_options": false)' % sym)
            else:
                if exch in EXCHANGES:
                    reasons.append("format: F&O contract %s must use exchange NFO or BFO on Kite, got %r"
                                   % (sym, exch))
                warns.append("NSE F&O derivative order: ~91%% of individual F&O traders lose money (SEBI study)")
        elif sym and not NSE_SYMBOL_RE.match(sym):
            reasons.append("asset: %s does not look like an NSE equity symbol" % sym)

        # entry vs exit (matched by exchange, symbol, and product)
        held_long = _avail_long(acct["holdings"], exch, sym, prod)
        held_short = _avail_short(acct["holdings"], exch, sym, prod)
        held_value = acct["values"].get(sym, 0.0)
        exiting = False
        if side == "SELL" and held_long > 1e-9 and q is not None:
            exiting = q <= held_long + 1e-9
        elif side == "BUY" and held_short > 1e-9 and q is not None:
            exiting = q <= held_short + 1e-9
        kind = "exit" if exiting else "entry"

        # reference price (never use a stale quote or stale/prior-day plan to approve a new MARKET entry)
        plan_entry_raw = _f(plan.get("entry"))
        plan_date = str(plan.get("date")).strip() if plan.get("date") else None
        plan_stale = bool(plan_date and plan_date != today)
        plan_time_stale = False
        if kind == "entry" and otype == "MARKET" and plan_entry_raw is not None:
            if plan.get("entry_time"):
                et_dt = _parse_plan_clock_ist(now_ist.date(), plan.get("entry_time"))
                age_et = (now_ist - et_dt).total_seconds() if et_dt else None
                plan_time_stale = (age_et is None) or not (-60 <= age_et <= FRESH_MINUTES * 60)
            elif sym in prices and fresh(sym) is None:
                plan_time_stale = True
        plan_entry = None if ((plan_stale or plan_time_stale) and kind == "entry") else plan_entry_raw
        live = fresh(sym)

        # NSE cash tick-size validation on order and exit legs
        if not is_fno and exch == "NSE":
            cfg_ticks = {normalize_symbol(str(tk)): _f(tv)
                         for tk, tv in ((c.get("tick_sizes") or {}).items()) if _f(tv) and _f(tv) > 0}
            explicit_tick = _f(o.get("tick_size")) or cfg_ticks.get(sym) or _f(plan.get("tick_size"))
            tick_ref = _f(o.get("price")) or _f(o.get("trigger_price")) or plan_entry_raw or live
            tick_step = explicit_tick or (tick_for(tick_ref) if tick_ref and tick_ref > 0 else None)
            if tick_step:
                tick_checks = []
                if otype in ("LIMIT", "SL") and _f(o.get("price")) and _f(o.get("price")) > 0:
                    tick_checks.append(("order price", _f(o.get("price"))))
                if otype in ("SL", "SL-M") and _f(o.get("trigger_price")) and _f(o.get("trigger_price")) > 0:
                    tick_checks.append(("order trigger_price", _f(o.get("trigger_price"))))
                if _f(sl_leg.get("trigger_price")) and _f(sl_leg.get("trigger_price")) > 0:
                    tick_checks.append(("stop_loss trigger_price", _f(sl_leg.get("trigger_price"))))
                if str(sl_leg.get("order_type") or "SL").strip().upper() == "SL" \
                        and _f(sl_leg.get("price")) and _f(sl_leg.get("price")) > 0:
                    tick_checks.append(("stop_loss price", _f(sl_leg.get("price"))))
                if _f(tp_leg.get("price")) and _f(tp_leg.get("price")) > 0:
                    tick_checks.append(("take_profit price", _f(tp_leg.get("price"))))
                for lbl_t, px_t in tick_checks:
                    if not _on_tick(px_t, tick_step):
                        reasons.append("format: %s %.4g is not a valid \u20b9%.2f NSE tick multiple "
                                       "(set tick_sizes in config if NSE's monthly tick differs)"
                                       % (lbl_t, px_t, tick_step))

        ref, ref_from = None, None
        if otype in ("LIMIT", "SL"):
            ref, ref_from = _f(o.get("price")), "limit"
        elif otype == "SL-M":
            ref, ref_from = _f(o.get("trigger_price")), "trigger"
        if ref is None:
            cands = [(p, w) for p, w in ((plan_entry, "plan"), (live, "price")) if p]
            if cands:
                ref, ref_from = max(cands, key=lambda x: x[0])
                ref = _paise(ref)
                if live and ref_from == "price" and plan_entry and live > plan_entry + PAISA_EPS:
                    info.append("%s last %s is above plan entry %s: risk measured from %s"
                                % (sym, money(ref), money(plan_entry), money(ref)))
            elif kind == "exit" and sym in prices:
                ref, ref_from = prices[sym], "stale price"
        if plan_entry and live is None and sym in prices and price_times is not None and otype == "MARKET":
            warns.append("the %s price in trader/prices.json is older than %d minutes: not used"
                         % (sym, FRESH_MINUTES))
        if q and ref:
            value = round(q * ref, 2)

        if kind == "entry" and value is None and q:
            if plan_time_stale and plan.get("entry_time"):
                later.append("price: plan entry at %s IST is older than %d minutes and there is no fresh quote "
                             "for %s; refresh quotes (alerts.py quote %s --write) or use a LIMIT order"
                             % (plan.get("entry_time"), FRESH_MINUTES, sym, sym))
            elif sym in prices and live is None:
                later.append("price: %s quote in trader/prices.json is stale (>%d min old or undated); "
                             "refresh quotes (alerts.py quote %s --write) or use a LIMIT order"
                             % (sym, FRESH_MINUTES, sym))
            elif plan_stale:
                later.append("price: plan entry for %s is dated %s, not %s; refresh the plan or quotes"
                             % (sym, plan_date, today))
            else:
                later.append("price: no price for %s to size %s shares; run trader-alerts: alerts.py quote %s --write"
                             % (sym, _num(q), sym))

        # blocked & size
        if sym in blocked:
            later.append("blocked: %s is on your blocked list" % sym)
        if value is not None:
            if value < float(c.get("min_order_inr") or 0) - PAISA_EPS:
                later.append("size: %s is under your %s minimum order" % (money(value), money(c["min_order_inr"])))
            if c.get("max_order_inr") and value > float(c["max_order_inr"]) + PAISA_EPS:
                later.append("size: %s is over your %s max order" % (money(value), money(c["max_order_inr"])))

        # account cash & position cap
        cash = acct["cash"]
        total = cash + sum(acct["values"].values())
        buffer_inr = total * float(c.get("cash_buffer_pct") or 0) / 100.0
        if value is not None and side == "BUY" and kind == "entry":
            after_cash = cash - value
            if after_cash < -PAISA_EPS and not c.get("allow_margin"):
                later.append("cash: needs %s but only %s cash; margin/MIS leverage is off"
                             % (money(value), money(cash)))
            elif after_cash < buffer_inr - PAISA_EPS:
                later.append("cash: leaves %s cash, under your %s%% buffer of %s"
                             % (money(max(after_cash, 0)), _pct(c["cash_buffer_pct"]), money(buffer_inr)))
            pos_after = held_value + value
            limit = total * float(c.get("max_position_pct") or 100) / 100.0
            if total > 0 and pos_after > limit + PAISA_EPS:
                later.append("position: %s would be %s, %.1f%% of the %s account, over your %s%% cap"
                             % (sym, money(pos_after), 100.0 * pos_after / total, money(total),
                                _pct(c["max_position_pct"])))
        if side == "SELL" and sym and kind == "entry":
            over = (q > held_long + 1e-9) if q is not None else (held_long <= 0)
            other_note = _other_holdings_note(acct["holdings"], exch, sym, prod)
            other_s = (" (%s held in another product/exchange)" % other_note) if other_note else ""
            if over and prod == "CNC":
                reasons.append("short: selling more %s:%s (CNC) than held (%s shares%s); Indian delivery (CNC) "
                               "shorts are not allowed and go to NSE auction with a penalty. Only intraday "
                               "(MIS) shorts are possible" % (exch, sym, _num(held_long), other_s))
            elif over and not c.get("allow_short"):
                reasons.append("short: selling more %s:%s (%s) than held (%s %s shares%s); short selling is off. "
                               "If you bought it, record the fill first (ticket.py fill)"
                               % (exch, sym, prod, _num(held_long), prod, other_s))

        # day-trade checks: stop (worst SL-limit fill), loss, R:R, charges impact, daily loss, trades, window
        max_loss = net_max_loss = risk_ps = worst_risk_ps = rr = net_rr = stop = worst_stop = target = None
        if kind == "entry" and side in ("BUY", "SELL"):
            long = side == "BUY"
            leg_stop = _f(sl_leg.get("trigger_price"))
            plan_stop = _f(plan.get("stop"))
            stop = leg_stop if leg_stop else plan_stop
            worst_stop = stop
            sl_otype = str(sl_leg.get("order_type") or "SL").strip().upper()
            sl_lim = _f(sl_leg.get("price")) if leg_stop and sl_otype == "SL" else _f(plan.get("stop_limit"))
            if stop and sl_lim and (leg_stop or not sl_leg):
                if long and sl_lim > stop + PAISA_EPS:
                    later.append("stop: SELL SL limit %s cannot be above trigger %s" % (money(sl_lim), money(stop)))
                elif not long and sl_lim < stop - PAISA_EPS:
                    later.append("stop: BUY SL limit %s cannot be below trigger %s" % (money(sl_lim), money(stop)))
                else:
                    worst_stop = sl_lim
            target = _f(tp_leg.get("price")) or _f(plan.get("target"))
            if leg_stop and plan_stop and abs(leg_stop - plan_stop) > PAISA_EPS:
                warns.append("SL leg trigger %s differs from plan stop %s: SL leg is what protects the trade"
                             % (money(leg_stop), money(plan_stop)))
            if stop and not leg_stop:
                warns.append("stop %s is in the plan only: place an SL order after entry and set alerts"
                             % money(stop))
            if prod == "MIS" and leg_stop and _f(tp_leg.get("price")):
                warns.append("NSE MIS SL and Target are separate orders (NOT OCO): cancel the opposite leg "
                             "immediately when one fills to avoid opening an unintended short")
            if not stop:
                if c.get("require_stop", True):
                    later.append('stop: no stop. Every entry needs one ("require_stop": true), from trader-exit '
                                 'and trader-budget')
                else:
                    warns.append("no stop: max loss is uncapped")
            elif ref:
                if (long and stop >= ref - PAISA_EPS) or (not long and stop <= ref + PAISA_EPS):
                    later.append("stop: stop %s must be %s entry %s for a %s"
                                 % (money(stop), "below" if long else "above", money(ref), side))
                else:
                    risk_p = int(round(abs(ref - stop) * 100))
                    worst_risk_p = int(round(abs(ref - worst_stop) * 100))
                    risk_ps = risk_p / 100.0
                    worst_risk_ps = worst_risk_p / 100.0
                    shares = q if q is not None else 0
                    max_loss = round(shares * worst_risk_ps, 2)
                    buy_s, sell_s = (ref, worst_stop) if long else (worst_stop, ref)
                    ch_stop = indian_charges(buy_s, sell_s, shares, prod, exch) if shares > 0 else {"total": 0.0}
                    net_max_loss = round(max_loss + ch_stop["total"], 2)
                    cap = _f(c.get("max_loss_per_trade_inr"))
                    stop_desc = ("SL limit %s (trigger %s)" % (money(worst_stop), money(stop))
                                 if abs(worst_stop - stop) > PAISA_EPS else "stop %s" % money(stop))
                    if cap and max_loss > cap + PAISA_EPS:
                        later.append("loss: %s shares x %s risk/share = %s at %s, over your %s max loss per trade"
                                     % (_num(shares), money(worst_risk_ps), money(max_loss), stop_desc, money(cap)))
                    elif cap and net_max_loss > cap + PAISA_EPS:
                        warns.append("net max loss incl. Indian %s charges (%s) is %s at %s, slightly above your %s cap"
                                     % (prod, money(ch_stop["total"]), money(net_max_loss), stop_desc, money(cap)))
                    min_rr = _f(c.get("min_reward_risk"))
                    if target:
                        if (long and target <= ref + PAISA_EPS) or (not long and target >= ref - PAISA_EPS):
                            later.append("target: target %s must be %s entry %s"
                                         % (money(target), "above" if long else "below", money(ref)))
                        else:
                            rr = round(int(round(abs(target - ref) * 100)) / float(risk_p), 2)
                            buy_t, sell_t = (ref, target) if long else (target, ref)
                            ch_tgt = indian_charges(buy_t, sell_t, shares, prod, exch) if shares > 0 else {"total": 0.0}
                            gross_gain = round(shares * abs(target - ref), 2)
                            net_gain = round(gross_gain - ch_tgt["total"], 2)
                            net_rr = round(net_gain / net_max_loss, 2) if net_max_loss > 0 else 0.0
                            if min_rr and rr < min_rr - 1e-9:
                                later.append("reward:risk: %.2f (target %s, entry %s, stop %s) is under your minimum %s"
                                             % (rr, money(target), money(ref), money(stop), _num(min_rr)))
                            elif min_rr and net_rr < min_rr - 1e-9:
                                warns.append("Indian %s charges (%s) pull net R:R down from %.2f to %.2f (under %s)"
                                             % (prod, money(ch_tgt["total"]), rr, net_rr, _num(min_rr)))
                    elif min_rr:
                        later.append("reward:risk: no target to measure against (min_reward_risk %s)" % _num(min_rr))
            daily = _f(c.get("max_daily_loss_inr"))
            if daily and max_loss is not None:
                used = loss_today + batch_loss
                if used + max_loss > daily + PAISA_EPS:
                    later.append("daily loss: %s already at risk today plus %s = %s, over your %s daily loss limit"
                                 % (money(used), money(max_loss), money(used + max_loss), money(daily)))
            cap_t = int(c.get("max_trades_per_day") or 0)
            if cap_t and len(entries_today) + batch_entries >= cap_t:
                later.append("trades: %d entries placed today plus %d passed in batch; limit is %d/day"
                             % (len(entries_today), batch_entries, cap_t))
            later.extend(win_reasons)
            if stop and ref and risk_ps:
                lim_note = (" (SL limit %s, %s/share; non-fill possible on gap/circuit lock)"
                            % (money(worst_stop), money(worst_risk_ps))
                            if worst_stop and abs(worst_stop - stop) > PAISA_EPS
                            else " (conditional on stop fill; gap/circuit lock can exceed)")
                info.append("entry %s (%s), stop %s%s, target %s: trigger risk %s/share"
                            % (money(ref), REF_WORDS.get(ref_from, ref_from), money(stop), lim_note,
                               money(target) if target else "none", money(risk_ps)))
                info.append("conditional max loss %s gross / %s net%s, R:R %s gross / %s net%s"
                            % (money(max_loss), money(net_max_loss),
                               (" (limit %s)" % money(c["max_loss_per_trade_inr"]))
                               if _f(c.get("max_loss_per_trade_inr")) else "",
                               ("%.2f" % rr) if rr is not None else "n/a",
                               ("%.2f" % net_rr) if net_rr is not None else "n/a",
                               (" (min %s)" % _num(c["min_reward_risk"])) if _f(c.get("min_reward_risk")) else ""))
            if daily or cap_t:
                info.append("today before this: %d of %s trades, %s of %s daily loss"
                            % (len(entries_today) + batch_entries, cap_t or "unlimited",
                               money(loss_today + batch_loss), money(daily) if daily else "no limit on"))

        # duplicates & daily order limit
        key = (sym, side)
        if key in seen:
            later.append("duplicate: a second %s %s in this batch" % (side, sym))
        if key in placed_keys:
            later.append("duplicate: %s %s was already placed today" % (side, sym))
        passed_so_far = sum(1 for r in results if r["verdict"] == "PASS")
        cap_n = int(c.get("max_orders_per_day") or 0)
        if cap_n and count_today + passed_so_far >= cap_n:
            later.append("daily limit: %d placed today plus %d passed in batch; limit is %d/day"
                         % (count_today, passed_so_far, cap_n))
        seen.add(key)

        if kind == "entry":
            reasons.extend(later)
        else:
            warns.extend("exit, not blocked: " + x for x in later)

        verdict = "BLOCK" if reasons else "PASS"
        if verdict == "PASS":
            if kind == "entry" and side in ("BUY", "SELL"):
                batch_entries += 1
                batch_loss += max_loss or 0.0
            if side == "BUY":
                if value is not None:
                    acct["cash"] -= value
                    acct["values"][sym] = acct["values"].get(sym, 0.0) + value
                if q is not None:
                    _apply_batch_shares(acct["holdings"], acct["shares"], exch, sym, prod, "BUY", q)
            elif side == "SELL":
                if value is not None:
                    acct["cash"] += value
                    acct["values"][sym] = max(acct["values"].get(sym, 0.0) - value, 0.0)
                if q is not None:
                    _apply_batch_shares(acct["holdings"], acct["shares"], exch, sym, prod, "SELL", q)

        results.append({
            "index": i, "exchange": exch, "symbol": sym, "side": side, "product": prod, "kind": kind,
            "quantity": int(round(q)) if q is not None else None,
            "amount": "%s shares" % (_num(q) if q is not None else "?"),
            "value_inr": round(value, 2) if value is not None else None,
            "entry_ref": round(ref, 2) if ref else None, "entry_ref_from": ref_from,
            "stop": stop, "stop_limit": worst_stop if worst_stop != stop else None,
            "target": target, "risk_per_share": risk_ps, "worst_risk_per_share": worst_risk_ps,
            "max_loss": max_loss, "net_max_loss": net_max_loss,
            "reward_risk": rr, "net_reward_risk": net_rr,
            "fingerprint": fingerprint(o), "verdict": verdict,
            "reasons": reasons, "warnings": warns, "info": info,
        })

    return {
        "exchange": "NSE",
        "currency": "INR",
        "date": today,
        "now_ist": now_ist.strftime("%Y-%m-%d %H:%M"),
        "checked_at": now_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "paper": bool(c.get("paper", True)),
        "config": _norm_cfg_snapshot(c),
        "config_fingerprint": config_fingerprint(c),
        "portfolio_fingerprint": portfolio_fingerprint(portfolio, str(c.get("exchange") or "NSE")),
        "executions_fingerprint": executions_fingerprint(state, today),
        "results": results,
        "pass": sum(1 for r in results if r["verdict"] == "PASS"),
        "block": sum(1 for r in results if r["verdict"] == "BLOCK"),
        "warnings": top_warn,
        "cash_after": round(acct["cash"], 2),
        "today": {"orders_placed": count_today, "entries_placed": len(entries_today),
                  "loss_at_risk": round(loss_today, 2), "realized_pnl": realized_pnl_today},
    }


def _pct(x):
    x = float(x)
    return str(int(x)) if x == int(x) else ("%.2f" % x)


def _num(x):
    x = float(x)
    return str(int(x)) if x == int(x) else ("%.4f" % x).rstrip("0")


def report(res):
    lines = []
    for w in res["warnings"]:
        lines.append("WARNING: " + w)
    if res["warnings"]:
        lines.append("")
    for r in res["results"]:
        lines.append("%-5s #%d %s %s:%s %s (%s), %s" % (
            r["verdict"], r["index"], r["side"], r["exchange"], r["symbol"], r["amount"], r["product"], r["kind"]))
        for x in r.get("info", []):
            lines.append("          " + x)
        for x in r["reasons"]:
            lines.append("        - " + x)
        for x in r["warnings"]:
            lines.append("        ~ " + x)
    lines.append("")
    lines.append("%d passed, %d blocked at %s IST. Cash after passed orders: %s (%s account)."
                 % (res["pass"], res["block"], res["now_ist"], money(res["cash_after"]),
                    "paper" if res["paper"] else "LIVE"))
    if res["block"]:
        lines.append("Blocked orders do not go to the broker. Fix the order or your rules, then check again.")
    else:
        lines.append("Every order passed. trader-broker still asks you yes or no for each one.")
    lines.append("Education and tooling, not financial advice.")
    return "\n".join(lines)


def load_prices(pdoc):
    if not isinstance(pdoc, dict):
        return {}, {}
    prices = pdoc.get("prices", pdoc)
    if not isinstance(prices, dict):
        return {}, {}
    out, times = {}, {}
    as_of = parse_utc(pdoc.get("as_of"))
    detail = pdoc.get("detail") or {}
    for s, p in prices.items():
        if _f(p) is None:
            continue
        ns = normalize_symbol(str(s))
        out[ns] = float(p)
        d = detail.get(ns) or detail.get(s) or {}
        times[ns] = parse_utc(d.get("time")) or parse_utc(d.get("fetched")) or as_of
    return out, times


def main(argv=None):
    ap = argparse.ArgumentParser(description="NSE pre-trade risk check (trader-risk).")
    ap.add_argument("--orders", default="trader/orders.json")
    ap.add_argument("--config", default="trader/config.json")
    ap.add_argument("--portfolio", default="trader/portfolio.json")
    ap.add_argument("--prices", default="trader/prices.json")
    ap.add_argument("--state", default="trader/state/broker.json")
    ap.add_argument("--now", help='pretend it is this IST time, e.g. "2026-12-11 10:00"')
    ap.add_argument("--today", help="YYYY-MM-DD (default: today IST)")
    ap.add_argument("--out", default="trader/state/risk.json")
    ap.add_argument("--no-write", action="store_true")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    try:
        now = parse_now(a.now)
        if a.today and not re.match(r"^\d{4}-\d{2}-\d{2}$", a.today):
            raise RiskError("--today wants a date like 2026-12-11")
        doc = read_json(a.orders, "orders file (run trader-budget first)")
        orders = doc.get("orders", doc) if isinstance(doc, dict) else doc
        if not isinstance(orders, list) or not orders:
            raise RiskError("no orders in %s" % a.orders)
        cfg = read_json(a.config, "config", required=False) or {}
        portfolio = read_json(a.portfolio, "portfolio", required=False)
        pdoc = read_json(a.prices, "prices", required=False) or {}
        prices, times = load_prices(pdoc)
        state = read_json(a.state, "broker state", required=False)
        res = check(orders, cfg, portfolio, prices, state, a.today, now, times)
        if pdoc.get("as_of"):
            res["prices_as_of"] = pdoc["as_of"]
        if not a.no_write:
            d = os.path.dirname(a.out)
            if d:
                os.makedirs(d, exist_ok=True)
            rec = dict(res)
            rec["checked_at"] = now.strftime("%Y-%m-%dT%H:%M:%SZ")
            rec["orders_file"] = a.orders
            rec["portfolio_path"] = a.portfolio
            tmp = a.out + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(rec, fh, indent=2)
                fh.write("\n")
            os.replace(tmp, a.out)
    except RiskError as e:
        print("check.py: %s" % e, file=sys.stderr)
        return 1
    print(json.dumps(res, indent=2) if a.json else report(res))
    return 1 if res["block"] else 0


if __name__ == "__main__":
    sys.exit(main())
