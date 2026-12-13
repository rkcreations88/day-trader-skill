#!/usr/bin/env python3
"""1-Week Real-Time Historical Replay Simulator for day-trader-skill (NSE India).
Standard library only (Python 3.8+).

Replays the last ~5 NSE trading sessions (09:00 to 15:30 IST per day) bar by bar
on a configurable simulated IST clock (1x wall-clock real-time, Nx accelerated,
or 0/instant batch), driving the actual production skill pipeline end-to-end
with strict zero look-ahead to surface cross-skill bugs and operational issues.

    python3 replay.py fetch --symbols RELIANCE,HDFCBANK,TCS,INFY,ICICIBANK
    python3 replay.py run --bundle trader/sim/bundle --speed 60 --mode interactive
    python3 replay.py run --bundle trader/sim/bundle --speed 0 --mode auto
    python3 replay.py report --run trader/sim/runs/<run-id>

Safety:
  - Hard paper-only lock: refuses to run unless config.json has "paper": true.
  - Always writes into an isolated run directory (default trader/sim/runs/<id>/trader/)
    and never mutates the user's live trader/ state or calls live Kite MCP tools.
  - Education and tooling, not financial advice.
"""

import argparse
import datetime
import gzip
import importlib.util
import io
import json
import math
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from contextlib import redirect_stderr, redirect_stdout

UA = "Mozilla/5.0 (compatible; day-trader-skill/2.0-nse; +https://github.com/rkcreations88/day-trader-skill)"
HOSTS = ("query2", "query1")
PAUSE = 0.5
BACKOFF = 5.0
EPOCH = datetime.datetime(1970, 1, 1)
IST_OFFSET = datetime.timedelta(hours=5, minutes=30)
OPEN_TIME = datetime.time(9, 15)
CLOSE_TIME = datetime.time(15, 30)
PREMARKET_TIME = datetime.time(9, 0)
PULSE_SYMBOLS = ("^NSEI", "^NSEBANK", "^INDIAVIX")
STEP_SECONDS = {"5m": 300, "1m": 60}
SESSION_SLOTS_5M = 75
NSE_SYMBOL_RE = re.compile(r"^[A-Z0-9][A-Z0-9&-]{0,19}$")

# Shared 2026-2027 NSE holiday list (matches trader-alerts/alerts.py)
NSE_HOLIDAYS = {
    "2026-01-15": "Municipal Corporation Election (Maharashtra)",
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
    "2026-11-10": "Diwali-Balipratipada",
    "2026-11-24": "Prakash Gurpurb Sri Guru Nanak Dev",
    "2026-12-25": "Christmas",
    "2027-01-26": "Republic Day",
    "2027-02-19": "Chhatrapati Shivaji Maharaj Jayanti",
    "2027-03-06": "Mahashivratri",
    "2027-03-22": "Holi",
    "2027-03-26": "Good Friday",
    "2027-04-14": "Dr. Baba Saheb Ambedkar Jayanti",
    "2027-04-15": "Shri Ram Navami",
    "2027-04-19": "Shri Mahavir Jayanti",
    "2027-05-01": "Maharashtra Day",
    "2027-05-18": "Bakri Id",
    "2027-06-16": "Muharram",
    "2027-08-15": "Independence Day",
    "2027-09-04": "Ganesh Chaturthi",
    "2027-10-02": "Mahatma Gandhi Jayanti",
    "2027-10-10": "Dussehra",
    "2027-10-29": "Diwali-Laxmi Pujan",
    "2027-11-14": "Gurunanak Jayanti",
    "2027-12-25": "Christmas",
}
SPECIAL_SESSIONS = {
    "2026-02-01": (datetime.time(9, 15), datetime.time(15, 30)),
}

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SKILL_FILES = {
    "scanner": ("trader-scanner", "scan.py"),
    "entry": ("trader-entry", "entry.py"),
    "exit": ("trader-exit", "exit.py"),
    "timemachine": ("trader-timemachine", "timemachine.py"),
    "budget": ("trader-budget", "size.py"),
    "risk": ("trader-risk", "check.py"),
    "broker": ("trader-broker", "ticket.py"),
    "alerts": ("trader-alerts", "alerts.py"),
}
_MODULE_CACHE = {}


class ReplayError(Exception):
    pass


# ---------------------------------------------------------------- time & symbols

def to_ist(utc):
    return utc.replace(tzinfo=None) + IST_OFFSET


def ist_to_utc(local):
    return local.replace(tzinfo=None) - IST_OFFSET


def utc_of(ts):
    return EPOCH + datetime.timedelta(seconds=int(ts))


def ts_of(utc):
    return int((utc.replace(tzinfo=None) - EPOCH).total_seconds())


def parse_now(text):
    if not text:
        return datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0, tzinfo=None)
    t = text.strip()
    if t.upper().endswith(" IST"):
        t = t[:-4].strip()
    t = t.replace("Z", "+00:00")
    try:
        dt = datetime.datetime.fromisoformat(t)
    except ValueError:
        raise ReplayError('--now wants an IST time like "2026-12-11 10:00" (or ...Z for UTC)')
    if dt.tzinfo is None:
        return ist_to_utc(dt)
    return (dt - dt.utcoffset()).replace(tzinfo=None)


def fmt_ist(utc):
    return to_ist(utc).strftime("%Y-%m-%d %H:%M")


def fmt_utc(utc):
    return utc.strftime("%Y-%m-%dT%H:%M:%SZ")


def is_trading_day(day):
    iso = day.isoformat()
    if iso in SPECIAL_SESSIONS:
        return True
    if day.weekday() >= 5 or iso in NSE_HOLIDAYS:
        return False
    return True


def normalize_symbol(sym):
    s = (sym or "").strip().upper()
    for pfx in ("NSE:", "BSE:", "NFO:", "BFO:"):
        if s.startswith(pfx):
            s = s[len(pfx):]
            break
    if s.endswith(".NS") or s.endswith(".BO"):
        s = s[:-3]
    return s


def to_yahoo(sym):
    ns = normalize_symbol(sym)
    return ns if ns.startswith("^") else (ns + ".NS")


def safe_fname(sym):
    return normalize_symbol(sym).replace("^", "IDX_")


# ---------------------------------------------------------------- IO & Yahoo fetch

_sleep = time.sleep
_urlopen = urllib.request.urlopen


def _read_json_maybe_gz(path):
    opener = gzip.open if path.endswith(".gz") else open
    with opener(path, "rt", encoding="utf-8") as fh:
        return json.load(fh)


def _write_json(path, doc, compress=False):
    d = os.path.dirname(path)
    if d:
        os.makedirs(d, exist_ok=True)
    if compress or path.endswith(".gz"):
        with gzip.open(path, "wt", encoding="utf-8") as fh:
            json.dump(doc, fh, separators=(",", ":"))
    else:
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(doc, fh, indent=2)
            fh.write("\n")


def _http_get(url, timeout=25):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
    with _urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", "replace")


def fetch_yahoo_chart(sym, rng, interval):
    ysym = to_yahoo(sym)
    path = "/v8/finance/chart/%s?range=%s&interval=%s" % (
        urllib.parse.quote(ysym, safe="."), rng, interval)
    last_err = None
    for idx, host in enumerate(HOSTS):
        if idx:
            _sleep(PAUSE)
        for attempt in (0, 1):
            url = "https://%s.finance.yahoo.com%s" % (host, path)
            try:
                text = _http_get(url)
                return json.loads(text)
            except urllib.error.HTTPError as exc:
                last_err = "HTTP %d" % exc.code
                try:
                    exc.close()
                except Exception:
                    pass
                if exc.code == 429 and attempt == 0:
                    _sleep(BACKOFF)
                    continue
                if exc.code == 429 or exc.code >= 500:
                    break
                raise ReplayError("Yahoo answered HTTP %d for %s (%s/%s)" % (exc.code, ysym, rng, interval))
            except (urllib.error.URLError, OSError, ValueError) as exc:
                last_err = str(getattr(exc, "reason", exc))
                break
    raise ReplayError("Yahoo fetch failed for %s (%s/%s): %s" % (ysym, rng, interval, last_err))


def _load_symbols_from_args(args):
    syms = []
    if getattr(args, "symbols", None):
        for tok in re.split(r"[,\s]+", args.symbols):
            if tok.strip():
                syms.append(normalize_symbol(tok))
    elif getattr(args, "watchlist", None):
        if not os.path.exists(args.watchlist):
            raise ReplayError("no watchlist at %s" % args.watchlist)
        with open(args.watchlist, encoding="utf-8") as fh:
            doc = json.load(fh)
        items = doc.get("hits", []) if isinstance(doc, dict) else doc
        for item in items:
            s = item.get("symbol") if isinstance(item, dict) else str(item)
            if s:
                syms.append(normalize_symbol(s))
    elif getattr(args, "universe", None):
        if not os.path.exists(args.universe):
            raise ReplayError("no universe file at %s" % args.universe)
        with open(args.universe, encoding="utf-8") as fh:
            for ln in fh:
                ln = ln.strip()
                if ln and not ln.startswith("#"):
                    syms.append(normalize_symbol(ln.split("|")[0]))
    out = []
    for s in syms:
        if s and not s.startswith("^") and s not in out:
            out.append(s)
    if getattr(args, "limit", None):
        out = out[:args.limit]
    if not out:
        raise ReplayError("provide --symbols RELIANCE,TCS,... or --watchlist PATH or --universe PATH")
    return out


# ---------------------------------------------------------------- chart normalization & quality

def parse_v8_bars(doc):
    """Yahoo v8 chart dict -> {meta, bars: [{t, o, h, l, c, v}], granularity}."""
    chart = doc.get("chart") if isinstance(doc, dict) else None
    res = (chart.get("result") or []) if isinstance(chart, dict) else []
    if not res:
        return {"meta": {}, "bars": [], "granularity": ""}
    r0 = res[0] or {}
    meta = dict(r0.get("meta") or {})
    stamps = r0.get("timestamp") or []
    q = ((r0.get("indicators") or {}).get("quote") or [{}])[0] or {}
    o_arr = q.get("open") or []
    h_arr = q.get("high") or []
    l_arr = q.get("low") or []
    c_arr = q.get("close") or []
    v_arr = q.get("volume") or []
    bars = []
    null_bars = 0
    for i, ts in enumerate(stamps):
        if ts is None:
            continue
        c_val = c_arr[i] if i < len(c_arr) else None
        if c_val is None:
            null_bars += 1
            continue
        c_f = float(c_val)
        o_val = o_arr[i] if i < len(o_arr) and o_arr[i] is not None else c_f
        h_val = h_arr[i] if i < len(h_arr) and h_arr[i] is not None else c_f
        l_val = l_arr[i] if i < len(l_arr) and l_arr[i] is not None else c_f
        v_val = v_arr[i] if i < len(v_arr) and v_arr[i] is not None else 0
        bars.append({
            "t": int(ts), "o": float(o_val), "h": float(h_val),
            "l": float(l_val), "c": c_f, "v": int(v_val),
        })
    bars.sort(key=lambda b: b["t"])
    return {
        "meta": meta,
        "bars": bars,
        "null_bars": null_bars,
        "granularity": str(meta.get("dataGranularity") or "").lower(),
    }


def _session_dates_from_5m(parsed, cutoff_date=None):
    by_day = {}
    for b in parsed["bars"]:
        ist = to_ist(utc_of(b["t"]))
        d = ist.date()
        if cutoff_date is not None and d > cutoff_date:
            continue
        if not is_trading_day(d):
            continue
        if OPEN_TIME <= ist.time() < CLOSE_TIME:
            by_day.setdefault(d, set()).add(ist.time())
    return by_day


def analyze_symbol_quality(parsed_5m, parsed_daily, replay_days):
    by_day = _session_dates_from_5m(parsed_5m)
    prior_full = 0
    first_replay = datetime.date.fromisoformat(replay_days[0]) if replay_days else None
    for d, slots in by_day.items():
        if first_replay and d < first_replay and len(slots) >= SESSION_SLOTS_5M - 6:
            prior_full += 1
    day_gaps = {}
    for iso in replay_days:
        d = datetime.date.fromisoformat(iso)
        got = len(by_day.get(d, set()))
        missing = max(0, SESSION_SLOTS_5M - got)
        if missing > 0:
            day_gaps[iso] = {"present": got, "missing": missing}
    daily_count = len(parsed_daily["bars"]) if parsed_daily else 0
    return {
        "prior_full_5m_sessions": prior_full,
        "daily_bars": daily_count,
        "null_5m_bars": parsed_5m.get("null_bars", 0),
        "replay_day_gaps": day_gaps,
    }


