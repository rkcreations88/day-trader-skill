#!/usr/bin/env python3
"""Chart Scanner for trader-scanner (NSE India): scan thousands of charts for
setups and check the morning market pulse. Standard library only.

    python3 scan.py universe                          # NSE EQUITY_L.csv -> trader/universe.txt
    python3 scan.py universe --index nifty500         # or --index nifty50
    python3 scan.py pulse                             # Nifty 50, Bank Nifty, India VIX regime
    python3 scan.py daily                             # pre-market: daily setups -> trader/watchlist.json
    python3 scan.py daily --symbols RELIANCE,TCS,INFY # or --watchlist FILE, or --limit 200
    python3 scan.py orb                               # after 9:35 AM IST: opening-range breakouts so far
    python3 scan.py orb --at 10:00 --or-minutes 15    # cut the clock at 10:00 AM IST
    python3 scan.py orb --offline wall5m.json.gz --now "2026-12-11 10:00" --min-price 0

universe  Downloads NSE's public equity list (EQUITY_L.csv, or Nifty 50 /
          Nifty 500 index constituent CSV from nsearchives.nseindia.com) and
          keeps active EQ-series equities:
            1. series == EQ (drops T2T/BE, BZ, SME/SM/ST, illiquid/warrant series)
            2. valid NSE symbol (1-20 chars, letters/digits/&/-, e.g. RELIANCE, M&M, BAJAJ-AUTO)
            3. drops ETFs, InvITs, REITs and liquid/gold/silver bees by name

pulse     Fetches Nifty 50 (^NSEI), Bank Nifty (^NSEBANK) and India VIX
          (^INDIAVIX) from Yahoo spark and reports levels, 1-day % change and
          the India VIX volatility regime (<13 low, 13-20 normal, 20-25
          elevated, >=25 high).

daily     Pre-market scan of daily CLOSES (Yahoo spark on <SYMBOL>.NS: 20
          symbols a request, 3 months of 1-day bars, closes only). Liquidity
          from the spark meta: regularMarketPrice >= --min-price (20 INR) and
          regularMarketVolume >= --min-volume (500,000). Setups, from closes:
            breakout_20d     the last close is above every close of the 20 before it
            bull_flag        up more than 10 % over the 10 sessions before the
                             last 5, then the last 5 closes inside a 5 % range
            reclaim_ma20     closed under the 20-day average, then closed above it
            oversold         RSI 14 (Wilder) under 30
            oversold_bounce  RSI 14 was under 30 yesterday and today closed up
          Today's daily bar is dropped until the 15:30 IST close.

orb       Opening-range breakouts, 5-minute bars. The range is the first
          --or-minutes (15) of the NSE session (9:15, 9:20, 9:25 bars).
          Stage 1: spark closes for every symbol (1 day of 5-minute bars, 20 a
          request); a chart goes on only if a completed bar after the range
          closed at or above the highest close of the range. Stage 2: each
          candidate's v8 chart (real highs and lows): range high = highest
          high of the range bars, a hit = first completed bar to CLOSE above
          it, at that bar's close time. Stage 2 fetches at most --max-confirm
          (200) charts, most traded first (price x volume so far). A chart is
          usable only when every 5-minute bar from 9:15 to the cutoff is
          present. Floors: --min-price 20 (last close), --min-volume 0.

Bars: null closes are dropped, a bar off the 5-minute grid (the live tick) is
dropped, and a bar counts only once complete (start + 5 minutes <= the clock).
Times are India Standard Time (IST, UTC+05:30, no DST). --now pins the clock
("2026-12-11 10:00", IST; ...Z for UTC).

Yahoo's endpoints are free, unofficial and can lag. query2 first, query1 on a
429 or 5xx, one retry after a pause on a 429. Partial results are reported as
partial.

--offline PATH reads files instead of the network: universe wants a CSV file
or folder with EQUITY_L.csv (or ind_nifty50list.csv / ind_nifty500list.csv);
daily, orb and pulse take a folder of <SYM>.json v8 chart files or spark
responses, or one file that is a spark response, v8 chart or bundle.

A scan is a list of charts that match a rule, not a list of stocks to buy.
Exit code 0 when the scan found something, 1 when it did not or could not run.
"""

import argparse
import csv
import datetime
import gzip
import io
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

UA = "Mozilla/5.0 (compatible; day-trader-skill/2.0-nse; +https://github.com/rkcreations88/day-trader-skill)"
# nsearchives.nseindia.com drops requests whose User-Agent is not a desktop browser.
NSE_HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,text/csv,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}
YAHOO_HOSTS = ("https://query2.finance.yahoo.com", "https://query1.finance.yahoo.com")
NSE_UNIVERSE_URLS = {
    "all": ("EQUITY_L.csv", "https://nsearchives.nseindia.com/content/equities/EQUITY_L.csv"),
    "nifty50": ("ind_nifty50list.csv", "https://nsearchives.nseindia.com/content/indices/ind_nifty50list.csv"),
    "nifty500": ("ind_nifty500list.csv", "https://nsearchives.nseindia.com/content/indices/ind_nifty500list.csv"),
}
PULSE_INDICES = [
    ("^NSEI", "Nifty 50"),
    ("^NSEBANK", "Bank Nifty"),
    ("^INDIAVIX", "India VIX"),
]
SPARK_MAX = 20      # Yahoo's spark answers 400 above 20 symbols
PAUSE = 0.3         # seconds between requests: be polite to free endpoints
BACKOFF = 5.0       # seconds to wait before the one retry after a 429
SLEEP = time.sleep  # tests swap this out
BAR_MIN = 5
MAX_CONFIRM = 200   # stage-2 v8 charts per orb scan, most traded first
MIN_DAILY_BARS = 30
DEFAULT_UNIVERSE = "trader/universe.txt"
NOTE = "A scan is a list of charts that match a rule, not a list of stocks to buy."

# Official 2026 NSE equity trading holidays (weekdays) and provisional 2027 dates
# (lunar holidays in 2027 should be verified against NSE's annual circular).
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
IST_OFFSET = datetime.timedelta(hours=5, minutes=30)
OPEN = datetime.time(9, 15)
CLOSE = datetime.time(15, 30)

SETUPS = [
    ("breakout_20d", "20-day closing-high breakout"),
    ("bull_flag", "bull flag"),
    ("reclaim_ma20", "reclaimed the 20-day average"),
    ("oversold", "oversold (RSI under 30)"),
    ("oversold_bounce", "oversold bounce"),
]
LABEL = dict(SETUPS)


class ScanError(Exception):
    pass


# ---------------------------------------------------------------- time (IST, UTC+05:30 fixed)

def to_ist(utc):
    return utc.replace(tzinfo=None) + IST_OFFSET


def ist_to_utc(local):
    return local.replace(tzinfo=None) - IST_OFFSET


