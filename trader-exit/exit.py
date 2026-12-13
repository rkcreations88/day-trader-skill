#!/usr/bin/env python3
"""Exit Planner for trader-exit (NSE India): sets the stop and the target
BEFORE you enter, so you know when to get out. Standard library only. Long
side only. It never places an order.

    python3 exit.py plan                                    # from trader/entry.json: or-mid stop, 2R target
    python3 exit.py plan --stop or-mid --target 1R --write  # save trader/plan.json
    python3 exit.py plan --symbol RELIANCE --entry 1285.50 --or-high 1284.00 --or-low 1272.00
    python3 exit.py plan --stop atr:1.5 --offline RELIANCE.json
    python3 exit.py plan --symbol TCS --entry 4120.00 --setup level --stop pct:1
    python3 exit.py show                                    # the current trader/plan.json

NSE tick sizes (price bands since 15 Apr 2025): ₹0.01 under ₹250, ₹0.05 to
  ₹1,000, ₹0.10 to ₹5,000, ₹0.50 to ₹10,000, ₹1 to ₹20,000, ₹5 above. The band
  is picked once from the entry, and stop, entry and target all use that tick.
  Stops round DOWN to the nearest valid NSE tick (away from the entry).
  Targets round half-up to the nearest valid NSE tick.

Stops:
  or-mid     the opening-range midpoint (the default for an orb entry)
  or-low     the opening-range low
  price:X    your price
  pct:X      X percent under the entry
  atr:K      K times the 14-bar ATR under the entry, on the session's bars up
             to the entry bar (--offline FILE or Yahoo .NS). With fewer than
             14 bars by then it averages all of them and says so.
  A level setup has no opening-range default: give a stop.

Targets:
  2R (default), 1R, 1.5R ...   entry + R x risk, where risk = entry - stop
  price:X                      your price

Refused, with the reason: a stop at or above the entry, a target at or below
it, a risk under 0.05% of the price (too tight to survive the spread), an
entry.json that has not triggered (unless you give --entry), a short (longs
only).

flat_by (default 15:15 IST, or "flat_by" in trader/config.json): out by then,
win or lose, ahead of Indian broker MIS auto-square-off (~15:20 IST).

A stop is a plan, not a guarantee: a gap, circuit lock or fast market can fill
past it. Exit codes: plan 0 = a plan, 1 = refused or an error.
"""

import argparse
import datetime
import gzip
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from decimal import Decimal, InvalidOperation, ROUND_FLOOR, ROUND_HALF_UP

UA = "Mozilla/5.0 (compatible; day-trader-skill/2.0-nse; +https://github.com/rkcreations88/day-trader-skill)"
BACKOFF = 5.0
HOSTS = ("query2", "query1")
INTERVALS = {"1m": 60, "5m": 300}
DEFAULTS = {
    "flat_by": "15:15",
    "min_reward_risk": 1.0,
    "no_entries_before": "09:30",
    "no_entries_after": "15:00",
}
ATR_BARS = 14
MIN_RISK_PCT = Decimal("0.05")
PAISA = Decimal("0.01")
TICK_SPLIT = Decimal("250")
# (upper bound, tick): under ₹250 -> 0.01, then each band includes its upper bound.
TICK_BANDS = (
    (TICK_SPLIT, PAISA),
    (Decimal("1000"), Decimal("0.05")),
    (Decimal("5000"), Decimal("0.10")),
    (Decimal("10000"), Decimal("0.50")),
    (Decimal("20000"), Decimal("1.00")),
    (None, Decimal("5.00")),
)
EPOCH = datetime.datetime(1970, 1, 1)
IST_OFFSET = datetime.timedelta(hours=5, minutes=30)
NOTE = ("A stop is a plan, not a guarantee: a gap, circuit limit lock or fast market can fill past it.")

# Variable NSE MIS statutory round-trip rate (STT 0.025% sell + stamp 0.003% buy
# + 2x(NSE txn 0.00307% + SEBI 0.0001%) * 1.18 GST) ~= 0.03548% of notional.
MIS_STATUTORY_PCT = Decimal("0.0355")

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
OPEN = datetime.time(9, 15)
CLOSE = datetime.time(15, 30)


class PlanError(Exception):
    pass


# ---------------------------------------------------------------- time (IST, UTC+05:30)

def to_ist(utc):
    return utc.replace(tzinfo=None) + IST_OFFSET


def ist_to_utc(local):
    return local.replace(tzinfo=None) - IST_OFFSET


