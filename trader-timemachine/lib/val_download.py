"""Kite v3, Upstox v3, and incremental Yahoo 5m data downloaders for validate.py."""

import csv
import datetime
import io
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request

from lib.nse_common import UA
from lib.val_csv import ValError, parse_ist_datetime, read_any_csv_bars, resample_to_5m, write_normalized_csv

_FACADE = None


def bind_facade(d):
    global _FACADE
    _FACADE = d


def _uopen():
    return (_FACADE.get("_urlopen") if isinstance(_FACADE, dict) else None) or urllib.request.urlopen


def _slp():
    return (_FACADE.get("_sleep") if isinstance(_FACADE, dict) else None) or time.sleep


def _load_sib(name):
    return _FACADE["_load_sibling"](name)


def _http_get(url, headers=None, timeout=30):
    hdrs = {"User-Agent": UA}
    if headers:
        hdrs.update(headers)
    req = urllib.request.Request(url, headers=hdrs)
    try:
        with _uopen()(req, timeout=timeout) as r:
            return r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        code = exc.code
        try:
            exc.close()
        except Exception:
            pass
        raise ValError("HTTP %d requesting %s" % (code, url))
    except (urllib.error.URLError, OSError) as exc:
        raise ValError("network error requesting %s: %s" % (url, getattr(exc, "reason", exc)))


def _parse_iso_date(text, flag_name):
    try:
        return datetime.date.fromisoformat(str(text or "").strip())
    except ValueError:
        raise ValError("%s wants YYYY-MM-DD, got %r" % (flag_name, text))


def _date_chunks(start_date, end_date, chunk_days):
    cur = start_date
    while cur <= end_date:
        nxt = min(end_date, cur + datetime.timedelta(days=chunk_days - 1))
        yield cur, nxt
        cur = nxt + datetime.timedelta(days=1)


def resolve_kite_token(symbol, exchange, headers):
    url = "https://api.kite.trade/instruments/%s" % urllib.parse.quote(exchange.upper())
    text = _http_get(url, headers=headers, timeout=60)
    want = symbol.strip().upper()
    for row in csv.DictReader(io.StringIO(text)):
        if str(row.get("tradingsymbol") or "").strip().upper() == want:
            return str(row["instrument_token"]).strip()
    raise ValError("symbol %s:%s not found in Kite instruments list" % (exchange.upper(), want))


def download_kite_5m(symbol, start_str, end_str, out_path, exchange="NSE", token=None, pause=0.4):
    """Download multi-year 5m bars from Zerodha Kite Historical API v3 (90-day chunks)."""
    api_key, access_token = os.environ.get("KITE_API_KEY", "").strip(), os.environ.get("KITE_ACCESS_TOKEN", "").strip()
    if not api_key or not access_token:
        raise ValError("set KITE_API_KEY and KITE_ACCESS_TOKEN in your environment (never paste keys in chat)")
    headers = {"X-Kite-Version": "3", "Authorization": "token %s:%s" % (api_key, access_token), "Accept": "application/json"}
    start_d, end_d = _parse_iso_date(start_str, "--from"), _parse_iso_date(end_str, "--to")
    if end_d < start_d:
        raise ValError("--to must be on or after --from")

    tok = str(token) if token else resolve_kite_token(symbol, exchange, headers)
    bars, chunks = {}, list(_date_chunks(start_d, end_d, 90))
    for idx, (c_from, c_to) in enumerate(chunks):
        if idx and pause:
            _slp()(pause)
        qs = urllib.parse.urlencode({"from": c_from.isoformat() + " 09:15:00", "to": c_to.isoformat() + " 15:30:00"})
        url = "https://api.kite.trade/instruments/historical/%s/5minute?%s" % (tok, qs)
        try:
            doc = json.loads(_http_get(url, headers=headers))
        except ValueError as exc:
            raise ValError("Kite returned invalid JSON for %s (%s..%s): %s" % (symbol, c_from, c_to, exc))
        for c in (((doc.get("data") or {}).get("candles") or []) if isinstance(doc, dict) else []):
            if len(c) >= 6:
                ist = parse_ist_datetime(c[0])
                if ist is not None:
                    bars[ist] = (float(c[1]), float(c[2]), float(c[3]), float(c[4]), int(float(c[5] or 0)))

    bars_5m, _ = resample_to_5m(bars)
    if not bars_5m:
        raise ValError("Kite returned 0 regular-session 5m bars for %s" % symbol)
    write_normalized_csv(out_path, bars_5m)
    days = sorted({b[0].date().isoformat() for b in bars_5m})
    return {"source": "kite", "symbol": symbol, "token": tok, "chunks": len(chunks),
            "bars_5m": len(bars_5m), "sessions": len(days), "date_range": [days[0], days[-1]], "out": out_path}