def _find_offline_file(folder, candidates):
    for name in candidates:
        p = os.path.join(folder, name)
        if os.path.isfile(p):
            return p
    return None


def build_bundle(symbols, out_dir, days=5, with_1m=False, pause=PAUSE, offline_dir=None, now_utc=None):
    """Fetch (or assemble from offline_dir) a self-contained 1-week historical bundle."""
    os.makedirs(out_dir, exist_ok=True)
    now_utc = now_utc or parse_now(None)
    cutoff_date = to_ist(now_utc).date()
    all_5m = {}
    all_daily = {}
    has_1m_syms = []
    errors = {}

    for idx, sym in enumerate(symbols):
        ns = normalize_symbol(sym)
        if offline_dir:
            p5 = _find_offline_file(offline_dir, [
                os.path.join("5m", "%s.json.gz" % ns), os.path.join("5m", "%s.json" % ns),
                "%s-60d5m.json.gz" % ns, "%s-60d5m.json" % ns,
                "%s.json.gz" % ns, "%s.json" % ns,
            ])
            if not p5:
                errors[ns] = "no offline 5m chart found in %s" % offline_dir
                continue
            doc5 = _read_json_maybe_gz(p5)
            pd = _find_offline_file(offline_dir, [
                os.path.join("daily", "%s.json.gz" % ns), os.path.join("daily", "%s.json" % ns),
                "%s-daily.json.gz" % ns, "%s-daily.json" % ns,
            ])
            doc_d = _read_json_maybe_gz(pd) if pd else None
            doc1 = None
            if with_1m:
                p1 = _find_offline_file(offline_dir, [
                    os.path.join("1m", "%s.json.gz" % ns), os.path.join("1m", "%s.json" % ns),
                    "%s-1m.json.gz" % ns, "%s-1m.json" % ns,
                ])
                doc1 = _read_json_maybe_gz(p1) if p1 else None
        else:
            if idx and pause:
                _sleep(pause)
            try:
                doc5 = fetch_yahoo_chart(ns, "60d", "5m")
            except ReplayError as exc:
                errors[ns] = str(exc)
                continue
            if pause:
                _sleep(pause)
            try:
                doc_d = fetch_yahoo_chart(ns, "3mo", "1d")
            except ReplayError as exc:
                doc_d = None
                errors[ns + ":daily"] = str(exc)
            doc1 = None
            if with_1m:
                if pause:
                    _sleep(pause)
                try:
                    doc1 = fetch_yahoo_chart(ns, "5d", "1m")
                except ReplayError as exc:
                    errors[ns + ":1m"] = str(exc)

        _write_json(os.path.join(out_dir, "5m", "%s.json.gz" % ns), doc5, compress=True)
        all_5m[ns] = parse_v8_bars(doc5)
        if doc_d is not None:
            _write_json(os.path.join(out_dir, "daily", "%s.json.gz" % ns), doc_d, compress=True)
            all_daily[ns] = parse_v8_bars(doc_d)
        if doc1 is not None:
            _write_json(os.path.join(out_dir, "1m", "%s.json.gz" % ns), doc1, compress=True)
            has_1m_syms.append(ns)

    # Pulse indices (^NSEI, ^NSEBANK, ^INDIAVIX)
    pulse_loaded = []
    for idx, psym in enumerate(PULSE_SYMBOLS):
        fn = safe_fname(psym)
        doc_p = None
        if offline_dir:
            pp = _find_offline_file(offline_dir, [
                os.path.join("pulse", "%s.json.gz" % fn), os.path.join("pulse", "%s.json" % fn),
                "%s.json.gz" % fn, "%s.json" % fn,
            ])
            if pp:
                doc_p = _read_json_maybe_gz(pp)
        else:
            if pause:
                _sleep(pause)
            try:
                doc_p = fetch_yahoo_chart(psym, "60d", "5m")
            except ReplayError as exc:
                errors[psym] = str(exc)
        if doc_p is not None:
            _write_json(os.path.join(out_dir, "pulse", "%s.json.gz" % fn), doc_p, compress=True)
            pulse_loaded.append(psym)

    if not all_5m:
        raise ReplayError("no 5m charts fetched for any symbol (%s)" % (errors or "empty"))

    # Determine the last `days` trading dates present across the bundle
    date_counts = {}
    for parsed in all_5m.values():
        for d, slots in _session_dates_from_5m(parsed, cutoff_date=cutoff_date).items():
            if len(slots) >= 4:  # at least opening range + 1 bar
                date_counts[d] = date_counts.get(d, 0) + 1
    sorted_days = sorted(date_counts.keys())
    replay_days = [d.isoformat() for d in sorted_days[-max(1, int(days)):]]

    quality = {}
    for ns, parsed in all_5m.items():
        quality[ns] = analyze_symbol_quality(parsed, all_daily.get(ns), replay_days)

    manifest = {
        "schema": "day-trader-replay-bundle/v1",
        "created_at": fmt_utc(now_utc),
        "symbols": sorted(all_5m.keys()),
        "pulse_symbols": pulse_loaded,
        "has_1m": sorted(has_1m_syms),
        "has_daily": sorted(all_daily.keys()),
        "days_requested": int(days),
        "sessions": replay_days,
        "quality": quality,
        "errors": errors,
    }
    _write_json(os.path.join(out_dir, "manifest.json"), manifest)
    return manifest


# ---------------------------------------------------------------- zero-look-ahead feed

def _build_v8_doc(symbol, gran, bars, prev_close, now_ts):
    """Build a strictly causal Yahoo v8 chart JSON from already-filtered bars."""
    ysym = to_yahoo(symbol)
    stamps = [b["t"] for b in bars]
    opens = [b["o"] for b in bars]
    highs = [b["h"] for b in bars]
    lows = [b["l"] for b in bars]
    closes = [b["c"] for b in bars]
    vols = [b["v"] for b in bars]
    if bars:
        last = bars[-1]
        last_day = to_ist(utc_of(last["t"])).date()
        day_bars = [b for b in bars if to_ist(utc_of(b["t"])).date() == last_day]
        reg_price = last["c"]
        day_high = max(b["h"] for b in day_bars)
        day_low = min(b["l"] for b in day_bars)
        day_vol = sum(b["v"] for b in day_bars)
        step = STEP_SECONDS.get(gran, 0)
        reg_time = min(now_ts, last["t"] + step) if step else min(now_ts, last["t"])
    else:
        reg_price = prev_close
        day_high = None
        day_low = None
        day_vol = 0
        reg_time = now_ts
    meta = {
        "currency": "INR",
        "symbol": ysym,
        "exchangeName": "NSI",
        "dataGranularity": gran,
        "regularMarketPrice": reg_price,
        "regularMarketDayHigh": day_high,
        "regularMarketDayLow": day_low,
        "regularMarketVolume": day_vol,
        "regularMarketTime": reg_time,
        "previousClose": prev_close,
        "chartPreviousClose": prev_close,
    }
    return {
        "chart": {
            "result": [{
                "meta": meta,
                "timestamp": stamps,
                "indicators": {"quote": [{
                    "open": opens, "high": highs, "low": lows, "close": closes, "volume": vols,
                }]},
            }],
            "error": None,
        }
    }


def _prior_session_close(bars, day, fallback=None):
    prior = [b["c"] for b in bars if to_ist(utc_of(b["t"])).date() < day]
    return prior[-1] if prior else fallback


