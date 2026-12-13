#!/usr/bin/env python3
"""Price alerts and the NSE clock for trader-alerts (India). Standard library only.

    python3 alerts.py clock                          # is NSE open? next open / close (IST)
    python3 alerts.py quote RELIANCE --write         # quotes -> trader/prices.json
    python3 alerts.py quote --holdings --write       # every symbol in your portfolio and plan
    python3 alerts.py add --from-plan                # stop, target and flat-by-close from trader/plan.json
    python3 alerts.py add --symbol RELIANCE --stop 1278.00
    python3 alerts.py add --symbol RELIANCE --target 1293.00
    python3 alerts.py add --at 15:15 --label "flat by close"
    python3 alerts.py add --symbol TCS --pct 3
    python3 alerts.py add --opening-bell
    python3 alerts.py check                          # rings what hit, once; exit 1 if nothing rang
    python3 alerts.py check --now "2026-12-11 15:15" --offline tests/fixtures/trader-alerts
    python3 alerts.py list
    python3 alerts.py reset reliance-plan-stop

Rule types:
  above / target  the price is at or above "price" (INR)
  below / stop    the price is at or below "price" (INR)
  pct_move        the price moved "pct" percent or more from the previous close
                  (or from "ref" if you give one); "direction": "up" or "down"
  opening_bell    NSE opened today (09:15 IST; rings once per trading day)
  time            the IST clock passed "at" (HH:MM) on an NSE trading day
                  (rings once per trading day)

A rule with "date" is only watched on that IST date (rules from a plan are for
the plan's day only). An above / below alert rings ONCE and then stays quiet
until you reset it, unless the rule has "rearm": true. A pct_move alert rings
at most once per day.

Quotes (free, delayed, unofficial; for alerts only, never for timing an order):
  yahoo   https://query2.finance.yahoo.com/v8/finance/chart/<SYMBOL>.NS
          (falls back to query1 on 429/5xx; one retry with a pause on 429)
  --offline DIR reads DIR/yahoo-<SYMBOL>.json (or .json.gz) instead.

NSE calendar: 2026 official NSE equity holidays and provisional 2027 dates
(IST, 09:15 to 15:30). Outside those years the clock notes holiday list unknown.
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

UA = "Mozilla/5.0 (compatible; day-trader-skill/2.0-nse; +https://github.com/rkcreations88/day-trader-skill)"
PAUSE = 0.5    # seconds between requests: be polite to free endpoints
BACKOFF = 2.0  # seconds to wait before the one retry after a 429
YAHOO_HOSTS = ("query2.finance.yahoo.com", "query1.finance.yahoo.com")
HHMM = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")
IST_OFFSET = datetime.timedelta(hours=5, minutes=30)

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
            tuple(doc.get("years") or (2026, 2027)),
            dict(doc.get("holidays") or _FALLBACK_HOLIDAYS),
            dict(doc.get("special_sessions") or _FALLBACK_SPECIAL_SESSIONS),
        )
    except (OSError, ValueError, TypeError):
        return (2026, 2027), dict(_FALLBACK_HOLIDAYS), dict(_FALLBACK_SPECIAL_SESSIONS)


CALENDAR_YEARS, NSE_HOLIDAYS, NSE_SPECIAL_SESSIONS = _load_nse_calendar()
OPEN = datetime.time(9, 15)
CLOSE = datetime.time(15, 30)


class AlertError(Exception):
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
        raise AlertError('--now wants a time like "2026-12-11 10:00" (IST) or ...Z (UTC)')
    if dt.tzinfo is None:
        return ist_to_utc(dt)
    return (dt - dt.utcoffset()).replace(tzinfo=None)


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
    """(is_trading_day, reason). Weekends, NSE holidays, and special sessions."""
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
        o_t, c_t = _hhmm(sp["open"]), _hhmm(sp["close"])
        if o_t and c_t:
            return o_t, c_t
    return OPEN, CLOSE


def market_status(now_utc, cfg=None):
    local = to_ist(now_utc)
    d = local.date()
    ok, reason = trading_day(d, cfg)
    st = {"now_ist": local.strftime("%Y-%m-%d %H:%M"), "date": d.isoformat(),
          "weekday": local.strftime("%A"), "exchange": "NSE",
          "calendar_known": d.year in CALENDAR_YEARS, "open": False, "reason": reason}
    s = session(d, cfg)
    if s:
        o, c = s
        st["opens"], st["closes"] = o.strftime("%H:%M"), c.strftime("%H:%M")
        if o <= local.time() < c:
            st["open"] = True
            st["reason"] = "regular session"
        elif local.time() < o:
            st["reason"] = "before the open"
        else:
            st["reason"] = "after the close"
    nd = d if (s and local.time() < s[0]) else d + datetime.timedelta(days=1)
    for _ in range(15):
        ns = session(nd, cfg)
        if ns:
            st["next_open"] = "%s %s" % (nd.isoformat(), ns[0].strftime("%H:%M"))
            break
        nd += datetime.timedelta(days=1)
    return st


# ---------------------------------------------------------------- symbols & quotes

def normalize_symbol(sym):
    s = (sym or "").strip().upper()
    for pfx in ("NSE:", "BSE:", "NFO:", "BFO:"):
        if s.startswith(pfx):
            s = s[len(pfx):]
            break
    if s.endswith(".NS") or s.endswith(".BO"):
        s = s[:-3]
    return s


def yahoo_url(sym, host=YAHOO_HOSTS[0]):
    ns = normalize_symbol(sym)
    ysym = ns if ns.startswith("^") else (ns + ".NS")
    return "https://%s/v8/finance/chart/%s?range=1d&interval=1d" % (
        host, urllib.parse.quote(ysym, safe="."))


INTRADAY_STEPS = {
    "1m": 60, "2m": 120, "5m": 300, "15m": 900, "30m": 1800, "60m": 3600, "1h": 3600,
}


def parse_yahoo(text, sym, now_utc=None):
    ns = normalize_symbol(sym)
    try:
        data = json.loads(text)
        res = data["chart"]["result"]
    except (ValueError, KeyError, TypeError):
        raise AlertError("Yahoo returned something unexpected for %s" % ns)
    if not res:
        err = (data.get("chart") or {}).get("error") or {}
        raise AlertError("Yahoo has no data for %s: %s" % (ns, err.get("description", "unknown symbol")))
    r0 = res[0] or {}
    m = r0.get("meta", {})
    q = (r0.get("indicators", {}).get("quote") or [{}])[0] or {}
    stamps = r0.get("timestamp") or []
    gran = str(m.get("dataGranularity") or "").lower()
    step_sec = INTRADAY_STEPS.get(gran)
    if now_utc is not None and step_sec and len(stamps) > 1:
        now_ts = int((now_utc - datetime.datetime(1970, 1, 1)).total_seconds())
        closes_arr = q.get("close") or []
        opens_arr = q.get("open") or []
        highs_arr = q.get("high") or []
        lows_arr = q.get("low") or []
        bars = []
        for i, ts in enumerate(stamps):
            if ts is None or i >= len(closes_arr) or closes_arr[i] is None:
                continue
            close_ts = int(ts) + step_sec
            if close_ts <= now_ts:
                c_val = float(closes_arr[i])
                o_val = float(opens_arr[i]) if i < len(opens_arr) and opens_arr[i] is not None else c_val
                h_val = float(highs_arr[i]) if i < len(highs_arr) and highs_arr[i] is not None else c_val
                l_val = float(lows_arr[i]) if i < len(lows_arr) and lows_arr[i] is not None else c_val
                bars.append((int(ts), close_ts, o_val, h_val, l_val, c_val))
        if not bars:
            raise AlertError("Yahoo has no closed %s bar for %s at or before %s"
                             % (gran, ns, to_ist(now_utc).strftime("%Y-%m-%d %H:%M IST")))
        last = bars[-1]
        last_day = to_ist(datetime.datetime.fromtimestamp(last[0], datetime.timezone.utc).replace(tzinfo=None)).date()
        day_bars = [b for b in bars
                    if to_ist(datetime.datetime.fromtimestamp(b[0], datetime.timezone.utc).replace(tzinfo=None)).date() == last_day]
        prior_bars = [b for b in bars
                      if to_ist(datetime.datetime.fromtimestamp(b[0], datetime.timezone.utc).replace(tzinfo=None)).date() < last_day]
        prev_close = prior_bars[-1][5] if prior_bars else (m.get("previousClose") or m.get("chartPreviousClose"))
        when = datetime.datetime.fromtimestamp(last[1], datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        return {"symbol": ns, "price": last[5], "open": day_bars[0][2] if day_bars else last[2],
                "high": max(b[3] for b in day_bars) if day_bars else last[3],
                "low": min(b[4] for b in day_bars) if day_bars else last[4],
                "prev_close": prev_close, "time": when,
                "currency": m.get("currency") or "INR", "source": "yahoo"}
    price = m.get("regularMarketPrice")
    if price is None:
        raise AlertError("Yahoo has no price for %s" % ns)
    t = m.get("regularMarketTime")
    when = (datetime.datetime.fromtimestamp(t, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            if t else "")
    opens = [x for x in (q.get("open") or []) if x is not None]
    return {"symbol": ns, "price": float(price), "open": opens[0] if opens else None,
            "high": m.get("regularMarketDayHigh"), "low": m.get("regularMarketDayLow"),
            "prev_close": m.get("previousClose") or m.get("chartPreviousClose"), "time": when,
            "currency": m.get("currency") or "INR", "source": "yahoo"}


_urlopen = urllib.request.urlopen   # tests swap these two
_sleep = time.sleep


def _get(url, timeout=20):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "*/*"})
    try:
        with _urlopen(req, timeout=timeout) as r:
            return 200, r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        try:
            body = e.read().decode("utf-8", "replace")
        except Exception:
            body = ""
        finally:
            try:
                e.close()
            except Exception:
                pass
        return e.code, body
    except urllib.error.URLError as e:
        raise AlertError("could not reach %s: %s" % (url.split("/")[2], e.reason))


def fetch_yahoo(sym, timeout=20):
    last = None
    for host in YAHOO_HOSTS:
        url = yahoo_url(sym, host)
        code, text = _get(url, timeout)
        if code == 429:
            _sleep(BACKOFF)
            code, text = _get(url, timeout)
        if code == 200:
            return text
        if code == 404 and text.strip().startswith("{"):
            return text
        last = (url, code)
        if code != 429 and code < 500:
            break
    raise AlertError("%s answered HTTP %d" % (last[0].split("?")[0], last[1]))


def _offline_text(folder, source, sym):
    ns = normalize_symbol(sym)
    for name in ("%s-%s.json" % (source, ns), "%s-%s.json.gz" % (source, ns),
                 "%s-%s.NS.json" % (source, ns), "%s-%s.NS.json.gz" % (source, ns)):
        p = os.path.join(folder, name)
        if os.path.exists(p):
            if p.endswith(".gz"):
                with gzip.open(p, "rt", encoding="utf-8") as fh:
                    return fh.read()
            with open(p, encoding="utf-8") as fh:
                return fh.read()
    raise AlertError("no offline quote file %s" % os.path.join(folder, "%s-%s.json" % (source, ns)))


def get_quotes(symbols, source="yahoo", offline=None, pause=PAUSE, now_utc=None):
    quotes, errors = {}, []
    for i, sym in enumerate(symbols):
        ns = normalize_symbol(sym)
        try:
            if offline:
                text = _offline_text(offline, source, ns)
            else:
                if i and pause:
                    _sleep(pause)
                text = fetch_yahoo(ns)
            quotes[ns] = parse_yahoo(text, ns, now_utc=now_utc if offline else None)
        except AlertError as e:
            errors.append(str(e))
    return quotes, errors


def write_prices(path, quotes, now_utc, source):
    old = {}
    if os.path.exists(path):
        try:
            with open(path, encoding="utf-8") as fh:
                old = json.load(fh)
        except (ValueError, OSError):
            old = {}
    prices = dict(old.get("prices", {}))
    detail = dict(old.get("detail", {}))
    stamp = now_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
    for s, q in quotes.items():
        prices[s] = q["price"]
        detail[s] = {"prev_close": q.get("prev_close"), "time": q.get("time"), "source": q.get("source"),
                     "currency": q.get("currency") or "INR", "fetched": stamp}
    doc = {"as_of": stamp, "exchange": "NSE", "currency": "INR", "source": source,
           "note": ("Delayed Yahoo .NS quotes for alerts and sizing checks. Your broker's price is the one "
                    "that fills. detail.fetched is when each price was read."),
           "prices": prices, "detail": detail}
    _write(path, doc)
    return doc


def _write(path, doc):
    d = os.path.dirname(path)
    if d:
        os.makedirs(d, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(doc, fh, indent=2)
        fh.write("\n")
    os.replace(tmp, path)


def _read(path, default):
    if not path or not os.path.exists(path):
        return default
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except ValueError as e:
        raise AlertError("%s is not valid JSON: %s" % (path, e))


# ---------------------------------------------------------------- rules

PRICE_TYPES = {"above", "below", "stop", "target", "pct_move", "opening_bell", "time"}
NO_QUOTE = {"opening_bell", "time"}


def _hhmm(text):
    m = HHMM.match(str(text or "").strip())
    if not m:
        return None
    return datetime.time(int(m.group(1)), int(m.group(2)))


def validate(rule):
    t = rule.get("type")
    if t not in PRICE_TYPES:
        raise AlertError("rule %s: unknown type %r" % (rule.get("id"), t))
    if t not in NO_QUOTE and not rule.get("symbol"):
        raise AlertError("rule %s needs a symbol" % rule.get("id"))
    if t in ("above", "below", "stop", "target") and not isinstance(rule.get("price"), (int, float)):
        raise AlertError("rule %s needs a numeric price" % rule.get("id"))
    if t == "pct_move" and not isinstance(rule.get("pct"), (int, float)):
        raise AlertError("rule %s needs a numeric pct" % rule.get("id"))
    if t == "time" and _hhmm(rule.get("at")) is None:
        raise AlertError('rule %s needs "at" as an IST time like "15:15"' % rule.get("id"))
    if rule.get("date") and not re.match(r"^\d{4}-\d{2}-\d{2}$", str(rule["date"])):
        raise AlertError("rule %s: date must be YYYY-MM-DD" % rule.get("id"))


def active(rule, today):
    return not rule.get("date") or str(rule["date"]) == today


def _rang_today(stamp, today):
    if not stamp:
        return False
    try:
        utc = datetime.datetime.strptime(stamp[:19], "%Y-%m-%dT%H:%M:%S")
    except ValueError:
        return stamp[:10] == today
    return to_ist(utc).date().isoformat() == today


def ring_time(rule, status):
    return _hhmm(rule.get("at"))


def _quote_is_current_session(q, status, local):
    """True only after today's NSE open and when quote timestamp (if present) belongs to today's session."""
    opens_t = _hhmm(status.get("opens"))
    if opens_t is None or local.time() < opens_t:
        return False
    qt = (q or {}).get("time")
    if not qt:
        return True
    try:
        dt = datetime.datetime.fromisoformat(str(qt).strip().replace("Z", "+00:00"))
        if dt.tzinfo is not None:
            dt = (dt - dt.utcoffset()).replace(tzinfo=None)
        q_ist = to_ist(dt)
    except ValueError:
        return False
    session_start = datetime.datetime.combine(datetime.date.fromisoformat(status["date"]), opens_t)
    return q_ist >= session_start


def evaluate(rules, quotes, status, state, now_utc):
    """Pure function. Returns (rings, new_state). Each ring: {id, symbol, message}."""
    state = json.loads(json.dumps(state or {}))
    rung = state.setdefault("rung", {})
    today = status["date"]
    local = to_ist(now_utc)
    stamp = now_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
    rings = []
    for r in rules:
        validate(r)
        rid = r.get("id") or "%s-%s" % (r.get("symbol", "market"), r["type"])
        if not active(r, today):
            continue
        typ = {"stop": "below", "target": "above"}.get(r["type"], r["type"])
        if typ == "opening_bell":
            if status["open"] and not _rang_today(rung.get(rid), today):
                rings.append({"id": rid, "symbol": "",
                              "message": "Opening bell: NSE is open (%s IST)." % status["now_ist"]})
                rung[rid] = stamp
            continue
        if typ == "time":
            at = ring_time(r, status)
            if status.get("opens") and local.time() >= at and not _rang_today(rung.get(rid), today):
                label = r.get("label") or "time alert"
                msg = "%s%s: it is %s IST (set for %s)" % (label[:1].upper(), label[1:],
                                                           local.strftime("%H:%M"), at.strftime("%H:%M"))
                msg += (", NSE closes at %s IST (broker MIS auto-square-off ~15:20)." % status["closes"]) if status["open"] else \
                    ", NSE has closed."
                sym = normalize_symbol(str(r.get("symbol") or ""))
                if sym:
                    msg += (" If %s is still open, cancel pending SL/target legs first, then run "
                            "trader-broker flatten --symbol %s, trader-risk and your yes." % (sym, sym))
                rings.append({"id": rid, "symbol": sym, "message": msg})
                rung[rid] = stamp
            continue
        sym = normalize_symbol(r["symbol"])
        q = quotes.get(sym)
        if not q or not _quote_is_current_session(q, status, local):
            continue
        p = q["price"]
        if typ in ("above", "below"):
            hit = p >= r["price"] if typ == "above" else p <= r["price"]
            already_rung = _rang_today(rung.get(rid), today) if r.get("date") else (rid in rung)
            if hit and not already_rung:
                word = "at or above" if typ == "above" else "at or below"
                label = {"stop": "stop", "target": "target"}.get(r["type"], "alert level")
                rings.append({"id": rid, "symbol": sym, "message": "%s %s \u20b9%.2f: %s your %s \u20b9%s%s."
                              % (sym, "is" if status["open"] else "last", p, word, label, _n(r["price"]),
                                 (" (" + r["note"] + ")") if r.get("note") else "")})
                rung[rid] = stamp
            elif not hit and already_rung and r.get("rearm"):
                del rung[rid]
        elif typ == "pct_move":
            ref = r.get("ref") or q.get("prev_close") or q.get("open")
            if not ref:
                continue
            move = 100.0 * (p / float(ref) - 1)
            want = r.get("direction")
            hit = abs(move) >= r["pct"] and (not want or (want == "up") == (move > 0))
            if hit and not _rang_today(rung.get(rid), today):
                rings.append({"id": rid, "symbol": sym, "message": "%s moved %+.2f%% to \u20b9%.2f (from \u20b9%.2f)."
                              % (sym, move, p, float(ref))})
                rung[rid] = stamp
    state["last_check"] = stamp
    return rings, state


def _n(x):
    x = float(x)
    return str(int(x)) if x == int(x) else "%.2f" % x


def rules_from_plan(plan, cfg_flat_by=None):
    """trader/plan.json -> stop alert, target alert and flat-by-close time alert for the plan's day."""
    if not isinstance(plan, dict) or not plan.get("symbol"):
        raise AlertError("the plan has no symbol (run trader-exit first)")
    sym = normalize_symbol(str(plan["symbol"]))
    out = []
    for key, typ, word in (("stop", "stop", "plan stop"), ("target", "target", "plan target")):
        v = plan.get(key)
        if not isinstance(v, (int, float)) or v <= 0:
            raise AlertError("the plan has no %s (run trader-exit)" % key)
        label = plan.get("%s_label" % key)
        out.append({"id": "%s-plan-%s" % (sym.lower(), key), "symbol": sym, "type": typ, "price": float(v),
                    "note": word + (": " + label if label else "")})
    flat = plan.get("flat_by") or cfg_flat_by or "15:15"
    if _hhmm(flat) is None:
        raise AlertError("the plan's flat_by %r is not an IST time like 15:15" % flat)
    out.append({"id": "%s-flat-by" % sym.lower(), "symbol": sym, "type": "time", "at": flat,
                "label": "flat by close"})
    if plan.get("date"):
        for r in out:
            r["date"] = str(plan["date"])
    return out


