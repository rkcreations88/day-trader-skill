"""Yahoo 60d/5m and multi-year CSV universe loaders for Sleeve B (stocks_in_play)."""

import csv
import datetime
import gzip
import json
import os

from lib.nse_common import (
    CLOSE_TIME, MAX_FILLED_BARS, OPEN_TIME, SESSION_SLOTS,
    fetch_yahoo_chart, normalize_symbol, parse_csv_ist, to_ist, utc_of,
)

PAUSE = 0.25
_FACADE = None


class SIPError(Exception):
    pass


def bind_facade(d):
    global _FACADE
    _FACADE = d


def fetch_yahoo_60d_5m(sym):
    uopen = _FACADE.get("_urlopen") if isinstance(_FACADE, dict) else None
    slp = _FACADE.get("_sleep") if isinstance(_FACADE, dict) else None
    return fetch_yahoo_chart(sym, "60d", "5m", SIPError, pause=PAUSE, urlopen_fn=uopen, sleep_fn=slp)


def group_sessions(raw_bars):
    """Group (ist_dt, o, h, l, c, v) into complete 75-slot NSE sessions with TR and opening vols."""
    by_day = {}
    for ist, o_f, h_f, l_f, c_f, v_i in raw_bars:
        if ist.second or ist.minute % 5 or ist.time() < OPEN_TIME or ist.time() >= CLOSE_TIME:
            continue
        slot = ((ist.hour * 60 + ist.minute) - (9 * 60 + 15)) // 5
        if 0 <= slot < SESSION_SLOTS:
            by_day.setdefault(ist.date(), {})[slot] = {
                "slot": slot, "start": ist, "end": ist + datetime.timedelta(minutes=5),
                "o": o_f, "h": h_f, "l": l_f, "c": c_f, "v": max(0, v_i),
            }
    sessions, prev_close = [], None
    for d in sorted(by_day):
        smap = by_day[d]
        if 0 not in smap or (SESSION_SLOTS - len(smap)) > MAX_FILLED_BARS:
            continue
        bars, last_c = [], smap[0]["c"]
        for k in range(SESSION_SLOTS):
            if k in smap:
                b = smap[k]; last_c = b["c"]; bars.append(b)
            else:
                st = datetime.datetime.combine(d, OPEN_TIME) + datetime.timedelta(minutes=5 * k)
                bars.append({"slot": k, "start": st, "end": st + datetime.timedelta(minutes=5),
                             "o": last_c, "h": last_c, "l": last_c, "c": last_c, "v": 0, "filled": True})
        day_hi, day_lo, day_cl = max(b["h"] for b in bars), min(b["l"] for b in bars), bars[-1]["c"]
        pc = prev_close if prev_close is not None else bars[0]["o"]
        sessions.append({
            "date": d.isoformat(), "open": bars[0]["o"], "high": day_hi, "low": day_lo,
            "close": day_cl, "prev_close": pc,
            "tr": max(day_hi - day_lo, abs(day_hi - pc), abs(day_lo - pc)),
            "volume": sum(b["v"] for b in bars),
            "bar0_vol": bars[0]["v"], "bar1_vol": bars[1]["v"] if len(bars) > 1 else 0,
            "bars": bars,
        })
        prev_close = day_cl
    return sessions


def load_yahoo_file(path):
    opener = gzip.open if path.endswith(".gz") else open
    with opener(path, "rt", encoding="utf-8") as fh:
        doc = json.load(fh)
    res = ((doc.get("chart") or {}).get("result") or []) if isinstance(doc, dict) else []
    if not res:
        return None, []
    r0 = res[0] or {}
    sym = normalize_symbol((r0.get("meta") or {}).get("symbol") or os.path.basename(path).split(".")[0])
    stamps = r0.get("timestamp") or []
    q = ((r0.get("indicators") or {}).get("quote") or [{}])[0] or {}
    o_a, h_a, l_a, c_a, v_a = (q.get(k) or [] for k in ("open", "high", "low", "close", "volume"))
    raw = []
    for i, ts in enumerate(stamps):
        if ts is None or i >= len(c_a) or c_a[i] is None:
            continue
        c_f = float(c_a[i])
        o_f = float(o_a[i]) if i < len(o_a) and o_a[i] is not None else c_f
        h_f = float(h_a[i]) if i < len(h_a) and h_a[i] is not None else c_f
        l_f = float(l_a[i]) if i < len(l_a) and l_a[i] is not None else c_f
        v_i = int(v_a[i]) if i < len(v_a) and v_a[i] is not None else 0
        raw.append((to_ist(utc_of(ts)), o_f, h_f, l_f, c_f, v_i))
    return sym, group_sessions(raw)


def load_csv_file(path):
    opener = gzip.open if path.endswith(".gz") else open
    sym = normalize_symbol(os.path.basename(path).split(".")[0])
    raw = []
    with opener(path, "rt", encoding="utf-8-sig") as fh:
        reader = csv.DictReader(fh)
        cols = {c.strip().lower(): c for c in (reader.fieldnames or []) if c}
        t_col = cols.get("timestamp") or cols.get("date") or cols.get("datetime") or cols.get("time")
        v_col = cols.get("volume") or cols.get("vol")
        if not t_col or not all(k in cols for k in ("open", "high", "low", "close")):
            return sym, []
        for row in reader:
            ist = parse_csv_ist(row.get(t_col))
            if ist is None:
                continue
            try:
                raw.append((ist, float(row[cols["open"]]), float(row[cols["high"]]),
                            float(row[cols["low"]]), float(row[cols["close"]]),
                            int(float(row[v_col])) if (v_col and row.get(v_col)) else 0))
            except (ValueError, TypeError):
                continue
    return sym, group_sessions(raw)


def load_universe_dir(folder):
    """Load all .json(.gz) or .csv(.gz) files in folder -> {SYM: {date: session}}."""
    if not os.path.isdir(folder):
        raise SIPError("folder not found: %s" % folder)
    universe = {}
    for name in sorted(os.listdir(folder)):
        p = os.path.join(folder, name)
        if not os.path.isfile(p):
            continue
        if name.endswith((".json", ".json.gz")) and name != "manifest.json":
            try:
                sym, sess = load_yahoo_file(p)
            except (OSError, ValueError):
                continue
        elif name.endswith((".csv", ".csv.gz")):
            try:
                sym, sess = load_csv_file(p)
            except (OSError, ValueError):
                continue
        else:
            continue
        if sym and not sym.startswith("^") and sess:
            universe[sym] = {s["date"]: s for s in sess}
    if not universe:
        raise SIPError("no valid symbol 5m files found in %s" % folder)
    return universe