class SnapshotFeed(object):
    """In-memory bundle store that materializes strictly causal --offline snapshots at time t."""

    def __init__(self, bundle_dir):
        mpath = os.path.join(bundle_dir, "manifest.json")
        if not os.path.isfile(mpath):
            raise ReplayError("no manifest.json in bundle %s (run replay.py fetch first)" % bundle_dir)
        self.bundle_dir = bundle_dir
        self.manifest = _read_json_maybe_gz(mpath)
        self.symbols = list(self.manifest.get("symbols") or [])
        self.bars_5m = {}
        self.bars_1m = {}
        self.bars_daily = {}
        self.pulse = {}
        self._by_day = {}   # (interval, sym) -> {date: [bars]}
        self._prev_close = {}  # (interval, sym) -> {date: prior_close}
        for ns in self.symbols:
            p5 = _find_offline_file(os.path.join(bundle_dir, "5m"), ["%s.json.gz" % ns, "%s.json" % ns])
            if p5:
                self.bars_5m[ns] = parse_v8_bars(_read_json_maybe_gz(p5))
                self._index_intraday("5m", ns, self.bars_5m[ns])
            p1 = _find_offline_file(os.path.join(bundle_dir, "1m"), ["%s.json.gz" % ns, "%s.json" % ns])
            if p1:
                self.bars_1m[ns] = parse_v8_bars(_read_json_maybe_gz(p1))
                self._index_intraday("1m", ns, self.bars_1m[ns])
            pd = _find_offline_file(os.path.join(bundle_dir, "daily"), ["%s.json.gz" % ns, "%s.json" % ns])
            if pd:
                self.bars_daily[ns] = parse_v8_bars(_read_json_maybe_gz(pd))
        for psym in self.manifest.get("pulse_symbols") or []:
            fn = safe_fname(psym)
            pp = _find_offline_file(os.path.join(bundle_dir, "pulse"), ["%s.json.gz" % fn, "%s.json" % fn])
            if pp:
                self.pulse[psym] = parse_v8_bars(_read_json_maybe_gz(pp))
                if self.pulse[psym]["granularity"] in STEP_SECONDS:
                    self._index_intraday(self.pulse[psym]["granularity"], psym, self.pulse[psym])

    def intraday_nifty_green(self, now_utc):
        """Causal intraday check at now_utc: is ^NSEI trading above today's 09:15 open?
        Returns (is_green_or_None, detail). Returns (None, ...) when intraday ^NSEI bars are unavailable."""
        parsed = self.pulse.get("^NSEI")
        if not parsed:
            return None, "no ^NSEI pulse in bundle"
        gran = parsed["granularity"]
        if gran not in STEP_SECONDS:
            return None, "^NSEI pulse is not intraday (%s)" % (gran or "unknown")
        step = STEP_SECONDS[gran]
        now_ts = ts_of(now_utc)
        today = to_ist(now_utc).date()
        day_all = (self._by_day.get((gran, "^NSEI")) or {}).get(today, ())
        closed = [b for b in day_all if b["t"] + step <= now_ts]
        if not closed:
            return None, "no closed ^NSEI bar yet at %s" % fmt_ist(now_utc)
        day_open = closed[0]["o"]
        last_c = closed[-1]["c"]
        pct = ((last_c / day_open) - 1.0) * 100.0 if day_open > 0 else 0.0
        return (last_c > day_open), "Nifty %.2f vs open %.2f (%+.2f%%)" % (last_c, day_open, pct)

    def _index_intraday(self, interval, sym, parsed):
        by_d = {}
        for b in parsed["bars"]:
            d = to_ist(utc_of(b["t"])).date()
            by_d.setdefault(d, []).append(b)
        prev_map = {}
        fallback = parsed["meta"].get("previousClose") or parsed["meta"].get("chartPreviousClose")
        last_c = fallback
        for d in sorted(by_d.keys()):
            prev_map[d] = last_c
            if by_d[d]:
                last_c = by_d[d][-1]["c"]
        self._by_day[(interval, sym)] = by_d
        self._prev_close[(interval, sym)] = prev_map

    def _causal_intraday(self, parsed, now_utc, interval):
        step = STEP_SECONDS[interval]
        now_ts = ts_of(now_utc)
        out = [b for b in parsed["bars"] if b["t"] + step <= now_ts]
        return out

    def _causal_daily(self, parsed, now_utc):
        now_ist = to_ist(now_utc)
        today = now_ist.date()
        today_done = now_ist.time() >= CLOSE_TIME
        out = []
        for b in parsed["bars"]:
            d = to_ist(utc_of(b["t"])).date()
            if d > today or (d == today and not today_done):
                continue
            out.append(b)
        return out

    def bar_at(self, sym, now_utc, interval="5m"):
        """Return the exact bar that just closed at now_utc (start = now_utc - step), or None."""
        step = STEP_SECONDS[interval]
        want_start = ts_of(now_utc) - step
        day = to_ist(utc_of(want_start)).date()
        for b in (self._by_day.get((interval, sym)) or {}).get(day, ()):
            if b["t"] == want_start:
                return b
        return None

    def sub_1m_bars(self, sym, start_utc, end_utc):
        """Return 1m bars closed within (start_utc, end_utc] when 1m data is available."""
        s_ts, e_ts = ts_of(start_utc), ts_of(end_utc)
        day = to_ist(start_utc).date()
        return [b for b in (self._by_day.get(("1m", sym)) or {}).get(day, ())
                if b["t"] >= s_ts and b["t"] + 60 <= e_ts]

    def materialize_premarket(self, now_utc, feed_dir):
        """Materialize causal daily charts + pulse snapshot at pre-market timestamp."""
        now_ts = ts_of(now_utc)
        today = to_ist(now_utc).date()
        daily_dir = os.path.join(feed_dir, "daily")
        pulse_dir = os.path.join(feed_dir, "pulse")
        os.makedirs(daily_dir, exist_ok=True)
        os.makedirs(pulse_dir, exist_ok=True)

        daily_written = []
        for ns, parsed in self.bars_daily.items():
            bars = self._causal_daily(parsed, now_utc)
            if not bars:
                continue
            prev = bars[-2]["c"] if len(bars) >= 2 else (parsed["meta"].get("chartPreviousClose") or bars[-1]["c"])
            doc = _build_v8_doc(ns, "1d", bars, prev, now_ts)
            p = os.path.join(daily_dir, "%s.json" % ns)
            _write_json(p, doc)
            daily_written.append(p)

        pulse_bundle = {}
        for psym, parsed in self.pulse.items():
            gran = parsed["granularity"] or "5m"
            if gran in STEP_SECONDS:
                bars = self._causal_intraday(parsed, now_utc, gran)
            else:
                bars = self._causal_daily(parsed, now_utc)
            if not bars:
                continue
            prev = _prior_session_close(bars, today, parsed["meta"].get("chartPreviousClose"))
            pulse_bundle[psym] = _build_v8_doc(psym, gran, bars, prev, now_ts)
        pulse_path = os.path.join(pulse_dir, "pulse.json")
        if pulse_bundle:
            _write_json(pulse_path, pulse_bundle)
        return {"daily_dir": daily_dir, "daily_count": len(daily_written),
                "pulse_path": pulse_path if pulse_bundle else None}

    def materialize_tick(self, now_utc, feed_dir, interval="5m", symbols=None):
        """Materialize strictly causal current-session intraday charts and alert quotes at now_utc."""
        now_ts = ts_of(now_utc)
        today = to_ist(now_utc).date()
        syms = symbols or self.symbols
        intra_dir = os.path.join(feed_dir, "intraday")
        tm_dir = os.path.join(feed_dir, "tm5m")
        alerts_dir = os.path.join(feed_dir, "alerts")
        for d in (intra_dir, tm_dir, alerts_dir):
            os.makedirs(d, exist_ok=True)

        written = []
        step = STEP_SECONDS[interval]
        for ns in syms:
            src_i = self.bars_1m.get(ns) if interval == "1m" else self.bars_5m.get(ns)
            if src_i:
                day_all = (self._by_day.get((interval, ns)) or {}).get(today, ())
                today_bars = [b for b in day_all if b["t"] + step <= now_ts]
                previ = (self._prev_close.get((interval, ns)) or {}).get(
                    today,
                    src_i["meta"].get("previousClose") or src_i["meta"].get("chartPreviousClose"),
                )
                doci = _build_v8_doc(ns, interval, today_bars, previ, now_ts)
                p_in = os.path.join(intra_dir, "%s.json" % ns)
                _write_json(p_in, doci)
                written.append((p_in, interval))
                p_al = os.path.join(alerts_dir, "yahoo-%s.json" % ns)
                _write_json(p_al, doci)
                written.append((p_al, interval))
        return {"intraday_dir": intra_dir, "tm_dir": tm_dir, "alerts_dir": alerts_dir, "written": written}

    def materialize_tm5m(self, sym, now_utc, tm_dir):
        """Lazily materialize the full causal 60d 5m history for one symbol (for timemachine / ATR)."""
        ns = normalize_symbol(sym)
        src_5m = self.bars_5m.get(ns)
        if not src_5m:
            return None
        os.makedirs(tm_dir, exist_ok=True)
        now_ts = ts_of(now_utc)
        today = to_ist(now_utc).date()
        c5 = self._causal_intraday(src_5m, now_utc, "5m")
        prev5 = _prior_session_close(
            c5, today,
            src_5m["meta"].get("previousClose") or src_5m["meta"].get("chartPreviousClose"),
        )
        doc5 = _build_v8_doc(ns, "5m", c5, prev5, now_ts)
        p_tm = os.path.join(tm_dir, "%s-60d5m.json" % ns)
        _write_json(p_tm, doc5)
        return p_tm

    def verify_no_lookahead(self, written, now_utc):
        """Assert that no emitted snapshot file contains a bar closing after now_utc or future meta time."""
        now_ts = ts_of(now_utc)
        violations = []
        for path, gran in written:
            doc = _read_json_maybe_gz(path)
            r0 = ((doc.get("chart") or {}).get("result") or [{}])[0]
            meta = r0.get("meta") or {}
            rmt = meta.get("regularMarketTime")
            if isinstance(rmt, (int, float)) and int(rmt) > now_ts:
                violations.append("%s: meta.regularMarketTime %d > now %d" % (os.path.basename(path), int(rmt), now_ts))
            step = STEP_SECONDS.get(gran, 0)
            stamps = r0.get("timestamp") or []
            if stamps:
                max_end = max(int(t) for t in stamps if t is not None) + step
                if max_end > now_ts:
                    violations.append("%s: bar end %d > now %d" % (os.path.basename(path), max_end, now_ts))
        return violations


# ---------------------------------------------------------------- skill loader & runner

def load_skill(key):
    if key in _MODULE_CACHE:
        return _MODULE_CACHE[key]
    folder, fname = SKILL_FILES[key]
    path = os.path.join(REPO_ROOT, folder, fname)
    if not os.path.isfile(path):
        raise ReplayError("missing skill script %s" % path)
    mod_name = "replay_skill_" + key
    spec = importlib.util.spec_from_file_location(mod_name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    _MODULE_CACHE[key] = mod
    return mod


def call_skill(key, argv):
    """Invoke a real skill's main(argv) in-process, returning (rc, stdout, stderr, exc_text, repro_cmd)."""
    folder, fname = SKILL_FILES[key]
    repro = "python3 %s/%s %s" % (folder, fname, " ".join(_sh_quote(x) for x in argv))
    mod = load_skill(key)
    out, err = io.StringIO(), io.StringIO()
    exc_text = None
    rc = 1
    try:
        with redirect_stdout(out), redirect_stderr(err):
            rc = mod.main(argv)
    except SystemExit as exc:
        rc = exc.code if isinstance(exc.code, int) else 1
    except Exception as exc:
        exc_text = "%s: %s" % (type(exc).__name__, exc)
        rc = 2
    return rc, out.getvalue(), err.getvalue(), exc_text, repro


def _sh_quote(s):
    s = str(s)
    if not s or any(ch in s for ch in " \t\"'$&;|<>()"):
        return '"%s"' % s.replace('"', '\\"')
    return s


# ---------------------------------------------------------------- issue auditor

SEVERITY_ORDER = {"CRITICAL": 0, "HIGH": 1, "WARN": 2, "INFO": 3}


class IssueAuditor(object):
    def __init__(self, events_path):
        self.issues = []
        self.events_path = events_path
        d = os.path.dirname(events_path)
        if d:
            os.makedirs(d, exist_ok=True)
        # Truncate events file for this run
        with open(events_path, "w", encoding="utf-8"):
            pass

    def log_event(self, at_ist, kind, skill="", symbol="", summary="", data=None):
        rec = {
            "at_ist": at_ist, "kind": kind, "skill": skill,
            "symbol": symbol, "summary": summary,
        }
        if data is not None:
            rec["data"] = data
        with open(self.events_path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, separators=(",", ":")) + "\n")

    def add_issue(self, severity, category, at_ist, skill, title, detail, symbol="", repro_cmd=""):
        idx = len(self.issues) + 1
        item = {
            "id": "ISS-%03d" % idx,
            "severity": severity,
            "category": category,
            "at_ist": at_ist,
            "skill": skill,
            "symbol": symbol,
            "title": title,
            "detail": detail,
            "repro_cmd": repro_cmd,
        }
        self.issues.append(item)
        self.log_event(at_ist, "issue", skill=skill, symbol=symbol,
                       summary="[%s/%s] %s" % (severity, category, title), data={"id": item["id"]})
        return item

    def counts(self):
        out = {"CRITICAL": 0, "HIGH": 0, "WARN": 0, "INFO": 0}
        for it in self.issues:
            out[it["severity"]] = out.get(it["severity"], 0) + 1
        return out


# ---------------------------------------------------------------- pacing & interactive prompt

def _pace_sleep(interval_sec, speed, sleep_fn):
    if speed and speed > 0:
        delay = float(interval_sec) / float(speed)
        if delay > 0:
            sleep_fn(delay)


def _prompt_interactive(prompt_text, input_fn=None):
    fn = input_fn or input
    try:
        ans = fn(prompt_text)
    except EOFError:
        return "q"
    return (ans or "").strip().lower()


# ---------------------------------------------------------------- simulation engine

def _load_or_init_config(config_path, out_config_path):
    default_cfg = os.path.join(REPO_ROOT, "trader-budget", "config.example.json")
    src = config_path or default_cfg
    if not os.path.isfile(src):
        raise ReplayError("config file not found: %s" % src)
    with open(src, encoding="utf-8") as fh:
        cfg = json.load(fh)
    if not isinstance(cfg, dict):
        raise ReplayError("config must be a JSON object: %s" % src)
    # Hard safety invariant: replay is strictly paper-only.
    if cfg.get("paper") is not True:
        raise ReplayError(
            'Refusing to run replay: config has "paper": %r. Historical replay is strictly paper-only '
            '("paper": true) and must never target a live broker account.' % (cfg.get("paper"),)
        )
    _write_json(out_config_path, cfg)
    return cfg


def _read_json_safe(path, default=None):
    if not path or not os.path.isfile(path):
        return default
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (ValueError, OSError):
        return default


def _open_positions(portfolio_path):
    pf = _read_json_safe(portfolio_path, {}) or {}
    out = {}
    for pos in pf.get("positions", []) or []:
        sym = normalize_symbol(str(pos.get("tradingsymbol") or pos.get("ticker") or pos.get("symbol") or ""))
        sh = int(round(float(pos.get("shares", 0) or 0)))
        if sym and sh > 0:
            out[sym] = sh
    return out


def _bar_exit_check(bar, stop, target, sub_1m=None):
    """Conservative intrabar stop/target check (stop before target).
    Returns (outcome, fill_price, note) where outcome is None|'stop'|'target'."""
    if sub_1m:
        for b1 in sub_1m:
            hit_s = b1["l"] <= stop
            hit_t = b1["h"] >= target
            if hit_s and hit_t:
                px = min(stop, b1["o"]) if b1["o"] < stop else stop
                return "stop", px, "1m bar touched both stop and target (conservative stop-first)"
            if hit_s:
                px = min(stop, b1["o"]) if b1["o"] < stop else stop
                gap = " (gap open below stop)" if b1["o"] < stop else ""
                return "stop", px, "1m intrabar stop hit" + gap
            if hit_t:
                px = max(target, b1["o"]) if b1["o"] > target else target
                return "target", px, "1m intrabar target hit"
        return None, None, ""
    if not bar:
        return None, None, ""
    hit_s = bar["l"] <= stop
    hit_t = bar["h"] >= target
    if hit_s and hit_t:
        px = min(stop, bar["o"]) if bar["o"] < stop else stop
        return "stop", px, "same bar touched both stop and target (conservative stop-first)"
    if hit_s:
        px = min(stop, bar["o"]) if bar["o"] < stop else stop
        gap = " (gap open below stop)" if bar["o"] < stop else ""
        return "stop", px, "intrabar stop hit" + gap
    if hit_t:
        px = max(target, bar["o"]) if bar["o"] > target else target
        return "target", px, "intrabar target hit"
    return None, None, ""