# ---------------------------------------------------------------- commands

def holdings(a):
    syms = []
    pf = _read(a.portfolio, {})
    for p in pf.get("positions", []) if isinstance(pf, dict) else []:
        syms.append(normalize_symbol(str(p.get("tradingsymbol") or p.get("ticker") or p.get("symbol") or "")))
    plan = _read(a.plan, {})
    if isinstance(plan, dict) and plan.get("symbol"):
        syms.append(normalize_symbol(str(plan["symbol"])))
    return [s for s in syms if s]


def _dedupe(items):
    out = []
    for s in items:
        if s and s not in out:
            out.append(s)
    return out


def cmd_clock(a):
    cfg = _read(getattr(a, "config", None), {}) or {}
    st = market_status(parse_now(a.now), cfg=cfg)
    if a.json:
        print(json.dumps(st, indent=2))
    else:
        print("IST %s (%s): NSE %s, %s." % (st["now_ist"], st["weekday"],
                                            "OPEN" if st["open"] else "closed", st["reason"]))
        if st.get("opens"):
            print("Today's NSE session: %s to %s IST." % (st["opens"], st["closes"]))
        if not st["open"] and st.get("next_open"):
            print("Next NSE open: %s IST." % st["next_open"])
        if not st["calendar_known"]:
            print("Holiday list covers %s only: check nseindia.com for this date." % " and ".join(map(str, CALENDAR_YEARS)))
    return 0 if st["open"] else 1


