"""Shared NSE time, symbol, Indian 2026 charge, and HTTP helpers (Python 3.8+ stdlib)."""

import datetime
import importlib.util
import json
import math
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request

UA = "Mozilla/5.0 (compatible; day-trader-skill/2.0-nse; +https://github.com/rkcreations88/day-trader-skill)"
HOSTS = ("query2", "query1")
BACKOFF = 5.0
EPOCH = datetime.datetime(1970, 1, 1)
IST_OFFSET = datetime.timedelta(hours=5, minutes=30)
OPEN_TIME = datetime.time(9, 15)
CLOSE_TIME = datetime.time(15, 30)
SESSION_SLOTS = 75
MAX_FILLED_BARS = 8

# 2026 Zerodha NSE statutory + brokerage parameters
MIS_TXN_RATE = 0.0000307
FUT_TXN_RATE = 0.0000173
SEBI_RATE = 0.000001
GST_RATE = 0.18
MIS_STT_SELL = 0.00025
FUT_STT_SELL = 0.00020
MIS_STAMP_BUY = 0.00003
FUT_STAMP_BUY = 0.00002
CNC_STT_RATE = 0.001
CNC_STAMP_BUY = 0.00015
DP_CHARGE_INR = 15.34

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
_SKILL_MODS = {}


def to_ist(utc):
    return utc.replace(tzinfo=None) + IST_OFFSET


def ist_to_utc(local):
    return local.replace(tzinfo=None) - IST_OFFSET


def utc_of(ts):
    return EPOCH + datetime.timedelta(seconds=int(ts))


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


def parse_hhmm(text, err_cls=ValueError):
    m = re.match(r"^\s*(\d{1,2}):(\d{2})\s*$", str(text or ""))
    if not m:
        raise err_cls("want HH:MM IST time, got %r" % (text,))
    h, mi = int(m.group(1)), int(m.group(2))
    if h > 23 or mi > 59:
        raise err_cls("invalid clock time %r" % (text,))
    return datetime.time(h, mi)


def paise(x):
    return math.floor(float(x) * 100.0 + 0.5 + 1e-9) / 100.0


def fmt_inr(val, decimals=2, signed=False):
    fmt = "{:+,.%df}" % decimals if signed else "{:,.%df}" % decimals
    return fmt.format(float(val))


def parse_csv_ist(text):
    t = str(text or "").strip().replace("T", " ")
    if not t:
        return None
    if t.endswith("Z"):
        return to_ist(datetime.datetime.fromisoformat(t[:-1]))
    m_off = re.match(r"^(\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}(?::\d{2})?)([+-]\d{2}:?\d{2})$", t)
    if m_off:
        off_s = m_off.group(2)
        if ":" not in off_s:
            off_s = off_s[:3] + ":" + off_s[3:]
        dt = datetime.datetime.fromisoformat(m_off.group(1) + off_s)
        return to_ist((dt - dt.utcoffset()).replace(tzinfo=None))
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%d-%m-%Y %H:%M:%S", "%d-%m-%Y %H:%M"):
        try:
            return datetime.datetime.strptime(t, fmt)
        except ValueError:
            pass
    return None