def _parse_hhmm(text, default_h, default_m):
    m = re.match(r"^\s*(\d{1,2}):(\d{2})\s*$", str(text or ""))
    if not m:
        return datetime.time(default_h, default_m)
    return datetime.time(int(m.group(1)), int(m.group(2)))


def _session_ticks(day, interval):
    step_min = 1 if interval == "1m" else 5
    t = datetime.datetime.combine(day, OPEN_TIME) + datetime.timedelta(minutes=step_min)
    end = datetime.datetime.combine(day, CLOSE_TIME)
    out = []
    while t <= end:
        out.append(ist_to_utc(t))
        t += datetime.timedelta(minutes=step_min)
    return out


def run_replay(bundle_dir, run_dir, config_path=None, days=None, dates=None, interval="5m",
               speed=0.0, mode="auto", or_minutes=15, stop_rule="or-mid", target_rule="2R",
               min_price=20.0, min_volume=0, skip_timemachine=False, tm_replays=1000,
               no_entries_after=None, max_trades_per_day=None, min_volume_x=None,
               min_stop_pct=None, min_net_rr=None, gate_timemachine=False,
               max_vix=None, min_nifty_pct=None, require_daily_hit=False,
               max_trigger_age=0, rank_by="turnover", require_nifty_green=False,
               breakeven_at=None, quiet=False, input_fn=None, sleep_fn=None):
    """Execute the end-to-end 1-week historical replay and return the summary dict."""
    if interval not in STEP_SECONDS:
        raise ReplayError("--interval must be 5m or 1m")
    if mode not in ("auto", "interactive"):
        raise ReplayError("--mode must be auto or interactive")
    if rank_by not in ("turnover", "pct-over", "alpha"):
        raise ReplayError("--rank-by must be turnover, pct-over, or alpha")
    sleep_fn = sleep_fn or _sleep

    feed = SnapshotFeed(bundle_dir)
    if interval == "1m" and not feed.bars_1m:
        raise ReplayError("bundle %s has no 1m charts: re-run fetch with --with-1m or use --interval 5m" % bundle_dir)

    all_sessions = list(feed.manifest.get("sessions") or [])
    if dates:
        want = [d.strip() for d in dates if d.strip()]
        sessions = [d for d in want if d in all_sessions]
        missing = [d for d in want if d not in all_sessions]
        if missing:
            raise ReplayError("requested date(s) not in bundle: %s (available: %s)"
                              % (", ".join(missing), ", ".join(all_sessions)))
    else:
        sessions = all_sessions[-int(days):] if days else all_sessions
    if not sessions:
        raise ReplayError("no trading sessions found in bundle %s" % bundle_dir)

    trader_dir = os.path.join(run_dir, "trader")
    state_dir = os.path.join(trader_dir, "state")
    feed_dir = os.path.join(run_dir, "feed")
    os.makedirs(state_dir, exist_ok=True)
    os.makedirs(feed_dir, exist_ok=True)

    cfg_path = os.path.join(trader_dir, "config.json")
    cfg = _load_or_init_config(config_path, cfg_path)
    if no_entries_after:
        cfg["no_entries_after"] = str(no_entries_after).strip()
    if max_trades_per_day is not None:
        cfg["max_trades_per_day"] = int(max_trades_per_day)
    if no_entries_after or max_trades_per_day is not None:
        _write_json(cfg_path, cfg)

    paths = {
        "config": cfg_path,
        "watchlist": os.path.join(trader_dir, "watchlist.json"),
        "entry": os.path.join(trader_dir, "entry.json"),
        "plan": os.path.join(trader_dir, "plan.json"),
        "timemachine": os.path.join(trader_dir, "timemachine.json"),
        "orders": os.path.join(trader_dir, "orders.json"),
        "prices": os.path.join(trader_dir, "prices.json"),
        "portfolio": os.path.join(trader_dir, "portfolio.json"),
        "alerts": os.path.join(trader_dir, "alerts.json"),
        "alerts_state": os.path.join(state_dir, "alerts.json"),
        "risk": os.path.join(state_dir, "risk.json"),
        "broker": os.path.join(state_dir, "broker.json"),
    }

    # Initialize clean isolated paper state so re-running into the same --out dir is deterministic
    for stale_key in ("watchlist", "entry", "plan", "timemachine", "orders",
                      "prices", "alerts", "alerts_state", "risk", "broker"):
        if os.path.isfile(paths[stale_key]):
            os.remove(paths[stale_key])
    init_budget = float(cfg.get("budget", 100000))
    _write_json(paths["portfolio"], {
        "exchange": cfg.get("exchange", "NSE"),
        "currency": "INR",
        "cash": init_budget,
        "charges_paid": 0.0,
        "positions": [],
    })

    auditor = IssueAuditor(os.path.join(run_dir, "events.jsonl"))

    # Data quality audit up front
    for ns, q in sorted((feed.manifest.get("quality") or {}).items()):
        if q.get("prior_full_5m_sessions", 0) < 20:
            auditor.add_issue(
                "WARN", "data_quality", sessions[0] + " 09:00", "trader-timemachine",
                "Fewer than 20 prior full 5m sessions for %s" % ns,
                "%s has only %d prior full 5m sessions; timemachine.py requires >=20." % (ns, q.get("prior_full_5m_sessions", 0)),
                symbol=ns,
            )
        if q.get("daily_bars", 0) < 30:
            auditor.add_issue(
                "WARN", "data_quality", sessions[0] + " 09:00", "trader-scanner",
                "Fewer than 30 daily bars for %s" % ns,
                "%s has %d daily bars; scan.py daily requires >=30." % (ns, q.get("daily_bars", 0)),
                symbol=ns,
            )
        for day_iso, ginfo in sorted((q.get("replay_day_gaps") or {}).items()):
            if day_iso in sessions:
                auditor.add_issue(
                    "INFO", "data_quality", day_iso + " 09:15", "trader-scanner",
                    "Yahoo 5m bar gap on %s for %s" % (day_iso, ns),
                    "%s is missing %d of %d regular-session 5m bars (%d present)." % (
                        ns, ginfo["missing"], SESSION_SLOTS_5M, ginfo["present"]),
                    symbol=ns,
                )

    flat_by_t = _parse_hhmm(cfg.get("flat_by"), 15, 15)
    no_after_t = _parse_hhmm(cfg.get("no_entries_after"), 15, 0)
    or_first_close = (datetime.datetime.combine(datetime.date(2026, 1, 1), OPEN_TIME)
                      + datetime.timedelta(minutes=or_minutes + (1 if interval == "1m" else 5))).time()
    max_trades_day = int(3 if cfg.get("max_trades_per_day") is None else cfg["max_trades_per_day"])
    min_rr = float(1.0 if cfg.get("min_reward_risk") is None else cfg["min_reward_risk"])

    metrics = {
        "sessions_replayed": 0,
        "ticks_processed": 0,
        "daily_hits": 0,
        "orb_triggers": 0,
        "risk_passed": 0,
        "risk_blocked": 0,
        "trades_entered": 0,
        "trades_exited": 0,
        "exits_by_reason": {"target": 0, "stop": 0, "breakeven": 0, "flat_by": 0, "eod_force": 0},
        "filtered_out": {},
        "trades": [],
        "day_summaries": [],
    }
    filters_applied = {
        "stop": stop_rule,
        "target": target_rule,
        "or_minutes": or_minutes,
        "no_entries_after": cfg.get("no_entries_after"),
        "max_trades_per_day": max_trades_day,
        "min_volume_x": min_volume_x,
        "min_stop_pct": min_stop_pct,
        "min_net_rr": min_net_rr,
        "gate_timemachine": bool(gate_timemachine),
        "max_vix": max_vix,
        "min_nifty_pct": min_nifty_pct,
        "require_daily_hit": bool(require_daily_hit),
        "max_trigger_age": int(max_trigger_age),
        "rank_by": rank_by,
        "require_nifty_green": bool(require_nifty_green),
        "breakeven_at": breakeven_at,
    }

    def _bump_filter(key):
        metrics["filtered_out"][key] = metrics["filtered_out"].get(key, 0) + 1
    cur_mode = mode
    aborted = False

    def _say(msg):
        if not quiet:
            print(msg)

    for day_iso in sessions:
        if aborted:
            break
        day = datetime.date.fromisoformat(day_iso)
        metrics["sessions_replayed"] += 1
        day_start_cash = float((_read_json_safe(paths["portfolio"], {}) or {}).get("cash", init_budget))
        day_start_charges = float((_read_json_safe(paths["portfolio"], {}) or {}).get("charges_paid", 0.0))

        # Check multi-day state hygiene before open
        prev_plan = _read_json_safe(paths["plan"])
        if prev_plan and prev_plan.get("date") and prev_plan.get("date") != day_iso:
            auditor.log_event(day_iso + " 09:00", "state_note", skill="replay",
                              summary="Prior-day plan.json (%s) on disk at new session open" % prev_plan.get("date"))

        # ---------------- 09:00 IST Pre-market: pulse + daily scan
        pre_utc = ist_to_utc(datetime.datetime.combine(day, PREMARKET_TIME))
        pre_str = fmt_ist(pre_utc)
        pre_snap = feed.materialize_premarket(pre_utc, feed_dir)
        _say("\n=== SESSION %s (%s) | mode=%s speed=%sx ===" % (
            day_iso, day.strftime("%A"), cur_mode, speed))

        day_pulse_blocked = False
        daily_hit_syms = set()
        if pre_snap["pulse_path"]:
            rc, out, err, exc, cmd = call_skill("scanner", [
                "pulse", "--offline", pre_snap["pulse_path"], "--now", pre_str, "--json",
            ])
            auditor.log_event(pre_str, "pulse", skill="trader-scanner", summary="rc=%d" % rc)
            if exc or rc not in (0, 1):
                auditor.add_issue("HIGH", "pipeline", pre_str, "trader-scanner",
                                  "scan.py pulse crashed", exc or err or out, repro_cmd=cmd)
            elif out.strip():
                try:
                    pdoc = json.loads(out)
                    vix_v = pdoc.get("india_vix")
                    if max_vix is not None and vix_v is not None and float(vix_v) > float(max_vix):
                        day_pulse_blocked = True
                        _bump_filter("pulse_vix")
                        _say("  [09:00 IST] Pulse filter: India VIX %.2f > %.2f (entries paused today)." % (
                            float(vix_v), float(max_vix)))
                    if min_nifty_pct is not None:
                        for row in pdoc.get("indices") or []:
                            if row.get("symbol") == "^NSEI" and row.get("change_pct") is not None:
                                if float(row["change_pct"]) < float(min_nifty_pct):
                                    day_pulse_blocked = True
                                    _bump_filter("pulse_nifty")
                                    _say("  [09:00 IST] Pulse filter: Nifty %+.2f%% < %+.2f%% (entries paused today)." % (
                                        float(row["change_pct"]), float(min_nifty_pct)))
                except ValueError:
                    pass

        if pre_snap["daily_count"] > 0:
            rc, out, err, exc, cmd = call_skill("scanner", [
                "daily", "--offline", pre_snap["daily_dir"], "--now", pre_str,
                "--min-price", str(min_price), "--min-volume", str(min_volume),
                "--out", paths["watchlist"], "--config", paths["config"], "--json",
            ])
            if exc or rc not in (0, 1):
                auditor.add_issue("HIGH", "pipeline", pre_str, "trader-scanner",
                                  "scan.py daily failed unexpectedly", exc or err or out, repro_cmd=cmd)
            else:
                try:
                    ddoc = json.loads(out) if out.strip() else {}
                    dhits_list = ddoc.get("hits") or []
                    for h in dhits_list:
                        s_h = normalize_symbol(h.get("symbol") or "")
                        if s_h:
                            daily_hit_syms.add(s_h)
                    dhits = len(dhits_list)
                    metrics["daily_hits"] += dhits
                    auditor.log_event(pre_str, "daily_scan", skill="trader-scanner",
                                      summary="%d daily setup hit(s)" % dhits)
                    _say("  [09:00 IST] Pre-market daily scan: %d hit(s)." % dhits)
                except ValueError:
                    auditor.add_issue("HIGH", "pipeline", pre_str, "trader-scanner",
                                      "scan.py daily returned invalid JSON", out[:300], repro_cmd=cmd)

        # ---------------- 09:15 IST Opening bell clock check
        open_utc = ist_to_utc(datetime.datetime.combine(day, OPEN_TIME))
        open_str = fmt_ist(open_utc)
        rc_clk, out_clk, err_clk, exc_clk, cmd_clk = call_skill("alerts", [
            "clock", "--now", open_str, "--json",
        ])
        if exc_clk or rc_clk != 0:
            auditor.add_issue("HIGH", "pipeline", open_str, "trader-alerts",
                              "alerts.py clock reported closed at 09:15 on a trading day",
                              exc_clk or err_clk or out_clk, repro_cmd=cmd_clk)

        # ---------------- Bar-by-bar intraday replay (09:20..15:30 IST for 5m)
        ticks = _session_ticks(day, interval)
        active_trade = None  # {symbol, entry_price, qty, stop, target, entered_at, order_idx}
        tried_today = set()
        day_trades_done = 0

        for tick_utc in ticks:
            if aborted:
                break
            metrics["ticks_processed"] += 1
            tick_ist = to_ist(tick_utc)
            tick_str = fmt_ist(tick_utc)
            snap = feed.materialize_tick(tick_utc, feed_dir, interval=interval)

            # Look-ahead guard
            violations = feed.verify_no_lookahead(snap["written"], tick_utc)
            if violations:
                auditor.add_issue("CRITICAL", "lookahead", tick_str, "replay",
                                  "Look-ahead violation in materialized feed",
                                  "; ".join(violations))

            # Refresh prices.json via alerts.py quote --write
            q_argv = ["quote"] + list(feed.symbols) + [
                "--offline", snap["alerts_dir"], "--now", tick_str,
                "--write", paths["prices"], "--json",
            ]
            rc_q, out_q, err_q, exc_q, cmd_q = call_skill("alerts", q_argv)
            if exc_q:
                auditor.add_issue("HIGH", "pipeline", tick_str, "trader-alerts",
                                  "alerts.py quote raised exception", exc_q, repro_cmd=cmd_q)

            # ---- A. Manage open position (alerts + intrabar oracle + flat_by)
            if active_trade is not None:
                sym = active_trade["symbol"]
                bar = feed.bar_at(sym, tick_utc, interval=interval)
                sub1 = (feed.sub_1m_bars(sym, tick_utc - datetime.timedelta(seconds=STEP_SECONDS[interval]), tick_utc)
                        if interval == "5m" else [])

                # Run real alerts.py check
                rings = []
                if os.path.isfile(paths["alerts"]):
                    rc_a, out_a, err_a, exc_a, cmd_a = call_skill("alerts", [
                        "check", "--rules", paths["alerts"], "--state", paths["alerts_state"],
                        "--prices-out", paths["prices"], "--offline", snap["alerts_dir"],
                        "--now", tick_str, "--json",
                    ])
                    if exc_a or rc_a not in (0, 1):
                        auditor.add_issue("HIGH", "pipeline", tick_str, "trader-alerts",
                                          "alerts.py check failed", exc_a or err_a or out_a,
                                          symbol=sym, repro_cmd=cmd_a)
                    else:
                        try:
                            adoc = json.loads(out_a) if out_a.strip() else {}
                            rings = adoc.get("rings") or []
                        except ValueError:
                            auditor.add_issue("HIGH", "pipeline", tick_str, "trader-alerts",
                                              "alerts.py check invalid JSON", out_a[:300],
                                              symbol=sym, repro_cmd=cmd_a)

                ring_ids = [r.get("id", "") for r in rings]
                stop_id = "%s-plan-stop" % sym.lower()
                tgt_id = "%s-plan-target" % sym.lower()
                flat_id = "%s-flat-by" % sym.lower()

                # Intrabar oracle check
                ib_outcome, ib_px, ib_note = _bar_exit_check(
                    bar, active_trade["stop"], active_trade["target"], sub_1m=sub1)

                # Compare intrabar oracle against close-only alerts.py
                if ib_outcome == "stop" and stop_id not in ring_ids:
                    close_px = bar["c"] if bar else None
                    auditor.add_issue(
                        "HIGH", "execution", tick_str, "trader-alerts",
                        "Intrabar stop breach missed by close-only alerts.py",
                        "%s wicked to low %.2f (<= stop %.2f), bar close %.2f; alerts.py only checks close. %s" % (
                            sym, bar["l"] if bar else 0.0, active_trade["stop"], close_px or 0.0, ib_note),
                        symbol=sym,
                    )
                if ib_outcome == "stop" and bar and bar["o"] < active_trade["stop"]:
                    auditor.add_issue(
                        "HIGH", "execution", tick_str, "trader-exit",
                        "Gap open below stop price (SL-limit non-fill / slippage risk)",
                        "%s opened at %.2f below stop %.2f (gap %.2f INR/share)." % (
                            sym, bar["o"], active_trade["stop"], active_trade["stop"] - bar["o"]),
                        symbol=sym,
                    )
                if bar and bar["l"] <= active_trade["stop"] and bar["h"] >= active_trade["target"] and not sub1:
                    auditor.add_issue(
                        "WARN", "execution", tick_str, "trader-timemachine",
                        "Ambiguous bar touched both stop and target on %s" % sym,
                        "Bar [%s] low=%.2f <= stop=%.2f AND high=%.2f >= target=%.2f; resolved stop-first." % (
                            tick_str, bar["l"], active_trade["stop"], bar["h"], active_trade["target"]),
                        symbol=sym,
                    )

                # Decide exit trigger & fill price
                exit_reason = None
                exit_px = None
                if ib_outcome in ("stop", "target"):
                    exit_reason = "breakeven" if (ib_outcome == "stop" and active_trade.get("at_breakeven")) else ib_outcome
                    exit_px = ib_px
                elif stop_id in ring_ids:
                    exit_reason = "breakeven" if active_trade.get("at_breakeven") else "stop"
                    exit_px = bar["c"] if bar else active_trade["stop"]
                elif tgt_id in ring_ids:
                    exit_reason = "target"
                    exit_px = bar["c"] if bar else active_trade["target"]
                elif tick_ist.time() >= flat_by_t:
                    if flat_id not in ring_ids and tick_ist.time() == flat_by_t:
                        auditor.add_issue(
                            "HIGH", "execution", tick_str, "trader-alerts",
                            "flat_by alert did not ring at %s IST" % flat_by_t.strftime("%H:%M"),
                            "Open MIS position in %s at %s IST but %s did not ring." % (sym, tick_str, flat_id),
                            symbol=sym,
                        )
                    exit_reason = "flat_by"
                    exit_px = bar["c"] if bar else active_trade["entry_price"]

                if exit_reason:
                    closed = _execute_paper_flatten(
                        sym, active_trade, exit_reason, exit_px, tick_str, paths, auditor,
                        cur_mode, input_fn=input_fn, say_fn=_say,
                    )
                    if closed == "quit":
                        aborted = True
                        break
                    elif closed == "auto":
                        cur_mode = "auto"
                        closed = _execute_paper_flatten(
                            sym, active_trade, exit_reason, exit_px, tick_str, paths, auditor,
                            "auto", input_fn=input_fn, say_fn=_say,
                        )
                    if isinstance(closed, dict):
                        metrics["trades_exited"] += 1
                        metrics["exits_by_reason"][exit_reason] = metrics["exits_by_reason"].get(exit_reason, 0) + 1
                        metrics["trades"].append(closed)
                        active_trade = None
                elif breakeven_at is not None and bar and not active_trade.get("at_breakeven"):
                    # Strictly causal: only ratchet stop AFTER this bar closes without stopping out,
                    # so the raised breakeven stop applies starting on the next bar.
                    init_risk = max(0.01, active_trade["entry_price"] - active_trade["initial_stop"])
                    if bar["h"] >= active_trade["entry_price"] + float(breakeven_at) * init_risk:
                        active_trade["stop"] = active_trade["entry_price"]
                        active_trade["at_breakeven"] = True
                        adoc = _read_json_safe(paths["alerts"], None)
                        if isinstance(adoc, dict) and isinstance(adoc.get("rules"), list):
                            changed = False
                            for r in adoc["rules"]:
                                if r.get("id") == stop_id:
                                    r["price"] = float(active_trade["entry_price"])
                                    r["note"] = "plan stop: breakeven ratchet"
                                    changed = True
                            if changed:
                                _write_json(paths["alerts"], adoc)
                        auditor.log_event(tick_str, "stop_ratchet", skill="replay", symbol=sym,
                                          summary="Raised stop to breakeven %.2f after reaching +%.2fR" % (
                                              active_trade["entry_price"], float(breakeven_at)))

            # ---- B. Look for new ORB entry while flat & inside entry window
            if (active_trade is None and not day_pulse_blocked and day_trades_done < max_trades_day
                    and or_first_close <= tick_ist.time() <= no_after_t):
                nifty_ok = True
                if require_nifty_green:
                    is_g, n_detail = feed.intraday_nifty_green(tick_utc)
                    if is_g is False:
                        nifty_ok = False
                        _bump_filter("nifty_red")
                        auditor.log_event(tick_str, "filtered_out", skill="trader-scanner",
                                          summary="Intraday Nifty red: " + n_detail)
                candidates = []
                if nifty_ok and interval == "5m":
                    rc_o, out_o, err_o, exc_o, cmd_o = call_skill("scanner", [
                        "orb", "--offline", snap["intraday_dir"], "--now", tick_str,
                        "--or-minutes", str(or_minutes), "--min-price", str(min_price),
                        "--min-volume", str(min_volume), "--out", paths["watchlist"],
                        "--config", paths["config"], "--json",
                    ])
                    if exc_o or rc_o not in (0, 1):
                        auditor.add_issue("HIGH", "pipeline", tick_str, "trader-scanner",
                                          "scan.py orb failed", exc_o or err_o or out_o, repro_cmd=cmd_o)
                    elif out_o.strip():
                        try:
                            odoc = json.loads(out_o)
                            hit_rows = [h for h in (odoc.get("hits") or [])
                                        if normalize_symbol(h.get("symbol") or "") not in tried_today]
                            if rank_by == "turnover":
                                hit_rows.sort(key=lambda h: (
                                    -(float(h.get("price") or 0.0) * float(h.get("volume") or 0.0)),
                                    -float(h.get("pct_over") or 0.0),
                                    normalize_symbol(h.get("symbol") or ""),
                                ))
                            elif rank_by == "pct-over":
                                hit_rows.sort(key=lambda h: (
                                    -float(h.get("pct_over") or 0.0),
                                    -(float(h.get("price") or 0.0) * float(h.get("volume") or 0.0)),
                                    normalize_symbol(h.get("symbol") or ""),
                                ))
                            for h in hit_rows:
                                s = normalize_symbol(h.get("symbol") or "")
                                if s and s not in candidates:
                                    candidates.append(s)
                        except ValueError:
                            auditor.add_issue("HIGH", "pipeline", tick_str, "trader-scanner",
                                              "scan.py orb invalid JSON", out_o[:300], repro_cmd=cmd_o)
                elif nifty_ok:
                    # 1m interval: probe each symbol directly with entry.py check
                    candidates = [s for s in feed.symbols if s not in tried_today]

                for cand in candidates:
                    if active_trade is not None or day_trades_done >= max_trades_day or aborted:
                        break
                    if require_daily_hit and cand not in daily_hit_syms:
                        tried_today.add(cand)
                        _bump_filter("no_daily_setup")
                        continue
                    entry_res = _evaluate_and_enter_candidate(
                        cand, tick_utc, tick_str, feed, snap, paths, cfg, auditor, metrics,
                        interval=interval, or_minutes=or_minutes, stop_rule=stop_rule,
                        target_rule=target_rule, min_rr=min_rr,
                        skip_timemachine=skip_timemachine, tm_replays=tm_replays,
                        min_volume_x=min_volume_x, min_stop_pct=min_stop_pct,
                        min_net_rr=min_net_rr, gate_timemachine=gate_timemachine,
                        max_trigger_age=max_trigger_age,
                        mode=cur_mode, input_fn=input_fn, say_fn=_say,
                    )
                    if entry_res == "quit":
                        aborted = True
                        break
                    if entry_res == "auto":
                        cur_mode = "auto"
                        entry_res = _evaluate_and_enter_candidate(
                            cand, tick_utc, tick_str, feed, snap, paths, cfg, auditor, metrics,
                            interval=interval, or_minutes=or_minutes, stop_rule=stop_rule,
                            target_rule=target_rule, min_rr=min_rr,
                            skip_timemachine=skip_timemachine, tm_replays=tm_replays,
                            min_volume_x=min_volume_x, min_stop_pct=min_stop_pct,
                            min_net_rr=min_net_rr, gate_timemachine=gate_timemachine,
                            max_trigger_age=max_trigger_age,
                            mode="auto", input_fn=input_fn, say_fn=_say,
                        )
                    if entry_res == "waiting":
                        continue
                    tried_today.add(cand)
                    if isinstance(entry_res, dict):
                        active_trade = entry_res
                        day_trades_done += 1

            _pace_sleep(STEP_SECONDS[interval], speed, sleep_fn)

        # ---------------- 15:30 IST EOD invariant checks
        eod_str = day_iso + " 15:30"
        still_open = _open_positions(paths["portfolio"])
        if still_open and str(cfg.get("product", "MIS")).upper() == "MIS":
            auditor.add_issue(
                "CRITICAL", "execution", eod_str, "trader-broker",
                "Open MIS position left past 15:15 IST flat_by / EOD",
                "Open MIS shares at EOD %s: %s (risk of broker ~15:20 auto-square-off penalty)." % (
                    day_iso, json.dumps(still_open)),
            )

        pf_end = _read_json_safe(paths["portfolio"], {}) or {}
        end_cash = float(pf_end.get("cash", day_start_cash))
        end_charges = float(pf_end.get("charges_paid", day_start_charges))
        day_pnl = round(end_cash - day_start_cash, 2)
        day_charges = round(end_charges - day_start_charges, 2)
        metrics["day_summaries"].append({
            "date": day_iso,
            "trades": day_trades_done,
            "net_pnl_inr": day_pnl,
            "charges_inr": day_charges,
            "end_cash_inr": round(end_cash, 2),
            "open_positions": still_open,
        })
        _say("  [15:30 IST] EOD %s: trades=%d, net P&L=%.2f INR (charges %.2f INR), cash=%.2f INR." % (
            day_iso, day_trades_done, day_pnl, day_charges, end_cash))

    # Persist final summary, issues, and markdown report
    pf_final = _read_json_safe(paths["portfolio"], {}) or {}
    final_cash = float(pf_final.get("cash", init_budget))
    total_charges = float(pf_final.get("charges_paid", 0.0))
    summary = {
        "schema": "day-trader-replay-run/v1",
        "bundle": os.path.abspath(bundle_dir),
        "run_dir": os.path.abspath(run_dir),
        "mode": mode,
        "interval": interval,
        "speed": speed,
        "filters": filters_applied,
        "sessions": sessions,
        "symbols": feed.symbols,
        "initial_cash_inr": round(init_budget, 2),
        "final_cash_inr": round(final_cash, 2),
        "net_pnl_inr": round(final_cash - init_budget, 2),
        "total_charges_inr": round(total_charges, 2),
        "aborted": aborted,
        "metrics": metrics,
        "issue_counts": auditor.counts(),
        "total_issues": len(auditor.issues),
    }
    _write_json(os.path.join(run_dir, "summary.json"), summary)
    _write_json(os.path.join(run_dir, "issues.json"), {
        "counts": auditor.counts(),
        "issues": auditor.issues,
    })
    report_md = format_report_md(summary, auditor.issues)
    with open(os.path.join(run_dir, "report.md"), "w", encoding="utf-8") as fh:
        fh.write(report_md)
    return summary