def utc_now():
    return datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0, tzinfo=None)


def utc_of(ts):
    return EPOCH + datetime.timedelta(seconds=int(ts))


def parse_now(text):
    """--now -> naive UTC. A time without an offset is IST."""
    if not text:
        return utc_now()
    t = text.strip()
    if t.upper().endswith(" IST"):
        t = t[:-4].strip()
    if re.match(r"^\d{1,2}:\d{2}$", t):
        t = "%s %s" % (to_ist(utc_now()).date().isoformat(), t.zfill(5))
    t = t.replace("Z", "+00:00")
    try:
        dt = datetime.datetime.fromisoformat(t)
    except ValueError:
        raise PlanError('--now wants an IST time like "2026-12-11 10:00" (or ...Z for UTC)')
    if dt.tzinfo is None:
        return ist_to_utc(dt)
    return (dt - dt.utcoffset()).replace(tzinfo=None)


def parse_hhmm(text, what):
    m = re.match(r"^\s*(\d{1,2}):(\d{2})\s*$", str(text))
    if not m or int(m.group(1)) > 23 or int(m.group(2)) > 59:
        raise PlanError("%s wants an IST time like 15:15, not %r" % (what, text))
    return datetime.time(int(m.group(1)), int(m.group(2)))


def parse_clock(text, what):
    """10:00 AM, 10:00, 3:05 PM -> time."""
    m = re.match(r"^\s*(\d{1,2}):(\d{2})\s*([AaPp][Mm])?\s*$", str(text))
    if not m:
        raise PlanError("%s wants a time like 10:00 AM, not %r" % (what, text))
    h, mi = int(m.group(1)), int(m.group(2))
    if m.group(3):
        if not 1 <= h <= 12:
            raise PlanError("%s wants a time like 10:00 AM, not %r" % (what, text))
        h = h % 12 + (12 if m.group(3).upper() == "PM" else 0)
    if h > 23 or mi > 59:
        raise PlanError("%s wants a time like 10:00 AM, not %r" % (what, text))
    return datetime.time(h, mi)


def hm(t):
    return "%02d:%02d" % (t.hour, t.minute)


def ampm(t):
    h = t.hour % 12 or 12
    return "%d:%02d %s" % (h, t.minute, "AM" if t.hour < 12 else "PM")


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


def session(d, cfg=None):
    """(open_time, close_time) in IST, or None if closed all day."""
    ok, _ = trading_day(d, cfg)
    if not ok:
        return None
    sp = _cfg_special_sessions(cfg).get(d.isoformat())
    if isinstance(sp, dict) and sp.get("open") and sp.get("close"):
        return parse_hhmm(sp["open"], "special_sessions.open"), parse_hhmm(sp["close"], "special_sessions.close")
    return OPEN, CLOSE


# ---------------------------------------------------------------- money & NSE tick math

def normalize_symbol(sym):
    s = (sym or "").strip().upper()
    for pfx in ("NSE:", "BSE:", "NFO:", "BFO:"):
        if s.startswith(pfx):
            s = s[len(pfx):]
            break
    if s.endswith(".NS") or s.endswith(".BO"):
        s = s[:-3]
    return s


def D(x, what="a number"):
    try:
        if isinstance(x, float):
            return Decimal(repr(x))
        s = str(x).strip().lstrip("\u20b9$").replace(",", "")
        if s.lower().startswith("rs."):
            s = s[3:].strip()
        return Decimal(s)
    except (InvalidOperation, ValueError):
        raise PlanError("%s is not a number: %r" % (what, x))


def tick_for(price):
    """NSE tick size by price band (NSE revision of 15 Apr 2025, F&O stocks; cash and F&O segments)."""
    p = D(price)
    if p < TICK_SPLIT:
        return PAISA
    for upto, tick in TICK_BANDS[1:]:
        if upto is None or p <= upto:
            return tick


def paise(x):
    """Round half up to ₹0.01."""
    return D(x).quantize(PAISA, rounding=ROUND_HALF_UP)


def round_tick(x, tick=None):
    """Round half up to the valid NSE tick."""
    v = D(x)
    t = tick if tick is not None else tick_for(v)
    return ((v / t).quantize(Decimal("1"), rounding=ROUND_HALF_UP) * t).quantize(PAISA)


def floor_tick(x, tick=None):
    """A long's stop: round DOWN to the valid NSE tick, away from the entry."""
    v = D(x)
    t = tick if tick is not None else tick_for(v)
    return ((v / t).quantize(Decimal("1"), rounding=ROUND_FLOOR) * t).quantize(PAISA)