def ts_to_ist(ts):
    """Unix seconds -> naive IST. Never uses the machine's time zone."""
    return to_ist(datetime.datetime(1970, 1, 1) + datetime.timedelta(seconds=int(ts)))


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
        raise ScanError('--now wants an IST time like "2026-12-11 10:00" or ...Z (UTC)')
    if dt.tzinfo is None:
        return ist_to_utc(dt)
    return (dt - dt.utcoffset()).replace(tzinfo=None)


def parse_hhmm(text, flag="--at"):
    m = re.match(r"^\s*(\d{1,2}):(\d{2})\s*$", text or "")
    if not m or int(m.group(1)) > 23 or int(m.group(2)) > 59:
        raise ScanError("%s wants an IST time like 10:00" % flag)
    return datetime.time(int(m.group(1)), int(m.group(2)))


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
        return parse_hhmm(sp["open"], "special_sessions.open"), parse_hhmm(sp["close"], "special_sessions.close")
    return OPEN, CLOSE


def clock_label(t):
    """datetime or time -> '10:00 AM'."""
    h = t.hour % 12 or 12
    return "%d:%02d %s" % (h, t.minute, "AM" if t.hour < 12 else "PM")


def day_label(d):
    return "%s %s" % (d.strftime("%a"), d.isoformat())


# ---------------------------------------------------------------- symbols & network

def normalize_symbol(sym):
    """Canonical NSE symbol: 'RELIANCE.NS' or 'NSE:RELIANCE' -> 'RELIANCE'. Index '^NSEI' stays '^NSEI'."""
    s = (sym or "").strip().upper()
    for pfx in ("NSE:", "BSE:", "NFO:", "BFO:"):
        if s.startswith(pfx):
            s = s[len(pfx):]
            break
    if s.startswith("^"):
        return s
    if s.endswith(".NS"):
        s = s[:-3]
    elif s.endswith(".BO"):
        s = s[:-3]
    return s


def to_yahoo(sym):
    """Canonical NSE symbol -> Yahoo symbol ('RELIANCE' -> 'RELIANCE.NS', '^NSEI' -> '^NSEI')."""
    s = normalize_symbol(sym)
    return s if s.startswith("^") else (s + ".NS")


def _q(ysym):
    return urllib.parse.quote(ysym, safe=".")


def http_get(url, timeout=20):
    headers = dict(NSE_HEADERS) if "nseindia.com" in url else {"User-Agent": UA, "Accept": "*/*"}
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "replace")


def yahoo_get(path):
    """GET a Yahoo Finance path. query2 first, query1 on a 429 or 5xx, and one
    more round after BACKOFF seconds if a 429 was seen. 4xx other than 429 is final."""
    last = "no answer"
    for attempt in (0, 1):
        saw_429 = False
        for host in YAHOO_HOSTS:
            try:
                return http_get(host + path)
            except urllib.error.HTTPError as e:
                last = "HTTP %d" % e.code
                try:
                    body = e.read().decode("utf-8", "replace") if 400 <= e.code < 500 and e.code != 429 else ""
                except Exception:
                    body = ""
                finally:
                    e.close()
                if e.code == 429:
                    saw_429 = True
                    continue
                if e.code >= 500:
                    continue
                if body.strip().startswith("{"):
                    return body
                raise ScanError("Yahoo answered %s for %s" % (last, path.split("?")[0]))
            except (urllib.error.URLError, OSError) as e:
                last = str(getattr(e, "reason", e))
                continue
        if attempt == 0 and saw_429:
            SLEEP(BACKOFF)
            continue
        break
    raise ScanError("Yahoo answered %s for %s" % (last, path.split("?")[0]))


def spark_path(symbols, rng, interval):
    return "/v7/finance/spark?symbols=%s&range=%s&interval=%s" % (
        ",".join(_q(to_yahoo(s)) for s in symbols), rng, interval)


def chart_path(sym, rng, interval):
    return "/v8/finance/chart/%s?range=%s&interval=%s" % (_q(to_yahoo(sym)), rng, interval)


# ---------------------------------------------------------------- parsing

def series_from_result(res):
    """A Yahoo chart result (v8 or one spark response) -> plain lists."""
    q = ((res.get("indicators") or {}).get("quote") or [{}])[0] or {}
    t = res.get("timestamp") or []
    n = len(t)

    def col(k):
        v = q.get(k)
        return list(v) + [None] * (n - len(v)) if isinstance(v, list) else None
    return {"t": list(t), "c": col("close") or [None] * n, "o": col("open"), "h": col("high"),
            "l": col("low"), "v": col("volume"), "meta": res.get("meta") or {}}


def parse_spark(text_or_doc, wanted=None):
    """Spark JSON -> {SYM: series}. `wanted` maps Yahoo symbols back to canonical NSE symbols."""
    doc = json.loads(text_or_doc) if isinstance(text_or_doc, str) else text_or_doc
    sp = (doc or {}).get("spark") if isinstance(doc, dict) else None
    if not isinstance(sp, dict):
        raise ScanError("Yahoo's spark answer is not the shape this tool knows")
    err = sp.get("error")
    out = {}
    for item in sp.get("result") or []:
        resp = item.get("response") or []
        if not resp:
            continue
        ysym = item.get("symbol") or (resp[0].get("meta") or {}).get("symbol") or ""
        sym = (wanted or {}).get(ysym.upper(), normalize_symbol(ysym))
        out[sym] = series_from_result(resp[0])
    if err and not out:
        raise ScanError("Yahoo spark: %s" % (err.get("description") or err.get("code") or err))
    return out


def parse_chart(text_or_doc, sym=""):
    """v8 chart JSON -> series. Raises ScanError for Yahoo's 'no data' answers."""
    try:
        doc = json.loads(text_or_doc) if isinstance(text_or_doc, str) else text_or_doc
        chart = doc["chart"]
    except (ValueError, KeyError, TypeError):
        raise ScanError("Yahoo returned something unexpected for %s" % sym)
    res = chart.get("result")
    if not res:
        err = chart.get("error") or {}
        raise ScanError("no data for %s: %s" % (sym, err.get("description", "unknown ticker")))
    return series_from_result(res[0])


def _read_maybe_gz(path):
    if path.endswith(".gz"):
        with gzip.open(path, "rt", encoding="utf-8") as fh:
            return fh.read()
    with open(path, encoding="utf-8") as fh:
        return fh.read()


def _stem(name):
    for ext in (".json.gz", ".json"):
        if name.endswith(ext):
            return name[:-len(ext)]
    return name


def _absorb(doc, name_hint, data, errors):
    """One parsed offline JSON doc -> data / errors."""
    if isinstance(doc, dict) and "spark" in doc:
        data.update(parse_spark(doc))
    elif isinstance(doc, dict) and "chart" in doc:
        sym = name_hint
        if not sym:
            try:
                sym = (doc["chart"].get("result") or [{}])[0]["meta"]["symbol"]
            except (AttributeError, KeyError, TypeError, IndexError):
                raise ScanError("an offline v8 chart without a symbol: name the file <SYMBOL>.json")
        sym = normalize_symbol(sym)
        try:
            data[sym] = parse_chart(doc, sym)
        except ScanError as e:
            errors[sym] = str(e)
    elif isinstance(doc, dict):
        for k, v in doc.items():
            _absorb(v, k, data, errors)
    else:
        raise ScanError("offline file %s is not a spark answer, a v8 chart or a bundle" % name_hint)


