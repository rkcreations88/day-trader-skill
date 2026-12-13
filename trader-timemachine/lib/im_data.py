"""Yahoo 60d/5m and multi-year CSV session loaders for Sleeve A (index_momentum)."""

import csv
import datetime
import gzip
import json
import os

from lib.nse_common import (
    CLOSE_TIME, MAX_FILLED_BARS, OPEN_TIME, SESSION_SLOTS,
    fetch_yahoo_chart, normalize_symbol, parse_csv_ist, to_ist, utc_of,
)

PAUSE = 0.5
_FACADE = None


class IMError(Exception):
    pass


def bind_facade(d):
    global _FACADE
    _FACADE = d


def fetch_yahoo_60d_5m(sym):
    uopen = _FACADE.get("_urlopen") if isinstance(_FACADE, dict) else None
    slp = _FACADE.get("_sleep") if isinstance(_FACADE, dict) else None
    return fetch_yahoo_chart(sym, "60d", "5m", IMError, pause=PAUSE, urlopen_fn=uopen, sleep_fn=slp)


def group_into_sessions(raw_bars):
    """Group (ist_dt, o, h, l, c, v) into complete 75-slot NSE sessions (09:15..15:30 IST)."""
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
        day_open, day_close = bars[0]["o"], bars[-1]["c"]
        sessions.append({
            "date": d.isoformat(), "open": day_open, "close": day_close,
            "prev_close": prev_close if prev_close is not None else day_open,
            "bars": bars, "filled_bars": SESSION_SLOTS - len(smap),
        })
        prev_close = day_close
    return sessions


def load_yahoo_sessions(path):
    """Load Yahoo v8 5m chart (.json or .json.gz) -> (symbol, ordered list of sessions)."""
    opener = gzip.open if path.endswith(".gz") else open
    try:
        with opener(path, "rt", encoding="utf-8") as fh:
            doc = json.load(fh)
    except (OSError, ValueError) as exc:
        raise IMError("could not read %s: %s" % (path, exc))
    res = ((doc.get("chart") or {}).get("result") or []) if isinstance(doc, dict) else []
    if not res:
        raise IMError("no chart.result in %s" % path)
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
    return sym, group_into_sessions(raw)


def load_csv_sessions(path, symbol_hint="INDEX"):
    """Load 5m OHLCV CSV (Kite Historical API / NSE vendor format) -> (symbol, sessions)."""
    opener = gzip.open if path.endswith(".gz") else open
    try:
        with opener(path, "rt", encoding="utf-8-sig") as fh:
            reader = csv.DictReader(fh)
            if not reader.fieldnames:
                raise IMError("empty CSV %s" % path)
            cols = {c.strip().lower(): c for c in reader.fieldnames if c}
            t_col = cols.get("timestamp") or cols.get("date") or cols.get("datetime") or cols.get("time")
            for req in ("open", "high", "low", "close"):
                if req not in cols:
                    raise IMError("CSV %s missing column %r" % (path, req))
            if not t_col:
                raise IMError("CSV %s missing timestamp/date/datetime column" % path)
            v_col = cols.get("volume") or cols.get("vol")
            raw = []
            for row in reader:
                ist = parse_csv_ist(row.get(t_col))
                if ist is None:
                    continue
                try:
                    raw.append((
                        ist, float(row[cols["open"]]), float(row[cols["high"]]),
                        float(row[cols["low"]]), float(row[cols["close"]]),
                        int(float(row[v_col])) if (v_col and row.get(v_col) not in (None, "")) else 0,
                    ))
                except (ValueError, TypeError):
                    continue
    except OSError as exc:
        raise IMError("could not read CSV %s: %s" % (path, exc))
    return normalize_symbol(symbol_hint), group_into_sessions(raw)