def money(x):
    return "\u20b9%s" % format(D(x).quantize(PAISA), ",f")


def num(x):
    s = format(D(x).normalize(), "f")
    return s


def ratio(x):
    s = "%.2f" % float(x)
    return s[:-1] if s.endswith("0") else s


WORDS = {1: "one", 2: "two", 3: "three", 4: "four", 5: "five"}


def parse_stop(text):
    t = str(text).strip().lower()
    if t in ("or-mid", "or_mid", "mid", "or-midpoint"):
        return "or_mid", None
    if t in ("or-low", "or_low", "low"):
        return "or_low", None
    m = re.match(r"^(price|pct|atr):\s*(?:\u20b9|rs\.?|\$)?([0-9][0-9,]*\.?[0-9]*)$", t)
    if not m:
        raise PlanError("--stop is or-mid, or-low, price:X, pct:X or atr:K (got %r)" % text)
    kind, val = m.group(1), D(m.group(2), "--stop")
    if val <= 0:
        raise PlanError("--stop %s needs a number above 0" % kind)
    if kind == "pct" and val >= 100:
        raise PlanError("--stop pct:X needs X under 100")
    return kind, val


def parse_target(text):
    t = str(text).strip()
    m = re.match(r"^([0-9]*\.?[0-9]+)\s*[Rr]$", t)
    if m:
        r = D(m.group(1), "--target")
        if r <= 0:
            raise PlanError("--target needs an R multiple above 0, like 1R or 2R")
        return "r", r
    m = re.match(r"^price:\s*(?:\u20b9|rs\.?|\$)?([0-9][0-9,]*\.?[0-9]*)$", t.lower())
    if m:
        return "price", D(m.group(1), "--target")
    raise PlanError("--target is 2R, 1R, 1.5R ... or price:X (got %r)" % text)


def r_label(r):
    n = int(r) if r == r.to_integral_value() else None
    return "%sR (%s times the risk)" % (num(r), WORDS.get(n, num(r)))


def compute(entry, stop_rule, stop_param, target_rule, target_param, or_high=None, or_low=None,
            atr=None, atr_bars=None, tick_size=None):
    """The stop, the target and the risk, rounded to NSE ticks. Raises PlanError with the reason."""
    e_raw = D(entry)
    if e_raw <= 0:
        raise PlanError("the entry price must be above \u20b90")
    if tick_size is not None:
        tick = D(tick_size, "--tick-size").quantize(PAISA, rounding=ROUND_HALF_UP)
        if tick <= 0:
            raise PlanError("--tick-size must be above \u20b90")
    else:
        tick = tick_for(e_raw)
    e = round_tick(e_raw, tick)
    detail = ""
    if stop_rule in ("or_mid", "or_low"):
        if or_high is None or or_low is None:
            raise PlanError("an %s stop needs the opening range (--or-high and --or-low)" % stop_rule.replace("_", "-"))
        oh, ol = paise(or_high), paise(or_low)
        if oh <= ol:
            raise PlanError("the opening-range high %s must be above its low %s" % (money(oh), money(ol)))
        if stop_rule == "or_mid":
            raw = (oh + ol) / 2
            label = "opening-range midpoint"
            detail = "(%s + %s) / 2 = \u20b9%s" % (money(oh), money(ol), num(raw))
        else:
            raw, label = ol, "opening-range low"
    elif stop_rule == "price":
        raw, label = stop_param, "your price"
    elif stop_rule == "pct":
        raw = e * (1 - stop_param / 100)
        label = "%s%% under the entry" % num(stop_param)
        detail = "%s x (1 - %s%%) = \u20b9%s" % (money(e), num(stop_param), num(raw))
    elif stop_rule == "atr":
        if atr is None:
            raise PlanError("an atr stop needs the session's bars")
        a = D(round(atr, 6))
        raw = e - stop_param * a
        label = "%s x ATR(%d) under the entry" % (num(stop_param), atr_bars)
        detail = "ATR \u20b9%s over the %d bars to the entry%s" % (
            num(a.quantize(Decimal("0.0001"))), atr_bars, " (fewer than 14 so far)" if atr_bars < ATR_BARS else "")
    else:
        raise PlanError("unknown stop rule %r" % stop_rule)
    stop = floor_tick(raw, tick)
    if stop != D(raw):
        detail = (detail + ", rounded down to NSE tick" if detail else "\u20b9%s rounded down to NSE tick" % num(raw))
    if stop >= e:
        raise PlanError("the stop %s (%s) is at or above the entry %s: a long's stop goes under the entry"
                        % (money(stop), label, money(e)))
    if stop <= 0:
        raise PlanError("the stop works out to %s: pick a stop above \u20b90" % money(stop))
    risk = e - stop
    floor_risk = e * MIN_RISK_PCT / 100
    if risk < floor_risk:
        raise PlanError("the stop is %s under the entry, less than 0.05%% of the price (%s on %s): too tight to "
                        "survive the spread, normal wiggle would stop you out. Widen it."
                        % (money(risk), money(paise(floor_risk)), money(e)))
    if target_rule == "r":
        target = round_tick(e + target_param * risk, tick)
        t_label = r_label(target_param)
    else:
        target = round_tick(target_param, tick)
        t_label = None
    if target <= e:
        raise PlanError("the target %s is at or below the entry %s: a long's target goes above it"
                        % (money(target), money(e)))
    rr = ((target - e) / risk).quantize(PAISA, rounding=ROUND_HALF_UP)
    if t_label is None:
        t_label = "your price (%sR)" % ratio(rr)
    return {"entry": e, "stop": stop, "stop_label": label, "stop_detail": detail, "target": target,
            "target_r": target_param if target_rule == "r" else rr, "target_label": t_label,
            "risk": risk, "reward_risk": rr, "tick_size": tick}