def load_offline(path):
    """A folder of <SYM>.json(.gz) files or one file -> ({SYM: series}, {SYM: error})."""
    data, errors = {}, {}
    if os.path.isdir(path):
        names = sorted(f for f in os.listdir(path) if f.endswith((".json", ".json.gz")))
        if not names:
            raise ScanError("no .json files in %s" % path)
        for f in names:
            try:
                doc = json.loads(_read_maybe_gz(os.path.join(path, f)))
            except ValueError as e:
                raise ScanError("%s is not valid JSON: %s" % (f, e))
            if isinstance(doc, dict) and ("chart" in doc or "spark" in doc):
                _absorb(doc, "" if "spark" in doc else _stem(f), data, errors)
            else:
                _absorb(doc, "", data, errors)
    elif os.path.isfile(path):
        try:
            doc = json.loads(_read_maybe_gz(path))
        except ValueError as e:
            raise ScanError("%s is not valid JSON: %s" % (path, e))
        _absorb(doc, "", data, errors)
    else:
        raise ScanError("no offline file or folder at %s" % path)
    return data, errors


# ---------------------------------------------------------------- universe (NSE EQUITY_L / index CSV)

TICKER = re.compile(r"^[A-Z0-9][A-Z0-9&-]{0,19}$")
NON_EQUITY_NAME = re.compile(
    r"\betf\b|\bexchange traded fund\b|\binvit\b|\breit\b|\bmutual fund\b|\bliquid bees\b|\bgold bees\b"
    r"|\bsilver bees\b|\bdebenture|\bbonds?\b|\bncd\b|\bwarrants?\b"
)


def classify(row):
    """One NSE equity CSV row -> 'keep' or the rule that drops it."""
    sym = normalize_symbol(row.get("SYMBOL") or row.get("Symbol") or "")
    series = (row.get("SERIES") or row.get("Series") or "").strip().upper()
    if series and series != "EQ":
        return "non-EQ series (%s)" % series
    if not TICKER.match(sym):
        return "not a plain NSE symbol"
    name = " ".join((row.get("NAME OF COMPANY") or row.get("Company Name") or "").lower().split())
    if NON_EQUITY_NAME.search(name):
        return "ETF / REIT / InvIT / debt"
    return "keep"


def parse_nse_csv(text):
    """NSE EQUITY_L.csv or ind_nifty*list.csv -> list of dicts with stripped headers."""
    text = text.lstrip("\ufeff")
    reader = csv.DictReader(io.StringIO(text))
    if not reader.fieldnames:
        raise ScanError("not a valid NSE CSV (empty header)")
    hdr = [h.strip() for h in reader.fieldnames if h is not None]
    if not ({"SYMBOL", "Symbol"} & set(hdr)):
        raise ScanError("not an NSE equity/index CSV (header %s)" % ", ".join(hdr[:6]))
    rows = []
    for raw in reader:
        row = {(k.strip() if k else ""): (v.strip() if isinstance(v, str) else "") for k, v in raw.items()}
        if row.get("SYMBOL") or row.get("Symbol"):
            rows.append(row)
    return rows


def build_universe(csv_text):
    """NSE CSV text -> (kept [(SYM, name)], counts)."""
    rows = parse_nse_csv(csv_text)
    kept, counts = {}, {"rows": len(rows)}
    for r in rows:
        why = classify(r)
        counts[why] = counts.get(why, 0) + 1
        if why == "keep":
            sym = normalize_symbol(r.get("SYMBOL") or r.get("Symbol") or "")
            name = " ".join((r.get("NAME OF COMPANY") or r.get("Company Name") or "").split())
            kept[sym] = name
    return sorted(kept.items()), counts


# ---------------------------------------------------------------- market pulse

def vix_regime(vix):
    if vix is None:
        return "unknown"
    if vix < 13.0:
        return "low (calm / breakout-friendly)"
    if vix < 20.0:
        return "normal"
    if vix < 25.0:
        return "elevated (wider stops needed)"
    return "high (stressed / choppy)"


PULSE_INTRADAY_STEPS = {
    "1m": 60, "2m": 120, "5m": 300, "15m": 900, "30m": 1800, "60m": 3600, "1h": 3600,
}


def build_pulse(data, now_utc=None, cfg=None):
    """{sym: series} -> list of index pulse dicts + VIX regime.
    When now_utc is provided and series timestamps span past now_utc (historical replay),
    slices causally to avoid reading future meta.regularMarketPrice."""
    rows = []
    vix_val = None
    now_ts = int((now_utc - datetime.datetime(1970, 1, 1)).total_seconds()) if now_utc is not None else None
    now_day = to_ist(now_utc).date() if now_utc is not None else None
    for sym, label in PULSE_INDICES:
        s = data.get(sym)
        if not s:
            rows.append({"symbol": sym, "name": label, "price": None, "prev_close": None, "change_pct": None})
            continue
        meta = s.get("meta") or {}
        stamps = s.get("t") or []
        raw_c = s.get("c") or []
        gran = str(meta.get("dataGranularity") or "").lower()
        step_sec = PULSE_INTRADAY_STEPS.get(gran)
        price = None
        prev = None
        if now_utc is not None and stamps and step_sec:
            closed = []
            for ts, c in zip(stamps, raw_c):
                if ts is None or c is None:
                    continue
                if int(ts) + step_sec <= now_ts:
                    closed.append((ts_to_ist(ts).date(), float(c)))
            if closed:
                price = closed[-1][1]
                cur_d = closed[-1][0]
                prior = [c for d, c in closed if d < cur_d]
                prev = prior[-1] if prior else (meta.get("previousClose") or meta.get("chartPreviousClose"))
        elif now_utc is not None and stamps:
            rmt = meta.get("regularMarketTime")
            rmt_day = ts_to_ist(rmt).date() if isinstance(rmt, (int, float)) else None
            if rmt_day is not None and rmt_day > now_day:
                dc = daily_closes(s, now_utc, cfg)
                if dc:
                    price = dc[-1][1]
                    prev = dc[-2][1] if len(dc) >= 2 else meta.get("chartPreviousClose")
        if price is None:
            closes = [float(c) for c in raw_c if c is not None]
            price = meta.get("regularMarketPrice")
            if price is None and closes:
                price = closes[-1]
            # chartPreviousClose is the close before the whole 5d range, not yesterday's close
            prev = meta.get("previousClose")
            if prev is None and len(closes) >= 2:
                prev = closes[-2]
            if prev is None:
                prev = meta.get("chartPreviousClose")
        chg_pct = round((float(price) / float(prev) - 1.0) * 100.0, 2) if (price is not None and prev) else None
        price_r = round(float(price), 2) if price is not None else None
        prev_r = round(float(prev), 2) if prev is not None else None
        if sym == "^INDIAVIX":
            vix_val = price_r
        rows.append({"symbol": sym, "name": label, "price": price_r, "prev_close": prev_r, "change_pct": chg_pct})
    return rows, vix_val, vix_regime(vix_val)


