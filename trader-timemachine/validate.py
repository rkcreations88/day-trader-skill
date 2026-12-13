#!/usr/bin/env python3
"""Phase 3: Multi-Year NSE 5m Data Downloader, CSV Normalizer & Walk-Forward
Go-Live Gate Validator for day-trader-skill (NSE India).
Standard library only (Python 3.8+).

Supports multi-year 5-minute NSE data ingestion from:
  1. Zerodha Kite Historical API v3 (download-kite, env KITE_API_KEY & KITE_ACCESS_TOKEN)
  2. Upstox Historical Candle API v3 (download-upstox, FREE back to Jan 2022, env UPSTOX_ACCESS_TOKEN)
  3. Any public CSV/TXT dataset (import-csv: Kaggle, GitHub aeron7, broker exports,
     with automatic Date+Time merging and 1-minute -> 5-minute NSE resampling)
  4. Incremental local Yahoo .NS archive builder (merge-yahoo)

And enforces strict In-Sample / Out-of-Sample + Rolling Walk-Forward validation
with hard Go-Live Promotion Gates (PROMOTE / HOLD / REJECT) for Sleeve A
(Index Noise Area + VWAP), Sleeve B (Stocks in Play), and Combined A+B.

    python3 validate.py import-csv --in /path/to/kaggle_banknifty_1m.csv --out /tmp/nse/BANKNIFTY.csv.gz
    python3 validate.py download-kite --symbol BANKBEES --from 2023-01-01 --to 2026-12-11 --out /tmp/nse/BANKBEES.csv.gz
    python3 validate.py download-upstox --instrument-key "NSE_EQ|INF204K01560" --from 2022-01-01 --to 2026-12-11 --out /tmp/nse/BANKBEES.csv.gz
    python3 validate.py merge-yahoo --symbols BANKBEES,NIFTYBEES --out /tmp/nse-archive
    python3 validate.py walkforward --sleeve a --csv /tmp/nse/BANKBEES.csv.gz --instrument futures --capital 1000000
    python3 validate.py walkforward --sleeve combined --a-csv /tmp/nse/BANKBEES.csv.gz --b-dir /tmp/nse/stocks --capital 1000000

Safety:
  - Credentials are read strictly from environment variables (never CLI args or chat).
  - Education and research tooling, not financial advice.
"""

import argparse
import csv
import datetime
import gzip
import importlib.util
import io
import json
import math
import os
import re
import statistics
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

UA = "Mozilla/5.0 (compatible; day-trader-skill/2.0-nse; +https://github.com/rkcreations88/day-trader-skill)"
EPOCH = datetime.datetime(1970, 1, 1)
IST_OFFSET = datetime.timedelta(hours=5, minutes=30)
OPEN_TIME = datetime.time(9, 15)
CLOSE_TIME = datetime.time(15, 30)
SESSION_SLOTS = 75

SKILL_DIR = os.path.dirname(os.path.abspath(__file__))
_MODS = {}


class ValError(Exception):
    pass