# ---------------------------------------------------------------- bars for ATR

def _open_url(url, timeout=20):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "replace")


def _sleep(seconds):
    time.sleep(seconds)


def yahoo_get(path):
    """query2 first, query1 on 429 or 5xx; one retry after a pause on 429."""
    last = "no answer"
    for host in HOSTS:
        url = "https://%s.finance.yahoo.com%s" % (host, path)
        for attempt in (0, 1):
            try:
                return _open_url(url)
            except urllib.error.HTTPError as e:
                code, body = e.code, None
                try:
                    if code == 404:
                        body = e.read().decode("utf-8", "replace")
                except Exception:
                    body = None
                finally:
                    e.close()
                if code == 404:
                    if body:
                        return body
                    raise PlanError("Yahoo has no chart at %s (HTTP 404)" % url.split("?")[0])
                last = "HTTP %d" % code
                if code == 429 and attempt == 0:
                    _sleep(BACKOFF)
                    continue
                if code == 429 or code >= 500:
                    break
                raise PlanError("Yahoo answered HTTP %d for %s" % (code, url.split("?")[0]))
            except urllib.error.URLError as e:
                last = "could not connect: %s" % (e.reason,)
                break
            except OSError as e:
                last = "network error: %s" % (e,)
                break
    raise PlanError("Yahoo did not answer (%s on query2 and query1): wait a minute and try again" % last)


def read_text(path):
    if path.endswith(".gz"):
        with gzip.open(path, "rt", encoding="utf-8") as fh:
            return fh.read()
    with open(path, encoding="utf-8") as fh:
        return fh.read()


def load_chart(sym, interval, day, offline=None):
    ns = normalize_symbol(sym)
    ysym = ns + ".NS"
    if offline:
        path = offline
        if os.path.isdir(offline):
            for name in (ns + ".json", ns + ".json.gz", ysym + ".json", ysym + ".json.gz"):
                p = os.path.join(offline, name)
                if os.path.exists(p):
                    path = p
                    break
            else:
                raise PlanError("no offline file for %s in %s" % (ns, offline))
        if not os.path.exists(path):
            raise PlanError("no offline file %s" % path)
        try:
            text = read_text(path)
        except (OSError, ValueError) as e:
            raise PlanError("could not read %s: %s" % (path, e))
    else:
        back = (to_ist(utc_now()).date() - day).days
        # Fetch 5d for recent sessions so morning ORBs have prior-session bars for 14-bar ATR
        rng = "5d" if back <= 6 else "1mo" if back <= 28 else "60d"
        if interval == "1m" and back > 6:
            raise PlanError("Yahoo keeps 1-minute bars for about a week")
        text = yahoo_get("/v8/finance/chart/%s?range=%s&interval=%s" % (
            urllib.parse.quote(ysym, safe="."), rng, interval))
    try:
        data = json.loads(text)
        res = data["chart"]["result"]
    except (ValueError, KeyError, TypeError):
        raise PlanError("Yahoo returned something unexpected for %s" % ns)
    if not res:
        err = (data.get("chart") or {}).get("error") or {}
        raise PlanError("Yahoo has no data for %s: %s" % (ns, err.get("description") or "unknown symbol"))
    r = res[0] or {}
    meta = r.get("meta") or {}
    if normalize_symbol(str(meta.get("symbol") or ns)) != ns:
        raise PlanError("the chart file holds %s, not %s" % (meta.get("symbol"), ns))
    q = ((r.get("indicators") or {}).get("quote") or [{}])[0] or {}

    def at(key, i):
        arr = q.get(key) or []
        return arr[i] if i < len(arr) else None

    bars = []
    for i, t in enumerate(r.get("timestamp") or []):
        c = at("close", i)
        if t is None or c is None:
            continue
        h, lo = at("high", i), at("low", i)
        bars.append({"t": int(t), "h": float(c if h is None else h), "l": float(c if lo is None else lo),
                     "c": float(c)})
    return {"bars": bars, "data_time": meta.get("regularMarketTime")}