# ---------------------------------------------------------------- daily setups

def rsi(closes, n=14):
    """Wilder's RSI on closes."""
    if len(closes) < n + 1:
        return None
    g = [max(0.0, closes[i] - closes[i - 1]) for i in range(1, len(closes))]
    lo = [max(0.0, closes[i - 1] - closes[i]) for i in range(1, len(closes))]
    ag, al = sum(g[:n]) / n, sum(lo[:n]) / n
    for i in range(n, len(g)):
        ag = (ag * (n - 1) + g[i]) / n
        al = (al * (n - 1) + lo[i]) / n
    return 100 - 100 / (1 + ag / al) if al else 100.0


def daily_closes(series, now_utc, cfg=None):
    """[(date, close)] of COMPLETE daily bars: null closes dropped, today's bar dropped
    until the 15:30 IST close, anything dated after the clock dropped."""
    now = to_ist(now_utc)
    today = now.date()
    s = session(today, cfg)
    today_done = s is None or now.time() >= s[1]
    out = {}
    for ts, c in zip(series["t"], series["c"]):
        if c is None:
            continue
        d = ts_to_ist(ts).date()
        if d > today or (d == today and not today_done):
            continue
        out[d] = float(c)
    return sorted(out.items())


def _daily_volumes(series, now_utc, cfg=None):
    """{date: volume} for completed daily bars when per-bar volume is available."""
    vols = series.get("v")
    if not isinstance(vols, list):
        return {}
    now = to_ist(now_utc)
    today = now.date()
    s = session(today, cfg)
    today_done = s is None or now.time() >= s[1]
    out = {}
    for ts, c, v in zip(series["t"], series["c"], vols):
        if c is None or v is None:
            continue
        d = ts_to_ist(ts).date()
        if d > today or (d == today and not today_done):
            continue
        out[d] = int(v)
    return out


def find_setups(closes):
    """closes (oldest first, >= 30) -> (setup keys, numbers)."""
    c = closes
    last = c[-1]
    hi20 = max(c[-21:-1])
    ma20 = sum(c[-20:]) / 20.0
    ma20_prev = sum(c[-21:-1]) / 20.0
    run = c[-6] / c[-16] - 1
    rng5 = (max(c[-5:]) - min(c[-5:])) / last
    r = rsi(c)
    r_prev = rsi(c[:-1])
    tags = []
    if last > hi20:
        tags.append("breakout_20d")
    if run > 0.10 and rng5 < 0.05:
        tags.append("bull_flag")
    if c[-2] < ma20_prev and last > ma20:
        tags.append("reclaim_ma20")
    if r is not None and r < 30:
        tags.append("oversold")
    if r_prev is not None and r_prev < 30 and last > c[-2]:
        tags.append("oversold_bounce")
    return tags, {"rsi": r, "rsi_prev": r_prev, "high20": hi20, "ma20": ma20,
                  "flag_high": max(c[-5:]), "run_pct": run * 100, "range5_pct": rng5 * 100}


def _daily_level(closes, tags, nums):
    """Trigger level for trader-entry --setup level on the next NSE session."""
    if "bull_flag" in tags and "breakout_20d" not in tags:
        return round(float(nums["flag_high"]), 2)
    return round(float(closes[-1]), 2)


def scan_daily(data, symbols, now_utc, min_price, min_volume, cfg=None):
    """Pure. data = {SYM: series}. Returns (hits, counts, last_date)."""
    hits, dates = [], {}
    counts = {"requested": len(symbols), "fetched": 0, "illiquid": 0, "short": 0, "scanned": 0}
    now_ist = to_ist(now_utc)
    today = now_ist.date()
    s_today = session(today, cfg)
    preopen_t = datetime.time(9, 0)
    for sym in symbols:
        s = data.get(sym)
        if not s:
            continue
        counts["fetched"] += 1
        bars = daily_closes(s, now_utc, cfg)
        bvols = _daily_volumes(s, now_utc, cfg)
        meta = s.get("meta") or {}
        d_last = bars[-1][0] if bars else None
        # Prefer the completed session's close and volume so pre-open / early-morning meta resets
        # never misclassify liquid NSE stocks while today's bar is still in progress.
        price = bars[-1][1] if bars else meta.get("regularMarketPrice")
        if d_last is not None and d_last in bvols:
            vol = bvols[d_last]
            vol_partial = False
        else:
            meta_vol = meta.get("regularMarketVolume")
            rmt = meta.get("regularMarketTime")
            rmt_day = ts_to_ist(rmt).date() if isinstance(rmt, (int, float)) else None
            in_morning_reset = bool(
                s_today and preopen_t <= now_ist.time() < s_today[1]
                and (d_last is None or d_last < today)
                and (rmt_day is None or rmt_day == today)
            )
            if rmt_day is not None and rmt_day > today:
                # Never leak future meta.regularMarketVolume into a historical --now replay.
                vol = None
                vol_partial = False
            elif in_morning_reset and (meta_vol is None or meta_vol < min_volume):
                vol = None
                vol_partial = True
            else:
                vol = meta_vol
                vol_partial = False
        if price is None or price < min_price or (min_volume > 0 and not vol_partial and (vol is None or vol < min_volume)):
            counts["illiquid"] += 1
            continue
        if len(bars) < MIN_DAILY_BARS:
            counts["short"] += 1
            continue
        counts["scanned"] += 1
        dates[d_last] = dates.get(d_last, 0) + 1
        closes = [c for _, c in bars]
        tags, nums = find_setups(closes)
        if tags:
            row = {"symbol": sym, "setups": tags, "price": round(closes[-1], 2),
                   "level": _daily_level(closes, tags, nums),
                   "high20": round(nums["high20"], 2),
                   "close_date": d_last.isoformat(), "rsi": round(nums["rsi"], 1),
                   "volume": int(vol) if vol is not None else None}
            if vol_partial:
                row["volume_partial"] = True
            hits.append(row)
    hits.sort(key=lambda h: (-(h["price"] * (h["volume"] or 0)), h["symbol"]))
    last_date = max(dates, key=lambda d: (dates[d], d)) if dates else None
    counts["hits"] = len(hits)
    return hits, counts, last_date


# ---------------------------------------------------------------- opening-range breakout

def slot(day, k):
    return datetime.datetime.combine(day, OPEN) + datetime.timedelta(minutes=BAR_MIN * k)