def cmd_quote(a):
    syms = _dedupe([normalize_symbol(s) for s in a.symbols] + (holdings(a) if a.holdings else []))
    if not syms:
        raise AlertError("which NSE symbols? alerts.py quote RELIANCE TCS, or --holdings")
    now = parse_now(a.now)
    quotes, errors = get_quotes(syms, a.source, a.offline, now_utc=now if (a.offline and a.now) else None)
    if a.write and quotes:
        write_prices(a.write, quotes, now, a.source)
    if a.json:
        print(json.dumps({"quotes": quotes, "errors": errors}, indent=2))
    else:
        for s in syms:
            q = quotes.get(s)
            if q:
                chg = ""
                if q.get("prev_close"):
                    chg = " (%+.2f%% vs prev close \u20b9%.2f)" % (100.0 * (q["price"] / q["prev_close"] - 1), q["prev_close"])
                print("%-12s \u20b9%.2f%s  %s  [%s]" % (s, q["price"], chg, q.get("time", ""), q["source"]))
        for e in errors:
            print("error: " + e)
        if a.write and quotes:
            print("Wrote %d price(s) to %s." % (len(quotes), a.write))
        print("Quotes are free, delayed Yahoo .NS data: for alerts only. Your broker's price is the one that fills.")
    return 0 if quotes else 1