def _evaluate_and_enter_candidate(sym, tick_utc, tick_str, feed, snap, paths, cfg, auditor, metrics,
                                  interval, or_minutes, stop_rule, target_rule, min_rr,
                                  skip_timemachine, tm_replays, min_volume_x=None, min_stop_pct=None,
                                  min_net_rr=None, gate_timemachine=False, max_trigger_age=0,
                                  mode="auto", input_fn=None, say_fn=None):
    """Run entry -> exit -> timemachine -> budget -> risk -> paper broker -> alerts for one candidate."""
    say = say_fn or (lambda _m: None)

    def _bump(key):
        fo = metrics.setdefault("filtered_out", {})
        fo[key] = fo.get(key, 0) + 1

    # 1. trader-entry check --write
    entry_argv = [
        "check", sym, "--setup", "orb", "--or-minutes", str(or_minutes),
        "--interval", interval, "--offline", snap["intraday_dir"],
        "--now", tick_str, "--config", paths["config"],
        "--write", paths["entry"], "--json",
    ]
    if min_volume_x is not None:
        entry_argv.extend(["--min-volume-x", str(min_volume_x)])
    rc_e, out_e, err_e, exc_e, cmd_e = call_skill("entry", entry_argv)
    if exc_e or rc_e not in (0, 1):
        auditor.add_issue("HIGH", "pipeline", tick_str, "trader-entry",
                          "entry.py check crashed for %s" % sym, exc_e or err_e or out_e,
                          symbol=sym, repro_cmd=cmd_e)
        return "error"
    if rc_e != 0:
        return "waiting"
    try:
        edoc = json.loads(out_e)
    except ValueError:
        auditor.add_issue("HIGH", "pipeline", tick_str, "trader-entry",
                          "entry.py returned invalid JSON", out_e[:300], symbol=sym, repro_cmd=cmd_e)
        return "error"
    if edoc.get("status") != "triggered":
        return "waiting"

    trig = edoc.get("trigger") or {}
    # Reject stale triggers from earlier bars (e.g. broke out while another trade was open)
    age_min = int(edoc.get("minutes_since") or 0)
    if age_min > int(max_trigger_age):
        _bump("stale_trigger")
        auditor.log_event(tick_str, "stale_trigger_skipped", skill="trader-entry", symbol=sym,
                          summary="Skipped stale ORB trigger from %s (%d min ago)" % (
                              trig.get("close_time") or trig.get("time") or "?", age_min))
        return "stale"

    metrics["orb_triggers"] += 1
    if int(trig.get("volume") or 0) == 0:
        auditor.add_issue("WARN", "data_quality", tick_str, "trader-entry",
                          "Zero-volume ORB trigger bar on %s" % sym,
                          "Trigger bar at %s had volume 0 in Yahoo data." % tick_str,
                          symbol=sym, repro_cmd=cmd_e)

    # Materialize causal 60d 5m history lazily only on confirmed trigger (for ATR stop / timemachine)
    tm_path = None
    if stop_rule.startswith("atr") or (not skip_timemachine and interval == "5m"):
        tm_path = feed.materialize_tm5m(sym, tick_utc, snap["tm_dir"])
        if tm_path:
            tm_viol = feed.verify_no_lookahead([(tm_path, "5m")], tick_utc)
            if tm_viol:
                auditor.add_issue("CRITICAL", "lookahead", tick_str, "replay",
                                  "Look-ahead violation in 60d 5m pool", "; ".join(tm_viol), symbol=sym)

    # 2. trader-exit plan --write
    exit_argv = [
        "plan", "--from", paths["entry"], "--stop", stop_rule, "--target", target_rule,
        "--config", paths["config"], "--now", tick_str, "--write", paths["plan"], "--json",
    ]
    if min_volume_x is not None:
        exit_argv.extend(["--min-volume-x", str(min_volume_x)])
    if stop_rule.startswith("atr") and tm_path:
        exit_argv.extend(["--offline", tm_path])
    rc_x, out_x, err_x, exc_x, cmd_x = call_skill("exit", exit_argv)
    if exc_x or rc_x != 0:
        auditor.add_issue("HIGH", "pipeline", tick_str, "trader-exit",
                          "exit.py plan failed for triggered entry %s" % sym,
                          exc_x or err_x or out_x, symbol=sym, repro_cmd=cmd_x)
        return "error"
    plan = _read_json_safe(paths["plan"], {}) or {}

    if min_stop_pct is not None and plan.get("entry") and plan.get("stop"):
        stop_pct = (float(plan["entry"]) - float(plan["stop"])) / float(plan["entry"]) * 100.0
        if stop_pct < float(min_stop_pct):
            _bump("narrow_stop")
            auditor.log_event(tick_str, "filtered_out", skill="trader-exit", symbol=sym,
                              summary="Stop width %.2f%% < min_stop_pct %.2f%%" % (stop_pct, float(min_stop_pct)))
            return "filtered"

    # 3. trader-timemachine run --write (5m plans only, per timemachine contract)
    tm_verdict = "skipped"
    if not skip_timemachine:
        if interval != "5m":
            tm_verdict = "skipped (1m plan; timemachine uses 5m)"
            auditor.log_event(tick_str, "timemachine_skip", skill="trader-timemachine", symbol=sym,
                              summary=tm_verdict)
        else:
            rc_t, out_t, err_t, exc_t, cmd_t = call_skill("timemachine", [
                "run", "--plan", paths["plan"], "--config", paths["config"],
                "--until", str(cfg.get("flat_by") or "15:15"),
                "--replays", str(tm_replays), "--seed", "19",
                "--offline", snap["tm_dir"], "--now", tick_str,
                "--write", paths["timemachine"], "--json",
            ])
            if exc_t:
                auditor.add_issue("HIGH", "pipeline", tick_str, "trader-timemachine",
                                  "timemachine.py crashed on %s" % sym, exc_t, symbol=sym, repro_cmd=cmd_t)
            elif rc_t != 0:
                auditor.add_issue("WARN", "data_quality", tick_str, "trader-timemachine",
                                  "timemachine.py refused %s" % sym, (err_t or out_t).strip()[:300],
                                  symbol=sym, repro_cmd=cmd_t)
                if gate_timemachine:
                    _bump("timemachine_unavailable")
                    return "filtered"
            else:
                tdoc = _read_json_safe(paths["timemachine"], {}) or {}
                tm_verdict = tdoc.get("verdict") or "ok"
                avg_r = (tdoc.get("mc") or {}).get("avg_R")
                if gate_timemachine and (avg_r is None or float(avg_r) <= 0.0):
                    _bump("timemachine_negative")
                    auditor.log_event(tick_str, "filtered_out", skill="trader-timemachine", symbol=sym,
                                      summary="Time Machine avg_R=%s <= 0" % avg_r)
                    return "filtered"

    # 4. trader-budget size --write
    rc_b, out_b, err_b, exc_b, cmd_b = call_skill("budget", [
        "--plan", paths["plan"], "--config", paths["config"],
        "--prices", paths["prices"], "--portfolio", paths["portfolio"],
        "--now", tick_str, "--write", paths["orders"], "--json",
    ])
    if exc_b or rc_b != 0:
        auditor.add_issue("HIGH", "pipeline", tick_str, "trader-budget",
                          "size.py failed to size %s" % sym, exc_b or err_b or out_b,
                          symbol=sym, repro_cmd=cmd_b)
        return "error"
    odoc = _read_json_safe(paths["orders"], {}) or {}
    orders_list = odoc.get("orders") or []
    if not orders_list:
        auditor.add_issue("WARN", "charges", tick_str, "trader-budget",
                          "size.py produced 0 orders for %s" % sym,
                          "Plan entry=%.2f stop=%.2f target=%.2f yielded empty orders." % (
                              plan.get("entry", 0), plan.get("stop", 0), plan.get("target", 0)),
                          symbol=sym, repro_cmd=cmd_b)
        return "unsized"

    order0 = orders_list[0]
    sizing_json = {}
    try:
        sizing_json = (json.loads(out_b) or {}).get("sizing") or {}
    except ValueError:
        sizing_json = {}
    gross_rr = sizing_json.get("reward_risk")
    net_rr = sizing_json.get("net_reward_risk")
    if net_rr is None:
        net_rr = (order0.get("plan") or {}).get("net_reward_risk")
    rt_charges = float((order0.get("charges") or {}).get("total") or 0.0)
    if gross_rr is not None and net_rr is not None and gross_rr >= min_rr and net_rr < min_rr:
        auditor.add_issue(
            "WARN", "charges", tick_str, "trader-budget",
            "Indian charges pushed net R:R below min_reward_risk on %s" % sym,
            "gross R:R=%.2f >= %.2f, but net R:R after charges=%.2f (round-trip charges %.2f INR)." % (
                gross_rr, min_rr, net_rr, rt_charges),
            symbol=sym, repro_cmd=cmd_b,
        )
    if min_net_rr is not None and net_rr is not None and float(net_rr) < float(min_net_rr):
        _bump("low_net_rr")
        auditor.log_event(tick_str, "filtered_out", skill="trader-budget", symbol=sym,
                          summary="net R:R %.2f < min_net_rr %.2f" % (float(net_rr), float(min_net_rr)))
        return "filtered"

    # 5. trader-risk check
    rc_r, out_r, err_r, exc_r, cmd_r = call_skill("risk", [
        "--orders", paths["orders"], "--config", paths["config"],
        "--portfolio", paths["portfolio"], "--prices", paths["prices"],
        "--state", paths["broker"], "--now", tick_str, "--out", paths["risk"], "--json",
    ])
    if exc_r or rc_r not in (0, 1):
        auditor.add_issue("HIGH", "pipeline", tick_str, "trader-risk",
                          "check.py crashed for %s" % sym, exc_r or err_r or out_r,
                          symbol=sym, repro_cmd=cmd_r)
        return "error"
    rdoc = _read_json_safe(paths["risk"], {}) or {}
    verdicts = rdoc.get("results") or rdoc.get("orders") or []
    v0 = verdicts[0] if verdicts else {}
    if rc_r != 0 or v0.get("verdict") != "PASS":
        metrics["risk_blocked"] += 1
        reasons = v0.get("reasons") or v0.get("blocks") or [out_r.strip()[:200]]
        reason_str = "; ".join(str(x) for x in reasons)
        auditor.log_event(tick_str, "risk_block", skill="trader-risk", symbol=sym, summary=reason_str)
        if "stale" in reason_str.lower() or "older than" in reason_str.lower():
            auditor.add_issue("HIGH", "lookahead", tick_str, "trader-risk",
                              "Stale price quote blocked risk check on %s" % sym,
                              reason_str, symbol=sym, repro_cmd=cmd_r)
        say("  [%s IST] %s ORB @ %.2f BLOCKED by risk: %s" % (tick_str[11:], sym, plan.get("entry", 0), reason_str))
        return "blocked"

    metrics["risk_passed"] += 1

    # 6. trader-broker show -> (interactive or auto) approve -> result (paper fill)
    rc_s, out_s, err_s, exc_s, cmd_s = call_skill("broker", [
        "show", "--index", "1", "--orders", paths["orders"], "--config", paths["config"],
        "--risk", paths["risk"], "--state", paths["broker"], "--portfolio", paths["portfolio"],
        "--now", tick_str, "--json",
    ])
    if exc_s or rc_s != 0:
        auditor.add_issue("HIGH", "pipeline", tick_str, "trader-broker",
                          "ticket.py show rejected a risk-PASS order on %s" % sym,
                          exc_s or err_s or out_s, symbol=sym, repro_cmd=cmd_s)
        return "error"

    qty = int(round(float(order0.get("quantity") or 0)))
    cur_bar = feed.bar_at(sym, tick_utc, interval=interval)
    entry_px = float(cur_bar["c"]) if cur_bar else float(plan.get("entry"))
    stop_px = float(plan.get("stop"))
    target_px = float(plan.get("target"))

    say("  [%s IST] TRIGGER %s BUY %d @ %.2f | stop %.2f | target %.2f | TM: %s" % (
        tick_str[11:], sym, qty, entry_px, stop_px, target_px, tm_verdict))

    if mode == "interactive":
        ans = _prompt_interactive(
            "    [y] paper approve | [n] decline | [c] switch to auto | [q] quit > ",
            input_fn=input_fn,
        )
        if ans == "q":
            return "quit"
        if ans == "c":
            return "auto"
        if ans not in ("y", "yes"):
            call_skill("broker", [
                "decline", "--index", "1", "--reply", "no (interactive sim)",
                "--orders", paths["orders"], "--config", paths["config"],
                "--risk", paths["risk"], "--state", paths["broker"], "--now", tick_str,
            ])
            auditor.log_event(tick_str, "declined", skill="trader-broker", symbol=sym, summary="User declined in interactive mode")
            return "declined"

    rc_ap, out_ap, err_ap, exc_ap, cmd_ap = call_skill("broker", [
        "approve", "--index", "1", "--reply", "yes",
        "--orders", paths["orders"], "--config", paths["config"],
        "--risk", paths["risk"], "--state", paths["broker"],
        "--portfolio", paths["portfolio"], "--now", tick_str,
    ])
    if exc_ap or rc_ap != 0:
        auditor.add_issue("HIGH", "pipeline", tick_str, "trader-broker",
                          "ticket.py approve failed on %s" % sym, exc_ap or err_ap or out_ap,
                          symbol=sym, repro_cmd=cmd_ap)
        return "error"

    broker_id = "SIM-%s-%s" % (tick_str[:10].replace("-", ""), sym)
    rc_res, out_res, err_res, exc_res, cmd_res = call_skill("broker", [
        "result", "--index", "1", "--status", "placed", "--broker-id", broker_id,
        "--filled-qty", str(qty), "--filled-price", "%.2f" % entry_px,
        "--note", "replay-sim paper entry",
        "--orders", paths["orders"], "--config", paths["config"],
        "--risk", paths["risk"], "--state", paths["broker"],
        "--portfolio", paths["portfolio"], "--now", tick_str,
    ])
    if exc_res or rc_res != 0:
        auditor.add_issue("HIGH", "pipeline", tick_str, "trader-broker",
                          "ticket.py result failed to record paper fill on %s" % sym,
                          exc_res or err_res or out_res, symbol=sym, repro_cmd=cmd_res)
        return "error"

    # 7. trader-alerts add --from-plan
    rc_al, out_al, err_al, exc_al, cmd_al = call_skill("alerts", [
        "add", "--from-plan", "--plan", paths["plan"], "--config", paths["config"],
        "--rules", paths["alerts"], "--state", paths["alerts_state"],
    ])
    if exc_al or rc_al != 0:
        auditor.add_issue("HIGH", "pipeline", tick_str, "trader-alerts",
                          "alerts.py add --from-plan failed on %s" % sym,
                          exc_al or err_al or out_al, symbol=sym, repro_cmd=cmd_al)

    metrics["trades_entered"] += 1
    auditor.log_event(tick_str, "entry_filled", skill="trader-broker", symbol=sym,
                      summary="Paper BUY %d %s @ %.2f (stop %.2f, target %.2f)" % (qty, sym, entry_px, stop_px, target_px))
    return {
        "symbol": sym,
        "date": tick_str[:10],
        "entered_at": tick_str,
        "entry_price": entry_px,
        "qty": qty,
        "stop": stop_px,
        "initial_stop": stop_px,
        "at_breakeven": False,
        "target": target_px,
        "tm_verdict": tm_verdict,
    }