def session_bars(chart, day, interval, upto_slot=None, now_utc=None, cfg=None):
    """Closed, on-grid NSE session bars up to the entry bar (including prior sessions in chart for ATR)."""
    step = INTERVALS[interval]
    s = session(day, cfg)
    if not s:
        return []
    if now_utc is None and chart.get("data_time"):
        now_utc = utc_of(chart["data_time"])
    local = to_ist(now_utc) if now_utc else None
    by_day_slot = {}
    for b in chart["bars"]:
        if b["t"] % step:
            continue
        ist = to_ist(utc_of(b["t"]))
        b_day = ist.date()
        if b_day > day:
            continue
        bs = session(b_day, cfg)
        if not bs:
            continue
        open_dt = datetime.datetime.combine(b_day, bs[0])
        close_dt = datetime.datetime.combine(b_day, bs[1])
        if not (open_dt <= ist < close_dt):
            continue
        if local and ist + datetime.timedelta(seconds=step) > local:
            continue
        slot = int((ist - open_dt).total_seconds()) // step
        if b_day == day and upto_slot is not None and slot > upto_slot:
            continue
        by_day_slot[(b_day, slot)] = dict(b, day=b_day.isoformat(), slot=slot)
    return [by_day_slot[k] for k in sorted(by_day_slot)]


def atr_of(bars, n=ATR_BARS):
    trs, prev, prev_day = [], None, None
    for b in bars:
        tr = b["h"] - b["l"]
        b_day = b.get("day")
        if prev is not None and (b_day is None or b_day == prev_day):
            tr = max(tr, abs(b["h"] - prev), abs(b["l"] - prev))
        trs.append(tr)
        prev = b["c"]
        prev_day = b_day
    use = trs[-n:]
    return sum(use) / len(use), len(use)


# ---------------------------------------------------------------- plan

def read_json(path, what):
    if not path or not os.path.exists(path):
        raise PlanError("no %s at %s" % (what, path))
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except ValueError as e:
        raise PlanError("%s is not valid JSON: %s" % (path, e))


def read_config(path):
    cfg = dict(DEFAULTS)
    if path and os.path.exists(path):
        doc = read_json(path, "config")
        for k in DEFAULTS:
            if doc.get(k) is not None:
                cfg[k] = doc[k]
        for k in ("extra_holidays", "special_sessions", "tick_sizes"):
            if doc.get(k) is not None:
                cfg[k] = doc[k]
    return cfg


def resolve_flat_by(day, explicit, cfg, entry_time):
    """(HH:MM, note). Must be before the 15:30 IST NSE close."""
    t = parse_hhmm(explicit or cfg.get("flat_by") or DEFAULTS["flat_by"], "--flat-by" if explicit else "flat_by")
    note = ""
    s = session(day, cfg) if day else None
    if s:
        close_dt = datetime.datetime.combine(day, s[1])
        at = datetime.datetime.combine(day, t)
        if at >= close_dt:
            raise PlanError("%s %s is at or after the %s NSE close on %s" % (
                "--flat-by" if explicit else "flat_by", hm(t), ampm(s[1]), day))
    if t > datetime.time(15, 20):
        note = "most Indian brokers auto-square-off MIS positions around 15:20 IST (consider 15:15)"
    if entry_time and entry_time >= t:
        raise PlanError("the entry at %s is at or after your flat-by %s: there is no time left to hold it"
                        % (ampm(entry_time), hm(t)))
    return hm(t), note