def cmd_check(a):
    doc = _read(a.rules, None)
    if not doc or not doc.get("rules"):
        raise AlertError("no rules in %s: add some with alerts.py add --from-plan" % a.rules)
    rules = doc["rules"]
    now = parse_now(a.now)
    cfg = _read(getattr(a, "config", None), {}) or {}
    status = market_status(now, cfg=cfg)
    watched = [r for r in rules if active(r, status["date"])]
    syms = _dedupe([normalize_symbol(str(r.get("symbol", ""))) for r in watched if r.get("type") not in NO_QUOTE])
    quotes, errors = (get_quotes(syms, a.source, a.offline, now_utc=now if (a.offline and a.now) else None)
                      if syms else ({}, []))
    state = _read(a.state, {})
    rings, state = evaluate(rules, quotes, status, state, now)
    if not a.no_write:
        _write(a.state, state)
        if quotes:
            write_prices(a.prices_out, quotes, now, a.source)
    if a.json:
        print(json.dumps({"market": status, "rings": rings, "errors": errors,
                          "quotes": {s: q["price"] for s, q in quotes.items()}}, indent=2))
    else:
        print("NSE %s (%s IST, %s)." % ("OPEN" if status["open"] else "closed", status["now_ist"],
                                        status["reason"]))
        for r in rings:
            print("ALERT " + r["message"])
        if not rings:
            print("Nothing hit. %d rule(s) watched today%s." % (
                len(watched), (", " + ", ".join("%s \u20b9%.2f" % (s, quotes[s]["price"]) for s in syms if s in quotes))
                if quotes else ""))
        for e in errors:
            print("error: " + e)
        if rings:
            print("An alert is information, not an order. On NSE MIS, stop-loss and target orders are separate "
                  "(not OCO): if one filled, cancel the opposite leg immediately so you do not accidentally go "
                  "short, and record the fill (ticket.py fill). To close manually: ticket.py flatten, then "
                  "trader-risk and your yes.")
    return 0 if rings else 1