def _execute_paper_flatten(sym, trade, reason, exit_px, tick_str, paths, auditor,
                           mode, input_fn=None, say_fn=None):
    """Run ticket.py flatten -> check.py -> approve -> result to exit an open paper position."""
    say = say_fn or (lambda _m: None)
    say("  [%s IST] EXIT (%s) %s SELL %d @ %.2f (entered %.2f)" % (
        tick_str[11:], reason, sym, trade["qty"], exit_px, trade["entry_price"]))

    if mode == "interactive":
        ans = _prompt_interactive(
            "    [y] confirm paper flatten | [c] switch to auto | [q] quit > ",
            input_fn=input_fn,
        )
        if ans == "q":
            return "quit"
        if ans == "c":
            return "auto"

    # 1. ticket.py flatten -> orders.json
    rc_f, out_f, err_f, exc_f, cmd_f = call_skill("broker", [
        "flatten", "--symbol", sym, "--qty", str(trade["qty"]),
        "--orders", paths["orders"], "--portfolio", paths["portfolio"],
        "--plan", paths["plan"], "--config", paths["config"], "--now", tick_str,
    ])
    if exc_f or rc_f != 0:
        auditor.add_issue("HIGH", "pipeline", tick_str, "trader-broker",
                          "ticket.py flatten failed for %s" % sym, exc_f or err_f or out_f,
                          symbol=sym, repro_cmd=cmd_f)
        return None

    # 2. trader-risk check on flatten order
    rc_r, out_r, err_r, exc_r, cmd_r = call_skill("risk", [
        "--orders", paths["orders"], "--config", paths["config"],
        "--portfolio", paths["portfolio"], "--prices", paths["prices"],
        "--state", paths["broker"], "--now", tick_str, "--out", paths["risk"], "--json",
    ])
    if exc_r or rc_r != 0:
        auditor.add_issue("CRITICAL", "pipeline", tick_str, "trader-risk",
                          "Risk check blocked a protective flatten order on %s" % sym,
                          exc_r or err_r or out_r, symbol=sym, repro_cmd=cmd_r)
        return None

    # 3. approve + result (paper fill)
    rc_ap, out_ap, err_ap, exc_ap, cmd_ap = call_skill("broker", [
        "approve", "--index", "1", "--reply", "yes",
        "--orders", paths["orders"], "--config", paths["config"],
        "--risk", paths["risk"], "--state", paths["broker"],
        "--portfolio", paths["portfolio"], "--now", tick_str,
    ])
    if exc_ap or rc_ap != 0:
        auditor.add_issue("CRITICAL", "pipeline", tick_str, "trader-broker",
                          "ticket.py approve failed on flatten for %s" % sym,
                          exc_ap or err_ap or out_ap, symbol=sym, repro_cmd=cmd_ap)
        return None

    pf_before = _read_json_safe(paths["portfolio"], {}) or {}
    cash_before = float(pf_before.get("cash", 0.0))
    charges_before = float(pf_before.get("charges_paid", 0.0))

    broker_id = "SIM-FLAT-%s-%s" % (tick_str[:10].replace("-", ""), sym)
    rc_res, out_res, err_res, exc_res, cmd_res = call_skill("broker", [
        "result", "--index", "1", "--status", "placed", "--broker-id", broker_id,
        "--filled-qty", str(trade["qty"]), "--filled-price", "%.2f" % exit_px,
        "--note", "replay-sim paper exit (%s)" % reason,
        "--orders", paths["orders"], "--config", paths["config"],
        "--risk", paths["risk"], "--state", paths["broker"],
        "--portfolio", paths["portfolio"], "--now", tick_str,
    ])
    if exc_res or rc_res != 0:
        auditor.add_issue("CRITICAL", "pipeline", tick_str, "trader-broker",
                          "ticket.py result failed on flatten for %s" % sym,
                          exc_res or err_res or out_res, symbol=sym, repro_cmd=cmd_res)
        return None

    pf_after = _read_json_safe(paths["portfolio"], {}) or {}
    exit_charges = round(float(pf_after.get("charges_paid", charges_before)) - charges_before, 2)
    gross_pnl = round((exit_px - trade["entry_price"]) * trade["qty"], 2)
    risk_per_sh = max(0.01, trade["entry_price"] - trade.get("initial_stop", trade["stop"]))
    gross_r = round((exit_px - trade["entry_price"]) / risk_per_sh, 2)

    rec = dict(trade, exited_at=tick_str, exit_price=round(exit_px, 2), exit_reason=reason,
               gross_pnl_inr=gross_pnl, exit_charges_inr=exit_charges, gross_r=gross_r,
               cash_after_inr=round(float(pf_after.get("cash", cash_before)), 2))
    auditor.log_event(tick_str, "exit_filled", skill="trader-broker", symbol=sym,
                      summary="Paper SELL %d %s @ %.2f (%s, gross %.2f INR)" % (
                          trade["qty"], sym, exit_px, reason, gross_pnl))
    return rec


