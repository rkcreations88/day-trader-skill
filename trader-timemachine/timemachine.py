#!/usr/bin/env python3
"""Time Machine for trader-timemachine (NSE India). Standard library only.

Replays a planned NSE day trade before you risk a rupee: 10,000 simulated runs
of the rest of the session from your entry, plus the same rule on every past
session in the data.

    python3 timemachine.py run                          # trader/plan.json, 10,000 replays, seed 19
    python3 timemachine.py run --write                  # also save trader/timemachine.json
    python3 timemachine.py run --until 15:15            # stop each replay at your flat-by time
    python3 timemachine.py run --seed 7 --replays 20000 --json
    python3 timemachine.py run --symbol RELIANCE --date 2026-12-11 --entry 1285.50 \\
        --stop 1278.00 --target 1293.00 --entry-time "10:00 AM"
    python3 timemachine.py chart                        # ASCII fan chart of the replays
    python3 timemachine.py chart --from trader/timemachine.json

How the replays work:
  1. Fetch 60 days of 5-minute NSE bars (Yahoo v8 chart on <SYMBOL>.NS,
     range=60d interval=5m; one request). Keep only FULL NSE sessions before
     the plan's date: 75 bars, 9:15 to 15:30 IST. Up to 6 null Yahoo bars a
     day are filled flat at the previous close; bigger gaps, special sessions
     and today are left out.
  2. The pool: for every bar slot 1..74 of the day, each past session's bar as
     ratios to the previous bar's close: (open, high, low, close) / prev close.
  3. One replay starts at the entry price and walks the rest of the session.
     For each bar i it picks a slot j = i + randint(-window, window), kept in
     1..74, then one past bar from pool[j] (random.choice), and scales it to
     the current price. The stop is checked before the target in every bar,
     so a bar that touches both counts as the stop (the conservative call).
  4. Outcomes: "target" or "stop" (whichever was touched first), or "neither"
     when the trade is still open at --until (default 15:30 IST, the NSE close).
     "green" = target first, or above the entry at --until (below for a sell).
     R = the target's R at the target, -1 at the stop, otherwise
     (price at --until - entry) / risk. A gap or circuit lock through the stop
     still counts -1R here; a real fill can be worse.
  5. The price at --until: median and the 5th to 95th percentile of all
     replays. The fan chart uses a second run of 2,000 paths with the same seed.
  6. History: the plan's own rule (opening-range breakout with the same
     opening range, stop rule and target R) re-run on every past full session.

5-minute bars only: Yahoo keeps 60 days of 5-min bars but only about 7 days of
1-min bars. Refuses when there are fewer than 20 full sessions or the entry bar
is not in the data. Same plan, same data and same --seed give the same numbers.

Data: https://query2.finance.yahoo.com/v8/finance/chart/<SYM>.NS?range=60d&interval=5m
--offline FILE reads a saved chart JSON (.json or .json.gz) instead.
Times are IST (UTC+05:30, no DST); --now "2026-12-11 10:00" pins the clock.
"""

import argparse
import datetime
import gzip
import json
import math
import os
import random
import re
import statistics
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

UA = "Mozilla/5.0 (compatible; day-trader-skill/2.0-nse; +https://github.com/rkcreations88/day-trader-skill)"
PAUSE = 0.5          # seconds between requests: be polite to free endpoints
BACKOFF = 5.0        # seconds to wait once after a 429
HOSTS = ("query2", "query1")
INTERVAL = 300       # 5-minute bars, in seconds
SESSION_BARS = 75    # 9:15 to 15:30 IST in 5-minute bars
OPEN_MIN = 9 * 60 + 15
CLOSE_MIN = 15 * 60 + 30
MIN_SESSIONS = 20
MAX_FILLED_BARS = 6
SAMPLE_PATHS = 160
BAND_PATHS = 2000
BAND_Q = (0.05, 0.25, 0.5, 0.75, 0.95)
HIST_BINS = 24
COIN_FLIP = 0.05
STRONG = 0.15
MANY_NEITHER = 0.40
DEFAULT_NO_ENTRIES_BEFORE = "09:30"
DEFAULT_NO_ENTRIES_AFTER = "15:00"
EPOCH = datetime.datetime(1970, 1, 1)
IST_OFFSET = datetime.timedelta(hours=5, minutes=30)
WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
NSE_SYMBOL_RE = re.compile(r"^[A-Z0-9][A-Z0-9&-]{0,19}$")


class TMError(Exception):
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
        raise TMError('--now wants a time like "2026-12-11 10:00" (IST) or ...Z (UTC)')
    if dt.tzinfo is None:
        return ist_to_utc(dt)
    return (dt - dt.utcoffset()).replace(tzinfo=None)


def utc_of(ts):
    return EPOCH + datetime.timedelta(seconds=int(ts))


def parse_clock(text, what):
    """'10:00 AM', '10:00am', '15:15' or '3:15' (a bare 1 to 8 o'clock means p.m.) -> minutes after midnight."""
    m = re.match(r"^\s*(\d{1,2}):(\d{2})\s*(?:([AaPp])\.?\s*[Mm]\.?)?\s*$", str(text or ""))
    if not m:
        raise TMError("%s wants an IST time like 10:00 AM or 15:15, not %r" % (what, text))
    h, mi, ap = int(m.group(1)), int(m.group(2)), (m.group(3) or "").lower()
    if mi > 59 or h > 23 or (ap and not 1 <= h <= 12):
        raise TMError("%s %r is not a clock time" % (what, text))
    if ap == "p" and h != 12:
        h += 12
    elif ap == "a" and h == 12:
        h = 0
    elif not ap and 1 <= h <= 8:
        h += 12
    return h * 60 + mi


def clock12(minutes):
    h, m = divmod(minutes, 60)
    return "%d:%02d %s" % (h % 12 or 12, m, "AM" if h < 12 else "PM")


def clock24(minutes):
    return "%02d:%02d" % divmod(minutes, 60)


# ---------------------------------------------------------------- symbols & data

def normalize_symbol(sym):
    s = (sym or "").strip().upper()
    for pfx in ("NSE:", "BSE:", "NFO:", "BFO:"):
        if s.startswith(pfx):
            s = s[len(pfx):]
            break
    if s.endswith(".NS") or s.endswith(".BO"):
        s = s[:-3]
    return s


def chart_url(sym, host="query2"):
    ysym = normalize_symbol(sym) + ".NS"
    return "https://%s.finance.yahoo.com/v8/finance/chart/%s?range=60d&interval=5m" % (
        host, urllib.parse.quote(ysym, safe="."))


def _sleep(seconds):
    time.sleep(seconds)


def _get(url, timeout=20):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "replace")