def download_upstox_5m(instrument_key, start_str, end_str, out_path, pause=0.35):
    """Download multi-year 5m bars from FREE Upstox Historical Candle API v3 (28-day chunks)."""
    tok = os.environ.get("UPSTOX_ACCESS_TOKEN", "").strip()
    if not tok:
        raise ValError("set UPSTOX_ACCESS_TOKEN in your environment (Upstox v3 historical API is free with an account)")
    headers = {"Authorization": "Bearer " + tok, "Accept": "application/json"}
    start_d, end_d = _parse_iso_date(start_str, "--from"), _parse_iso_date(end_str, "--to")
    if end_d < start_d:
        raise ValError("--to must be on or after --from")

    enc_key = urllib.parse.quote(instrument_key, safe="")
    bars, chunks = {}, list(_date_chunks(start_d, end_d, 28))
    for idx, (c_from, c_to) in enumerate(chunks):
        if idx and pause:
            _slp()(pause)
        url = "https://api.upstox.com/v3/historical-candle/%s/minutes/5/%s/%s" % (enc_key, c_to.isoformat(), c_from.isoformat())
        try:
            doc = json.loads(_http_get(url, headers=headers))
        except ValueError as exc:
            raise ValError("Upstox returned invalid JSON for %s (%s..%s): %s" % (instrument_key, c_from, c_to, exc))
        for c in (((doc.get("data") or {}).get("candles") or []) if isinstance(doc, dict) else []):
            if len(c) >= 6:
                ist = parse_ist_datetime(c[0])
                if ist is not None:
                    bars[ist] = (float(c[1]), float(c[2]), float(c[3]), float(c[4]), int(float(c[5] or 0)))

    bars_5m, _ = resample_to_5m(bars)
    if not bars_5m:
        raise ValError("Upstox returned 0 regular-session 5m bars for %s" % instrument_key)
    write_normalized_csv(out_path, bars_5m)
    days = sorted({b[0].date().isoformat() for b in bars_5m})
    return {"source": "upstox-v3", "instrument_key": instrument_key, "chunks": len(chunks),
            "bars_5m": len(bars_5m), "sessions": len(days), "date_range": [days[0], days[-1]], "out": out_path}


def merge_yahoo_archive(symbols, out_dir, offline_dir=None, pause=0.4):
    """Incrementally merge Yahoo 60d/5m fetches into persistent <out_dir>/<SYM>.csv.gz archives."""
    im = _load_sib("index_momentum")
    os.makedirs(out_dir, exist_ok=True)
    report = []
    for idx, raw_sym in enumerate(symbols):
        sym = im.normalize_symbol(raw_sym)
        arch_p = os.path.join(out_dir, "%s.csv.gz" % sym.replace("^", "IDX_"))
        merged = read_any_csv_bars(arch_p) if os.path.isfile(arch_p) else {}
        before_n = len(merged)

        if offline_dir:
            cand = next((os.path.join(offline_dir, nm) for nm in (
                "%s.json.gz" % sym.replace("^", "IDX_"), "%s.json" % sym.replace("^", "IDX_"),
                "%s.json.gz" % sym, "%s.json" % sym) if os.path.isfile(os.path.join(offline_dir, nm))), None)
            if not cand:
                raise ValError("no offline Yahoo file for %s in %s" % (sym, offline_dir))
            _, sess_list = im.load_yahoo_sessions(cand)
        else:
            if idx and pause:
                _slp()(pause)
            doc = im.fetch_yahoo_60d_5m(sym)
            tmp_p = os.path.join(out_dir, ".tmp_%s.json" % sym.replace("^", "IDX_"))
            with open(tmp_p, "w", encoding="utf-8") as fh:
                json.dump(doc, fh)
            try:
                _, sess_list = im.load_yahoo_sessions(tmp_p)
            finally:
                if os.path.isfile(tmp_p):
                    os.remove(tmp_p)

        for s in sess_list:
            for b in s["bars"]:
                if not b.get("filled"):
                    merged[b["start"]] = (b["o"], b["h"], b["l"], b["c"], b["v"])
        bars_5m, _ = resample_to_5m(merged)
        write_normalized_csv(arch_p, bars_5m)
        days = sorted({b[0].date().isoformat() for b in bars_5m})
        report.append({
            "symbol": sym, "path": arch_p, "bars_before": before_n, "bars_after": len(bars_5m),
            "added": max(0, len(bars_5m) - before_n), "sessions": len(days),
            "date_range": [days[0], days[-1]] if days else [],
        })
    return report