# ---------------------------------------------------------------- reporting

def format_report_md(summary, issues):
    m = summary["metrics"]
    ic = summary["issue_counts"]
    lines = [
        "# 1-Week Historical Replay Report",
        "",
        "- **Sessions replayed**: %s (%d)" % (", ".join(summary["sessions"]), m["sessions_replayed"]),
        "- **Symbols**: %s" % ", ".join(summary["symbols"]),
        "- **Interval / Mode / Speed**: `%s` / `%s` / `%sx`" % (
            summary["interval"], summary["mode"], summary["speed"]),
        "- **Paper Cash**: INR %.2f -> INR %.2f (net P&L: %+.2f INR, charges: %.2f INR)" % (
            summary["initial_cash_inr"], summary["final_cash_inr"],
            summary["net_pnl_inr"], summary["total_charges_inr"]),
        "- **Pipeline Totals**: %d ticks | %d daily hits | %d ORB triggers | %d risk PASS / %d BLOCK | %d entered / %d exited" % (
            m["ticks_processed"], m["daily_hits"], m["orb_triggers"],
            m["risk_passed"], m["risk_blocked"], m["trades_entered"], m["trades_exited"]),
        "- **Filtered Out**: %s" % (
            ", ".join("%s=%d" % (k, v) for k, v in sorted((m.get("filtered_out") or {}).items())) or "none"),
        "- **Issues Found**: %d total (CRITICAL: %d, HIGH: %d, WARN: %d, INFO: %d)" % (
            summary["total_issues"], ic.get("CRITICAL", 0), ic.get("HIGH", 0),
            ic.get("WARN", 0), ic.get("INFO", 0)),
        "",
        "## Daily Summary",
        "",
        "| Date | Trades | Net P&L (INR) | Charges (INR) | End Cash (INR) | Open EOD |",
        "| --- | ---: | ---: | ---: | ---: | --- |",
    ]
    for d in m.get("day_summaries") or []:
        open_str = ", ".join("%s:%d" % (k, v) for k, v in sorted((d.get("open_positions") or {}).items())) or "none"
        lines.append("| %s | %d | %+.2f | %.2f | %.2f | %s |" % (
            d["date"], d["trades"], d["net_pnl_inr"], d["charges_inr"], d["end_cash_inr"], open_str))
    lines.append("")
    lines.append("## Paper Trades")
    lines.append("")
    if m.get("trades"):
        lines.append("| Date | Symbol | Qty | Entry | Exit | Reason | Gross P&L (INR) | Gross R |")
        lines.append("| --- | --- | ---: | ---: | ---: | --- | ---: | ---: |")
        for t in m["trades"]:
            lines.append("| %s | %s | %d | %.2f (%s) | %.2f (%s) | %s | %+.2f | %+.2fR |" % (
                t["date"], t["symbol"], t["qty"], t["entry_price"], t["entered_at"][11:],
                t["exit_price"], t["exited_at"][11:], t["exit_reason"], t["gross_pnl_inr"], t["gross_r"]))
    else:
        lines.append("No completed paper trades in this run.")
    lines.append("")
    lines.append("## Issues & Diagnostic Findings")
    lines.append("")
    if not issues:
        lines.append("No issues detected.")
    else:
        ordered = sorted(issues, key=lambda it: (SEVERITY_ORDER.get(it["severity"], 9), it["at_ist"], it["id"]))
        for it in ordered:
            sym_tag = (" [%s]" % it["symbol"]) if it.get("symbol") else ""
            lines.append("- **%s [%s / %s]** `%s` (`%s`%s): %s" % (
                it["id"], it["severity"], it["category"], it["at_ist"], it["skill"], sym_tag, it["title"]))
            lines.append("  - %s" % it["detail"])
            if it.get("repro_cmd"):
                lines.append("  - Repro: `%s`" % it["repro_cmd"])
    lines.append("")
    lines.append("Paper-only historical replay for diagnostics. Education and tooling, not financial advice.")
    lines.append("")
    return "\n".join(lines)