def fetch_chart(sym):
    """One request for 60 days of 5-min NSE bars. query2 first, one retry after a 429,
    then query1 on 429 or 5xx."""
    ns = normalize_symbol(sym)
    last = None
    for n, host in enumerate(HOSTS):
        if n:
            _sleep(PAUSE)
        for attempt in (0, 1):
            url = chart_url(ns, host)
            try:
                return _get(url)
            except urllib.error.HTTPError as e:
                last = e.code
                try:
                    e.close()
                except Exception:
                    pass
                if e.code == 429 and attempt == 0:
                    _sleep(BACKOFF)
                    continue
                if e.code == 429 or e.code >= 500:
                    break
                if e.code == 404:
                    raise TMError("Yahoo has no chart for %s.NS (HTTP 404): check the NSE symbol" % ns)
                raise TMError("Yahoo answered HTTP %d for %s.NS" % (e.code, ns))
            except urllib.error.URLError as e:
                raise TMError("could not reach Yahoo: %s" % e.reason)
            except OSError as e:
                raise TMError("could not reach Yahoo: %s" % e)
    if last == 429:
        raise TMError("Yahoo is rate limiting (HTTP 429). Wait a minute and run it again.")
    raise TMError("Yahoo answered HTTP %s for %s.NS on both hosts. Try again later." % (last, ns))


def read_offline(path, sym):
    """A saved Yahoo chart file (.json or .json.gz), or a folder holding <SYM>-60d5m.json(.gz)."""
    ns = normalize_symbol(sym)
    if os.path.isdir(path):
        for name in ("%s-60d5m.json" % ns, "%s-60d5m.json.gz" % ns, "%s.NS-60d5m.json" % ns, "%s.NS-60d5m.json.gz" % ns):
            if os.path.exists(os.path.join(path, name)):
                path = os.path.join(path, name)
                break
        else:
            raise TMError("no %s-60d5m.json(.gz) in %s" % (ns, path))
    if not os.path.exists(path):
        raise TMError("no offline chart file %s" % path)
    opener = gzip.open if path.endswith(".gz") else open
    try:
        with opener(path, "rt", encoding="utf-8") as fh:
            return fh.read()
    except OSError as e:
        raise TMError("could not read %s: %s" % (path, e))


def chart_result(text, sym):
    ns = normalize_symbol(sym)
    try:
        data = json.loads(text)
    except ValueError:
        raise TMError("Yahoo returned something that is not JSON for %s" % ns)
    chart = data.get("chart") if isinstance(data, dict) else None
    if not isinstance(chart, dict):
        raise TMError("Yahoo returned something unexpected for %s" % ns)
    res = chart.get("result")
    if not res:
        err = chart.get("error") or {}
        raise TMError("Yahoo has no data for %s: %s" % (ns, err.get("description") or "unknown symbol"))
    return res[0]


def parse_bars(result, now_utc):
    """Yahoo chart result -> (meta, bars, dropped). Regular-session 5-min NSE bars only
    (9:15 to 15:30 IST, 75 bars), oldest first."""
    meta = result.get("meta") or {}
    stamps = result.get("timestamp") or []
    q = ((result.get("indicators") or {}).get("quote") or [{}])[0] or {}
    cols = [q.get(k) or [] for k in ("open", "high", "low", "close", "volume")]
    as_of = now_utc
    rmt = meta.get("regularMarketTime")
    if isinstance(rmt, (int, float)) and utc_of(rmt) < as_of:
        as_of = utc_of(rmt)
    dropped = {"no_price": 0, "off_grid": 0, "not_complete": 0, "outside_hours": 0}
    bars = {}
    for i, ts in enumerate(stamps):
        o, h, l, c, v = [col[i] if i < len(col) else None for col in cols]
        if ts is None or None in (o, h, l, c):
            dropped["no_price"] += 1
            continue
        ts = int(ts)
        if ts % INTERVAL:
            dropped["off_grid"] += 1
            continue
        start = utc_of(ts)
        local = to_ist(start)
        mins = local.hour * 60 + local.minute - OPEN_MIN
        if mins < 0 or mins >= SESSION_BARS * 5:
            dropped["outside_hours"] += 1
            continue
        if start + datetime.timedelta(seconds=INTERVAL) > as_of:
            dropped["not_complete"] += 1
            continue
        bars[ts] = {"date": local.date().isoformat(), "slot": mins // 5, "start": local.strftime("%H:%M"),
                    "o": o, "h": h, "l": l, "c": c, "v": v or 0}
    return meta, [bars[t] for t in sorted(bars)], dropped


def split_sessions(bars):
    days = {}
    for b in bars:
        days.setdefault(b["date"], {})[b["slot"]] = b
    return days


def _flat_bar(prev, slot):
    pc = prev["c"]
    return {"date": prev["date"], "slot": slot, "start": clock24(OPEN_MIN + 5 * slot),
            "o": pc, "h": pc, "l": pc, "c": pc, "v": 0, "filled": True}


def full_sessions(days, before, max_fill=MAX_FILLED_BARS):
    """Full NSE sessions (75 bars) strictly before the plan's date, oldest first.

    Yahoo's .NS 5-minute data routinely has null bars (most days at 15:20, often
    15:15/15:25). A session with its first bar and at most max_fill missing bars
    is kept, each gap filled with a flat bar at the previous close.
    """
    full, short, filled = [], [], []
    for d in sorted(days):
        if d >= before:
            continue
        s = days[d]
        missing = [i for i in range(SESSION_BARS) if i not in s]
        if missing and (0 in missing or len(missing) > max_fill):
            short.append({"date": d, "bars": len(s)})
            continue
        rows = []
        for i in range(SESSION_BARS):
            rows.append(s[i] if i in s else _flat_bar(rows[-1], i))
        if missing:
            filled.append({"date": d, "bars_filled": len(missing)})
        full.append((d, rows))
    return full, short, filled


# ---------------------------------------------------------------- the simulation

def build_pool(sessions):
    pool = [[] for _ in range(SESSION_BARS)]
    for _, D in sessions:
        for i in range(1, SESSION_BARS):
            pc = D[i - 1]["c"]
            pool[i].append((D[i]["o"] / pc, D[i]["h"] / pc, D[i]["l"] / pc, D[i]["c"] / pc))
    return pool


def pct(a, q):
    return a[min(len(a) - 1, int(q * len(a)))]


def _eval_bar_step(op, hi, lo, cl, stop, sl_lim, target, long, outcome, exit_px, stop_trig, gapped):
    """Advance one 5-min bar under Kite SL (stop-limit) + target LIMIT mechanics.
    Accounts for opening gaps past the stop and non-fills when price stays beyond sl_lim."""
    if outcome is not None:
        return outcome, exit_px, stop_trig, gapped
    if stop_trig:
        if long and hi >= sl_lim:
            return "stop", (op if op >= sl_lim else sl_lim), False, gapped
        if not long and lo <= sl_lim:
            return "stop", (op if op <= sl_lim else sl_lim), False, gapped
        return None, None, True, gapped
    if long:
        if op >= target:
            return "target", op, False, False
        if lo <= stop:
            if op >= stop:
                return "stop", stop, False, False
            if op >= sl_lim:
                return "stop", op, False, True
            if hi >= sl_lim:
                return "stop", sl_lim, False, True
            return None, None, True, True
        if hi >= target:
            return "target", (op if op >= target else target), False, False
    else:
        if op <= target:
            return "target", op, False, False
        if hi >= stop:
            if op <= stop:
                return "stop", stop, False, False
            if op <= sl_lim:
                return "stop", op, False, True
            if lo <= sl_lim:
                return "stop", sl_lim, False, True
            return None, None, True, True
        if lo <= target:
            return "target", (op if op <= target else target), False, False
    return None, None, False, gapped