def _load_sibling(name):
    if name in _MODS:
        return _MODS[name]
    path = os.path.join(SKILL_DIR, name + ".py")
    if not os.path.isfile(path):
        raise ValError("missing module %s" % path)
    spec = importlib.util.spec_from_file_location("val_" + name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    _MODS[name] = mod
    return mod


# ---------------------------------------------------------------- time & formatting

def to_ist(utc):
    return utc.replace(tzinfo=None) + IST_OFFSET


def _fmt_inr(val, decimals=2, signed=False):
    fmt = "{:+,.%df}" % decimals if signed else "{:,.%df}" % decimals
    return fmt.format(float(val))


def parse_ist_datetime(date_text, time_text=None, date_order="dmy"):
    """Parse ISO, epoch, or separate Date + Time strings -> naive IST datetime (or None).
    date_order='dmy' (default, Indian NSE DD/MM/YYYY) or 'mdy' (US MM/DD/YYYY) avoids
    row-by-row ambiguity on slash-separated dates."""
    raw_d = str(date_text or "").strip()
    raw_t = str(time_text or "").strip() if time_text is not None else ""
    if not raw_d:
        return None

    # Unix epoch seconds or milliseconds
    if not raw_t and re.match(r"^\d{10,13}$", raw_d):
        sec = int(raw_d) // (1000 if len(raw_d) > 10 else 1)
        return to_ist(EPOCH + datetime.timedelta(seconds=sec))

    if raw_t:
        # Normalize compact YYYYMMDD or DD/MM/YYYY + HH:MM(:SS)
        combo = raw_d + " " + raw_t
    else:
        combo = raw_d

    combo = combo.replace("T", " ").strip()
    if combo.endswith("Z"):
        try:
            return to_ist(datetime.datetime.fromisoformat(combo[:-1]))
        except ValueError:
            pass
    m_off = re.match(r"^(\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}(?::\d{2})?)([+-]\d{2}:?\d{2})$", combo)
    if m_off:
        off_s = m_off.group(2)
        if ":" not in off_s:
            off_s = off_s[:3] + ":" + off_s[3:]
        try:
            dt = datetime.datetime.fromisoformat(m_off.group(1) + off_s)
            return to_ist((dt - dt.utcoffset()).replace(tzinfo=None))
        except ValueError:
            pass

    if str(date_order).lower() == "mdy":
        slash_fmts = ("%m/%d/%Y %H:%M:%S", "%m/%d/%Y %H:%M", "%m-%d-%Y %H:%M:%S", "%m-%d-%Y %H:%M")
    else:
        slash_fmts = ("%d-%m-%Y %H:%M:%S", "%d-%m-%Y %H:%M", "%d/%m/%Y %H:%M:%S", "%d/%m/%Y %H:%M")

    for fmt in (
        "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M",
        "%Y/%m/%d %H:%M:%S", "%Y/%m/%d %H:%M",
        "%Y%m%d %H:%M:%S", "%Y%m%d %H:%M",
    ) + slash_fmts:
        try:
            return datetime.datetime.strptime(combo, fmt)
        except ValueError:
            pass
    return None


def _infer_file_date_order(path):
    """Inspect slash/dash NN/NN/YYYY dates across a file to choose 'dmy' vs 'mdy' consistently."""
    opener = gzip.open if path.endswith(".gz") else open
    dmy_votes, mdy_votes = 0, 0
    pat = re.compile(r"\b(\d{1,2})[/-](\d{1,2})[/-](\d{4})\b")
    try:
        with opener(path, "rt", encoding="utf-8-sig", errors="replace") as fh:
            for idx, line in enumerate(fh):
                if idx >= 5000:
                    break
                for m in pat.finditer(line):
                    a, b = int(m.group(1)), int(m.group(2))
                    if a > 12 and b <= 12:
                        dmy_votes += 1
                    elif b > 12 and a <= 12:
                        mdy_votes += 1
    except OSError:
        return "dmy"
    if mdy_votes > 0 and dmy_votes == 0:
        return "mdy"
    return "dmy"


# ---------------------------------------------------------------- CSV normalization & 1m -> 5m resampling

def resample_to_5m(bars_dict, shift_minutes=0):
    """{ist_dt: (o, h, l, c, v)} -> sorted list of regular-session 5m bars
    [(ist_5m_start, o, h, l, c, v)] + metadata (resampled_from_sub5m).
    shift_minutes=-1 converts bar-END 1m timestamps (09:16..15:30) to bar-START (09:15..15:29)."""
    buckets = {}  # (date, slot) -> list of (ist_dt, o, h, l, c, v)
    sub5_count = 0
    shift_td = datetime.timedelta(minutes=int(shift_minutes or 0))
    for raw_ist in sorted(bars_dict.keys()):
        ist = raw_ist + shift_td
        if ist.time() < OPEN_TIME or ist.time() >= CLOSE_TIME:
            continue
        mins = (ist.hour * 60 + ist.minute) - (9 * 60 + 15)
        if mins < 0 or mins >= SESSION_SLOTS * 5:
            continue
        if mins % 5 != 0 or ist.second != 0:
            sub5_count += 1
        slot = mins // 5
        key = (ist.date(), slot)
        buckets.setdefault(key, []).append((ist,) + bars_dict[raw_ist])

    out = []
    for (day, slot) in sorted(buckets.keys()):
        items = sorted(buckets[(day, slot)], key=lambda x: x[0])
        st = datetime.datetime.combine(day, OPEN_TIME) + datetime.timedelta(minutes=5 * slot)
        o_v = items[0][1]
        h_v = max(x[2] for x in items)
        l_v = min(x[3] for x in items)
        c_v = items[-1][4]
        v_v = sum(x[5] for x in items)
        out.append((st, o_v, h_v, l_v, c_v, v_v))
    return out, (sub5_count > 0)


def write_normalized_csv(path, bars_5m):
    d = os.path.dirname(path)
    if d:
        os.makedirs(d, exist_ok=True)
    opener = gzip.open if path.endswith(".gz") else open
    with opener(path, "wt", encoding="utf-8", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["timestamp", "open", "high", "low", "close", "volume"])
        for st, o_v, h_v, l_v, c_v, v_v in bars_5m:
            w.writerow([st.strftime("%Y-%m-%d %H:%M:%S+05:30"),
                        "%.4f" % o_v, "%.4f" % h_v, "%.4f" % l_v, "%.4f" % c_v, int(v_v)])


def read_any_csv_bars(path, symbol_filter=None, date_order="auto"):
    """Read flexible CSV/TXT OHLCV file -> {ist_dt: (o, h, l, c, v)}."""
    resolved_order = _infer_file_date_order(path) if str(date_order).lower() == "auto" else str(date_order).lower()
    opener = gzip.open if path.endswith(".gz") else open
    bars = {}
    with opener(path, "rt", encoding="utf-8-sig", errors="replace") as fh:
        sample = fh.read(4096)
        fh.seek(0)
        if not sample.strip():
            return bars
        first_line = sample.splitlines()[0]
        first_tokens = {tok.strip().lower() for tok in next(csv.reader([first_line]), [])}
        has_header = ("open" in first_tokens and "close" in first_tokens)
        if has_header:
            reader = csv.DictReader(fh)
            cols = {c.strip().lower(): c for c in (reader.fieldnames or []) if c}
            sym_col = cols.get("symbol") or cols.get("ticker") or cols.get("tradingsymbol")
            dt_col = cols.get("timestamp") or cols.get("datetime") or cols.get("date") or cols.get("time")
            tm_col = cols.get("time") if (dt_col and dt_col.lower() != "time") else None
            o_c, h_c, l_c, c_c = cols.get("open"), cols.get("high"), cols.get("low"), cols.get("close")
            v_c = cols.get("volume") or cols.get("vol")
            if not (dt_col and o_c and h_c and l_c and c_c):
                return bars
            want_sym = symbol_filter.strip().upper() if symbol_filter else None
            for row in reader:
                if want_sym and sym_col:
                    if str(row.get(sym_col) or "").strip().upper() != want_sym:
                        continue
                ist = parse_ist_datetime(row.get(dt_col), row.get(tm_col) if tm_col else None, date_order=resolved_order)
                if ist is None:
                    continue
                try:
                    o_v = float(row[o_c]); h_v = float(row[h_c]); l_v = float(row[l_c]); c_v = float(row[c_c])
                    v_v = int(float(row[v_c])) if (v_c and row.get(v_c) not in (None, "")) else 0
                except (ValueError, TypeError):
                    continue
                bars[ist] = (o_v, h_v, l_v, c_v, max(0, v_v))
        else:
            # Headerless Amibroker / aeron7 TXT: Symbol,Date,Time,Open,High,Low,Close[,Volume]
            reader = csv.reader(fh)
            want_sym = symbol_filter.strip().upper() if symbol_filter else None
            for row in reader:
                if len(row) < 7:
                    continue
                if want_sym and row[0].strip().upper() != want_sym:
                    continue
                ist = parse_ist_datetime(row[1], row[2], date_order=resolved_order)
                if ist is None:
                    continue
                try:
                    o_v = float(row[3]); h_v = float(row[4]); l_v = float(row[5]); c_v = float(row[6])
                    v_v = int(float(row[7])) if len(row) >= 8 and row[7].strip() else 0
                except (ValueError, TypeError):
                    continue
                bars[ist] = (o_v, h_v, l_v, c_v, max(0, v_v))
    return bars


def import_csv_source(in_path, out_path, symbol_filter=None, shift_minutes=0, date_order="auto"):
    """Import one CSV/TXT or recursively walk a folder, normalize + resample to 5m, write CSV(.gz)."""
    files = []
    if os.path.isfile(in_path):
        files.append(in_path)
    elif os.path.isdir(in_path):
        for root, _, fnames in os.walk(in_path):
            for fn in sorted(fnames):
                if fn.lower().endswith((".csv", ".txt", ".csv.gz")):
                    files.append(os.path.join(root, fn))
    else:
        raise ValError("input path not found: %s" % in_path)
    if not files:
        raise ValError("no .csv / .txt files found under %s" % in_path)

    merged = {}
    for fp in files:
        merged.update(read_any_csv_bars(fp, symbol_filter=symbol_filter, date_order=date_order))
    if not merged:
        raise ValError("no valid NSE OHLCV rows parsed from %s" % in_path)

    bars_5m, resampled = resample_to_5m(merged, shift_minutes=shift_minutes)
    if not bars_5m:
        raise ValError("no regular-session (09:15-15:30 IST) bars found in %s" % in_path)
    write_normalized_csv(out_path, bars_5m)

    days = sorted({b[0].date().isoformat() for b in bars_5m})
    vol_bars = sum(1 for b in bars_5m if b[5] > 0)
    return {
        "files_read": len(files),
        "raw_rows": len(merged),
        "bars_5m": len(bars_5m),
        "resampled_from_sub5m": resampled,
        "sessions": len(days),
        "date_range": [days[0], days[-1]],
        "bars_with_volume": vol_bars,
        "out": out_path,
    }


# ---------------------------------------------------------------- broker & Yahoo downloaders

_urlopen = urllib.request.urlopen
_sleep = time.sleep


def _http_get(url, headers=None, timeout=30):
    hdrs = {"User-Agent": UA}
    if headers:
        hdrs.update(headers)
    req = urllib.request.Request(url, headers=hdrs)
    try:
        with _urlopen(req, timeout=timeout) as r:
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
    """Fetch Kite instruments CSV for exchange and resolve tradingsymbol -> numeric token."""
    url = "https://api.kite.trade/instruments/%s" % urllib.parse.quote(exchange.upper())
    text = _http_get(url, headers=headers, timeout=60)
    want = symbol.strip().upper()
    for row in csv.DictReader(io.StringIO(text)):
        if str(row.get("tradingsymbol") or "").strip().upper() == want:
            return str(row["instrument_token"]).strip()
    raise ValError("symbol %s:%s not found in Kite instruments list" % (exchange.upper(), want))


def download_kite_5m(symbol, start_str, end_str, out_path, exchange="NSE", token=None, pause=0.4):
    """Download multi-year 5m bars from Zerodha Kite Historical API v3 (chunked in 90-day windows).
    Reads KITE_API_KEY and KITE_ACCESS_TOKEN from environment variables."""
    api_key = os.environ.get("KITE_API_KEY", "").strip()
    access_token = os.environ.get("KITE_ACCESS_TOKEN", "").strip()
    if not api_key or not access_token:
        raise ValError("set KITE_API_KEY and KITE_ACCESS_TOKEN in your environment (never paste keys in chat)")
    headers = {
        "X-Kite-Version": "3",
        "Authorization": "token %s:%s" % (api_key, access_token),
        "Accept": "application/json",
    }
    start_d = _parse_iso_date(start_str, "--from")
    end_d = _parse_iso_date(end_str, "--to")
    if end_d < start_d:
        raise ValError("--to must be on or after --from")

    tok = str(token) if token else resolve_kite_token(symbol, exchange, headers)
    bars = {}
    chunks = list(_date_chunks(start_d, end_d, 90))
    for idx, (c_from, c_to) in enumerate(chunks):
        if idx and pause:
            _sleep(pause)
        qs = urllib.parse.urlencode({"from": c_from.isoformat() + " 09:15:00",
                                     "to": c_to.isoformat() + " 15:30:00"})
        url = "https://api.kite.trade/instruments/historical/%s/5minute?%s" % (tok, qs)
        try:
            doc = json.loads(_http_get(url, headers=headers))
        except ValueError as exc:
            raise ValError("Kite returned invalid JSON for %s (%s..%s): %s" % (
                symbol, c_from.isoformat(), c_to.isoformat(), exc))
        candles = ((doc.get("data") or {}).get("candles") or []) if isinstance(doc, dict) else []
        for c in candles:
            if len(c) < 6:
                continue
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
    """Download multi-year 5m bars from FREE Upstox Historical Candle API v3 (back to Jan 2022).
    Reads UPSTOX_ACCESS_TOKEN from environment variables."""
    tok = os.environ.get("UPSTOX_ACCESS_TOKEN", "").strip()
    if not tok:
        raise ValError("set UPSTOX_ACCESS_TOKEN in your environment (Upstox v3 historical API is free with an account)")
    headers = {"Authorization": "Bearer " + tok, "Accept": "application/json"}
    start_d = _parse_iso_date(start_str, "--from")
    end_d = _parse_iso_date(end_str, "--to")
    if end_d < start_d:
        raise ValError("--to must be on or after --from")

    enc_key = urllib.parse.quote(instrument_key, safe="")
    bars = {}
    chunks = list(_date_chunks(start_d, end_d, 28))
    for idx, (c_from, c_to) in enumerate(chunks):
        if idx and pause:
            _sleep(pause)
        url = "https://api.upstox.com/v3/historical-candle/%s/minutes/5/%s/%s" % (
            enc_key, c_to.isoformat(), c_from.isoformat())
        try:
            doc = json.loads(_http_get(url, headers=headers))
        except ValueError as exc:
            raise ValError("Upstox returned invalid JSON for %s (%s..%s): %s" % (
                instrument_key, c_from.isoformat(), c_to.isoformat(), exc))
        candles = ((doc.get("data") or {}).get("candles") or []) if isinstance(doc, dict) else []
        for c in candles:
            if len(c) < 6:
                continue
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
    im = _load_sibling("index_momentum")
    os.makedirs(out_dir, exist_ok=True)
    report = []
    for idx, raw_sym in enumerate(symbols):
        sym = im.normalize_symbol(raw_sym)
        fname = "%s.csv.gz" % sym.replace("^", "IDX_")
        arch_p = os.path.join(out_dir, fname)
        merged = read_any_csv_bars(arch_p) if os.path.isfile(arch_p) else {}
        before_n = len(merged)

        if offline_dir:
            cand = None
            for nm in ("%s.json.gz" % sym.replace("^", "IDX_"), "%s.json" % sym.replace("^", "IDX_"),
                       "%s.json.gz" % sym, "%s.json" % sym):
                p = os.path.join(offline_dir, nm)
                if os.path.isfile(p):
                    cand = p
                    break
            if not cand:
                raise ValError("no offline Yahoo file for %s in %s" % (sym, offline_dir))
            _, sess_list = im.load_yahoo_sessions(cand)
        else:
            if idx and pause:
                _sleep(pause)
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
            "symbol": sym, "path": arch_p, "bars_before": before_n,
            "bars_after": len(bars_5m), "added": max(0, len(bars_5m) - before_n),
            "sessions": len(days), "date_range": [days[0], days[-1]] if days else [],
        })
    return report


