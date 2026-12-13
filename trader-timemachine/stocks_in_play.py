#!/usr/bin/env python3
"""Sleeve B: NSE "Stocks in Play" 5-Minute ORB Portfolio Simulator.
Standard library only (Python 3.8+).

Implements the peer-reviewed causal equity day-trading model from:
  - Zarattini, Barbon & Aziz (2024), "A Profitable Day Trading Strategy For
    The U.S. Equity Market" (SSRN 4729284)

Adapted for NSE India cash-equity MIS (09:15-15:30 IST) with exact 2026 Indian
MIS charges, realistic per-leg slippage, multi-position equal-risk sizing,
multi-year CSV support, and a Sleeve A + Sleeve B portfolio combiner.

    python3 stocks_in_play.py fetch --universe /tmp/trader-sim/nifty500.txt --limit 80 --out /tmp/trader-sim/sip-60d
    python3 stocks_in_play.py run --dir /tmp/trader-sim/sip-60d --capital 1000000
    python3 stocks_in_play.py sweep --dir /tmp/trader-sim/sip-60d --capital 1000000
    python3 stocks_in_play.py combine --a /tmp/trader-sim/sleeve_a.json --b /tmp/trader-sim/sleeve_b.json

Rules (strictly causal, zero look-ahead):
  1. Using ONLY the previous L completed full sessions (default L = 14) per stock:
       - Daily ATR(14) from full-session High / Low / prior Close
       - Average Daily Volume ADV(14)
       - Average first-5m-bar (09:15-09:20) volume OR5_VOL(14)
  2. At 09:20 IST (close of first 5-minute bar):
       - Filter liquid, volatile stocks: Open >= min_price, ADV(14) >= min_adv,
         ATR(14)/Open >= min_atr_pct.
       - Compute Relative Volume RVOL = today_bar0_vol / OR5_VOL(14).
       - Keep stocks with RVOL >= min_rvol; select Top-N highest RVOL ("Stocks in Play").
  3. First-candle directional alignment:
       - Green 09:15-09:20 candle (close > open): LONG only above bar0 high.
       - Red   09:15-09:20 candle (close < open): SHORT only below bar0 low (unless --long-only).
       - Doji  (close == open): skip.
  4. Stop loss: stop_atr_frac * ATR(14) from entry (default 0.15; paper tests 0.10),
     or opposite side of bar0 (--stop-mode or5). Conservative intrabar fill with
     gap-open slippage modeling.
  5. Exit: Hold to --flat-by (15:15 IST) with NO fixed profit cap (optional --target-r).
  6. Multi-position sizing: equal risk (default 0.5% of equity per trade) across up to
     --max-positions concurrent Stocks in Play, with total portfolio leverage capped by
     --max-leverage.

Paper-only diagnostic simulator. Education and research, not financial advice.
"""

import argparse
import csv
import datetime
import gzip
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
HOSTS = ("query2", "query1")
PAUSE = 0.25
BACKOFF = 5.0
EPOCH = datetime.datetime(1970, 1, 1)
IST_OFFSET = datetime.timedelta(hours=5, minutes=30)
OPEN_TIME = datetime.time(9, 15)
CLOSE_TIME = datetime.time(15, 30)
SESSION_SLOTS = 75
MAX_FILLED_BARS = 8

MIS_TXN_RATE = 0.0000307
SEBI_RATE = 0.000001
GST_RATE = 0.18
MIS_STT_SELL = 0.00025
MIS_STAMP_BUY = 0.00003


class SIPError(Exception):
    pass


# ---------------------------------------------------------------- helpers

def to_ist(utc):
    return utc.replace(tzinfo=None) + IST_OFFSET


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


def _parse_hhmm(text):
    m = re.match(r"^\s*(\d{1,2}):(\d{2})\s*$", str(text or ""))
    if not m:
        raise SIPError("want HH:MM IST time, got %r" % (text,))
    h, mi = int(m.group(1)), int(m.group(2))
    if h > 23 or mi > 59:
        raise SIPError("invalid clock time %r" % (text,))
    return datetime.time(h, mi)


def _paise(x):
    return math.floor(float(x) * 100.0 + 0.5 + 1e-9) / 100.0


def _fmt_inr(val, decimals=2, signed=False):
    fmt = "{:+,.%df}" % decimals if signed else "{:,.%df}" % decimals
    return fmt.format(float(val))


def indian_mis_charges(entry_price, exit_price, qty, side="LONG"):
    """Exact 2026 Zerodha NSE equity MIS round-trip charges in INR."""
    if qty <= 0 or entry_price <= 0 or exit_price <= 0:
        return 0.0
    if str(side).upper() == "LONG":
        buy_val = _paise(entry_price * qty)
        sell_val = _paise(exit_price * qty)
    else:
        sell_val = _paise(entry_price * qty)
        buy_val = _paise(exit_price * qty)
    turnover = _paise(buy_val + sell_val)
    brok = _paise(min(20.0, 0.0003 * buy_val) + min(20.0, 0.0003 * sell_val))
    stt = _paise(MIS_STT_SELL * sell_val)
    txn = _paise(MIS_TXN_RATE * turnover)
    sebi = _paise(SEBI_RATE * turnover)
    stamp = _paise(MIS_STAMP_BUY * buy_val)
    gst = _paise(GST_RATE * (brok + txn + sebi))
    return _paise(brok + stt + txn + sebi + stamp + gst)


# ---------------------------------------------------------------- fetch & load