def simulate(pool, entry, stop, target, k, last, replays=10000, seed=19, window=2, side="buy",
             stop_limit=None, tick_size=None):
    """Monte Carlo replays of bars k+1..last, modeling SL-limit gap slippage and non-fills."""
    long = side == "buy"
    risk = (entry - stop) if long else (stop - entry)
    r_target = round(((target - entry) if long else (entry - target)) / risk, 4)
    step = tick_size or tick_for(entry)
    sl_lim = stop_limit if stop_limit is not None else sl_limit_price(stop, long, step)

    def slot(rng, i):
        return i if window == 0 else min(SESSION_BARS - 1, max(1, i + rng.randint(-window, window)))

    rng = random.Random(seed)
    choice = rng.choice
    outcomes, closes, Rs, paths = [], [], [], []
    gap_cnt = unfilled_cnt = 0
    for n in range(replays):
        p = entry
        outcome = exit_px = None
        stop_trig = gapped = False
        keep = n < SAMPLE_PATHS
        path = [entry]
        for i in range(k + 1, last + 1):
            o, h, l, c = choice(pool[slot(rng, i)])
            op, hi, lo, cl = p * o, p * h, p * l, p * c
            outcome, exit_px, stop_trig, gapped = _eval_bar_step(
                op, hi, lo, cl, stop, sl_lim, target, long, outcome, exit_px, stop_trig, gapped)
            p = cl
            if keep:
                path.append(round(p, 2))
        if outcome is None and stop_trig:
            outcome = "stop"
            exit_px = p
            unfilled_cnt += 1
        elif outcome is None:
            outcome = "close"
            exit_px = p
        if gapped:
            gap_cnt += 1
        outcomes.append(outcome)
        closes.append(p)
        Rs.append(((exit_px - entry) if long else (entry - exit_px)) / risk)
        if keep:
            paths.append(path)
    cnt = {x: outcomes.count(x) for x in ("target", "stop", "close")}
    green = sum(1 for r_val in Rs if r_val > 0)
    srt = sorted(closes)
    rng = random.Random(seed)
    choice = rng.choice
    allp = []
    for n in range(BAND_PATHS):
        p = entry
        path = [entry]
        for i in range(k + 1, last + 1):
            o, h, l, c = choice(pool[slot(rng, i)])
            p = p * c
            path.append(p)
        allp.append(path)
    bands = []
    for j in range(last - k + 1):
        col = sorted(pp[j] for pp in allp)
        bands.append([round(pct(col, q), 2) for q in BAND_Q])
    lo_, hi_ = pct(srt, 0.01), pct(srt, 0.99)
    W = (hi_ - lo_) / HIST_BINS
    bins = [0] * HIST_BINS
    for c in srt:
        b = int((c - lo_) / W) if W > 0 else 0
        if 0 <= b < HIST_BINS:
            bins[b] += 1
    return {
        "replays": replays, "seed": seed, "window": window, "bars_left": last - k,
        "stop_limit": sl_lim,
        "p_target": round(cnt["target"] / replays, 4), "p_stop": round(cnt["stop"] / replays, 4),
        "p_stop_gap": round(gap_cnt / replays, 4), "p_stop_unfilled": round(unfilled_cnt / replays, 4),
        "p_neither": round(cnt["close"] / replays, 4), "p_green": round(green / replays, 4),
        "median_close": round(pct(srt, 0.5), 2), "p5_close": round(pct(srt, 0.05), 2),
        "p95_close": round(pct(srt, 0.95), 2), "avg_R": round(statistics.mean(Rs), 3),
        "r_at_target": r_target, "band_paths": BAND_PATHS, "bands": bands, "sample_paths": paths,
        "hist": {"lo": round(lo_, 2), "hi": round(hi_, 2), "bins": bins},
    }


# ---------------------------------------------------------------- stop rules and history replay

# NSE tick bands since 15 Apr 2025 (F&O stocks, cash and F&O segments): (upper bound, tick).
TICK_BANDS = ((1000.0, 0.05), (5000.0, 0.10), (10000.0, 0.50), (20000.0, 1.00), (None, 5.00))


def tick_for(price):
    """NSE tick size: ₹0.01 under ₹250, then ₹0.05 / 0.10 / 0.50 / 1 / 5 by price band."""
    if price < 250.0:
        return 0.01
    for upto, tick in TICK_BANDS:
        if upto is None or price <= upto:
            return tick


def tick_away(x, long, step=None):
    """Round a stop to a valid NSE tick, away from entry."""
    step = step or tick_for(x)
    q = round(x / step, 6)
    return round((math.floor(q) if long else math.ceil(q)) * step, 2)


def tick_near(x, step=None):
    step = step or tick_for(x)
    return round(round(x / step) * step, 2)


def sl_limit_price(stop, long=True, step=None):
    """Protective SL limit price (0.1% or 2 NSE ticks beyond trigger), matching trader-budget."""
    t = step or tick_for(stop)
    buf = max(2 * t, float(stop) * 0.001)
    if long:
        lim = tick_away(max(t, float(stop) - buf), True, t)
        return lim if lim < stop else round(stop - t, 2)
    lim = tick_away(float(stop) + buf, False, t)
    return lim if lim > stop else round(stop + t, 2)


def opening_range(D, n):
    rows = [D[i] for i in range(n)]
    return max(b["h"] for b in rows), min(b["l"] for b in rows)


def _atr_at_bar(prev_D, cur_D, upto_idx, n=14):
    """Intraday 14-bar ATR up to cur_D[upto_idx], drawing prior-session bars when needed."""
    trs = []
    if prev_D:
        pc = None
        for b in prev_D:
            tr = b["h"] - b["l"]
            if pc is not None:
                tr = max(tr, abs(b["h"] - pc), abs(b["l"] - pc))
            trs.append(tr)
            pc = b["c"]
    pc = None
    for b in cur_D[:upto_idx + 1]:
        tr = b["h"] - b["l"]
        if pc is not None:
            tr = max(tr, abs(b["h"] - pc), abs(b["l"] - pc))
        trs.append(tr)
        pc = b["c"]
    use = trs[-n:]
    return (sum(use) / float(len(use))) if use else 0.0