def gather(a):
    """The entry facts, from trader/entry.json or the flags."""
    if a.symbol and a.from_path:
        raise PlanError("use --from or --symbol, not both")
    if a.side in ("sell", "short"):
        raise PlanError("plans longs only: no stops above a short entry. Plan a buy instead.")
    if a.symbol:
        if a.entry is None:
            raise PlanError("--symbol needs --entry PRICE")
        if (a.or_high is None) != (a.or_low is None):
            raise PlanError("give both --or-high and --or-low, or neither")
        info = {"symbol": normalize_symbol(a.symbol), "entry": a.entry,
                "setup": a.setup or ("orb" if a.or_high is not None else "level"),
                "date": a.date, "entry_time": a.time, "entry_bar": a.entry_bar, "interval": a.interval or "5m",
                "or_high": a.or_high, "or_low": a.or_low, "or_minutes": a.or_minutes,
                "no_entries_before": None, "no_entries_after": None,
                "min_volume_x": getattr(a, "min_volume_x", None),
                "tick_size": getattr(a, "tick_size", None), "source": "flags"}
    else:
        path = a.from_path or "trader/entry.json"
        doc = read_json(path, "entry (run /trader-entry first, or give --symbol and --entry)")
        if str(doc.get("side") or "buy").lower() not in ("buy", "long"):
            raise PlanError("%s is a %s: plans longs only" % (path, doc.get("side")))
        triggered = doc.get("status") == "triggered"
        if not triggered and a.entry is None:
            raise PlanError("%s says %s is %s, not triggered: plan once it triggers, or give --entry PRICE to plan ahead"
                            % (path, doc.get("symbol"), doc.get("status") or "unknown"))
        orr = doc.get("opening_range") or {}
        mvx = getattr(a, "min_volume_x", None)
        if mvx is None:
            mvx = doc.get("min_volume_x")
        info = {"symbol": normalize_symbol(str(doc.get("symbol") or "")),
                "entry": a.entry if a.entry is not None else doc.get("price"),
                "setup": a.setup or doc.get("setup") or "orb", "date": a.date or doc.get("date"),
                "entry_time": a.time or (doc.get("time") if (triggered or a.entry is None) else None),
                "entry_bar": (a.entry_bar if a.entry_bar is not None
                              else (doc.get("bar_index") if (triggered or a.entry is None) else None)),
                "interval": a.interval or doc.get("interval") or "5m",
                "or_high": a.or_high if a.or_high is not None else orr.get("high"),
                "or_low": a.or_low if a.or_low is not None else orr.get("low"),
                "or_minutes": orr.get("minutes") or a.or_minutes,
                "no_entries_before": doc.get("no_entries_before"),
                "no_entries_after": doc.get("no_entries_after"),
                "min_volume_x": mvx,
                "tick_size": getattr(a, "tick_size", None) or doc.get("tick_size"),
                "source": path}
        if not info["symbol"] or info["entry"] is None:
            raise PlanError("%s has no symbol or price" % path)
    if info["interval"] not in INTERVALS:
        raise PlanError("interval is 5m or 1m")
    return info