def session_bars(series, day, cutoff):
    """5-minute bars of `day` that are complete at `cutoff` (naive IST),
    on the grid, with a close. Sorted, one per slot."""
    s = session(day)
    close_t = s[1] if s else CLOSE
    out = {}
    hs, ls = series.get("h"), series.get("l")
    for i, ts in enumerate(series["t"]):
        c = series["c"][i]
        if c is None:
            continue
        ist = ts_to_ist(ts)
        if ist.date() != day or ist.second or ist.minute % BAR_MIN:
            continue
        if ist.time() < OPEN or ist.time() >= close_t:
            continue
        if ist + datetime.timedelta(minutes=BAR_MIN) > cutoff:
            continue
        v = series.get("v")
        out[ist] = {"start": ist, "c": float(c),
                    "h": None if not hs or hs[i] is None else float(hs[i]),
                    "l": None if not ls or ls[i] is None else float(ls[i]),
                    "v": (v[i] or 0) if v else 0}
    return [out[k] for k in sorted(out)]


def usable(bars, day, cutoff, n_range):
    """Every slot from 9:15 to the cutoff is there, and at least the range."""
    want = int((cutoff - slot(day, 0)).total_seconds() // (BAR_MIN * 60))
    s = session(day)
    if s:
        want = min(want, int((datetime.datetime.combine(day, s[1]) - slot(day, 0)).total_seconds()
                             // (BAR_MIN * 60)))
    if want < n_range or len(bars) != want:
        return False
    return all(b["start"] == slot(day, k) for k, b in enumerate(bars))


def orb_candidate(bars, n_range):
    """Stage 1, closes only: some completed bar after the range closed at or above
    the highest close of the range."""
    top = max(b["c"] for b in bars[:n_range])
    return any(b["c"] >= top for b in bars[n_range:])


def orb_hit(bars, n_range):
    """Stage 2, real highs and lows: the first completed bar to CLOSE above the range high."""
    rng = bars[:n_range]
    if any(b["h"] is None or b["l"] is None for b in rng):
        return None
    oh = max(b["h"] for b in rng)
    ol = min(b["l"] for b in rng)
    for k in range(n_range, len(bars)):
        b = bars[k]
        if b["c"] > oh:
            closes_at = b["start"] + datetime.timedelta(minutes=BAR_MIN)
            return {"price": round(b["c"], 2), "level": round(oh, 2), "at": clock_label(closes_at),
                    "bar_start": b["start"].strftime("%H:%M"), "bar_index": k,
                    "or_high": round(oh, 2), "or_low": round(ol, 2),
                    "pct_over": round((b["c"] / oh - 1) * 100, 2), "_t": closes_at}
    return None


def orb_window(now_utc, at, or_minutes, until, explicit_day=None, cfg=None):
    """-> (day, cutoff naive IST) or raise ScanError with the plain message."""
    now = to_ist(now_utc)
    day = explicit_day or now.date()
    if or_minutes < BAR_MIN or or_minutes % BAR_MIN or or_minutes > 120:
        raise ScanError("--or-minutes wants a multiple of 5 from 5 to 120 (15 is the classic)")
    ok, why = trading_day(day, cfg)
    if not ok:
        raise ScanError("No session on %s (%s): NSE is closed. Run orb on a trading day "
                        "after the opening range, or replay a past day with --offline." % (day_label(day), why))
    s = session(day, cfg)
    range_end = slot(day, or_minutes // BAR_MIN)
    first_close = range_end + datetime.timedelta(minutes=BAR_MIN)
    close_dt = datetime.datetime.combine(day, s[1])
    if at is not None:
        cutoff = datetime.datetime.combine(day, at)
        if explicit_day is None and cutoff > now + datetime.timedelta(seconds=59):
            raise ScanError("--at %s is later than now (%s IST)." % (at.strftime("%H:%M"), clock_label(now)))
        if cutoff > close_dt:
            raise ScanError("--at %s is after the %s close on %s." % (at.strftime("%H:%M"), clock_label(close_dt),
                                                                       day_label(day)))
    else:
        cutoff = now.replace(second=0, microsecond=0)
        if cutoff >= close_dt:
            raise ScanError("NSE closed at %s IST on %s. Replay the session with --at 10:00."
                            % (clock_label(close_dt), day_label(day)))
    if cutoff < first_close:
        raise ScanError("It is %s IST: the %d-minute opening range runs 9:15 to %s and the first bar after it "
                        "closes at %s. Run orb again after %s."
                        % (clock_label(cutoff), or_minutes, clock_label(range_end), clock_label(first_close),
                           clock_label(first_close)))
    if until is not None and cutoff.time() > until:
        raise ScanError("It is %s IST, after %s, your last time for new entries (no_entries_after): an "
                        "opening-range breakout found now is expired. Run orb tomorrow after %s, or replay "
                        "today with --at 10:00." % (clock_label(cutoff), until.strftime("%H:%M"),
                                                      clock_label(first_close)))
    return day, cutoff


def _stage1_breakout_pct(bars, n_range):
    top = max(b["c"] for b in bars[:n_range])
    best = max(b["c"] for b in bars[n_range:])
    return (best / top - 1.0) if top > 0 else 0.0


def scan_orb(stage1, symbols, day, cutoff, or_minutes, min_price=0.0, min_volume=0, confirm=None,
             max_confirm=None):
    """stage1 = {SYM: series} with closes (spark or v8). confirm(sym) -> series with highs/lows/volumes.
    Never uses snapshot regularMarketVolume to pass or rank an as-of cutoff when per-bar volume is absent;
    marks liquidity unknown until Stage 2 chart data confirms completed-bar volume through cutoff."""
    n_range = or_minutes // BAR_MIN
    counts = {"requested": len(symbols), "fetched": 0, "unusable": 0, "illiquid": 0, "scanned": 0,
              "candidates": 0, "confirmed": 0, "unconfirmed": 0}
    hits, failed, cands = [], {}, []
    for sym in symbols:
        s = stage1.get(sym)
        if not s:
            continue
        counts["fetched"] += 1
        bars = session_bars(s, day, cutoff)
        if not usable(bars, day, cutoff, n_range):
            counts["unusable"] += 1
            continue
        if bars[-1]["c"] < min_price:
            counts["illiquid"] += 1
            continue
        has_bar_vol = s.get("v") is not None
        vol1 = sum(b["v"] for b in bars) if has_bar_vol else None
        if vol1 is not None:
            if vol1 < min_volume:
                counts["illiquid"] += 1
                continue
        elif min_volume > 0 and confirm is None:
            # Spark-only series without Stage 2 chart cannot verify cutoff volume without snapshot look-ahead.
            counts["illiquid"] += 1
            continue
        counts["scanned"] += 1
        if orb_candidate(bars, n_range):
            rank_key = (1, bars[-1]["c"] * vol1, _stage1_breakout_pct(bars, n_range)) if vol1 is not None \
                else (0, _stage1_breakout_pct(bars, n_range), 0.0)
            cands.append((sym, bars, vol1, rank_key))
    counts["candidates"] = len(cands)
    if confirm is not None and max_confirm and len(cands) > max_confirm:
        cands.sort(key=lambda x: (-x[3][0], -x[3][1], -x[3][2], x[0]))
    for sym, bars, vol1, _ in cands:
        if confirm is not None and max_confirm and counts["confirmed"] >= max_confirm:
            counts["unconfirmed"] += 1
            continue
        full = bars
        vol_at_cutoff = vol1
        if confirm is not None:
            try:
                s2 = confirm(sym)
            except ScanError as e:
                failed[sym] = str(e)
                continue
            full = session_bars(s2, day, cutoff)
            if not usable(full, day, cutoff, n_range):
                failed[sym] = "the v8 chart has a missing bar"
                continue
            vol_at_cutoff = sum(b["v"] for b in full) if s2.get("v") is not None else None
            if min_volume > 0 and (vol_at_cutoff is None or vol_at_cutoff < min_volume):
                counts["illiquid"] += 1
                if vol1 is None:
                    counts["scanned"] = max(0, counts["scanned"] - 1)
                continue
        counts["confirmed"] += 1
        h = orb_hit(full, n_range)
        if h:
            if vol_at_cutoff is not None:
                h["volume"] = int(vol_at_cutoff)
            hits.append(dict({"symbol": sym, "setups": ["orb"]}, **h))
    hits.sort(key=lambda x: (x["_t"], x["symbol"]))
    for h in hits:
        del h["_t"]
    counts["hits"] = len(hits)
    return hits, counts, failed


# ---------------------------------------------------------------- fetching

def progress(a, msg):
    if not getattr(a, "json", False) and not getattr(a, "quiet", False):
        print(msg, file=sys.stderr)


def fetch_spark(symbols, rng, interval, pause, a=None):
    """Batches of 20. -> ({SYM: series}, {SYM: error})."""
    data, failed = {}, {}
    batches = [symbols[i:i + SPARK_MAX] for i in range(0, len(symbols), SPARK_MAX)]
    for k, batch in enumerate(batches):
        if k and pause:
            SLEEP(pause)
        wanted = {to_yahoo(s).upper(): normalize_symbol(s) for s in batch}
        try:
            got = parse_spark(yahoo_get(spark_path(batch, rng, interval)), wanted)
        except (ScanError, ValueError) as e:
            for s in batch:
                failed[normalize_symbol(s)] = str(e)
            continue
        for s in batch:
            ns = normalize_symbol(s)
            if ns in got:
                data[ns] = got[ns]
            else:
                failed[ns] = "no data from Yahoo"
        if a is not None and len(batches) > 25 and (k + 1) % 50 == 0:
            progress(a, "  spark %d of %d requests" % (k + 1, len(batches)))
    return data, failed


def read_symbols(a, offline_syms=None):
    if a.symbols:
        syms = [normalize_symbol(s) for s in re.split(r"[,\s]+", a.symbols) if s.strip()]
    elif a.watchlist:
        syms = symbols_from_file(a.watchlist)
    elif offline_syms is not None and not a.universe:
        syms = sorted(s for s in offline_syms if not s.startswith("^"))
    else:
        path = a.universe or DEFAULT_UNIVERSE
        if not os.path.exists(path):
            raise ScanError("no %s yet: run `scan.py universe` first, or pass --symbols" % path)
        syms = symbols_from_file(path)
    out = []
    for s in syms:
        if s and s not in out:
            out.append(s)
    if a.limit:
        out = out[:a.limit]
    if not out:
        raise ScanError("no symbols to scan")
    return out


def symbols_from_file(path):
    if not os.path.exists(path):
        raise ScanError("no file at %s" % path)
    with open(path, encoding="utf-8") as fh:
        text = fh.read()
    if text.lstrip().startswith(("{", "[")):
        try:
            doc = json.loads(text)
        except ValueError as e:
            raise ScanError("%s is not valid JSON: %s" % (path, e))
        items = doc.get("hits", []) if isinstance(doc, dict) else doc
        return [normalize_symbol(str(x.get("symbol") if isinstance(x, dict) else x)) for x in items if x]
    out = []
    for ln in text.splitlines():
        ln = ln.strip()
        if ln and not ln.startswith("#"):
            out.append(normalize_symbol(ln.split("|")[0]))
    return out


def read_config(path):
    if not path or not os.path.exists(path):
        return {}
    try:
        with open(path, encoding="utf-8") as fh:
            cfg = json.load(fh)
    except ValueError as e:
        raise ScanError("%s is not valid JSON: %s" % (path, e))
    return cfg if isinstance(cfg, dict) else {}


def write_json(path, doc):
    d = os.path.dirname(path)
    if d:
        os.makedirs(d, exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(doc, fh, indent=2)
        fh.write("\n")


def money(x):
    return "\u20b9{:,.2f}".format(x)


# ---------------------------------------------------------------- commands

def cmd_universe(a):
    t0 = time.time()
    fname, url = NSE_UNIVERSE_URLS[a.index]
    if a.offline:
        p = a.offline if os.path.isfile(a.offline) else os.path.join(a.offline, fname)
        if not os.path.exists(p):
            raise ScanError("no %s at %s" % (fname, a.offline))
        with open(p, encoding="utf-8", errors="replace") as fh:
            csv_text = fh.read()
    else:
        try:
            csv_text = http_get(url, timeout=60)
        except urllib.error.HTTPError as e:
            raise ScanError("nsearchives.nseindia.com answered HTTP %d for %s" % (e.code, fname))
        except (urllib.error.URLError, OSError) as e:
            raise ScanError("could not reach nsearchives.nseindia.com: %s" % getattr(e, "reason", e))
    kept, counts = build_universe(csv_text)
    if not a.no_write:
        d = os.path.dirname(a.out)
        if d:
            os.makedirs(d, exist_ok=True)
        with open(a.out, "w", encoding="utf-8") as fh:
            for sym, name in kept:
                fh.write("%s|%s\n" % (sym, name))
    dropped = {k: v for k, v in counts.items() if k not in ("keep", "rows")}
    if a.json:
        print(json.dumps({"index": a.index, "source_file": fname, "count": len(kept),
                          "rows": counts.get("rows", 0), "dropped": dropped,
                          "out": None if a.no_write else a.out, "seconds": round(time.time() - t0, 1)}, indent=2))
    else:
        print("NSE %s list (%s): %s rows." % (a.index, fname, "{:,}".format(counts.get("rows", 0))))
        print("Kept %s NSE EQ-series stocks." % "{:,}".format(len(kept)))
        if dropped:
            print("Dropped: " + ", ".join("%s %s" % ("{:,}".format(v), k)
                                          for k, v in sorted(dropped.items(), key=lambda kv: -kv[1])) + ".")
        if not a.no_write:
            print("Wrote %s (one SYMBOL|Name a line)." % a.out)
    return 0 if kept else 1


def cmd_pulse(a):
    now = parse_now(a.now)
    syms = [s for s, _ in PULSE_INDICES]
    if a.offline:
        data, failed = load_offline(a.offline)
    else:
        data, failed = fetch_spark(syms, "5d", "1d", a.pause, a)
    rows, vix_val, regime = build_pulse(data, now_utc=now if (a.offline and a.now) else None)
    doc = {"created_by": "trader-scanner", "as_of": to_ist(now).strftime("%Y-%m-%d %H:%M IST"),
           "source": "yahoo", "indices": rows, "india_vix": vix_val, "vix_regime": regime}
    if a.json:
        print(json.dumps(doc, indent=2))
        return 0 if any(r["price"] is not None for r in rows) else 1
    print("NSE Market Pulse, %s (Yahoo, free, can lag):" % doc["as_of"])
    for r in rows:
        if r["price"] is None:
            print("  %-12s %-10s  no data" % (r["name"], r["symbol"]))
        else:
            chg = ("%+.2f%%" % r["change_pct"]) if r["change_pct"] is not None else "n/a"
            print("  %-12s %-10s  %10s  (%s vs prev close)" % (r["name"], r["symbol"], _p(r["price"]), chg))
    print("Volatility regime (India VIX): %s." % regime)
    return 0 if any(r["price"] is not None for r in rows) else 1


def cmd_daily(a):
    t0 = time.time()
    now = parse_now(a.now)
    cfg = read_config(getattr(a, "config", None))
    offline_syms = None
    if a.offline:
        data, failed = load_offline(a.offline)
        offline_syms = sorted(set(data) | set(failed))
    symbols = read_symbols(a, offline_syms)
    if not a.offline:
        progress(a, "Fetching NSE daily closes for %s symbols (%d spark requests)..."
                 % ("{:,}".format(len(symbols)), (len(symbols) + SPARK_MAX - 1) // SPARK_MAX))
        data, failed = fetch_spark(symbols, "3mo", "1d", a.pause, a)
    hits, counts, last_date = scan_daily(data, symbols, now, a.min_price, a.min_volume, cfg=cfg)
    nfailed = len(symbols) - counts["fetched"]
    as_of = ("%s close" % last_date.isoformat()) if last_date else None
    doc = {"created_by": "trader-scanner", "created_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"), "mode": "daily",
           "exchange": "NSE", "as_of": as_of, "universe": len(symbols), "scanned": counts["scanned"],
           "failed": nfailed, "source": "yahoo",
           "filters": {"min_price": a.min_price, "min_volume": a.min_volume}, "note": NOTE, "hits": hits}
    if a.offline:
        doc["offline"] = os.path.basename(a.offline.rstrip("/"))
    if not a.no_write:
        write_json(a.out, doc)
    if a.json:
        print(json.dumps(dict(doc, counts=counts, seconds=round(time.time() - t0, 1)), indent=2))
        return 0 if hits else 1
    local = to_ist(now)
    print("NSE daily scan, %s IST, closes through %s (Yahoo spark .NS, daily closes only)." % (
        local.strftime("%a %Y-%m-%d %H:%M"), last_date.isoformat() if last_date else "nothing"))
    print("Fetched %s of %s charts%s. %s passed the liquidity filter (\u20b9%s+ and %s+ shares)%s; "
          "%s scanned." % ("{:,}".format(counts["fetched"]), "{:,}".format(len(symbols)),
                           (" (%s failed or had no data)" % "{:,}".format(nfailed)) if nfailed else "",
                           "{:,}".format(counts["fetched"] - counts["illiquid"]), _n(a.min_price),
                           "{:,}".format(a.min_volume),
                           (", %d had under %d days" % (counts["short"], MIN_DAILY_BARS)) if counts["short"] else "",
                           "{:,}".format(counts["scanned"])))
    if hits:
        per = [(k, sum(1 for h in hits if k in h["setups"])) for k, _ in SETUPS]
        print("%d chart%s matched a setup: %s." % (len(hits), "" if len(hits) == 1 else "s",
                                                  ", ".join("%d %s" % (n, LABEL[k]) for k, n in per if n)))
        print("Most traded first (price x volume):")
    else:
        print("No setups.")
    for h in hits[:a.show]:
        print("  %-12s %11s  RSI %5.1f  %s" % (h["symbol"], money(h["price"]), h["rsi"],
                                               ", ".join(LABEL[t] for t in h["setups"])))
    if len(hits) > a.show:
        print("  ... and %d more in the watchlist (--show N for more)." % (len(hits) - a.show))
    if not a.no_write:
        print("Wrote %s (mode daily, %d hit%s)." % (a.out, len(hits), "" if len(hits) == 1 else "s"))
    print(NOTE + " Next: pick one chart, then /trader-news SYMBOL.")
    return 0 if hits else 1


def _n(x):
    x = float(x)
    return str(int(x)) if x == int(x) else "%.2f" % x


def cmd_orb(a):
    t0 = time.time()
    now = parse_now(a.now)
    at = parse_hhmm(a.at) if a.at else None
    cfg = read_config(a.config)
    until = parse_hhmm(a.until or cfg.get("no_entries_after") or "15:00", "--until")
    data = failed = None
    explicit_day = None
    offline_syms = None
    if a.offline:
        data, failed = load_offline(a.offline)
        offline_syms = sorted(set(data) | set(failed))
        if not a.now:
            days = [ts_to_ist(s["t"][-1]).date() for s in data.values() if s["t"]]
            if days:
                explicit_day = max(days)
                if at is None:
                    raise ScanError("offline replay: give --at HH:MM or --now \"YYYY-MM-DD HH:MM\"")
    day, cutoff = orb_window(now, at, a.or_minutes, until, explicit_day, cfg=cfg)
    symbols = read_symbols(a, offline_syms)
    confirm = None
    if not a.offline:
        today = to_ist(parse_now(None)).date()
        if (today - day).days > 6:
            raise ScanError("Yahoo's free 5-minute history is short: replay %s with --offline" % day.isoformat())
        rng = "1d" if day == today else "5d"
        progress(a, "Stage 1: NSE 5-minute closes for %s symbols (%d spark requests)..."
                 % ("{:,}".format(len(symbols)), (len(symbols) + SPARK_MAX - 1) // SPARK_MAX))
        data, failed = fetch_spark(symbols, rng, "%dm" % BAR_MIN, a.pause, a)
        done = []

        def confirm(sym):
            if a.pause:
                SLEEP(a.pause)
            done.append(sym)
            if len(done) % 50 == 0:
                progress(a, "  stage 2: %d v8 charts so far" % len(done))
            return parse_chart(yahoo_get(chart_path(sym, rng, "%dm" % BAR_MIN)), sym)
    hits, counts, failed2 = scan_orb(data, symbols, day, cutoff, a.or_minutes, a.min_price, a.min_volume, confirm,
                                     a.max_confirm)
    failed = dict(failed or {})
    failed.update(failed2)
    nfailed = len([s for s in symbols if s in failed])
    as_of = "%s %s IST" % (day.isoformat(), cutoff.strftime("%H:%M"))
    doc = {"created_by": "trader-scanner", "created_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"), "mode": "orb",
           "exchange": "NSE", "as_of": as_of, "universe": len(symbols), "scanned": counts["scanned"],
           "failed": nfailed, "unconfirmed": counts["unconfirmed"], "source": "yahoo",
           "or_minutes": a.or_minutes, "interval": "%dm" % BAR_MIN,
           "filters": {"min_price": a.min_price, "min_volume": a.min_volume}, "note": NOTE, "hits": hits}
    if a.offline:
        doc["offline"] = os.path.basename(a.offline.rstrip("/"))
    if not a.no_write:
        write_json(a.out, doc)
    if a.json:
        print(json.dumps(dict(doc, counts=counts, seconds=round(time.time() - t0, 1)), indent=2))
        return 0 if hits else 1
    print("NSE opening-range breakout scan, %s %s IST: %d-minute range (9:15 to %s), 5-minute bars, Yahoo."
          % (day_label(day), clock_label(cutoff), a.or_minutes, clock_label(slot(day, a.or_minutes // BAR_MIN))))
    print("Fetched %s of %s charts%s; %s usable%s; %s candidates, %s confirmed with real highs and lows."
          % ("{:,}".format(counts["fetched"]), "{:,}".format(len(symbols)),
             (" (%s failed or had no data)" % "{:,}".format(nfailed)) if nfailed else "",
             "{:,}".format(counts["scanned"]),
             (" (%s under the price / volume floor)" % "{:,}".format(counts["illiquid"])) if counts["illiquid"] else "",
             "{:,}".format(counts["candidates"]), "{:,}".format(counts["confirmed"])))
    if counts["unconfirmed"]:
        print("PARTIAL: %s more candidates were not checked (only the %s most traded are; --max-confirm 0 "
              "checks all)." % ("{:,}".format(counts["unconfirmed"]), "{:,}".format(a.max_confirm)))
    if hits:
        print("%d of %s charts closed above their opening-range high by %s:"
              % (len(hits), ("the %s checked" % "{:,}".format(counts["confirmed"])) if counts["unconfirmed"]
                 else "{:,}".format(counts["scanned"]), clock_label(cutoff)))
        for h in hits[:a.show]:
            print("  %8s  %-12s %11s  range %s to %s  %+.2f%% over" % (
                h["at"], h["symbol"], money(h["price"]), _p(h["or_low"]), _p(h["or_high"]), h["pct_over"]))
        if len(hits) > a.show:
            print("  ... and %d more in the watchlist (--show N for more)." % (len(hits) - a.show))
    else:
        print("No chart closed above its opening-range high by %s." % clock_label(cutoff))
    if not a.no_write:
        print("Wrote %s (mode orb, %d hit%s)." % (a.out, len(hits), "" if len(hits) == 1 else "s"))
    print(NOTE + " Next: pick one chart, then /trader-news SYMBOL and /trader-entry SYMBOL.")
    return 0 if hits else 1


def _p(x):
    return "{:,.2f}".format(x)


def main(argv=None):
    ap = argparse.ArgumentParser(description="NSE Chart Scanner (trader-scanner): pulse, daily setups and ORB.")
    sub = ap.add_subparsers(dest="cmd")

    p = sub.add_parser("universe", help="download NSE equity list -> trader/universe.txt")
    p.add_argument("--index", choices=("all", "nifty50", "nifty500"), default="all",
                   help="all (EQUITY_L.csv), nifty50 or nifty500")
    p.add_argument("--out", default=DEFAULT_UNIVERSE)
    p.add_argument("--offline", metavar="PATH", help="a CSV file or folder with EQUITY_L.csv / index CSV")
    p.add_argument("--no-write", action="store_true")
    p.add_argument("--pause", type=float, default=PAUSE)
    p.add_argument("--json", action="store_true")

    p = sub.add_parser("pulse", help="NSE Market Pulse: Nifty 50, Bank Nifty and India VIX regime")
    p.add_argument("--offline", metavar="PATH", help="fixture folder or file instead of the network")
    p.add_argument("--now", help='pretend it is this time ("2026-12-11 09:05" IST, or ...Z)')
    p.add_argument("--pause", type=float, default=PAUSE)
    p.add_argument("--quiet", action="store_true")
    p.add_argument("--json", action="store_true")

    def common(p, min_price, min_volume):
        g = p.add_mutually_exclusive_group()
        g.add_argument("--symbols", help="comma-separated NSE symbols instead of the universe")
        g.add_argument("--watchlist", metavar="FILE", help="a watchlist.json (hits) or a text file of symbols")
        p.add_argument("--universe", help="symbol list, one SYMBOL|Name a line (default %s)" % DEFAULT_UNIVERSE)
        p.add_argument("--limit", type=int, help="scan only the first N symbols")
        p.add_argument("--min-price", type=float, default=min_price)
        p.add_argument("--min-volume", type=int, default=min_volume)
        p.add_argument("--offline", metavar="PATH", help="fixture folder or file instead of the network")
        p.add_argument("--now", help='pretend it is this time ("2026-12-11 10:00" IST, or ...Z)')
        p.add_argument("--out", default="trader/watchlist.json")
        p.add_argument("--no-write", action="store_true")
        p.add_argument("--pause", type=float, default=PAUSE, help="seconds between requests (%.1f)" % PAUSE)
        p.add_argument("--show", type=int, default=50, help="hits to print (all are written)")
        p.add_argument("--quiet", action="store_true")
        p.add_argument("--json", action="store_true")

    p = sub.add_parser("daily", help="pre-market setups from daily closes")
    common(p, 20.0, 500000)
    p.add_argument("--config", default="trader/config.json")
    p = sub.add_parser("orb", help="opening-range breakouts so far today")
    common(p, 20.0, 0)
    p.add_argument("--or-minutes", type=int, default=15)
    p.add_argument("--max-confirm", type=int, default=MAX_CONFIRM,
                   help="v8 charts to fetch in stage 2, most traded first (%d; 0 = all)" % MAX_CONFIRM)
    p.add_argument("--at", help="cut the clock at this IST time, HH:MM")
    p.add_argument("--until", help="no new entries after HH:MM (default: config no_entries_after, 15:00)")
    p.add_argument("--config", default="trader/config.json")
    a = ap.parse_args(argv)
    if not a.cmd:
        ap.print_help()
        return 1
    try:
        return {"universe": cmd_universe, "pulse": cmd_pulse, "daily": cmd_daily, "orb": cmd_orb}[a.cmd](a)
    except ScanError as e:
        print("scan.py: %s" % e, file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("scan.py: stopped", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