def rule_stop(rule, oh, ol, entry, long, atr_val=None, step=None):
    r = rule["stop_rule"]
    step = step or rule.get("tick_size") or tick_for(entry)
    if r == "or_mid":
        return tick_away((oh + ol) / 2, long, step)
    if r in ("or_low", "or_high"):
        return tick_away(ol if long else oh, long, step)
    if r == "atr" and atr_val and atr_val > 0:
        dist = float(rule.get("atr_mult") or 1.5) * atr_val
        return tick_away(entry - dist if long else entry + dist, long, step)
    frac = rule["stop_pct"] / 100.0
    return tick_away(entry * (1 - frac) if long else entry * (1 + frac), long, step)


def history_replay(sessions, rule, last, side="buy"):
    """The plan's live rule (including entry window, volume filter, ATR/OR/pct stop, and SL-limit gaps) on past sessions."""
    long = side == "buy"
    n = rule["or_minutes"] // 5
    before_min = parse_clock(rule.get("no_entries_before") or DEFAULT_NO_ENTRIES_BEFORE, "no_entries_before")
    after_min = parse_clock(rule.get("no_entries_after") or DEFAULT_NO_ENTRIES_AFTER, "no_entries_after")
    min_vx = rule.get("min_volume_x")
    fixed_tick = rule.get("tick_size")
    trades = []
    gap_cnt = unfilled_cnt = 0
    for s_idx, (d, D) in enumerate(sessions):
        if any(D[j].get("filled") for j in range(n)):
            continue
        oh, ol = opening_range(D, n)
        avg_vol = (sum(D[j].get("v", 0) for j in range(n)) / float(n)) if n else 0.0
        kk = None
        for i in range(n, last):
            close_min = OPEN_MIN + 5 * (i + 1)
            if close_min < before_min or close_min > after_min:
                continue
            if not (D[i]["c"] > oh if long else D[i]["c"] < ol):
                continue
            if min_vx:
                vx = (D[i].get("v", 0) / avg_vol) if avg_vol > 0 else 0.0
                if vx < min_vx:
                    continue
            kk = i
            break
        if kk is None:
            continue
        step = fixed_tick or tick_for(D[kk]["c"])
        e = tick_near(D[kk]["c"], step)
        prev_D = sessions[s_idx - 1][1] if s_idx > 0 else None
        atr_val = _atr_at_bar(prev_D, D, kk) if rule["stop_rule"] == "atr" else None
        s = rule_stop(rule, oh, ol, e, long, atr_val=atr_val, step=step)
        risk = (e - s) if long else (s - e)
        if risk <= 0:
            continue
        sl_lim = sl_limit_price(s, long, step)
        t = tick_near(e + rule["target_r"] * risk, step) if long else tick_near(e - rule["target_r"] * risk, step)
        oc = exit_px = None
        stop_trig = gapped = unfilled = False
        for b in D[kk + 1:last + 1]:
            op = b.get("o", b["c"])
            oc, exit_px, stop_trig, gapped = _eval_bar_step(
                op, b["h"], b["l"], b["c"], s, sl_lim, t, long, oc, exit_px, stop_trig, gapped)
            if oc is not None:
                break
        cl = D[last]["c"]
        if oc is None and stop_trig:
            oc = "stop"
            exit_px = cl
            unfilled = True
            unfilled_cnt += 1
        elif oc is None:
            oc = "close"
            exit_px = cl
        if gapped:
            gap_cnt += 1
        R = ((exit_px - e) if long else (e - exit_px)) / risk
        row = {"date": d, "time": clock12(OPEN_MIN + 5 * (kk + 1)), "entry": e, "stop": s,
               "stop_limit": sl_lim, "target": t, "outcome": oc, "R": round(R, 2)}
        if unfilled:
            row["stop_unfilled"] = True
        trades.append(row)
    return {
        "sessions": len(sessions), "triggered": len(trades),
        "target": sum(1 for x in trades if x["outcome"] == "target"),
        "stop": sum(1 for x in trades if x["outcome"] == "stop"),
        "stop_gap": gap_cnt, "stop_unfilled": unfilled_cnt,
        "close": sum(1 for x in trades if x["outcome"] == "close"),
        "green": sum(1 for x in trades if x["R"] > 0),
        "avg_R": round(statistics.mean(x["R"] for x in trades), 3) if trades else None,
        "rule": rule, "trades": trades,
    }


# ---------------------------------------------------------------- the plan

def _num(v, what):
    try:
        x = float(v)
    except (TypeError, ValueError):
        raise TMError("the plan needs a number for %s, got %r" % (what, v))
    if not x > 0 or math.isinf(x):
        raise TMError("the plan's %s must be a positive price, got %r" % (what, v))
    return x


def load_plan(a, now_utc):
    cfg = {}
    cfg_path = getattr(a, "config", None)
    if cfg_path and os.path.exists(cfg_path):
        try:
            with open(cfg_path, encoding="utf-8") as fh:
                doc = json.load(fh)
            if isinstance(doc, dict):
                cfg = doc
        except ValueError as e:
            raise TMError("%s is not valid JSON: %s" % (cfg_path, e))
    if a.symbol:
        missing = [f for f in ("entry", "stop", "target", "entry_time") if getattr(a, f) is None]
        if missing:
            raise TMError("with --symbol also give %s" % ", ".join("--" + m.replace("_", "-") for m in missing))
        raw = {"symbol": a.symbol, "side": a.side, "date": a.date or to_ist(now_utc).date().isoformat(),
               "entry": a.entry, "stop": a.stop, "target": a.target, "entry_time": a.entry_time,
               "setup": a.setup, "opening_range": {"minutes": a.or_minutes}, "stop_rule": a.stop_rule,
               "no_entries_before": getattr(a, "no_entries_before", None) or cfg.get("no_entries_before"),
               "no_entries_after": getattr(a, "no_entries_after", None) or cfg.get("no_entries_after"),
               "min_volume_x": getattr(a, "min_volume_x", None),
               "interval": "5m"}
        src = "flags"
    else:
        if not os.path.exists(a.plan):
            raise TMError("no plan at %s: run /trader-exit first, or pass --symbol --date --entry --stop "
                          "--target --entry-time" % a.plan)
        try:
            with open(a.plan, encoding="utf-8") as fh:
                raw = json.load(fh)
        except ValueError as e:
            raise TMError("%s is not valid JSON: %s" % (a.plan, e))
        if not isinstance(raw, dict):
            raise TMError("%s is not a plan" % a.plan)
        raw = dict(raw)
        if getattr(a, "no_entries_before", None):
            raw["no_entries_before"] = a.no_entries_before
        elif not raw.get("no_entries_before") and cfg.get("no_entries_before"):
            raw["no_entries_before"] = cfg["no_entries_before"]
        if getattr(a, "no_entries_after", None):
            raw["no_entries_after"] = a.no_entries_after
        elif not raw.get("no_entries_after") and cfg.get("no_entries_after"):
            raw["no_entries_after"] = cfg["no_entries_after"]
        if getattr(a, "min_volume_x", None) is not None:
            raw["min_volume_x"] = a.min_volume_x
        src = a.plan
    return normalize_plan(raw, src)