# ---------------------------------------------------------------- CLI

def cmd_fetch(a):
    syms = _load_symbols_from_args(a)
    now_utc = parse_now(a.now)
    manifest = build_bundle(
        syms, a.out, days=a.days, with_1m=a.with_1m, pause=a.pause,
        offline_dir=a.offline, now_utc=now_utc,
    )
    if a.json:
        print(json.dumps(manifest, indent=2))
    else:
        print("Fetched 1-week replay bundle -> %s" % a.out)
        print("Symbols (%d): %s" % (len(manifest["symbols"]), ", ".join(manifest["symbols"])))
        print("Sessions (%d): %s" % (len(manifest["sessions"]), ", ".join(manifest["sessions"])))
        if manifest["has_1m"]:
            print("1m charts: %d symbol(s)" % len(manifest["has_1m"]))
        if manifest["pulse_symbols"]:
            print("Pulse indices: %s" % ", ".join(manifest["pulse_symbols"]))
        if manifest["errors"]:
            print("Warnings (%d): %s" % (len(manifest["errors"]), json.dumps(manifest["errors"])))
    return 0


def cmd_run(a):
    run_id = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    run_dir = a.out or os.path.join("trader", "sim", "runs", run_id)
    dates = [d.strip() for d in a.dates.split(",") if d.strip()] if a.dates else None
    summary = run_replay(
        bundle_dir=a.bundle,
        run_dir=run_dir,
        config_path=a.config,
        days=a.days,
        dates=dates,
        interval=a.interval,
        speed=a.speed,
        mode=a.mode,
        or_minutes=a.or_minutes,
        stop_rule=a.stop,
        target_rule=a.target,
        min_price=a.min_price,
        min_volume=a.min_volume,
        skip_timemachine=a.skip_timemachine,
        tm_replays=a.tm_replays,
        no_entries_after=a.no_entries_after,
        max_trades_per_day=a.max_trades_per_day,
        min_volume_x=a.min_volume_x,
        min_stop_pct=a.min_stop_pct,
        min_net_rr=a.min_net_rr,
        gate_timemachine=a.gate_timemachine,
        max_vix=a.max_vix,
        min_nifty_pct=a.min_nifty_pct,
        require_daily_hit=a.require_daily_hit,
        max_trigger_age=a.max_trigger_age,
        rank_by=a.rank_by,
        require_nifty_green=a.require_nifty_green,
        breakeven_at=a.breakeven_at,
        quiet=a.json or a.quiet,
    )
    if a.json:
        print(json.dumps(summary, indent=2))
    else:
        ic = summary["issue_counts"]
        print("\nReplay complete -> %s" % run_dir)
        print("Report: %s" % os.path.join(run_dir, "report.md"))
        print("Net P&L: %+.2f INR (charges %.2f INR) | Trades: %d entered / %d exited" % (
            summary["net_pnl_inr"], summary["total_charges_inr"],
            summary["metrics"]["trades_entered"], summary["metrics"]["trades_exited"]))
        print("Issues: %d total (CRITICAL=%d, HIGH=%d, WARN=%d, INFO=%d)" % (
            summary["total_issues"], ic.get("CRITICAL", 0), ic.get("HIGH", 0),
            ic.get("WARN", 0), ic.get("INFO", 0)))
    return 0 if summary["issue_counts"].get("CRITICAL", 0) == 0 else 1


def cmd_report(a):
    s_path = os.path.join(a.run, "summary.json")
    i_path = os.path.join(a.run, "issues.json")
    if not os.path.isfile(s_path) or not os.path.isfile(i_path):
        raise ReplayError("no summary.json / issues.json in %s" % a.run)
    summary = _read_json_maybe_gz(s_path)
    issues_doc = _read_json_maybe_gz(i_path)
    issues = issues_doc.get("issues") or []
    if a.min_severity:
        cutoff = SEVERITY_ORDER[a.min_severity]
        issues = [it for it in issues if SEVERITY_ORDER.get(it["severity"], 9) <= cutoff]
    if a.json:
        print(json.dumps({"summary": summary, "issues": issues}, indent=2))
    else:
        print(format_report_md(summary, issues))
    return 0


def build_parser():
    ap = argparse.ArgumentParser(
        description="1-Week Real-Time Historical Replay Simulator (NSE India, paper-only).")
    sub = ap.add_subparsers(dest="cmd")

    p = sub.add_parser("fetch", help="download a reproducible 1-week Yahoo .NS replay bundle")
    p.add_argument("--symbols", help="comma or space separated NSE symbols (e.g. RELIANCE,TCS,INFY)")
    p.add_argument("--watchlist", help="watchlist.json to pull symbols from")
    p.add_argument("--universe", help="universe.txt to pull symbols from")
    p.add_argument("--limit", type=int, help="max symbols to fetch")
    p.add_argument("--days", type=int, default=5, help="number of recent NSE trading sessions (default 5)")
    p.add_argument("--with-1m", action="store_true", help="also fetch 5d of 1-minute bars for high-res auditing")
    p.add_argument("--pause", type=float, default=PAUSE, help="seconds between Yahoo requests")
    p.add_argument("--offline", metavar="DIR", help="build bundle from local saved Yahoo chart JSON files")
    p.add_argument("--now", help='pin clock (IST, e.g. "2026-12-11 16:00")')
    p.add_argument("--out", default=os.path.join("trader", "sim", "bundle"), help="bundle output directory")
    p.add_argument("--json", action="store_true")

    p = sub.add_parser("run", help="run real-time or accelerated 1-week replay over a bundle")
    p.add_argument("--bundle", default=os.path.join("trader", "sim", "bundle"), help="bundle directory")
    p.add_argument("--out", help="isolated run output directory (default trader/sim/runs/<timestamp>)")
    p.add_argument("--config", help="config JSON path (must have paper=true)")
    p.add_argument("--days", type=int, help="replay only the last N sessions in the bundle")
    p.add_argument("--dates", help="comma-separated YYYY-MM-DD sessions to replay")
    p.add_argument("--interval", choices=["5m", "1m"], default="5m", help="bar interval (default 5m)")
    p.add_argument("--speed", type=float, default=0.0,
                   help="clock speed: 0=instant batch, 1=true 1x real-time, 60=60x accelerated")
    p.add_argument("--mode", choices=["auto", "interactive"], default="auto",
                   help="auto (unattended paper bug hunt) or interactive (step/approve)")
    p.add_argument("--or-minutes", type=int, default=15, help="opening range minutes (default 15)")
    p.add_argument("--stop", default="or-mid", help="trader-exit stop rule (default or-mid)")
    p.add_argument("--target", default="2R", help="trader-exit target rule (default 2R)")
    p.add_argument("--min-price", type=float, default=20.0)
    p.add_argument("--min-volume", type=int, default=0)
    p.add_argument("--skip-timemachine", action="store_true", help="skip Monte Carlo step during replay")
    p.add_argument("--tm-replays", type=int, default=1000, help="timemachine Monte Carlo replays per trade")
    p.add_argument("--no-entries-after", help="override config no_entries_after HH:MM IST (e.g. 10:00)")
    p.add_argument("--max-trades-per-day", type=int, help="override config max_trades_per_day (e.g. 1)")
    p.add_argument("--min-volume-x", type=float, help="require trigger bar volume >= X times OR average")
    p.add_argument("--min-stop-pct", type=float, help="skip plans with stop distance < X%% of entry")
    p.add_argument("--min-net-rr", type=float, help="skip plans whose net R:R after Indian charges < X")
    p.add_argument("--gate-timemachine", action="store_true", help="only enter when timemachine avg_R > 0")
    p.add_argument("--max-vix", type=float, help="skip new entries on days with pre-market India VIX > X")
    p.add_argument("--min-nifty-pct", type=float, help="skip new entries when pre-market Nifty change %% < X")
    p.add_argument("--require-daily-hit", action="store_true", help="only trade symbols that hit scan.py daily")
    p.add_argument("--max-trigger-age", type=int, default=0,
                   help="max minutes since ORB trigger bar closed (default 0 = fresh bar only)")
    p.add_argument("--rank-by", choices=["turnover", "pct-over", "alpha"], default="turnover",
                   help="rank simultaneous ORB hits (default turnover = price*volume, vs pct-over or alpha)")
    p.add_argument("--require-nifty-green", action="store_true",
                   help="only enter long ORBs when intraday ^NSEI is above today's 09:15 open")
    p.add_argument("--breakeven-at", type=float,
                   help="ratchet stop to entry price after a closed bar reaches +X R (e.g. 1.0)")
    p.add_argument("--quiet", action="store_true")
    p.add_argument("--json", action="store_true")

    p = sub.add_parser("report", help="render diagnostic issue report from a completed run")
    p.add_argument("--run", required=True, help="completed run directory")
    p.add_argument("--min-severity", choices=["CRITICAL", "HIGH", "WARN", "INFO"])
    p.add_argument("--json", action="store_true")
    return ap


def main(argv=None):
    ap = build_parser()
    a = ap.parse_args(argv)
    if not a.cmd:
        ap.print_help()
        return 2
    try:
        return {"fetch": cmd_fetch, "run": cmd_run, "report": cmd_report}[a.cmd](a)
    except ReplayError as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