def build_plan(a, now_utc):
    info = gather(a)
    cfg = read_config(a.config)
    stop_text = a.stop
    if not stop_text:
        if info["setup"] != "orb":
            raise PlanError("a %s setup has no opening-range stop to default to: give --stop price:X, pct:X or atr:K"
                            % info["setup"])
        stop_text = "or-mid"
    stop_rule, stop_param = parse_stop(stop_text)
    target_rule, target_param = parse_target(a.target or "2R")
    if info["date"]:
        try:
            day = datetime.date.fromisoformat(str(info["date"]))
        except ValueError:
            raise PlanError("date wants YYYY-MM-DD, not %r" % info["date"])
    else:
        day = to_ist(now_utc).date()
    entry_time = parse_clock(info["entry_time"], "the entry time") if info["entry_time"] else None
    atr = atr_n = None
    if stop_rule == "atr":
        chart = load_chart(info["symbol"], info["interval"], day, a.offline)
        bars = session_bars(chart, day, info["interval"], info["entry_bar"],
                            parse_now(a.now) if a.now else None, cfg=cfg)
        if len(bars) < 3:
            raise PlanError("an atr stop needs at least 3 closed %s bars of %s on %s by the entry; found %d"
                            % (info["interval"], info["symbol"], day, len(bars)))
        atr, atr_n = atr_of(bars)
    cfg_ticks = {normalize_symbol(str(tk)): tv for tk, tv in ((cfg.get("tick_sizes") or {}).items()) if tv}
    eff_tick = info.get("tick_size") or cfg_ticks.get(info["symbol"])
    c = compute(info["entry"], stop_rule, stop_param, target_rule, target_param, info["or_high"], info["or_low"],
                atr, atr_n, tick_size=eff_tick)
    flat_by, flat_note = resolve_flat_by(day, a.flat_by, cfg, entry_time)
    orr = None
    if info["or_high"] is not None and info["or_low"] is not None:
        orr = {"high": float(paise(info["or_high"])), "low": float(paise(info["or_low"])),
               "minutes": int(info["or_minutes"] or 15)}
    est_stat_per_share = paise(c["entry"] * MIS_STATUTORY_PCT / 100)
    no_before = hm(parse_hhmm(info.get("no_entries_before") or cfg.get("no_entries_before") or "09:30",
                              "no_entries_before"))
    no_after = hm(parse_hhmm(info.get("no_entries_after") or cfg.get("no_entries_after") or "15:00",
                             "no_entries_after"))
    plan = {"created_by": "trader-exit", "exchange": "NSE", "symbol": info["symbol"], "side": "buy",
            "product": "MIS", "date": day.isoformat(), "setup": info["setup"],
            "entry": float(c["entry"]), "entry_time": ampm(entry_time) if entry_time else None,
            "entry_bar": info["entry_bar"], "interval": info["interval"], "opening_range": orr,
            "no_entries_before": no_before, "no_entries_after": no_after,
            "stop": float(c["stop"]), "stop_rule": stop_rule, "stop_label": c["stop_label"],
            "target": float(c["target"]), "target_r": float(c["target_r"]), "target_label": c["target_label"],
            "risk_per_share": float(c["risk"]), "reward_risk": float(c["reward_risk"]),
            "tick_size": float(c["tick_size"]), "est_statutory_per_share": float(est_stat_per_share),
            "flat_by": flat_by, "stop_detail": c["stop_detail"],
            "created_at": now_utc.strftime("%Y-%m-%dT%H:%M:%SZ"), "note": NOTE}
    if stop_param is not None:
        plan["stop_param"] = float(stop_param)
    if info.get("min_volume_x") is not None:
        mv = float(info["min_volume_x"])
        if mv <= 0:
            raise PlanError("--min-volume-x must be above 0")
        plan["min_volume_x"] = mv
    if atr is not None:
        plan["atr"] = round(atr, 4)
        plan["atr_bars"] = atr_n
    warnings = []
    if flat_note:
        warnings.append("Flat-by %s: %s." % (flat_by, flat_note))
    mrr = cfg.get("min_reward_risk")
    try:
        if mrr is not None and c["reward_risk"] < D(mrr):
            warnings.append("Reward:risk %s is under your min_reward_risk %s in the config: trader-risk checks that."
                            % (ratio(c["reward_risk"]), num(D(mrr))))
    except PlanError:
        pass
    today = to_ist(now_utc).date()
    if day != today:
        warnings.append("This plan is for %s, not today (%s)." % (day.isoformat(), today.isoformat()))
    return plan, warnings


def describe(plan):
    day = datetime.date.fromisoformat(plan["date"])
    setup = {"orb": "opening-range breakout", "level": "close above a level"}.get(plan["setup"], plan["setup"])
    e = D(plan["entry"])
    risk = D(plan["risk_per_share"])
    pct = (risk / e * 100).quantize(PAISA, rounding=ROUND_HALF_UP)
    when = ""
    if plan.get("entry_time"):
        when = " at %s" % plan["entry_time"]
        if plan.get("entry_bar") is not None:
            when += " (bar %d)" % plan["entry_bar"]
    out = ["NSE exit plan: %s long (MIS), %s, %s on %s bars" % (
        plan["symbol"], day.strftime("%a %Y-%m-%d"), setup, "5-minute" if plan["interval"] == "5m" else "1-minute")]
    out.append("  Entry         %s%s  (NSE tick %s)" % (money(plan["entry"]), when,
                                                        money(plan.get("tick_size") or tick_for(e))))
    out.append("  Stop          %s  %s%s" % (money(plan["stop"]), plan["stop_label"],
                                             (": " + plan["stop_detail"]) if plan.get("stop_detail") else ""))
    out.append("  Target        %s  %s" % (money(plan["target"]), plan["target_label"]))
    out.append("  Risk a share  %s (%s%% of the entry)" % (money(plan["risk_per_share"]), pct))
    out.append("  Reward:risk   %s (gross; trader-budget computes exact net R:R after Indian MIS charges)"
               % ratio(plan["reward_risk"]))
    out.append("  Est. MIS cost ~%s%% statutory + up to \u20b947.20 brokerage+GST round trip" % MIS_STATUTORY_PCT)
    out.append("  Flat by       %s IST, win or lose: no overnight hold (ahead of ~15:20 broker MIS square-off)"
               % plan["flat_by"])
    out.append("Set before the entry. If price hits the stop, you are out; never move it further away.")
    out.append(NOTE)
    return out