def indian_round_trip_charges(entry_price, exit_price, qty, side="LONG", instrument="mis"):
    """Exact 2026 Indian statutory + Zerodha brokerage charges in INR (mis or futures)."""
    if qty <= 0 or entry_price <= 0 or exit_price <= 0:
        return {"brokerage": 0.0, "stt": 0.0, "exchange_txn": 0.0, "sebi": 0.0,
                "stamp": 0.0, "gst": 0.0, "total": 0.0}
    side_u = str(side).upper()
    inst = str(instrument).lower()
    if side_u == "LONG":
        buy_val, sell_val = paise(entry_price * qty), paise(exit_price * qty)
    else:
        sell_val, buy_val = paise(entry_price * qty), paise(exit_price * qty)
    turnover = paise(buy_val + sell_val)
    brokerage = paise(paise(min(20.0, 0.0003 * buy_val)) + paise(min(20.0, 0.0003 * sell_val)))
    if inst == "futures":
        stt, txn, stamp = paise(FUT_STT_SELL * sell_val), paise(FUT_TXN_RATE * turnover), paise(FUT_STAMP_BUY * buy_val)
    else:
        stt, txn, stamp = paise(MIS_STT_SELL * sell_val), paise(MIS_TXN_RATE * turnover), paise(MIS_STAMP_BUY * buy_val)
    sebi = paise(SEBI_RATE * turnover)
    gst = paise(GST_RATE * (brokerage + txn + sebi))
    total = paise(brokerage + stt + txn + sebi + stamp + gst)
    return {"brokerage": brokerage, "stt": stt, "exchange_txn": txn,
            "sebi": sebi, "stamp": stamp, "gst": gst, "total": total}


def indian_cnc_leg_charges(side, value_inr):
    """Exact 2026 Zerodha NSE Equity Delivery (CNC) single-leg charges in INR."""
    val = paise(abs(float(value_inr)))
    if val <= 0:
        return 0.0
    side_u = str(side).upper()
    stt = paise(CNC_STT_RATE * val)
    txn = paise(MIS_TXN_RATE * val)
    sebi = paise(SEBI_RATE * val)
    stamp = paise(CNC_STAMP_BUY * val) if side_u == "BUY" else 0.0
    dp = DP_CHARGE_INR if side_u == "SELL" else 0.0
    gst = paise(GST_RATE * (txn + sebi))
    return paise(stt + txn + sebi + stamp + gst + dp)


def fetch_yahoo_chart(sym, rng, interval, err_cls, pause=0.25, urlopen_fn=None, sleep_fn=None):
    """Fetch Yahoo Finance v8 chart JSON with query2->query1 fallback and 429 backoff."""
    uopen = urlopen_fn or urllib.request.urlopen
    slp = sleep_fn or time.sleep
    ysym = to_yahoo(sym)
    path = "/v8/finance/chart/%s?range=%s&interval=%s" % (urllib.parse.quote(ysym, safe="."), rng, interval)
    last_err = None
    for idx, host in enumerate(HOSTS):
        if idx:
            slp(pause)
        for attempt in (0, 1):
            url = "https://%s.finance.yahoo.com%s" % (host, path)
            req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
            try:
                with uopen(req, timeout=25) as r:
                    return json.loads(r.read().decode("utf-8", "replace"))
            except urllib.error.HTTPError as exc:
                last_err = "HTTP %d" % exc.code
                try:
                    exc.close()
                except Exception:
                    pass
                if exc.code == 429 and attempt == 0:
                    slp(BACKOFF)
                    continue
                if exc.code == 429 or exc.code >= 500:
                    break
                raise err_cls("Yahoo HTTP %d for %s" % (exc.code, ysym))
            except (urllib.error.URLError, OSError, ValueError) as exc:
                last_err = str(getattr(exc, "reason", exc))
                break
    raise err_cls("Yahoo fetch failed for %s: %s" % (ysym, last_err))


def load_skill_mod(folder, mod_name, err_cls=RuntimeError):
    """Lazily load sibling NSE skill module (trader-budget/size, trader-risk/check, trader-broker/ticket)."""
    key = (folder, mod_name)
    if key in _SKILL_MODS:
        return _SKILL_MODS[key]
    path = os.path.join(REPO_ROOT, folder, mod_name + ".py")
    if not os.path.isfile(path):
        raise err_cls("missing sibling skill module %s" % path)
    spec = importlib.util.spec_from_file_location("tm_%s_%s" % (folder.replace("-", "_"), mod_name), path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    _SKILL_MODS[key] = mod
    return mod


def write_json_file(path, doc):
    d = os.path.dirname(path)
    if d:
        os.makedirs(d, exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(doc, fh, indent=2)
        fh.write("\n")