def cmd_add(a):
    doc = _read(a.rules, {"rules": []})
    doc.setdefault("rules", [])
    if a.from_plan:
        plan = _read(a.plan, None)
        if plan is None:
            raise AlertError("no plan at %s (run trader-exit first)" % a.plan)
        cfg = _read(a.config, {}) if a.config else {}
        new = rules_from_plan(plan, (cfg or {}).get("flat_by"))
        ids = {r["id"] for r in new}
        doc["rules"] = [r for r in doc["rules"] if r.get("id") not in ids] + new
        state = _read(a.state, {})
        if state.get("rung"):
            for i in ids:
                state["rung"].pop(i, None)
            _write(a.state, state)
        _write(a.rules, doc)
        for r in new:
            print("Added %s: %s" % (r["id"], json.dumps(r)))
        print("Run alerts.py check every few minutes while the trade is open (never auto-place orders from a loop). "
              "Free quotes are delayed; your broker's SL order is what protects the position.")
        return 0
    if a.opening_bell:
        rule = {"id": a.id or "opening-bell", "type": "opening_bell"}
    elif a.at:
        if _hhmm(a.at) is None:
            raise AlertError("--at wants an IST time like 15:15")
        rule = {"id": a.id or ("time-%s" % a.at.replace(":", "")), "type": "time", "at": a.at,
                "label": a.label or "time alert"}
        if a.symbol:
            rule["symbol"] = normalize_symbol(a.symbol)
    else:
        if not a.symbol:
            raise AlertError("--symbol is required (or --from-plan, --at, --opening-bell)")
        sym = normalize_symbol(a.symbol)
        if a.above is not None:
            rule = {"type": "above", "price": a.above}
        elif a.below is not None:
            rule = {"type": "below", "price": a.below}
        elif a.stop is not None:
            rule = {"type": "stop", "price": a.stop}
        elif a.target is not None:
            rule = {"type": "target", "price": a.target}
        elif a.pct is not None:
            rule = {"type": "pct_move", "pct": a.pct}
            if a.direction:
                rule["direction"] = a.direction
        else:
            raise AlertError("give one of --above, --below, --stop, --target or --pct")
        val = rule.get("price", rule.get("pct"))
        rule = dict({"id": a.id or ("%s-%s-%s" % (sym.lower(), rule["type"], _n(val)))}, symbol=sym, **rule)
        if a.rearm:
            rule["rearm"] = True
        if a.note:
            rule["note"] = a.note
    if a.date:
        rule["date"] = a.date
    validate(rule)
    if any(r.get("id") == rule["id"] for r in doc["rules"]):
        raise AlertError("a rule with id %s already exists" % rule["id"])
    doc["rules"].append(rule)
    _write(a.rules, doc)
    print("Added %s: %s" % (rule["id"], json.dumps(rule)))
    return 0