def cmd_plan(a):
    now = parse_now(a.now)
    plan, warnings = build_plan(a, now)
    if a.write:
        d = os.path.dirname(a.write)
        if d:
            os.makedirs(d, exist_ok=True)
        with open(a.write, "w", encoding="utf-8") as fh:
            json.dump(plan, fh, indent=2)
            fh.write("\n")
    if a.json:
        print(json.dumps(dict(plan, warnings=warnings), indent=2))
        return 0
    for line in describe(plan):
        print(line)
    for w in warnings:
        print("Note: " + w)
    if a.write:
        print("Wrote %s." % a.write)
    print("Next: /trader-timemachine replays it, then /trader-budget sizes it to your max loss. Nothing was placed.")
    return 0


def cmd_show(a):
    if not os.path.exists(a.plan):
        print("No plan at %s yet. Make one: exit.py plan --write" % a.plan)
        return 1
    plan = read_json(a.plan, "plan")
    for k in ("symbol", "date", "entry", "stop", "target", "risk_per_share", "reward_risk", "flat_by"):
        if plan.get(k) is None:
            raise PlanError("%s is missing %r: make a new plan with exit.py plan --write" % (a.plan, k))
    if a.json:
        print(json.dumps(plan, indent=2))
        return 0
    for line in describe(dict({"setup": "orb", "interval": "5m", "stop_label": "", "target_label": ""}, **plan)):
        print(line)
    today = to_ist(parse_now(a.now)).date().isoformat()
    if plan["date"] != today:
        print("Note: this plan is for %s, not today (%s)." % (plan["date"], today))
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description="NSE Exit Planner (trader-exit): the stop and target before the entry.")
    sub = ap.add_subparsers(dest="cmd")
    p = sub.add_parser("plan", help="set the stop and target")
    p.add_argument("--from", dest="from_path", metavar="PATH", help="entry.json to plan from (default trader/entry.json)")
    p.add_argument("--symbol")
    p.add_argument("--entry", type=float, help="entry price in INR (or a plan-ahead price with --from)")
    p.add_argument("--or-high", type=float)
    p.add_argument("--or-low", type=float)
    p.add_argument("--or-minutes", type=int, default=15)
    p.add_argument("--setup", choices=["orb", "level"])
    p.add_argument("--date", help="session date YYYY-MM-DD (default: the entry's, or today)")
    p.add_argument("--time", help="entry time, e.g. 10:00 AM")
    p.add_argument("--entry-bar", type=int)
    p.add_argument("--interval", choices=["5m", "1m"])
    p.add_argument("--side", default="buy", choices=["buy", "long", "sell", "short"], help="buy only")
    p.add_argument("--stop", help="or-mid (orb default), or-low, price:X, pct:X, atr:K")
    p.add_argument("--target", help="2R (default), 1R, 1.5R, price:X")
    p.add_argument("--tick-size", type=float, help="override NSE monthly tick size (e.g. 0.05 or 0.10)")
    p.add_argument("--min-volume-x", type=float, help="carry trigger volume threshold into plan.json")
    p.add_argument("--flat-by", help="HH:MM IST (default: config flat_by, 15:15)")
    p.add_argument("--config", default="trader/config.json")
    p.add_argument("--offline", metavar="PATH", help="saved Yahoo .NS chart JSON for an atr stop")
    p.add_argument("--now", help='pretend it is this IST time, e.g. "2026-12-11 10:00"')
    p.add_argument("--write", nargs="?", const="trader/plan.json", metavar="PATH",
                   help="save the plan (default trader/plan.json)")
    p.add_argument("--json", action="store_true")
    p = sub.add_parser("show", help="print the current plan")
    p.add_argument("--plan", default="trader/plan.json")
    p.add_argument("--now")
    p.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    if not a.cmd:
        ap.print_help()
        return 1
    try:
        return {"plan": cmd_plan, "show": cmd_show}[a.cmd](a)
    except PlanError as e:
        print("exit.py: %s" % e, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