def normalize_plan(raw, src="flags"):
    sym = normalize_symbol(str(raw.get("symbol") or ""))
    if not NSE_SYMBOL_RE.match(sym):
        raise TMError("the plan needs an NSE symbol, got %r" % raw.get("symbol"))
    side = str(raw.get("side") or "buy").lower()
    if side not in ("buy", "sell"):
        raise TMError("side must be buy or sell, got %r" % raw.get("side"))
    interval = str(raw.get("interval") or "5m")
    if interval != "5m":
        raise TMError("5-minute bars only (the plan says %s): Yahoo keeps 60 days of 5-min bars but only about "
                      "7 days of 1-min bars, too few sessions for a fair replay pool" % interval)
    try:
        date = datetime.date.fromisoformat(str(raw.get("date") or "")).isoformat()
    except ValueError:
        raise TMError("the plan needs a date like 2026-12-11, got %r" % raw.get("date"))
    entry, stop, target = (_num(raw.get(k), k) for k in ("entry", "stop", "target"))
    long = side == "buy"
    if long and not stop < entry < target:
        raise TMError("a buy needs stop < entry < target (got stop %s, entry %s, target %s)" % (stop, entry, target))
    if not long and not target < entry < stop:
        raise TMError("a sell needs target < entry < stop (got target %s, entry %s, stop %s)" % (target, entry, stop))
    k = None
    if raw.get("entry_time"):
        close_min = parse_clock(raw["entry_time"], "entry_time")
        if (close_min - OPEN_MIN) % 5:
            raise TMError("entry_time %s is not on the 5-minute grid (use the bar's close, e.g. 10:00 AM)"
                          % raw["entry_time"])
        k = (close_min - OPEN_MIN) // 5 - 1
    if raw.get("entry_bar") is not None:
        try:
            kb = int(raw["entry_bar"])
        except (TypeError, ValueError):
            raise TMError("entry_bar must be a bar number, got %r" % raw["entry_bar"])
        if k is not None and kb != k:
            raise TMError("the plan disagrees with itself: entry_bar %d but entry_time %s is bar %d"
                          % (kb, raw["entry_time"], k))
        k = kb
    if k is None:
        raise TMError("the plan needs entry_time (the entry bar's close, e.g. 10:00 AM) or entry_bar")
    if not 0 <= k <= SESSION_BARS - 2:
        raise TMError("the entry must close between 9:20 AM and 3:25 PM IST to leave bars to replay "
                      "(got %s)" % clock12(OPEN_MIN + 5 * (k + 1)))
    orng = raw.get("opening_range") or {}
    or_min = orng.get("minutes", 15) if isinstance(orng, dict) else 15
    try:
        or_min = int(or_min)
    except (TypeError, ValueError):
        raise TMError("opening_range.minutes must be a number")
    if or_min < 5 or or_min % 5 or or_min >= SESSION_BARS * 5:
        raise TMError("opening_range.minutes must be a multiple of 5 (got %s)" % or_min)
    risk = (entry - stop) if long else (stop - entry)
    no_before = clock24(parse_clock(raw.get("no_entries_before") or DEFAULT_NO_ENTRIES_BEFORE, "no_entries_before"))
    no_after = clock24(parse_clock(raw.get("no_entries_after") or DEFAULT_NO_ENTRIES_AFTER, "no_entries_after"))
    min_vx = None
    if raw.get("min_volume_x") is not None:
        min_vx = _num(raw["min_volume_x"], "min_volume_x")
    tick_sz = _num(raw["tick_size"], "tick_size") if raw.get("tick_size") is not None else tick_for(entry)
    sl_lim = _num(raw["stop_limit"], "stop_limit") if raw.get("stop_limit") is not None else sl_limit_price(
        stop, long, tick_sz)
    out_plan = {
        "exchange": "NSE", "symbol": sym, "side": side, "date": date, "setup": str(raw.get("setup") or "orb"),
        "entry": entry, "entry_time": clock12(OPEN_MIN + 5 * (k + 1)), "entry_bar": k,
        "stop": stop, "stop_limit": sl_lim, "target": target, "risk_per_share": round(risk, 2),
        "tick_size": tick_sz,
        "target_r": round(((target - entry) if long else (entry - target)) / risk, 2),
        "opening_range": dict(orng, minutes=or_min) if isinstance(orng, dict) else {"minutes": or_min},
        "no_entries_before": no_before, "no_entries_after": no_after, "min_volume_x": min_vx,
        "stop_rule": str(raw.get("stop_rule") or "auto"), "interval": "5m",
        "flat_by": raw.get("flat_by"), "from": src,
    }
    if raw.get("stop_param") is not None:
        out_plan["stop_param"] = _num(raw["stop_param"], "stop_param")
    if raw.get("atr") is not None:
        out_plan["atr"] = _num(raw["atr"], "atr")
    return out_plan


def resolve_rule(plan, entry_day, prev_session=None):
    if plan["setup"].lower() != "orb":
        return None
    long = plan["side"] == "buy"
    n = plan["opening_range"]["minutes"] // 5
    raw_sr = str(plan.get("stop_rule") or "auto").lower()
    rule = {"setup": "orb", "or_minutes": plan["opening_range"]["minutes"], "stop_rule": raw_sr,
            "target_r": plan["target_r"],
            "no_entries_before": plan.get("no_entries_before") or DEFAULT_NO_ENTRIES_BEFORE,
            "no_entries_after": plan.get("no_entries_after") or DEFAULT_NO_ENTRIES_AFTER,
            "stop_pct": round(100.0 * plan["risk_per_share"] / plan["entry"], 4)}
    if plan.get("min_volume_x") is not None:
        rule["min_volume_x"] = plan["min_volume_x"]
    if plan.get("tick_size") is not None:
        rule["tick_size"] = plan["tick_size"]
    far = "or_low" if long else "or_high"
    if raw_sr == "auto":
        rule["stop_rule"] = "pct"
        if all(i in entry_day for i in range(n)):
            oh, ol = opening_range(entry_day, n)
            step = plan.get("tick_size") or tick_for(plan["entry"])
            if abs(tick_away((oh + ol) / 2, long, step) - plan["stop"]) < step + 0.005:
                rule["stop_rule"] = "or_mid"
            elif abs(tick_away(ol if long else oh, long, step) - plan["stop"]) < step + 0.005:
                rule["stop_rule"] = far
    elif raw_sr == "atr":
        mult = plan.get("stop_param")
        if mult is None and plan.get("atr"):
            mult = round(plan["risk_per_share"] / float(plan["atr"]), 4)
        if mult is None:
            cur_bars = [entry_day[i] for i in sorted(entry_day) if i <= plan["entry_bar"]]
            atr_est = _atr_at_bar(prev_session, cur_bars, len(cur_bars) - 1) if cur_bars else 0.0
            mult = round(plan["risk_per_share"] / atr_est, 4) if atr_est > 0 else 1.5
        rule["stop_rule"] = "atr"
        rule["atr_mult"] = round(float(mult), 4)
    elif raw_sr == "price":
        rule["stop_rule"] = "price_pct"
    elif raw_sr in ("or_low", "or_high") and raw_sr != far:
        rule["stop_rule"] = "pct"
    elif raw_sr not in ("or_mid", far):
        rule["stop_rule"] = "pct"
    if rule["stop_rule"] not in ("pct", "price_pct"):
        del rule["stop_pct"]
    return rule