_urlopen = urllib.request.urlopen
_sleep = time.sleep


def _http_get(url, timeout=25):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
    with _urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "replace")


def fetch_yahoo_60d_5m(sym):
    ysym = to_yahoo(sym)
    path = "/v8/finance/chart/%s?range=60d&interval=5m" % urllib.parse.quote(ysym, safe=".")
    last_err = None
    for idx, host in enumerate(HOSTS):
        if idx:
            _sleep(PAUSE)
        for attempt in (0, 1):
            url = "https://%s.finance.yahoo.com%s" % (host, path)
            try:
                return json.loads(_http_get(url))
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
                raise SIPError("Yahoo HTTP %d for %s" % (exc.code, ysym))
            except (urllib.error.URLError, OSError, ValueError) as exc:
                last_err = str(getattr(exc, "reason", exc))
                break
    raise SIPError("Yahoo failed for %s: %s" % (ysym, last_err))


def _group_sessions(raw_bars):
    """Group (ist_dt, o, h, l, c, v) into complete 75-slot NSE sessions."""
    by_day = {}
    for ist, o_f, h_f, l_f, c_f, v_i in raw_bars:
        if ist.second or ist.minute % 5:
            continue
        if ist.time() < OPEN_TIME or ist.time() >= CLOSE_TIME:
            continue
        d = ist.date()
        slot = ((ist.hour * 60 + ist.minute) - (9 * 60 + 15)) // 5
        if 0 <= slot < SESSION_SLOTS:
            by_day.setdefault(d, {})[slot] = {
                "slot": slot, "start": ist, "end": ist + datetime.timedelta(minutes=5),
                "o": o_f, "h": h_f, "l": l_f, "c": c_f, "v": max(0, v_i),
            }
    sessions = []
    prev_close = None
    for d in sorted(by_day.keys()):
        smap = by_day[d]
        if 0 not in smap:
            continue
        missing = SESSION_SLOTS - len(smap)
        if missing > MAX_FILLED_BARS:
            continue
        bars = []
        last_c = smap[0]["c"]
        for k in range(SESSION_SLOTS):
            if k in smap:
                b = smap[k]
                last_c = b["c"]
                bars.append(b)
            else:
                st = datetime.datetime.combine(d, OPEN_TIME) + datetime.timedelta(minutes=5 * k)
                bars.append({
                    "slot": k, "start": st, "end": st + datetime.timedelta(minutes=5),
                    "o": last_c, "h": last_c, "l": last_c, "c": last_c, "v": 0, "filled": True,
                })
        day_hi = max(b["h"] for b in bars)
        day_lo = min(b["l"] for b in bars)
        day_cl = bars[-1]["c"]
        day_vol = sum(b["v"] for b in bars)
        pc = prev_close if prev_close is not None else bars[0]["o"]
        tr = max(day_hi - day_lo, abs(day_hi - pc), abs(day_lo - pc))
        sessions.append({
            "date": d.isoformat(),
            "open": bars[0]["o"],
            "high": day_hi,
            "low": day_lo,
            "close": day_cl,
            "prev_close": pc,
            "tr": tr,
            "volume": day_vol,
            "bar0_vol": bars[0]["v"],
            "bar1_vol": bars[1]["v"] if len(bars) > 1 else 0,
            "bars": bars,
        })
        prev_close = day_cl
    return sessions


def _parse_csv_ist(text):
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
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            return datetime.datetime.strptime(t, fmt)
        except ValueError:
            pass
    return None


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
    return sym, _group_sessions(raw)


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
            ist = _parse_csv_ist(row.get(t_col))
            if ist is None:
                continue
            try:
                raw.append((ist, float(row[cols["open"]]), float(row[cols["high"]]),
                            float(row[cols["low"]]), float(row[cols["close"]]),
                            int(float(row[v_col])) if (v_col and row.get(v_col)) else 0))
            except (ValueError, TypeError):
                continue
    return sym, _group_sessions(raw)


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


# ---------------------------------------------------------------- causal Stocks-in-Play engine