# ---------------------------------------------------------------- walk-forward & go-live gates

def _regime_breakdown(day_rows, sessions_ref=None):
    """Group daily P&L by calendar year/quarter and (if sessions_ref provided) High-Vol vs Low-Vol days."""
    by_period = {}
    for d in day_rows:
        dt = d["date"]
        yr = dt[:4]
        mo = int(dt[5:7])
        qtr = "%s-Q%d" % (yr, (mo - 1) // 3 + 1)
        by_period.setdefault(qtr, []).append(d["net_pnl_inr"])

    quarters = []
    for q in sorted(by_period.keys()):
        arr = by_period[q]
        quarters.append({
            "period": q, "sessions": len(arr),
            "net_pnl_inr": round(sum(arr), 2),
            "win_days_pct": round(100.0 * sum(1 for x in arr if x > 0) / len(arr), 1),
        })

    vol_split = {}
    if sessions_ref:
        rng_map = {}
        for s in sessions_ref:
            hi = max(b["h"] for b in s["bars"])
            lo = min(b["l"] for b in s["bars"])
            op = s["open"]
            rng_map[s["date"]] = ((hi - lo) / op * 100.0) if op > 0 else 0.0
        vals = [rng_map[d["date"]] for d in day_rows if d["date"] in rng_map]
        if len(vals) >= 4:
            med = statistics.median(vals)
            hi_v = [d["net_pnl_inr"] for d in day_rows if rng_map.get(d["date"], 0.0) >= med]
            lo_v = [d["net_pnl_inr"] for d in day_rows if rng_map.get(d["date"], 0.0) < med]
            vol_split = {
                "median_intraday_range_pct": round(med, 2),
                "high_vol_days": len(hi_v), "high_vol_net_inr": round(sum(hi_v), 2),
                "low_vol_days": len(lo_v), "low_vol_net_inr": round(sum(lo_v), 2),
            }
    return {"quarters": quarters, "volatility_regimes": vol_split}


def evaluate_promotion_gates(oos_summary, min_oos_sessions=60, min_oos_trades=40,
                             min_sharpe=1.2, min_pf=1.3, max_dd=15.0):
    """Apply hard Go-Live Promotion Gates strictly to untouched Out-of-Sample metrics."""
    n_sess = int(oos_summary.get("sessions_tested", oos_summary.get("sessions_overlapping", 0)))
    n_tr = oos_summary.get("trades_count")
    sharpe = float(oos_summary.get("sharpe", 0.0))
    pf = oos_summary.get("profit_factor")
    dd = float(oos_summary.get("max_drawdown_pct", 100.0))
    h1 = oos_summary.get("half1_net_inr")
    h2 = oos_summary.get("half2_net_inr")
    if h1 is None or h2 is None:
        days = oos_summary.get("days") or []
        mid = len(days) // 2
        h1 = round(sum(d["net_pnl_inr"] for d in days[:mid]), 2)
        h2 = round(sum(d["net_pnl_inr"] for d in days[mid:]), 2)

    checks = [
        {"gate": "oos_sessions", "required": ">= %d" % min_oos_sessions, "actual": n_sess,
         "passed": n_sess >= min_oos_sessions, "sample_gate": True},
        {"gate": "oos_sharpe", "required": ">= %.2f" % min_sharpe, "actual": sharpe,
         "passed": sharpe >= min_sharpe, "sample_gate": False},
        {"gate": "oos_max_dd_pct", "required": "<= %.1f%%" % max_dd, "actual": dd,
         "passed": dd <= max_dd, "sample_gate": False},
        {"gate": "oos_both_halves_positive", "required": "H1 > 0 and H2 > 0",
         "actual": "H1=%+.0f, H2=%+.0f" % (h1, h2),
         "passed": (h1 > 0 and h2 > 0), "sample_gate": False},
    ]
    if n_tr is not None:
        checks.insert(1, {"gate": "oos_trades", "required": ">= %d" % min_oos_trades, "actual": int(n_tr),
                          "passed": int(n_tr) >= min_oos_trades, "sample_gate": True})
    if pf is not None:
        checks.append({"gate": "oos_profit_factor", "required": ">= %.2f" % min_pf, "actual": float(pf),
                       "passed": float(pf) >= min_pf, "sample_gate": False})

    perf_ok = all(c["passed"] for c in checks if not c["sample_gate"])
    sample_ok = all(c["passed"] for c in checks if c["sample_gate"])
    if perf_ok and sample_ok:
        verdict = "PROMOTE"
        reason = "All out-of-sample performance, risk, stability, and sample-size gates passed."
    elif perf_ok and not sample_ok:
        verdict = "HOLD"
        reason = "Out-of-sample performance/risk gates passed, but sample size is too small; validate on 2-3 years of CSV data before live capital."
    else:
        verdict = "REJECT"
        failed = [c["gate"] for c in checks if not c["passed"] and not c["sample_gate"]]
        reason = "Failed out-of-sample gate(s): %s." % ", ".join(failed)
    return {"verdict": verdict, "reason": reason, "checks": checks}


def _slice_sessions_for_window(sessions, start_idx, end_idx, lookback):
    """Return slice with exact `lookback` warm-up sessions strictly preceding start_idx."""
    w_start = max(0, start_idx - lookback)
    return sessions[w_start:end_idx]


def run_walkforward_sleeve_a(sessions, symbol, lookback=14, train_frac=0.65, split_date=None,
                             folds=3, min_oos_sessions=60, min_oos_trades=40, **bt_kwargs):
    """Run strict IS/OOS + rolling walk-forward validation on Sleeve A (index_momentum)."""
    im = _load_sibling("index_momentum")
    usable_n = len(sessions) - lookback
    if usable_n < 10:
        raise ValError("need at least %d sessions for walk-forward (got %d)" % (lookback + 10, len(sessions)))

    if split_date:
        split_idx = next((i for i, s in enumerate(sessions) if s["date"] >= split_date), None)
        if split_idx is None or split_idx <= lookback + 2 or split_idx >= len(sessions) - 2:
            raise ValError("--split-date %s does not split sessions cleanly" % split_date)
    else:
        split_idx = lookback + max(5, int(round(usable_n * float(train_frac))))
        split_idx = min(split_idx, len(sessions) - 4)

    is_slice = sessions[:split_idx]
    oos_slice = _slice_sessions_for_window(sessions, split_idx, len(sessions), lookback)
    is_res = im.run_backtest(is_slice, symbol=symbol, lookback=lookback, **bt_kwargs)
    oos_res = im.run_backtest(oos_slice, symbol=symbol, lookback=lookback, **bt_kwargs)

    # Rolling OOS folds across usable sessions
    fold_results = []
    if folds and folds >= 2 and usable_n >= folds * 4:
        step = usable_n // folds
        for f in range(folds):
            f_start = lookback + f * step
            f_end = len(sessions) if f == folds - 1 else (lookback + (f + 1) * step)
            f_slice = _slice_sessions_for_window(sessions, f_start, f_end, lookback)
            fr = im.run_backtest(f_slice, symbol=symbol, lookback=lookback, **bt_kwargs)
            fold_results.append({
                "fold": f + 1, "date_range": fr["date_range"], "sessions": fr["sessions_tested"],
                "trades": fr["trades_count"], "net_pnl_inr": fr["net_pnl_inr"],
                "sharpe": fr["sharpe"], "max_drawdown_pct": fr["max_drawdown_pct"],
                "profit_factor": fr["profit_factor"],
            })

    regimes = _regime_breakdown(oos_res["days"], sessions_ref=sessions[split_idx:])
    gates = evaluate_promotion_gates(oos_res, min_oos_sessions=min_oos_sessions, min_oos_trades=min_oos_trades)
    return {
        "schema": "day-trader-walkforward/v1",
        "sleeve": "A",
        "symbol": symbol,
        "total_sessions": len(sessions),
        "split_date": sessions[split_idx]["date"],
        "in_sample": {k: v for k, v in is_res.items() if k not in ("trades", "days")},
        "out_of_sample": {k: v for k, v in oos_res.items() if k not in ("trades", "days")},
        "rolling_folds": fold_results,
        "oos_regimes": regimes,
        "gates": gates,
    }


def _filter_universe_dates(universe, allowed_dates):
    allow = set(allowed_dates)
    out = {}
    for sym, smap in universe.items():
        sub = {d: s for d, s in smap.items() if d in allow}
        if sub:
            out[sym] = sub
    return out


def run_walkforward_sleeve_b(universe, lookback=14, train_frac=0.65, split_date=None,
                             folds=3, min_oos_sessions=60, min_oos_trades=40, **bt_kwargs):
    """Run strict IS/OOS + rolling walk-forward validation on Sleeve B (stocks_in_play)."""
    sip = _load_sibling("stocks_in_play")
    date_counts = {}
    for smap in universe.values():
        for d in smap:
            date_counts[d] = date_counts.get(d, 0) + 1
    min_syms = max(1, len(universe) // 4)
    all_dates = sorted(d for d, cnt in date_counts.items() if cnt >= min_syms)
    usable_n = len(all_dates) - lookback
    if usable_n < 10:
        raise ValError("need at least %d trading dates across universe (got %d)" % (lookback + 10, len(all_dates)))

    if split_date:
        split_idx = next((i for i, d in enumerate(all_dates) if d >= split_date), None)
        if split_idx is None or split_idx <= lookback + 2 or split_idx >= len(all_dates) - 2:
            raise ValError("--split-date %s does not split universe dates cleanly" % split_date)
    else:
        split_idx = lookback + max(5, int(round(usable_n * float(train_frac))))
        split_idx = min(split_idx, len(all_dates) - 4)

    is_u = _filter_universe_dates(universe, all_dates[:split_idx])
    oos_u = _filter_universe_dates(universe, all_dates[max(0, split_idx - lookback):])
    is_res = sip.run_backtest(is_u, lookback=lookback, **bt_kwargs)
    oos_res = sip.run_backtest(oos_u, lookback=lookback, **bt_kwargs)

    fold_results = []
    if folds and folds >= 2 and usable_n >= folds * 4:
        step = usable_n // folds
        for f in range(folds):
            f_start = lookback + f * step
            f_end = len(all_dates) if f == folds - 1 else (lookback + (f + 1) * step)
            fu = _filter_universe_dates(universe, all_dates[max(0, f_start - lookback):f_end])
            fr = sip.run_backtest(fu, lookback=lookback, **bt_kwargs)
            fold_results.append({
                "fold": f + 1, "date_range": fr["date_range"], "sessions": fr["sessions_tested"],
                "trades": fr["trades_count"], "net_pnl_inr": fr["net_pnl_inr"],
                "sharpe": fr["sharpe"], "max_drawdown_pct": fr["max_drawdown_pct"],
                "profit_factor": fr["profit_factor"],
            })

    regimes = _regime_breakdown(oos_res["days"])
    gates = evaluate_promotion_gates(oos_res, min_oos_sessions=min_oos_sessions, min_oos_trades=min_oos_trades)
    return {
        "schema": "day-trader-walkforward/v1",
        "sleeve": "B",
        "symbol": "%d-stock universe" % len(universe),
        "total_sessions": len(all_dates),
        "split_date": all_dates[split_idx],
        "in_sample": {k: v for k, v in is_res.items() if k not in ("trades", "days")},
        "out_of_sample": {k: v for k, v in oos_res.items() if k not in ("trades", "days")},
        "rolling_folds": fold_results,
        "oos_regimes": regimes,
        "gates": gates,
    }


def run_walkforward_combined(sessions_a, sym_a, universe_b, capital=1000000.0, lookback=14,
                             train_frac=0.65, split_date=None, weight_a=0.65, weight_b=0.35,
                             min_oos_sessions=60, a_kwargs=None, b_kwargs=None):
    """Run strict IS/OOS walk-forward validation on the combined Sleeve A + Sleeve B portfolio."""
    im = _load_sibling("index_momentum")
    sip = _load_sibling("stocks_in_play")
    a_kw = dict(a_kwargs or {})
    b_kw = dict(b_kwargs or {})

    dates_a = {s["date"] for s in sessions_a}
    date_counts_b = {}
    for smap in universe_b.values():
        for d in smap:
            date_counts_b[d] = date_counts_b.get(d, 0) + 1
    min_syms_b = max(1, len(universe_b) // 4)
    dates_b = {d for d, cnt in date_counts_b.items() if cnt >= min_syms_b}
    common = sorted(dates_a & dates_b)
    if len(common) <= lookback + 8:
        raise ValError("need > %d overlapping sessions between Sleeve A and Sleeve B (got %d)" % (
            lookback + 8, len(common)))

    if split_date:
        split_idx = next((i for i, d in enumerate(common) if d >= split_date), None)
        if split_idx is None or split_idx <= lookback + 2 or split_idx >= len(common) - 2:
            raise ValError("--split-date %s does not split overlapping dates cleanly" % split_date)
    else:
        usable = len(common) - lookback
        split_idx = lookback + max(5, int(round(usable * float(train_frac))))
        split_idx = min(split_idx, len(common) - 4)

    split_d = common[split_idx]
    a_is = [s for s in sessions_a if s["date"] < split_d]
    a_oos_start = max(0, next((i for i, s in enumerate(sessions_a) if s["date"] >= split_d), 0) - lookback)
    a_oos = sessions_a[a_oos_start:]
    b_is = _filter_universe_dates(universe_b, common[:split_idx])
    b_oos = _filter_universe_dates(universe_b, common[max(0, split_idx - lookback):])

    ra_is = im.run_backtest(a_is, symbol=sym_a, capital=capital, lookback=lookback, **a_kw)
    rb_is = sip.run_backtest(b_is, capital=capital, lookback=lookback, **b_kw)
    comb_is = sip.combine_sleeves(ra_is, rb_is, weight_a=weight_a, weight_b=weight_b, capital=capital)

    ra_oos = im.run_backtest(a_oos, symbol=sym_a, capital=capital, lookback=lookback, **a_kw)
    rb_oos = sip.run_backtest(b_oos, capital=capital, lookback=lookback, **b_kw)
    comb_oos = sip.combine_sleeves(ra_oos, rb_oos, weight_a=weight_a, weight_b=weight_b, capital=capital)

    regimes = _regime_breakdown(comb_oos["days"])
    gates = evaluate_promotion_gates(comb_oos, min_oos_sessions=min_oos_sessions)
    return {
        "schema": "day-trader-walkforward/v1",
        "sleeve": "COMBINED (%.0f%% A / %.0f%% B)" % (weight_a * 100, weight_b * 100),
        "symbol": "%s + %d-stock SIP" % (sym_a, len(universe_b)),
        "total_sessions": len(common),
        "split_date": split_d,
        "in_sample": {k: v for k, v in comb_is.items() if k != "days"},
        "out_of_sample": {k: v for k, v in comb_oos.items() if k != "days"},
        "rolling_folds": [],
        "oos_regimes": regimes,
        "gates": gates,
    }


def format_walkforward_md(doc):
    is_s = doc["in_sample"]
    oos = doc["out_of_sample"]
    g = doc["gates"]
    lines = [
        "# Phase 3 Walk-Forward Validation Report (Sleeve %s: %s)" % (doc["sleeve"], doc["symbol"]),
        "",
        "- **Verdict**: **`%s`** - %s" % (g["verdict"], g["reason"]),
        "- **Total Sessions**: %d | **OOS Split Date**: `%s`" % (doc["total_sessions"], doc["split_date"]),
        "",
        "## In-Sample vs Untouched Out-of-Sample",
        "",
        "| Window | Range | Sessions | Net P&L (INR) | Avg/Day (INR) | Sharpe | Max DD | Calmar |",
        "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for label, s in (("In-Sample (Train)", is_s), ("Out-of-Sample (Test)", oos)):
        dr = "%s .. %s" % (s["date_range"][0], s["date_range"][1]) if s.get("date_range") else "n/a"
        ns = s.get("sessions_tested", s.get("sessions_overlapping", 0))
        lines.append("| %s | %s | %d | %s | %s | %.2f | %.2f%% | %.2f |" % (
            label, dr, ns, _fmt_inr(s["net_pnl_inr"], 0, True), _fmt_inr(s["avg_daily_net_inr"], 0, True),
            s["sharpe"], s["max_drawdown_pct"], s["calmar"]))
    lines.append("")
    lines.append("## Hard Go-Live Promotion Gates (Evaluated on OOS Only)")
    lines.append("")
    lines.append("| Gate | Required | Actual | Status |")
    lines.append("| --- | --- | --- | --- |")
    for c in g["checks"]:
        lines.append("| `%s` | %s | %s | **%s** |" % (
            c["gate"], c["required"], c["actual"], "PASS" if c["passed"] else "FAIL"))
    if doc.get("rolling_folds"):
        lines.append("")
        lines.append("## Rolling Walk-Forward Folds")
        lines.append("")
        lines.append("| Fold | Range | Sessions | Trades | Net P&L (INR) | Sharpe | Max DD | PF |")
        lines.append("| ---: | --- | ---: | ---: | ---: | ---: | ---: | ---: |")
        for f in doc["rolling_folds"]:
            dr = "%s .. %s" % (f["date_range"][0], f["date_range"][1]) if f.get("date_range") else "n/a"
            lines.append("| %d | %s | %d | %d | %s | %.2f | %.2f%% | %.2f |" % (
                f["fold"], dr, f["sessions"], f["trades"], _fmt_inr(f["net_pnl_inr"], 0, True),
                f["sharpe"], f["max_drawdown_pct"], f["profit_factor"]))
    reg = doc.get("oos_regimes") or {}
    if reg.get("quarters"):
        lines.append("")
        lines.append("## OOS Quarterly Breakdown")
        lines.append("")
        lines.append("| Quarter | Sessions | Net P&L (INR) | Green Days % |")
        lines.append("| --- | ---: | ---: | ---: |")
        for q in reg["quarters"]:
            lines.append("| %s | %d | %s | %.1f%% |" % (
                q["period"], q["sessions"], _fmt_inr(q["net_pnl_inr"], 0, True), q["win_days_pct"]))
    vs = reg.get("volatility_regimes") or {}
    if vs:
        lines.append("")
        lines.append("- **OOS Volatility Split** (median daily range %.2f%%): High-Vol (%d days) = INR %s | Low-Vol (%d days) = INR %s" % (
            vs["median_intraday_range_pct"], vs["high_vol_days"], _fmt_inr(vs["high_vol_net_inr"], 0, True),
            vs["low_vol_days"], _fmt_inr(vs["low_vol_net_inr"], 0, True)))
    lines.append("")
    lines.append("Education and research tooling, not financial advice.")
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------- CLI

def cmd_import_csv(a):
    res = import_csv_source(
        a.in_path, a.out, symbol_filter=a.symbol_filter,
        shift_minutes=a.shift_minutes, date_order=a.date_order,
    )
    if a.json:
        print(json.dumps(res, indent=2))
    else:
        print("Imported %d file(s) -> %s (%d 5m bars across %d NSE sessions: %s .. %s%s)" % (
            res["files_read"], res["out"], res["bars_5m"], res["sessions"],
            res["date_range"][0], res["date_range"][1],
            ", resampled from sub-5m" if res["resampled_from_sub5m"] else ""))
    return 0


def cmd_download_kite(a):
    res = download_kite_5m(a.symbol, a.from_date, a.to_date, a.out,
                           exchange=a.exchange, token=a.token, pause=a.pause)
    if a.json:
        print(json.dumps(res, indent=2))
    else:
        print("Kite downloaded %s (%d chunks) -> %s (%d 5m bars, %d sessions: %s .. %s)" % (
            res["symbol"], res["chunks"], res["out"], res["bars_5m"], res["sessions"],
            res["date_range"][0], res["date_range"][1]))
    return 0


def cmd_download_upstox(a):
    res = download_upstox_5m(a.instrument_key, a.from_date, a.to_date, a.out, pause=a.pause)
    if a.json:
        print(json.dumps(res, indent=2))
    else:
        print("Upstox v3 downloaded %s (%d chunks) -> %s (%d 5m bars, %d sessions: %s .. %s)" % (
            res["instrument_key"], res["chunks"], res["out"], res["bars_5m"], res["sessions"],
            res["date_range"][0], res["date_range"][1]))
    return 0


def cmd_merge_yahoo(a):
    syms = [s.strip() for s in re.split(r"[,\s]+", a.symbols) if s.strip()]
    if not syms:
        raise ValError("provide --symbols BANKBEES,NIFTYBEES")
    rep = merge_yahoo_archive(syms, a.out, offline_dir=a.offline, pause=a.pause)
    if a.json:
        print(json.dumps(rep, indent=2))
    else:
        for r in rep:
            print("%-10s -> %s (+%d new bars, total %d bars / %d sessions: %s)" % (
                r["symbol"], r["path"], r["added"], r["bars_after"], r["sessions"],
                " .. ".join(r["date_range"]) if r["date_range"] else "none"))
    return 0


def cmd_walkforward(a):
    im = _load_sibling("index_momentum")
    sip = _load_sibling("stocks_in_play")
    if a.sleeve == "a":
        if a.csv:
            sym, sess = im.load_csv_sessions(a.csv, symbol_hint=a.symbol or os.path.basename(a.csv).split(".")[0])
        elif a.data:
            sym, sess = im.load_yahoo_sessions(a.data)
            if a.symbol:
                sym = im.normalize_symbol(a.symbol)
        else:
            raise ValError("--sleeve a needs --csv FILE or --data FILE")
        doc = run_walkforward_sleeve_a(
            sess, symbol=sym, capital=a.capital, lookback=a.lookback,
            train_frac=a.train_frac, split_date=a.split_date, folds=a.folds,
            min_oos_sessions=a.min_oos_sessions, min_oos_trades=a.min_oos_trades,
            vm=a.vm, checkpoint_min=a.checkpoint_min, instrument=a.instrument,
            max_leverage=a.max_leverage, slippage_bps=a.slippage_bps,
            flat_by="15:25" if a.instrument == "futures" else "15:15",
        )
    elif a.sleeve == "b":
        if not a.dir:
            raise ValError("--sleeve b needs --dir FOLDER")
        univ = sip.load_universe_dir(a.dir)
        doc = run_walkforward_sleeve_b(
            univ, capital=a.capital, lookback=a.lookback,
            train_frac=a.train_frac, split_date=a.split_date, folds=a.folds,
            min_oos_sessions=a.min_oos_sessions, min_oos_trades=a.min_oos_trades,
            min_rvol=a.min_rvol, stop_atr_frac=a.stop_atr_frac, entry_mode="close",
            max_leverage=a.max_leverage, slippage_bps=a.b_slippage_bps,
        )
    else:
        if not (a.a_csv or a.a_data) or not a.b_dir:
            raise ValError("--sleeve combined needs (--a-csv or --a-data) and --b-dir")
        if a.a_csv:
            sym_a, sess_a = im.load_csv_sessions(a.a_csv, symbol_hint=a.symbol or "BANKBEES")
        else:
            sym_a, sess_a = im.load_yahoo_sessions(a.a_data)
        univ_b = sip.load_universe_dir(a.b_dir)
        doc = run_walkforward_combined(
            sess_a, sym_a, univ_b, capital=a.capital, lookback=a.lookback,
            train_frac=a.train_frac, split_date=a.split_date,
            weight_a=a.weight_a, weight_b=a.weight_b,
            min_oos_sessions=a.min_oos_sessions,
            a_kwargs=dict(vm=a.vm, checkpoint_min=a.checkpoint_min, instrument=a.instrument,
                          max_leverage=a.max_leverage, slippage_bps=a.slippage_bps,
                          flat_by="15:25" if a.instrument == "futures" else "15:15"),
            b_kwargs=dict(min_rvol=a.min_rvol, stop_atr_frac=a.stop_atr_frac, entry_mode="close",
                          max_leverage=a.max_leverage, slippage_bps=a.b_slippage_bps),
        )

    md = format_walkforward_md(doc)
    if a.out:
        os.makedirs(a.out, exist_ok=True)
        with open(os.path.join(a.out, "walkforward.json"), "w", encoding="utf-8") as fh:
            json.dump(doc, fh, indent=2)
            fh.write("\n")
        with open(os.path.join(a.out, "walkforward.md"), "w", encoding="utf-8") as fh:
            fh.write(md)
    if a.json:
        print(json.dumps(doc, indent=2))
    else:
        print(md)
    return 0 if doc["gates"]["verdict"] == "PROMOTE" else 1


def build_parser():
    ap = argparse.ArgumentParser(description="Phase 3: Multi-Year NSE Data Downloader & Walk-Forward Validator.")
    sub = ap.add_subparsers(dest="cmd")

    p = sub.add_parser("import-csv", help="normalize/resample any Kaggle/GitHub/broker CSV(s) into 5m NSE .csv.gz")
    p.add_argument("--in", dest="in_path", required=True, help="CSV/TXT file or folder to walk recursively")
    p.add_argument("--out", required=True, help="output .csv or .csv.gz path")
    p.add_argument("--symbol-filter", help="keep only rows matching this Symbol column value")
    p.add_argument("--shift-minutes", type=int, default=0,
                   help="shift raw timestamps by N minutes (use -1 for bar-END 09:16..15:30 files)")
    p.add_argument("--date-order", choices=["auto", "dmy", "mdy"], default="auto",
                   help="slash/dash date order for non-ISO CSVs (default auto: infer once per file, fallback dmy)")
    p.add_argument("--json", action="store_true")

    p = sub.add_parser("download-kite", help="download multi-year 5m bars via Zerodha Kite Historical API v3")
    p.add_argument("--symbol", required=True, help="NSE tradingsymbol (e.g. BANKBEES, RELIANCE, 'NIFTY BANK')")
    p.add_argument("--exchange", default="NSE")
    p.add_argument("--token", help="numeric Kite instrument_token (optional; auto-resolved if omitted)")
    p.add_argument("--from", dest="from_date", required=True, help="YYYY-MM-DD")
    p.add_argument("--to", dest="to_date", required=True, help="YYYY-MM-DD")
    p.add_argument("--pause", type=float, default=0.4)
    p.add_argument("--out", required=True, help="output .csv.gz path")
    p.add_argument("--json", action="store_true")

    p = sub.add_parser("download-upstox", help="download multi-year 5m bars via FREE Upstox v3 Historical API (from Jan 2022)")
    p.add_argument("--instrument-key", required=True, help='e.g. "NSE_EQ|INF204K01560" or "NSE_INDEX|Nifty Bank"')
    p.add_argument("--from", dest="from_date", required=True, help="YYYY-MM-DD")
    p.add_argument("--to", dest="to_date", required=True, help="YYYY-MM-DD")
    p.add_argument("--pause", type=float, default=0.35)
    p.add_argument("--out", required=True, help="output .csv.gz path")
    p.add_argument("--json", action="store_true")

    p = sub.add_parser("merge-yahoo", help="incrementally merge 60d Yahoo .NS fetches into local .csv.gz archives")
    p.add_argument("--symbols", required=True, help="comma/space separated symbols (e.g. BANKBEES,NIFTYBEES)")
    p.add_argument("--out", required=True, help="archive directory")
    p.add_argument("--offline", help="optional folder of saved Yahoo .json(.gz) files instead of network")
    p.add_argument("--pause", type=float, default=0.4)
    p.add_argument("--json", action="store_true")

    p = sub.add_parser("walkforward", help="run strict IS/OOS + rolling walk-forward validation & Go-Live gates")
    p.add_argument("--sleeve", choices=["a", "b", "combined"], required=True)
    p.add_argument("--csv", help="Sleeve A 5m CSV(.gz)")
    p.add_argument("--data", help="Sleeve A Yahoo 5m JSON(.gz)")
    p.add_argument("--dir", help="Sleeve B folder of 5m CSV/JSON files")
    p.add_argument("--a-csv", help="Combined mode: Sleeve A 5m CSV(.gz)")
    p.add_argument("--a-data", help="Combined mode: Sleeve A Yahoo 5m JSON(.gz)")
    p.add_argument("--b-dir", help="Combined mode: Sleeve B folder")
    p.add_argument("--symbol", help="symbol label override")
    p.add_argument("--capital", type=float, default=1000000.0)
    p.add_argument("--lookback", type=int, default=14)
    p.add_argument("--train-frac", type=float, default=0.65)
    p.add_argument("--split-date", help="explicit OOS start date YYYY-MM-DD")
    p.add_argument("--folds", type=int, default=3)
    p.add_argument("--min-oos-sessions", type=int, default=60)
    p.add_argument("--min-oos-trades", type=int, default=40)
    p.add_argument("--instrument", choices=["mis", "futures"], default="futures")
    p.add_argument("--max-leverage", type=float, default=3.0)
    p.add_argument("--vm", type=float, default=1.0)
    p.add_argument("--checkpoint-min", type=int, default=15)
    p.add_argument("--slippage-bps", type=float, default=3.0)
    p.add_argument("--min-rvol", type=float, default=1.5)
    p.add_argument("--stop-atr-frac", type=float, default=0.20)
    p.add_argument("--b-slippage-bps", type=float, default=5.0)
    p.add_argument("--weight-a", type=float, default=0.65)
    p.add_argument("--weight-b", type=float, default=0.35)
    p.add_argument("--out", help="optional folder to save walkforward.json and walkforward.md")
    p.add_argument("--json", action="store_true")
    return ap


def main(argv=None):
    ap = build_parser()
    a = ap.parse_args(argv)
    if not a.cmd:
        ap.print_help()
        return 2
    try:
        return {
            "import-csv": cmd_import_csv,
            "download-kite": cmd_download_kite,
            "download-upstox": cmd_download_upstox,
            "merge-yahoo": cmd_merge_yahoo,
            "walkforward": cmd_walkforward,
        }[a.cmd](a)
    except Exception as exc:
        # Siblings are loaded lazily by the commands that need them, so only
        # their error types that were actually loaded can be raised here.
        handled = (ValError,) + tuple(
            getattr(mod, attr) for mod in _MODS.values()
            for attr in ("IMError", "SIPError") if hasattr(mod, attr))
        if not isinstance(exc, handled):
            raise
        print("error: %s" % exc, file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