# ---------------------------------------------------------------- the run

def _until12(mc):
    t = mc.get("until") or "15:30"
    return clock12(int(t[:2]) * 60 + int(t[3:]))


def lean(mc):
    pt, ps = mc["p_target"], mc["p_stop"]
    if pt + ps <= 0:
        return None
    r = mc.get("r_at_target") or 1.0
    share, even = pt / (pt + ps), 1.0 / (1.0 + r)
    return share - even, share, even


def verdict(mc):
    pt, ps = mc["p_target"], mc["p_stop"]
    pn = mc.get("p_neither", max(0.0, 1.0 - pt - ps))
    avg = mc.get("avg_R")
    lv = lean(mc)
    if lv is None:
        avg_s = (" (average %+.2fR across all replays)" % avg) if avg is not None else ""
        return "No replay reached the target or the stop by %s: the price at %s decides every one%s." % (
            _until12(mc), _until12(mc), avg_s)
    d, share, even = lv
    resolved = pt + ps
    r = mc.get("r_at_target") or 1.0
    one_r = abs(r - 1.0) < 0.005
    # When timeouts dominate (>= 50%) or overall expectancy across all paths opposes the conditional barrier
    # split, lead with overall expectancy so a small resolved subset never claims an opposite edge.
    disagrees = avg is not None and ((d >= COIN_FLIP and avg <= 0) or (d <= -COIN_FLIP and avg >= 0))
    if avg is not None and (disagrees or pn >= 0.50):
        cond = ("conditional on the %.0f %% that hit a barrier: target first %.1f %% vs stop first %.1f %%"
                % (100 * resolved, 100 * pt, 100 * ps))
        if abs(avg) < 0.05:
            return ("Close to break-even across all replays (avg %+.2fR by %s; %.1f %% hit neither; %s)."
                    % (avg, _until12(mc), 100 * pn, cond))
        if avg < 0:
            return ("Negative expectancy across all replays (avg %+.2fR by %s): %.1f %% hit neither at %s (%s)."
                    % (avg, _until12(mc), 100 * pn, _until12(mc), cond))
        return ("Positive expectancy across all replays (avg %+.2fR by %s): %.1f %% hit neither at %s (%s)."
                % (avg, _until12(mc), 100 * pn, _until12(mc), cond))
    if abs(d) < COIN_FLIP:
        head = "Close to a coin flip" if one_r else "Close to break-even"
    elif abs(d) < STRONG:
        head = "Leans toward the target" if d > 0 else "Leans toward the stop"
    else:
        head = "Strongly toward the target" if d > 0 else "Strongly toward the stop"
    odds = "target first %.1f %% vs stop first %.1f %%" % (100 * pt, 100 * ps)
    avg_tail = (", avg %+.2fR across all replays" % avg) if avg is not None else ""
    if one_r and pn <= 0.005:
        return "%s: %s%s." % (head, odds, avg_tail)
    if one_r:
        return ("%s (%s; %.0f %% conditional share of the %.0f %% that hit a barrier%s)."
                % (head, odds, 100 * share, 100 * resolved, avg_tail))
    return ("%s: at %gR the target has to come first in %.0f %% of the replays that hit one side; "
            "it did in %.0f %% (%s%s)." % (head, round(r, 2), 100 * even, 100 * share, odds, avg_tail))


def verdict_notes(mc):
    notes = []
    pn = mc.get("p_neither", 0)
    if pn > MANY_NEITHER and lean(mc) is not None:
        notes.append("%.1f %% of the replays hit neither by %s; the price at %s decides those."
                     % (100 * pn, _until12(mc), _until12(mc)))
    pu = mc.get("p_stop_unfilled", 0)
    pg = mc.get("p_stop_gap", 0)
    if pu > 0:
        notes.append("%.2f %% of replays gapped and stayed past the SL limit (\u20b9%.2f), leaving the stop-limit "
                     "unfilled until %s." % (100 * pu, mc.get("stop_limit") or 0.0, _until12(mc)))
    elif pg > 0:
        notes.append("%.2f %% of replays gapped through the stop trigger and filled worse than -1R." % (100 * pg))
    return notes