def _prior_stats(sym_sessions, all_dates_idx, cur_date, lookback):
    """Causal 14-day stats strictly BEFORE cur_date: (atr14, adv14, or0_vol14, or1_vol14) or None."""
    prior_dates = [d for d in all_dates_idx if d < cur_date and d in sym_sessions]
    if len(prior_dates) < lookback:
        return None
    window = [sym_sessions[d] for d in prior_dates[-lookback:]]
    atr14 = sum(s["tr"] for s in window) / float(lookback)
    adv14 = sum(s["volume"] for s in window) / float(lookback)
    min_need = max(5, lookback // 2)
    v0 = [s["bar0_vol"] for s in window if s["bar0_vol"] > 0]
    v1 = [s.get("bar1_vol", 0) for s in window if s.get("bar1_vol", 0) > 0]
    or0_vol14 = (sum(v0) / float(len(v0))) if len(v0) >= min_need else 0.0
    or1_vol14 = (sum(v1) / float(len(v1))) if len(v1) >= min_need else 0.0
    return atr14, adv14, or0_vol14, or1_vol14


def _simulate_stock_trade(sym, sess, side, atr14, risk_budget, notional_cap, stop_mode,
                          stop_atr_frac, entry_mode, entry_cutoff_slot, flat_slot, slip_frac,
                          or_bars=1, target_r=None, first_entry_slot=None):
    """Simulate one Stock-in-Play ORB trade on sess with zero look-ahead.
    or_bars=1 -> 5m ORB (09:15-09:20, entries from slot 1);
    or_bars=2 -> 10m ORB fallback when Yahoo .NS reports V=0 on slot 0 (entries from slot 2).
    first_entry_slot delays entries until the portfolio selection decision is known."""
    bars = sess["bars"]
    or_slice = bars[:or_bars]
    or_high = max(b["h"] for b in or_slice)
    or_low = min(b["l"] for b in or_slice)
    trig_px = or_high if side == "LONG" else or_low

    # Scan slots or_bars..entry_cutoff_slot for first breakout trigger
    entered_slot = None
    raw_entry = None
    start_slot = max(or_bars, int(first_entry_slot or 0))
    for k in range(start_slot, min(entry_cutoff_slot, flat_slot) + 1):
        b = bars[k]
        if entry_mode == "breakout":
            if side == "LONG" and b["h"] > trig_px:
                raw_entry = max(b["o"], trig_px)
                entered_slot = k
                break
            if side == "SHORT" and b["l"] < trig_px:
                raw_entry = min(b["o"], trig_px)
                entered_slot = k
                break
        else:  # closed-bar entry
            if side == "LONG" and b["c"] > trig_px:
                raw_entry = b["c"]
                entered_slot = k
                break
            if side == "SHORT" and b["c"] < trig_px:
                raw_entry = b["c"]
                entered_slot = k
                break

    if entered_slot is None or raw_entry is None or raw_entry <= 0:
        return None

    fill_entry = raw_entry * (1.0 + slip_frac) if side == "LONG" else raw_entry * (1.0 - slip_frac)
    if stop_mode == "or5":
        stop_px = or_low if side == "LONG" else or_high
    else:
        dist = float(stop_atr_frac) * atr14
        stop_px = (raw_entry - dist) if side == "LONG" else (raw_entry + dist)

    risk_per_sh = abs(raw_entry - stop_px)
    if risk_per_sh <= 1e-6 or fill_entry <= 0:
        return None

    qty_risk = int(float(risk_budget) // risk_per_sh)
    qty_cap = int(float(notional_cap) // fill_entry)
    qty = min(qty_risk, qty_cap)
    if qty <= 0:
        return None

    tgt_px = None
    if target_r is not None and float(target_r) > 0:
        tgt_px = (raw_entry + float(target_r) * risk_per_sh) if side == "LONG" else (raw_entry - float(target_r) * risk_per_sh)

    # Walk bars after entry (for breakout mode, conservatively check stop on entry bar if low/high breached!)
    start_walk = entered_slot if entry_mode == "breakout" else (entered_slot + 1)
    raw_exit = None
    exit_slot = flat_slot
    reason = "flat_by"

    for k in range(start_walk, flat_slot + 1):
        b = bars[k]
        if k == flat_slot:
            raw_exit = b["c"]
            exit_slot = k
            reason = "flat_by"
            break
        # On entry bar in breakout mode, only check stop conservatively if bar range hit stop
        if side == "LONG":
            hit_s = b["l"] <= stop_px
            hit_t = (tgt_px is not None and b["h"] >= tgt_px)
            if hit_s:
                raw_exit = min(b["o"], stop_px) if (k > entered_slot and b["o"] < stop_px) else stop_px
                exit_slot = k
                reason = "stop"
                break
            if hit_t and k > entered_slot:
                raw_exit = max(b["o"], tgt_px) if b["o"] > tgt_px else tgt_px
                exit_slot = k
                reason = "target"
                break
        else:
            hit_s = b["h"] >= stop_px
            hit_t = (tgt_px is not None and b["l"] <= tgt_px)
            if hit_s:
                raw_exit = max(b["o"], stop_px) if (k > entered_slot and b["o"] > stop_px) else stop_px
                exit_slot = k
                reason = "stop"
                break
            if hit_t and k > entered_slot:
                raw_exit = min(b["o"], tgt_px) if b["o"] < tgt_px else tgt_px
                exit_slot = k
                reason = "target"
                break

    if raw_exit is None:
        raw_exit = bars[flat_slot]["c"]
        exit_slot = flat_slot
        reason = "flat_by"

    fill_exit = raw_exit * (1.0 - slip_frac) if side == "LONG" else raw_exit * (1.0 + slip_frac)
    if side == "LONG":
        gross_no_slip = (raw_exit - raw_entry) * qty
        gross_after_slip = (fill_exit - fill_entry) * qty
    else:
        gross_no_slip = (raw_entry - raw_exit) * qty
        gross_after_slip = (fill_entry - fill_exit) * qty
    slip_inr = round(gross_no_slip - gross_after_slip, 2)
    charges = indian_mis_charges(fill_entry, fill_exit, qty, side=side)
    net_pnl = round(gross_after_slip - charges, 2)
    r_mult = round((gross_no_slip / (risk_per_sh * qty)), 2) if qty > 0 else 0.0

    return {
        "date": sess["date"],
        "symbol": sym,
        "side": side,
        "qty": qty,
        "entered_at": bars[entered_slot]["end"].strftime("%H:%M"),
        "exited_at": bars[exit_slot]["end"].strftime("%H:%M"),
        "entry_px": round(fill_entry, 2),
        "stop_px": round(stop_px, 2),
        "exit_px": round(fill_exit, 2),
        "reason": reason,
        "gross_r": r_mult,
        "gross_pnl_inr": round(gross_no_slip, 2),
        "slippage_inr": slip_inr,
        "charges_inr": charges,
        "net_pnl_inr": net_pnl,
    }


def run_backtest(universe, capital=1000000.0, lookback=14, min_price=100.0, min_adv=300000,
                 min_atr_pct=1.2, min_rvol=1.5, max_positions=5, risk_pct=0.005,
                 max_leverage=3.0, stop_mode="atr", stop_atr_frac=0.20, entry_mode="close",
                 entry_until="11:30", flat_by="15:15", long_only=False, target_r=None,
                 slippage_bps=5.0):
    """Run causal Stocks-in-Play 5m ORB multi-position portfolio simulation across universe."""
    date_counts = {}
    for smap in universe.values():
        for d in smap:
            date_counts[d] = date_counts.get(d, 0) + 1
    min_syms = max(1, len(universe) // 4)
    all_dates = sorted(d for d, cnt in date_counts.items() if cnt >= min_syms)
    if len(all_dates) <= lookback:
        raise SIPError("need > %d trading dates across universe (got %d)" % (lookback, len(all_dates)))

    flat_t = _parse_hhmm(flat_by)
    flat_slot = max(2, min(SESSION_SLOTS - 1, ((flat_t.hour * 60 + flat_t.minute) - (9 * 60 + 15)) // 5 - 1))
    ent_t = _parse_hhmm(entry_until)
    entry_cutoff_slot = max(1, min(flat_slot - 1, ((ent_t.hour * 60 + ent_t.minute) - (9 * 60 + 15)) // 5 - 1))
    slip_frac = float(slippage_bps) / 10000.0

    equity = float(capital)
    peak_eq = equity
    max_dd_pct = 0.0
    trades = []
    day_rows = []
    total_candidates = 0

    for d_idx in range(lookback, len(all_dates)):
        cur_date = all_dates[d_idx]
        day_start_eq = equity

        # 1. Rank Stocks in Play at opening range close (strictly causal)
        cands = []
        for sym, smap in universe.items():
            sess = smap.get(cur_date)
            if not sess:
                continue
            stats = _prior_stats(smap, all_dates, cur_date, lookback)
            if stats is None:
                continue
            atr14, adv14, or0_vol14, or1_vol14 = stats
            bar0 = sess["bars"][0]
            op = bar0["o"]
            if op < float(min_price) or adv14 < float(min_adv):
                continue
            atr_pct = (atr14 / op) * 100.0 if op > 0 else 0.0
            if atr_pct < float(min_atr_pct):
                continue
            if or0_vol14 > 0 and bar0["v"] > 0:
                or_bars = 1
                rvol = float(bar0["v"]) / float(or0_vol14)
                or_close = bar0["c"]
            elif or1_vol14 > 0 and len(sess["bars"]) > 1 and sess["bars"][1]["v"] > 0:
                # Yahoo .NS quirk: slot 0 reports V=0; use slot 1 causally (10m ORB, entries from slot 2)
                or_bars = 2
                rvol = float(sess["bars"][1]["v"]) / float(or1_vol14)
                or_close = sess["bars"][1]["c"]
            else:
                continue
            if rvol < float(min_rvol):
                continue
            if or_close > op:
                side = "LONG"
            elif or_close < op and not long_only:
                side = "SHORT"
            else:
                continue
            cands.append((rvol, sym, sess, side, atr14, or_bars))

        cands.sort(key=lambda x: (-x[0], x[1]))
        selected = cands[:int(max_positions)]
        total_candidates += len(selected)
        # The ranking uses RVOL of every candidate, so in breakout mode no entry may
        # fill before the latest opening-range bar used in that ranking has closed.
        first_entry_slot = max((c[5] for c in cands), default=1) if entry_mode == "breakout" else None

        # 2. Equal-risk + leverage-capped sizing per selected Stock in Play
        per_pos_notional_cap = (day_start_eq * float(max_leverage)) / float(max(1, int(max_positions)))
        risk_budget_per_trade = day_start_eq * float(risk_pct)
        day_trades = []

        for rvol, sym, sess, side, atr14, or_bars in selected:
            tr = _simulate_stock_trade(
                sym, sess, side, atr14, risk_budget_per_trade, per_pos_notional_cap,
                stop_mode, stop_atr_frac, entry_mode, entry_cutoff_slot, flat_slot,
                slip_frac, or_bars=or_bars, target_r=target_r,
                first_entry_slot=first_entry_slot,
            )
            if tr is not None:
                tr["rvol"] = round(rvol, 2)
                day_trades.append(tr)
                trades.append(tr)

        day_net = round(sum(t["net_pnl_inr"] for t in day_trades), 2)
        equity = round(equity + day_net, 2)
        day_ret = (equity / day_start_eq - 1.0) if day_start_eq > 0 else 0.0
        if equity > peak_eq:
            peak_eq = equity
        dd_pct = ((peak_eq - equity) / peak_eq * 100.0) if peak_eq > 0 else 0.0
        if dd_pct > max_dd_pct:
            max_dd_pct = dd_pct
        day_rows.append({
            "date": cur_date,
            "candidates": len(selected),
            "trades": len(day_trades),
            "net_pnl_inr": day_net,
            "return_pct": round(day_ret * 100.0, 3),
            "equity_inr": equity,
            "drawdown_pct": round(dd_pct, 2),
        })

    return _summarize(len(universe), capital, equity, max_dd_pct, trades, day_rows, total_candidates, {
        "lookback": lookback, "min_price": min_price, "min_adv": min_adv,
        "min_atr_pct": min_atr_pct, "min_rvol": min_rvol, "max_positions": max_positions,
        "risk_pct": risk_pct, "max_leverage": max_leverage, "stop_mode": stop_mode,
        "stop_atr_frac": stop_atr_frac, "entry_mode": entry_mode,
        "entry_until": entry_until, "flat_by": flat_by, "long_only": long_only,
        "target_r": target_r, "slippage_bps": slippage_bps,
    })


def _summarize(n_syms, init_cap, final_eq, max_dd_pct, trades, day_rows, total_cands, params):
    n_days = len(day_rows)
    net_pnl = round(final_eq - init_cap, 2)
    gross_pnl = round(sum(t["gross_pnl_inr"] for t in trades), 2)
    charges = round(sum(t["charges_inr"] for t in trades), 2)
    slip = round(sum(t["slippage_inr"] for t in trades), 2)
    avg_day = round(net_pnl / n_days, 2) if n_days else 0.0
    tot_ret = round((final_eq / init_cap - 1.0) * 100.0, 2) if init_cap > 0 else 0.0

    rets = [d["return_pct"] / 100.0 for d in day_rows]
    if len(rets) >= 2:
        mean_r = sum(rets) / len(rets)
        sd_r = statistics.stdev(rets)
        sharpe = round((mean_r / sd_r) * math.sqrt(248.0), 2) if sd_r > 1e-12 else 0.0
        down = [r for r in rets if r < 0]
        ds_sd = math.sqrt(sum(r * r for r in down) / len(rets)) if down else 0.0
        sortino = round((mean_r / ds_sd) * math.sqrt(248.0), 2) if ds_sd > 1e-12 else 0.0
    else:
        sharpe, sortino = 0.0, 0.0

    ann_ret = round(((final_eq / init_cap) ** (248.0 / max(1, n_days)) - 1.0) * 100.0, 2) if final_eq > 0 else -100.0
    calmar = round(ann_ret / max_dd_pct, 2) if max_dd_pct > 0.01 else 0.0

    wins = [t["net_pnl_inr"] for t in trades if t["net_pnl_inr"] > 0]
    losses = [-t["net_pnl_inr"] for t in trades if t["net_pnl_inr"] <= 0]
    wr = round(100.0 * len(wins) / len(trades), 1) if trades else 0.0
    pf = round(sum(wins) / sum(losses), 2) if sum(losses) > 0 else (99.0 if wins else 0.0)
    avg_r = round(sum(t["gross_r"] for t in trades) / len(trades), 3) if trades else 0.0
    max_r = round(max((t["gross_r"] for t in trades), default=0.0), 2)

    longs = [t for t in trades if t["side"] == "LONG"]
    shorts = [t for t in trades if t["side"] == "SHORT"]
    mid = n_days // 2
    h1 = round(sum(d["net_pnl_inr"] for d in day_rows[:mid]), 2)
    h2 = round(sum(d["net_pnl_inr"] for d in day_rows[mid:]), 2)

    return {
        "schema": "day-trader-stocks-in-play/v1",
        "universe_size": n_syms,
        "params": params,
        "sessions_tested": n_days,
        "date_range": [day_rows[0]["date"], day_rows[-1]["date"]] if day_rows else [],
        "initial_capital_inr": round(init_cap, 2),
        "final_equity_inr": round(final_eq, 2),
        "gross_pnl_inr": gross_pnl,
        "slippage_inr": slip,
        "charges_inr": charges,
        "net_pnl_inr": net_pnl,
        "total_return_pct": tot_ret,
        "annualized_return_pct": ann_ret,
        "avg_daily_net_inr": avg_day,
        "sharpe": sharpe,
        "sortino": sortino,
        "max_drawdown_pct": round(max_dd_pct, 2),
        "calmar": calmar,
        "candidates_selected": total_cands,
        "trades_count": len(trades),
        "win_rate_pct": wr,
        "profit_factor": pf,
        "avg_gross_r": avg_r,
        "best_trade_r": max_r,
        "long_trades": len(longs),
        "long_net_inr": round(sum(t["net_pnl_inr"] for t in longs), 2),
        "short_trades": len(shorts),
        "short_net_inr": round(sum(t["net_pnl_inr"] for t in shorts), 2),
        "half1_net_inr": h1,
        "half2_net_inr": h2,
        "trades": trades,
        "days": day_rows,
    }


def _day_return_frac(row, fallback_capital):
    """Extract true daily fractional return against day-start equity (avoiding double compounding)."""
    pnl = float(row["net_pnl_inr"])
    if row.get("equity_inr") is not None:
        start_eq = float(row["equity_inr"]) - pnl
        if start_eq > 0:
            return pnl / start_eq
    if row.get("return_pct") is not None:
        return float(row["return_pct"]) / 100.0
    return pnl / max(1.0, float(fallback_capital))


def combine_sleeves(doc_a, doc_b, weight_a=0.5, weight_b=0.5, capital=1000000.0):
    """Combine daily P&L series of Sleeve A and Sleeve B on overlapping NSE dates."""
    cap_a = float(doc_a.get("initial_capital_inr", 1.0))
    cap_b = float(doc_b.get("initial_capital_inr", 1.0))
    map_a = {d["date"]: _day_return_frac(d, cap_a) for d in (doc_a.get("days") or [])}
    map_b = {d["date"]: _day_return_frac(d, cap_b) for d in (doc_b.get("days") or [])}
    dates = sorted(set(map_a) & set(map_b))
    if not dates:
        raise SIPError("no overlapping dates between Sleeve A and Sleeve B")

    ra = [map_a[d] for d in dates]
    rb = [map_b[d] for d in dates]
    corr = _pearson(ra, rb)

    eq = float(capital)
    peak = eq
    max_dd = 0.0
    comb_rets = []
    comb_days = []
    for d in dates:
        r_c = float(weight_a) * map_a[d] + float(weight_b) * map_b[d]
        pnl = round(eq * r_c, 2)
        eq = round(eq + pnl, 2)
        if eq > peak:
            peak = eq
        dd = ((peak - eq) / peak * 100.0) if peak > 0 else 0.0
        if dd > max_dd:
            max_dd = dd
        comb_rets.append(r_c)
        comb_days.append({"date": d, "net_pnl_inr": pnl, "equity_inr": eq, "drawdown_pct": round(dd, 2)})

    mean_r = sum(comb_rets) / len(comb_rets)
    sd_r = statistics.stdev(comb_rets) if len(comb_rets) >= 2 else 0.0
    sharpe = round((mean_r / sd_r) * math.sqrt(248.0), 2) if sd_r > 1e-12 else 0.0
    net_pnl = round(eq - capital, 2)
    ann_ret = round(((eq / capital) ** (248.0 / len(dates)) - 1.0) * 100.0, 2) if eq > 0 else -100.0
    calmar = round(ann_ret / max_dd, 2) if max_dd > 0.01 else 0.0
    return {
        "schema": "day-trader-combined-portfolio/v1",
        "sessions_overlapping": len(dates),
        "date_range": [dates[0], dates[-1]],
        "weights": {"sleeve_a": weight_a, "sleeve_b": weight_b},
        "daily_correlation": round(corr, 3),
        "initial_capital_inr": round(capital, 2),
        "final_equity_inr": eq,
        "net_pnl_inr": net_pnl,
        "avg_daily_net_inr": round(net_pnl / len(dates), 2),
        "total_return_pct": round((eq / capital - 1.0) * 100.0, 2),
        "annualized_return_pct": ann_ret,
        "sharpe": sharpe,
        "max_drawdown_pct": round(max_dd, 2),
        "calmar": calmar,
        "days": comb_days,
    }


def _pearson(xs, ys):
    n = len(xs)
    if n < 2:
        return 0.0
    mx, my = sum(xs) / n, sum(ys) / n
    num = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    dx = math.sqrt(sum((x - mx) ** 2 for x in xs))
    dy = math.sqrt(sum((y - my) ** 2 for y in ys))
    return (num / (dx * dy)) if (dx > 1e-12 and dy > 1e-12) else 0.0


def format_summary_text(res):
    p = res["params"]
    dr = "%s .. %s" % (res["date_range"][0], res["date_range"][1]) if res["date_range"] else "n/a"
    lines = [
        "=== Sleeve B: NSE Stocks-in-Play 5m ORB (%d stocks) ===" % res["universe_size"],
        "Window      : %s (%d sessions)" % (dr, res["sessions_tested"]),
        "Config      : capital=INR %s | RVOL>=%.1fx | top=%d | stop=%s(%.2f) | entry=%s | %s | slip=%.1fbps" % (
            _fmt_inr(res["initial_capital_inr"], 0), p["min_rvol"], p["max_positions"],
            p["stop_mode"], p["stop_atr_frac"], p["entry_mode"],
            "long-only" if p["long_only"] else "long+short", p["slippage_bps"]),
        "Net P&L     : INR %s (%+.2f%%) | Avg/session: INR %s" % (
            _fmt_inr(res["net_pnl_inr"], 2, True), res["total_return_pct"],
            _fmt_inr(res["avg_daily_net_inr"], 2, True)),
        "Breakdown   : Gross INR %s | Charges INR %s | Slippage INR %s" % (
            _fmt_inr(res["gross_pnl_inr"], 2, True), _fmt_inr(res["charges_inr"]),
            _fmt_inr(res["slippage_inr"])),
        "Risk Metrics: Sharpe=%.2f | Sortino=%.2f | MaxDD=%.2f%% | Calmar=%.2f | PF=%.2f | Win=%.1f%% (%d trades, avg %+.2fR, best +%.1fR)" % (
            res["sharpe"], res["sortino"], res["max_drawdown_pct"], res["calmar"],
            res["profit_factor"], res["win_rate_pct"], res["trades_count"],
            res["avg_gross_r"], res["best_trade_r"]),
        "Sides/Split : Long %d (INR %s) | Short %d (INR %s) | H1 INR %s | H2 INR %s" % (
            res["long_trades"], _fmt_inr(res["long_net_inr"], 2, True),
            res["short_trades"], _fmt_inr(res["short_net_inr"], 2, True),
            _fmt_inr(res["half1_net_inr"], 2, True), _fmt_inr(res["half2_net_inr"], 2, True)),
    ]
    return "\n".join(lines)


# ---------------------------------------------------------------- CLI

def _read_symbol_list(a):
    syms = []
    if a.symbols:
        for tok in re.split(r"[,\s]+", a.symbols):
            if tok.strip():
                syms.append(normalize_symbol(tok))
    elif a.universe:
        if not os.path.isfile(a.universe):
            raise SIPError("universe file not found: %s" % a.universe)
        with open(a.universe, encoding="utf-8") as fh:
            for ln in fh:
                ln = ln.strip()
                if ln and not ln.startswith("#"):
                    syms.append(normalize_symbol(ln.split("|")[0]))
    out = []
    for s in syms:
        if s and not s.startswith("^") and s not in out:
            out.append(s)
    if a.limit:
        out = out[:a.limit]
    if not out:
        raise SIPError("provide --symbols ... or --universe PATH")
    return out


def cmd_fetch(a):
    os.makedirs(a.out, exist_ok=True)
    syms = _read_symbol_list(a)
    ok, failed = 0, {}
    for i, sym in enumerate(syms):
        out_p = os.path.join(a.out, "%s.json.gz" % sym)
        if a.resume and os.path.isfile(out_p):
            ok += 1
            continue
        if i and a.pause:
            _sleep(a.pause)
        try:
            doc = fetch_yahoo_60d_5m(sym)
            with gzip.open(out_p, "wt", encoding="utf-8") as fh:
                json.dump(doc, fh, separators=(",", ":"))
            ok += 1
        except SIPError as exc:
            failed[sym] = str(exc)
        if not a.json and (i + 1) % 25 == 0:
            print("  fetched %d/%d (%d ok, %d failed)..." % (i + 1, len(syms), ok, len(failed)), file=sys.stderr)
    summary = {"out": a.out, "requested": len(syms), "saved": ok, "failed_count": len(failed), "failed": failed}
    if a.json:
        print(json.dumps(summary, indent=2))
    else:
        print("Fetched %d/%d symbols -> %s (%d failed)." % (ok, len(syms), a.out, len(failed)))
    return 0 if ok > 0 else 1


def cmd_run(a):
    univ = load_universe_dir(a.dir)
    res = run_backtest(
        univ, capital=a.capital, lookback=a.lookback, min_price=a.min_price, min_adv=a.min_adv,
        min_atr_pct=a.min_atr_pct, min_rvol=a.min_rvol, max_positions=a.max_positions,
        risk_pct=a.risk_pct, max_leverage=a.max_leverage, stop_mode=a.stop_mode,
        stop_atr_frac=a.stop_atr_frac, entry_mode=a.entry_mode, entry_until=a.entry_until,
        flat_by=a.flat_by, long_only=a.long_only, target_r=a.target_r, slippage_bps=a.slippage_bps,
    )
    if a.out:
        d = os.path.dirname(a.out)
        if d:
            os.makedirs(d, exist_ok=True)
        with open(a.out, "w", encoding="utf-8") as fh:
            json.dump(res, fh, indent=2)
            fh.write("\n")
    if a.json:
        print(json.dumps(res, indent=2))
    else:
        print(format_summary_text(res))
    return 0


def cmd_sweep(a):
    univ = load_universe_dir(a.dir)
    configs = [
        ("RVOL>=1.5 | stop=10%ATR | brk | L+S", dict(min_rvol=1.5, stop_mode="atr", stop_atr_frac=0.10, entry_mode="breakout", long_only=False)),
        ("RVOL>=1.5 | stop=15%ATR | brk | L+S", dict(min_rvol=1.5, stop_mode="atr", stop_atr_frac=0.15, entry_mode="breakout", long_only=False)),
        ("RVOL>=1.5 | stop=20%ATR | brk | L+S", dict(min_rvol=1.5, stop_mode="atr", stop_atr_frac=0.20, entry_mode="breakout", long_only=False)),
        ("RVOL>=2.0 | stop=15%ATR | brk | L+S", dict(min_rvol=2.0, stop_mode="atr", stop_atr_frac=0.15, entry_mode="breakout", long_only=False)),
        ("RVOL>=2.0 | stop=20%ATR | brk | L+S", dict(min_rvol=2.0, stop_mode="atr", stop_atr_frac=0.20, entry_mode="breakout", long_only=False)),
        ("RVOL>=1.5 | stop=OR5    | brk | L+S", dict(min_rvol=1.5, stop_mode="or5", stop_atr_frac=0.15, entry_mode="breakout", long_only=False)),
        ("RVOL>=1.5 | stop=15%ATR | cls | L+S", dict(min_rvol=1.5, stop_mode="atr", stop_atr_frac=0.15, entry_mode="close", long_only=False)),
        ("RVOL>=2.0 | stop=15%ATR | brk | L-only", dict(min_rvol=2.0, stop_mode="atr", stop_atr_frac=0.15, entry_mode="breakout", long_only=True)),
        ("RVOL>=2.0 | stop=15%ATR | 3R  | L+S", dict(min_rvol=2.0, stop_mode="atr", stop_atr_frac=0.15, entry_mode="breakout", long_only=False, target_r=3.0)),
    ]
    rows = []
    for lb, kw in configs:
        r = run_backtest(
            univ, capital=a.capital, lookback=a.lookback, min_price=a.min_price,
            min_adv=a.min_adv, min_atr_pct=a.min_atr_pct, max_positions=a.max_positions,
            risk_pct=a.risk_pct, max_leverage=a.max_leverage, slippage_bps=a.slippage_bps, **kw
        )
        rows.append((lb, r))
    if a.json:
        print(json.dumps([{"label": lb, "summary": {k: v for k, v in r.items() if k not in ("trades", "days")}}
                          for lb, r in rows], indent=2))
    else:
        print("Sleeve B Robustness Sweep (%d stocks | Capital INR %s | max_lev=%.1fx | slip=%.1f bps | %d sessions)" % (
            len(univ), _fmt_inr(a.capital, 0), a.max_leverage, a.slippage_bps, rows[0][1]["sessions_tested"]))
        print("%-38s | %3s | %5s | %9s | %8s | %6s | %6s | %5s | %9s | %9s" % (
            "Config", "Tr", "Win%", "Net PnL", "Avg/Day", "Sharpe", "MaxDD", "PF", "H1 Net", "H2 Net"))
        print("-" * 120)
        for lb, r in rows:
            print("%-38s | %3d | %4.1f%% | %+9.0f | %+8.0f | %6.2f | %5.2f%% | %5.2f | %+9.0f | %+9.0f" % (
                lb, r["trades_count"], r["win_rate_pct"], r["net_pnl_inr"], r["avg_daily_net_inr"],
                r["sharpe"], r["max_drawdown_pct"], r["profit_factor"], r["half1_net_inr"], r["half2_net_inr"]))
    return 0


def cmd_combine(a):
    with open(a.a, encoding="utf-8") as fh:
        doc_a = json.load(fh)
    with open(a.b, encoding="utf-8") as fh:
        doc_b = json.load(fh)
    res = combine_sleeves(doc_a, doc_b, weight_a=a.weight_a, weight_b=a.weight_b, capital=a.capital)
    if a.json:
        print(json.dumps(res, indent=2))
    else:
        print("=== Combined 2-Sleeve Portfolio (A=%.0f%% / B=%.0f%%) ===" % (a.weight_a * 100, a.weight_b * 100))
        print("Overlap     : %s .. %s (%d sessions) | Daily Correlation: %+.3f" % (
            res["date_range"][0], res["date_range"][1], res["sessions_overlapping"], res["daily_correlation"]))
        print("Net P&L     : INR %s (%+.2f%%) | Avg/session: INR %s" % (
            _fmt_inr(res["net_pnl_inr"], 2, True), res["total_return_pct"],
            _fmt_inr(res["avg_daily_net_inr"], 2, True)))
        print("Risk Metrics: Sharpe=%.2f | MaxDD=%.2f%% | Calmar=%.2f | AnnRet=%+.1f%%" % (
            res["sharpe"], res["max_drawdown_pct"], res["calmar"], res["annualized_return_pct"]))
    return 0


def build_parser():
    ap = argparse.ArgumentParser(description="Sleeve B: NSE Stocks-in-Play 5-Minute ORB Simulator.")
    sub = ap.add_subparsers(dest="cmd")

    p = sub.add_parser("fetch", help="download 60d 5m Yahoo .NS charts for a stock universe")
    p.add_argument("--symbols", help="comma/space separated NSE symbols")
    p.add_argument("--universe", help="universe.txt (e.g. nifty500.txt)")
    p.add_argument("--limit", type=int, default=80, help="max symbols to fetch (default 80)")
    p.add_argument("--pause", type=float, default=PAUSE)
    p.add_argument("--resume", action="store_true", help="skip symbols already saved in --out")
    p.add_argument("--out", default=os.path.join("trader", "sim", "sip"))
    p.add_argument("--json", action="store_true")

    for name, htxt in (("run", "run single multi-position backtest"), ("sweep", "run robustness matrix")):
        p = sub.add_parser(name, help=htxt)
        p.add_argument("--dir", required=True, help="directory of 5m .json.gz or .csv files")
        p.add_argument("--capital", type=float, default=1000000.0)
        p.add_argument("--lookback", type=int, default=14)
        p.add_argument("--min-price", type=float, default=100.0)
        p.add_argument("--min-adv", type=int, default=300000)
        p.add_argument("--min-atr-pct", type=float, default=1.2)
        p.add_argument("--max-positions", type=int, default=5)
        p.add_argument("--risk-pct", type=float, default=0.005)
        p.add_argument("--max-leverage", type=float, default=3.0)
        p.add_argument("--slippage-bps", type=float, default=5.0)
        p.add_argument("--json", action="store_true")
        if name == "run":
            p.add_argument("--min-rvol", type=float, default=1.5)
            p.add_argument("--stop-mode", choices=["atr", "or5"], default="atr")
            p.add_argument("--stop-atr-frac", type=float, default=0.20)
            p.add_argument("--entry-mode", choices=["close", "breakout"], default="close")
            p.add_argument("--entry-until", default="11:30")
            p.add_argument("--flat-by", default="15:15")
            p.add_argument("--long-only", action="store_true")
            p.add_argument("--target-r", type=float)
            p.add_argument("--out", help="write full JSON result to path")

    p = sub.add_parser("combine", help="combine Sleeve A and Sleeve B daily JSON outputs")
    p.add_argument("--a", required=True, help="Sleeve A JSON output from index_momentum.py run --out")
    p.add_argument("--b", required=True, help="Sleeve B JSON output from stocks_in_play.py run --out")
    p.add_argument("--weight-a", type=float, default=0.5)
    p.add_argument("--weight-b", type=float, default=0.5)
    p.add_argument("--capital", type=float, default=1000000.0)
    p.add_argument("--json", action="store_true")
    return ap


def main(argv=None):
    ap = build_parser()
    a = ap.parse_args(argv)
    if not a.cmd:
        ap.print_help()
        return 2
    try:
        return {"fetch": cmd_fetch, "run": cmd_run, "sweep": cmd_sweep, "combine": cmd_combine}[a.cmd](a)
    except SIPError as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