def cmd_list(a):
    doc = _read(a.rules, {"rules": []})
    state = _read(a.state, {})
    if not doc.get("rules"):
        print("No rules yet.")
        return 1
    for r in doc["rules"]:
        rid = r.get("id")
        rung = state.get("rung", {}).get(rid)
        print("%-28s %s%s" % (rid, json.dumps({k: v for k, v in r.items() if k != "id"}),
                              ("  (rang %s)" % rung) if rung else ""))
    return 0


def cmd_reset(a):
    state = _read(a.state, {})
    if a.id not in state.get("rung", {}):
        print("%s has not rung (nothing to reset)." % a.id)
        return 1
    del state["rung"][a.id]
    _write(a.state, state)
    print("Re-armed %s." % a.id)
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description="NSE price alerts and IST market clock (trader-alerts).")
    sub = ap.add_subparsers(dest="cmd")

    def net(p):
        p.add_argument("--source", default="yahoo", choices=["yahoo"])
        p.add_argument("--offline", metavar="DIR", help="read yahoo-<SYMBOL>.json files, no network")
        p.add_argument("--now", help="pretend it is this time (no offset = IST)")
        p.add_argument("--json", action="store_true")

    p = sub.add_parser("clock", help="is NSE open?")
    p.add_argument("--now")
    p.add_argument("--config", default="trader/config.json")
    p.add_argument("--json", action="store_true")
    p = sub.add_parser("quote", help="latest delayed NSE quotes")
    net(p)
    p.add_argument("symbols", nargs="*")
    p.add_argument("--holdings", action="store_true", help="add symbols from your portfolio and plan")
    p.add_argument("--portfolio", default="trader/portfolio.json")
    p.add_argument("--plan", default="trader/plan.json")
    p.add_argument("--write", nargs="?", const="trader/prices.json", metavar="PATH",
                   help="save to prices.json (default trader/prices.json)")
    p = sub.add_parser("check", help="check every rule, ring what hit")
    net(p)
    p.add_argument("--rules", default="trader/alerts.json")
    p.add_argument("--state", default="trader/state/alerts.json")
    p.add_argument("--config", default="trader/config.json")
    p.add_argument("--prices-out", default="trader/prices.json")
    p.add_argument("--no-write", action="store_true")
    p = sub.add_parser("add", help="add a rule")
    p.add_argument("--rules", default="trader/alerts.json")
    p.add_argument("--state", default="trader/state/alerts.json")
    p.add_argument("--symbol")
    g = p.add_mutually_exclusive_group()
    g.add_argument("--above", type=float)
    g.add_argument("--below", type=float)
    g.add_argument("--stop", type=float)
    g.add_argument("--target", type=float)
    g.add_argument("--pct", type=float)
    g.add_argument("--opening-bell", action="store_true")
    g.add_argument("--at", metavar="HH:MM", help="a time alert, IST")
    g.add_argument("--from-plan", action="store_true", help="stop, target and flat-by-close from the plan")
    p.add_argument("--plan", default="trader/plan.json")
    p.add_argument("--config", default="trader/config.json", help="flat_by when the plan has none")
    p.add_argument("--label", help='what a time alert says, e.g. "flat by close"')
    p.add_argument("--date", help="watch this rule on this IST date only (YYYY-MM-DD)")
    p.add_argument("--direction", choices=["up", "down"])
    p.add_argument("--rearm", action="store_true")
    p.add_argument("--note")
    p.add_argument("--id")
    p = sub.add_parser("list", help="list the rules")
    p.add_argument("--rules", default="trader/alerts.json")
    p.add_argument("--state", default="trader/state/alerts.json")
    p = sub.add_parser("reset", help="re-arm a rule that rang")
    p.add_argument("id")
    p.add_argument("--state", default="trader/state/alerts.json")
    a = ap.parse_args(argv)
    if not a.cmd:
        ap.print_help()
        return 1
    try:
        return {"clock": cmd_clock, "quote": cmd_quote, "check": cmd_check, "add": cmd_add,
                "list": cmd_list, "reset": cmd_reset}[a.cmd](a)
    except AlertError as e:
        print("alerts.py: %s" % e, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