def time_machine(text, plan, now_utc, replays=10000, seed=19, window=2, until=None, source="yahoo"):
    if not 1 <= replays <= 1000000:
        raise TMError("--replays must be between 1 and 1,000,000")
    if not 0 <= window <= 10:
        raise TMError("--window must be between 0 and 10 bars")
    sym = plan["symbol"]
    result = chart_result(text, sym)
    meta, bars, dropped = parse_bars(result, now_utc)
    msym = normalize_symbol(str(meta.get("symbol") or ""))
    if msym and msym != sym:
        raise TMError("the data is for %s but the plan is for %s" % (msym, sym))
    gran = meta.get("dataGranularity")
    if gran and gran != "5m":
        raise TMError("the data has %s bars; the time machine needs 5-minute bars" % gran)
    if not bars:
        raise TMError("no complete 5-minute bars for %s in the data" % sym)
    k = plan["entry_bar"]
    end_min = CLOSE_MIN
    if until is not None:
        until_min = parse_clock(until, "--until")
        if (until_min - OPEN_MIN) % 5 or until_min > end_min:
            raise TMError("--until must be on the 5-minute grid and no later than %s IST" % clock12(end_min))
    elif plan.get("flat_by"):
        fb_min = min(end_min, parse_clock(plan["flat_by"], "flat_by"))
        until_min = OPEN_MIN + ((fb_min - OPEN_MIN) // 5) * 5
    else:
        until_min = end_min
    last = (until_min - OPEN_MIN) // 5 - 1
    if last <= k:
        raise TMError("--until %s leaves nothing to replay after the %s entry" % (clock12(until_min),
                                                                                  plan["entry_time"]))
    days = split_sessions(bars)
    entry_day = days.get(plan["date"], {})
    if k not in entry_day:
        reason = ("no bars for that day" if not entry_day else
                  "the data stops at the %s bar" % entry_day[max(entry_day)]["start"])
        raise TMError("the entry is not in the data: no complete %s bar (closing %s) on %s for %s (%s)"
                      % (clock24(OPEN_MIN + 5 * k), plan["entry_time"], plan["date"], sym, reason))
    eb = entry_day[k]
    warn = []
    if not eb["l"] - 0.05 <= plan["entry"] <= eb["h"] + 0.05:
        warn.append("the plan's entry \u20b9%.2f is outside that bar's range \u20b9%.2f to \u20b9%.2f"
                    % (plan["entry"], eb["l"], eb["h"]))
    sessions, short, filled = full_sessions(days, plan["date"])
    if len(sessions) < MIN_SESSIONS:
        raise TMError("only %d full NSE session(s) of %s before %s in the data; the time machine needs at least %d"
                      % (len(sessions), sym, plan["date"], MIN_SESSIONS))
    pool = build_pool(sessions)
    mc = simulate(pool, plan["entry"], plan["stop"], plan["target"], k, last, replays, seed, window, plan["side"],
                  plan.get("stop_limit"), plan.get("tick_size"))
    mc = dict(mc, until=clock24(until_min), pool_sessions=len(sessions), pool_from=sessions[0][0],
              pool_to=sessions[-1][0],
              band_times=[clock24(OPEN_MIN + 5 * (j + 1)) for j in range(k, last + 1)])
    rule = resolve_rule(plan, entry_day, sessions[-1][1] if sessions else None)
    plan_out = {kk: v for kk, v in plan.items() if v is not None}
    if rule and plan_out.get("stop_rule") == "auto":
        plan_out["stop_rule"] = rule["stop_rule"]
    if rule:
        history = history_replay(sessions, rule, last, plan["side"])
    else:
        history = {"sessions": len(sessions), "triggered": 0, "rule": None, "trades": [],
                   "note": "skipped: the history replay knows the opening-range breakout (orb) only, "
                           "this plan's setup is %r" % plan["setup"]}
    last_bar = bars[-1]
    return {
        "created_by": "trader-timemachine",
        "created_at": now_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "exchange": "NSE",
        "source": source,
        "data": {"symbol": sym, "interval": "5m", "range": "60d",
                 "last_bar": "%s %s IST" % (last_bar["date"], last_bar["start"]),
                 "dropped": dropped, "short_sessions_left_out": short,
                 "sessions_with_filled_bars": filled},
        "plan": plan_out,
        "mc": mc,
        "history": history,
        "verdict": verdict(mc),
        "verdict_notes": verdict_notes(mc),
        "warnings": warn,
        "note": ("A simulation built from %s's own last %d full NSE sessions (75 bars each). It is not a "
                 "prediction: earnings, news, RBI events and circuit locks can do things those sessions never "
                 "did. Same seed, same numbers." % (sym, len(sessions))),
    }


# ---------------------------------------------------------------- output

def pc(x):
    return "%.1f %%" % (100.0 * x)


def report(doc):
    p, m, h = doc["plan"], doc["mc"], doc["history"]
    long = p["side"] == "buy"
    until = clock12(int(m["until"][:2]) * 60 + int(m["until"][3:]))
    wd = WEEKDAYS[datetime.date.fromisoformat(p["date"]).weekday()]
    r = p["target_r"]
    lines = [
        "NSE %s %s, %s %s: entry \u20b9%.2f at %s IST (bar %d), stop \u20b9%.2f, target \u20b9%.2f (%sR, risk \u20b9%.2f a share)."
        % (p["symbol"], p["side"], wd, p["date"], p["entry"], p["entry_time"], p["entry_bar"], p["stop"],
           p["target"], ("%g" % r), p["risk_per_share"]),
        "%s replays of the rest of the NSE session, %s to %s IST (%d five-minute bars), seed %d."
        % ("{:,}".format(m["replays"]), p["entry_time"], until, m["bars_left"], m["seed"]),
        "Each bar is drawn whole from %s's own 5-min bars at the same time of day (+-%d bars) over its last "
        "%d full sessions (%s to %s)." % (p["symbol"], m["window"], m["pool_sessions"], m["pool_from"], m["pool_to"]),
        "",
        "  target first   %s" % pc(m["p_target"]),
        "  stop first     %s" % pc(m["p_stop"]),
        "  neither        %-8s still open at %s" % (pc(m["p_neither"]), until),
        "  green          %-8s target first, or %s the entry at %s" % (pc(m["p_green"]),
                                                                       "above" if long else "below", until),
        "",
        "  Price at %s: median \u20b9%.2f, 90 %% of replays between \u20b9%.2f and \u20b9%.2f."
        % (until, m["median_close"], m["p5_close"], m["p95_close"]),
        "  Average R: %+.3f (R = the \u20b9%.2f risk: %sR at target, SL limit \u20b9%.2f with gap/non-fill slippage modeled, before charges)."
        % (m["avg_R"], p["risk_per_share"], ("+%g" % m["r_at_target"]), m.get("stop_limit") or p["stop"]),
        "",
    ]
    if h.get("rule"):
        ru = h["rule"]
        if ru["stop_rule"] == "atr":
            stop_words = "%gx ATR(14) from the entry" % ru.get("atr_mult", 1.5)
            rule_kind = "the same rule"
        elif ru["stop_rule"] == "price_pct":
            stop_words = "fixed price stop approximated at %.2f %% from the entry" % ru.get("stop_pct", 0)
            rule_kind = "an approximated rule"
        else:
            stop_words = {"or_mid": "opening-range midpoint", "or_low": "opening-range low",
                          "or_high": "opening-range high"}.get(ru["stop_rule"],
                                                               "%.2f %% from the entry" % ru.get("stop_pct", 0))
            rule_kind = "the same rule"
        win_words = ", entries %s-%s IST" % (ru.get("no_entries_before", "09:30"),
                                             ru.get("no_entries_after", "15:00"))
        if ru.get("min_volume_x"):
            win_words += ", >= %.2fx range volume" % ru["min_volume_x"]
        if h["triggered"]:
            lines.append("History: %s (%d-min opening range%s, stop at the %s, %gR target) on each of "
                         "those %d real sessions fired %d times: %d target, %d stop%s, %d neither. Average R %+.3f."
                         % (rule_kind, ru["or_minutes"], win_words, stop_words, ru["target_r"], h["sessions"],
                            h["triggered"], h["target"], h["stop"],
                            (" (%d unfilled past SL limit)" % h["stop_unfilled"]) if h.get("stop_unfilled") else "",
                            h["close"], h["avg_R"]))
        else:
            lines.append("History: %s (%d-min opening range%s) never fired in those %d sessions."
                         % (rule_kind, ru["or_minutes"], win_words, h["sessions"]))
    else:
        lines.append("History: " + h.get("note", "skipped."))
    lines += ["", doc["verdict"]] + list(doc.get("verdict_notes") or []) + [""]
    for w in doc.get("warnings") or []:
        lines.append("Note: " + w + ".")
    if doc["data"]["short_sessions_left_out"]:
        lines.append("Left out %d short session(s) (special sessions or gaps): %s."
                     % (len(doc["data"]["short_sessions_left_out"]),
                        ", ".join(x["date"] for x in doc["data"]["short_sessions_left_out"])))
    filled = doc["data"].get("sessions_with_filled_bars") or []
    if filled:
        lines.append("Filled %d missing Yahoo bar(s) in %d session(s) with flat bars at the previous close."
                     % (sum(x["bars_filled"] for x in filled), len(filled)))
    lines.append(doc["note"] + " Repeat this run with --seed %d." % m["seed"])
    return lines


def render_chart(doc, height=17):
    p, m = doc["plan"], doc["mc"]
    bands, times = m["bands"], m["band_times"]
    lo = min([b[0] for b in bands] + [p["stop"], p["target"]])
    hi = max([b[4] for b in bands] + [p["stop"], p["target"]])
    pad = (hi - lo) * 0.04 or 0.01
    lo, hi = lo - pad, hi + pad
    step = (hi - lo) / (height - 1)

    def row(price):
        return max(0, min(height - 1, int(round((hi - price) / step))))
    grid = [[" "] * len(bands) for _ in range(height)]
    for j, b in enumerate(bands):
        r5, r25, r50, r75, r95 = [row(x) for x in b]
        for r in range(r95, r5 + 1):
            grid[r][j] = "."
        for r in range(r75, r25 + 1):
            grid[r][j] = ":"
        grid[r50][j] = "*"
    marks = {row(p["target"]): "target", row(p["stop"]): "stop"}
    if row(p["entry"]) not in marks:
        marks[row(p["entry"])] = "entry"
    for r in (row(p["target"]), row(p["stop"])):
        grid[r] = ["-" if ch == " " else ch for ch in grid[r]]
    out = ["NSE %s %s, %s replay paths from the %s IST entry (seed %d)" % (
        p["symbol"], p["date"], "{:,}".format(m.get("band_paths", BAND_PATHS)), p["entry_time"], m["seed"])]
    for r in range(height):
        label = marks.get(r)
        price = {"target": p["target"], "stop": p["stop"], "entry": p["entry"]}.get(label, hi - r * step)
        left = ("%9.2f |" % price) if (label or r in (0, height - 1)) else "          |"
        out.append(left + "".join(grid[r]) + ("  " + label if label else ""))
    axis = [" "] * len(bands)
    for j in sorted({0, len(bands) // 2, len(bands) - 1}):
        t = times[j]
        hh, mm = int(t[:2]), t[3:]
        lab = "%d:%s" % (hh % 12 or 12, mm)
        s = max(0, min(j, len(bands) - len(lab)))
        axis[s:s + len(lab)] = list(lab)
    out.append("          +" + "-" * len(bands))
    out.append("           " + "".join(axis))
    out.append("* median   : middle half of the paths   . 90 % of the paths   - stop and target")
    return out


# ---------------------------------------------------------------- commands

def _write(path, doc):
    d = os.path.dirname(path)
    if d:
        os.makedirs(d, exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(doc, fh, indent=1)
        fh.write("\n")


def compute(a):
    now = parse_now(a.now)
    plan = load_plan(a, now)
    if a.offline:
        text, source = read_offline(a.offline, plan["symbol"]), "offline"
    else:
        text, source = fetch_chart(plan["symbol"]), "yahoo"
    return time_machine(text, plan, now, a.replays, a.seed, a.window, a.until, source)


def cmd_run(a):
    doc = compute(a)
    if a.write:
        _write(a.write, doc)
    if a.json:
        slim = dict(doc, mc={k: v for k, v in doc["mc"].items() if k != "sample_paths"})
        print(json.dumps(slim, indent=2))
    else:
        print("\n".join(report(doc)))
        if a.write:
            print("Wrote %s." % a.write)
        print("Next: /trader-budget sizes it to your INR budget, max loss and exact Indian charges.")
    return 0


def cmd_chart(a):
    if a.from_file:
        if not os.path.exists(a.from_file):
            raise TMError("no %s: run timemachine.py run --write first" % a.from_file)
        try:
            with open(a.from_file, encoding="utf-8") as fh:
                doc = json.load(fh)
            doc["mc"]["bands"]
        except (ValueError, KeyError, TypeError):
            raise TMError("%s is not a time machine result" % a.from_file)
    else:
        doc = compute(a)
    print("\n".join(render_chart(doc)))
    print("\n".join([doc.get("verdict", "")] + list(doc.get("verdict_notes") or [])))
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description="NSE Time Machine: replay a planned day trade (trader-timemachine).")
    sub = ap.add_subparsers(dest="cmd")

    def common(p):
        p.add_argument("--plan", default="trader/plan.json", help="the plan from trader-exit")
        p.add_argument("--symbol", help="or give the plan as flags: NSE symbol")
        p.add_argument("--side", default="buy", choices=["buy", "sell"])
        p.add_argument("--date", help="the plan's day, YYYY-MM-DD (default today, IST)")
        p.add_argument("--entry", type=float)
        p.add_argument("--stop", type=float)
        p.add_argument("--target", type=float)
        p.add_argument("--entry-time", help='the entry bar\'s close, e.g. "10:00 AM"')
        p.add_argument("--setup", default="orb")
        p.add_argument("--or-minutes", type=int, default=15)
        p.add_argument("--stop-rule", default="auto", choices=["auto", "or_mid", "or_low", "or_high", "pct"])
        p.add_argument("--config", default="trader/config.json", help="optional config for entry window defaults")
        p.add_argument("--no-entries-before", help="earliest IST entry time for history replay (default 09:30)")
        p.add_argument("--no-entries-after", help="latest IST entry time for history replay (default 15:00)")
        p.add_argument("--min-volume-x", type=float, help="trigger volume threshold vs opening range for history")
        p.add_argument("--replays", type=int, default=10000)
        p.add_argument("--seed", type=int, default=19)
        p.add_argument("--window", type=int, default=2, help="draw from the same time of day +- this many bars")
        p.add_argument("--until", help="end each replay at this IST time (default 15:30, the NSE close)")
        p.add_argument("--offline", metavar="FILE", help="a saved Yahoo .NS chart JSON (.json or .json.gz)")
        p.add_argument("--now", help='pretend it is this time ("2026-12-11 10:00" IST, or ISO with Z)')

    p = sub.add_parser("run", help="replay the plan: 10,000 simulated sessions plus the history")
    common(p)
    p.add_argument("--json", action="store_true")
    p.add_argument("--write", nargs="?", const="trader/timemachine.json", metavar="PATH",
                   help="save the result (default trader/timemachine.json)")
    p = sub.add_parser("chart", help="ASCII fan chart of the replays")
    common(p)
    p.add_argument("--from", dest="from_file", nargs="?", const="trader/timemachine.json", metavar="PATH",
                   help="draw a saved result instead of running again")
    a = ap.parse_args(argv)
    if not a.cmd:
        ap.print_help()
        return 1
    try:
        return {"run": cmd_run, "chart": cmd_chart}[a.cmd](a)
    except TMError as e:
        print("timemachine.py: %s" % e, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
