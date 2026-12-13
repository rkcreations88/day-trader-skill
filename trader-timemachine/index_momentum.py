#!/usr/bin/env python3
"""Sleeve A: NSE Index Noise Area + VWAP Intraday Momentum Simulator.
Standard library only (Python 3.8+).

Implements the peer-reviewed causal intraday index momentum model from:
  - Zarattini, Aziz & Barbon (2024), "Beat the Market: An Effective Intraday
    Momentum Strategy for S&P500 ETF (SPY)" (SSRN 4824172)
  - Delgado (2026), independent 2000-2026 replication (SSRN 7323419)
  - Zarattini & Aziz (2023), VWAP trend trailing stop (SSRN 4631351)

Adapted cleanly for NSE India (09:15-15:30 IST, NIFTYBEES / BANKBEES / Nifty
Futures / Bank Nifty Futures) with exact 2026 Indian MIS & Futures charges,
realistic per-leg slippage, volatility-targeted sizing, and zero look-ahead.

    python3 index_momentum.py fetch --symbols NIFTYBEES,BANKBEES --out /tmp/trader-sim/index-60d
    python3 index_momentum.py run --data /tmp/trader-sim/index-60d/NIFTYBEES.json.gz --capital 1000000
    python3 index_momentum.py run --csv /path/to/nifty_5m_3yr.csv --symbol NIFTY --instrument futures --capital 1000000
    python3 index_momentum.py sweep --data /tmp/trader-sim/index-60d/NIFTYBEES.json.gz --capital 1000000

Rules (strictly causal, zero look-ahead):
  1. For each intraday 5-min bar slot k (09:20..15:30 IST), compute sigma(d, k)
     as the mean of abs(Close(d-j, k) / Open(d-j) - 1) over the previous L
     completed full sessions (default L = 14).
  2. Gap-aware Noise Area boundaries at slot k:
       Upper(d, k) = max(Open(d), PrevClose(d)) * (1 + VM * sigma(d, k))
       Lower(d, k) = min(Open(d), PrevClose(d)) * (1 - VM * sigma(d, k))
  3. Cumulative intraday VWAP from 09:15 through slot k:
       VWAP(d, k) = sum(typical_price * volume) / sum(volume)
     (falls back to equal-weighted typical price if volume is absent).
  4. At each checkpoint (default every 15 or 30 minutes, after bar close):
       - Enter LONG  when close > Upper(d, k) (and close > VWAP if --use-vwap)
       - Enter SHORT when close < Lower(d, k) (and close < VWAP if --use-vwap), unless --long-only
       - Exit LONG   when close < trail_long  = max(Upper, VWAP) (or Upper if no VWAP)
       - Exit SHORT  when close > trail_short = min(Lower, VWAP) (or Lower if no VWAP)
       - Flatten all positions at --flat-by (default 15:15 IST for MIS, 15:25 for Futures).
  5. Volatility-targeted sizing:
       notional = equity * min(max_leverage, target_daily_vol / realized_14d_daily_vol)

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
PAUSE = 0.5
BACKOFF = 5.0
EPOCH = datetime.datetime(1970, 1, 1)
IST_OFFSET = datetime.timedelta(hours=5, minutes=30)
OPEN_TIME = datetime.time(9, 15)
CLOSE_TIME = datetime.time(15, 30)
STEP_SEC = 300        # 5-minute bars
SESSION_SLOTS = 75    # 09:15..15:30 IST
MAX_FILLED_BARS = 8   # tolerate Yahoo null closing bars cleanly

# 2026 Zerodha equity MIS and NSE index futures fee parameters
MIS_TXN_RATE = 0.0000307
FUT_TXN_RATE = 0.0000173
SEBI_RATE = 0.000001
GST_RATE = 0.18
MIS_STT_SELL = 0.00025
FUT_STT_SELL = 0.00020
MIS_STAMP_BUY = 0.00003
FUT_STAMP_BUY = 0.00002


class IMError(Exception):
    pass


# ---------------------------------------------------------------- time & symbols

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


def _parse_hhmm(text):
    m = re.match(r"^\s*(\d{1,2}):(\d{2})\s*$", str(text or ""))
    if not m:
        raise IMError("want HH:MM IST time, got %r" % (text,))
    h, mi = int(m.group(1)), int(m.group(2))
    if h > 23 or mi > 59:
        raise IMError("invalid clock time %r" % (text,))
    return datetime.time(h, mi)


# ---------------------------------------------------------------- Indian charges

def _paise(x):
    return math.floor(float(x) * 100.0 + 0.5 + 1e-9) / 100.0


def indian_round_trip_charges(entry_price, exit_price, qty, side="LONG", instrument="mis"):
    """Exact 2026 Indian statutory + Zerodha brokerage charges in INR.
    instrument='mis' (NSE equity MIS) or 'futures' (NSE index futures)."""
    if qty <= 0 or entry_price <= 0 or exit_price <= 0:
        return {"brokerage": 0.0, "stt": 0.0, "exchange_txn": 0.0, "sebi": 0.0,
                "stamp": 0.0, "gst": 0.0, "total": 0.0}
    side_u = str(side).upper()
    inst = str(instrument).lower()
    if side_u == "LONG":
        buy_val = _paise(entry_price * qty)
        sell_val = _paise(exit_price * qty)
    else:
        sell_val = _paise(entry_price * qty)
        buy_val = _paise(exit_price * qty)
    turnover = _paise(buy_val + sell_val)

    brok_buy = _paise(min(20.0, 0.0003 * buy_val))
    brok_sell = _paise(min(20.0, 0.0003 * sell_val))
    brokerage = _paise(brok_buy + brok_sell)

    if inst == "futures":
        stt = _paise(FUT_STT_SELL * sell_val)
        txn = _paise(FUT_TXN_RATE * turnover)
        stamp = _paise(FUT_STAMP_BUY * buy_val)
    else:
        stt = _paise(MIS_STT_SELL * sell_val)
        txn = _paise(MIS_TXN_RATE * turnover)
        stamp = _paise(MIS_STAMP_BUY * buy_val)

    sebi = _paise(SEBI_RATE * turnover)
    gst = _paise(GST_RATE * (brokerage + txn + sebi))
    total = _paise(brokerage + stt + txn + sebi + stamp + gst)
    return {
        "brokerage": brokerage, "stt": stt, "exchange_txn": txn,
        "sebi": sebi, "stamp": stamp, "gst": gst, "total": total,
    }


# ---------------------------------------------------------------- fetching & loading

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
                raise IMError("Yahoo answered HTTP %d for %s" % (exc.code, ysym))
            except (urllib.error.URLError, OSError, ValueError) as exc:
                last_err = str(getattr(exc, "reason", exc))
                break
    raise IMError("Yahoo fetch failed for %s: %s" % (ysym, last_err))


def load_yahoo_sessions(path):
    """Load Yahoo v8 5m chart (.json or .json.gz) -> (symbol, ordered list of day session dicts)."""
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
    meta = r0.get("meta") or {}
    sym = normalize_symbol(meta.get("symbol") or os.path.basename(path).split(".")[0])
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
        ist = to_ist(utc_of(ts))
        raw.append((ist, o_f, h_f, l_f, c_f, v_i))
    return sym, _group_into_sessions(raw)


def _parse_csv_ist(text):
    t = str(text or "").strip()
    if not t:
        return None
    t = t.replace("T", " ")
    if t.endswith("Z"):
        dt = datetime.datetime.fromisoformat(t[:-1])
        return to_ist(dt)
    # Handle +05:30 or similar offset
    m_off = re.match(r"^(\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}(?::\d{2})?)([+-]\d{2}:?\d{2})$", t)
    if m_off:
        off_s = m_off.group(2)
        if ":" not in off_s:
            off_s = off_s[:3] + ":" + off_s[3:]
        dt = datetime.datetime.fromisoformat(m_off.group(1) + off_s)
        utc = (dt - dt.utcoffset()).replace(tzinfo=None)
        return to_ist(utc)
    # Naive timestamp assumed IST (standard for Kite Historical API / NSE CSV exports)
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%d-%m-%Y %H:%M:%S", "%d-%m-%Y %H:%M"):
        try:
            return datetime.datetime.strptime(t, fmt)
        except ValueError:
            pass
    return None


def load_csv_sessions(path, symbol_hint="INDEX"):
    """Load 5m OHLCV CSV (Kite Historical API / NSE vendor format) -> (symbol, sessions).
    Expected columns (case-insensitive): date/timestamp/datetime, open, high, low, close, [volume]."""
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
                ist = _parse_csv_ist(row.get(t_col))
                if ist is None:
                    continue
                try:
                    o_f = float(row[cols["open"]])
                    h_f = float(row[cols["high"]])
                    l_f = float(row[cols["low"]])
                    c_f = float(row[cols["close"]])
                    v_i = int(float(row[v_col])) if (v_col and row.get(v_col) not in (None, "")) else 0
                except (ValueError, TypeError):
                    continue
                raw.append((ist, o_f, h_f, l_f, c_f, v_i))
    except OSError as exc:
        raise IMError("could not read CSV %s: %s" % (path, exc))
    return normalize_symbol(symbol_hint), _group_into_sessions(raw)


def _group_into_sessions(raw_bars):
    """Group (ist_dt, o, h, l, c, v) into complete 75-slot NSE sessions (09:15..15:30 IST).
    Fills up to MAX_FILLED_BARS missing 5m slots flat at previous close."""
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
                "slot": slot,
                "start": ist,
                "end": ist + datetime.timedelta(minutes=5),
                "o": o_f, "h": h_f, "l": l_f, "c": c_f, "v": max(0, v_i),
            }
    sessions = []
    prev_close = None
    for d in sorted(by_day.keys()):
        slots_map = by_day[d]
        if 0 not in slots_map:
            continue
        missing = SESSION_SLOTS - len(slots_map)
        if missing > MAX_FILLED_BARS:
            continue
        bars = []
        last_c = slots_map[0]["c"]
        for k in range(SESSION_SLOTS):
            if k in slots_map:
                b = slots_map[k]
                last_c = b["c"]
                bars.append(b)
            else:
                st = datetime.datetime.combine(d, OPEN_TIME) + datetime.timedelta(minutes=5 * k)
                bars.append({
                    "slot": k, "start": st, "end": st + datetime.timedelta(minutes=5),
                    "o": last_c, "h": last_c, "l": last_c, "c": last_c, "v": 0, "filled": True,
                })
        day_open = bars[0]["o"]
        day_close = bars[-1]["c"]
        sessions.append({
            "date": d.isoformat(),
            "open": day_open,
            "close": day_close,
            "prev_close": prev_close if prev_close is not None else day_open,
            "bars": bars,
            "filled_bars": missing,
        })
        prev_close = day_close
    return sessions


# ---------------------------------------------------------------- causal Noise Area + VWAP engine

def compute_causal_sigma(prior_sessions):
    """Given the previous L completed sessions, return list of length 75:
    sigma[k] = mean(abs(Close(s, k) / Open(s) - 1) for s in prior_sessions)."""
    n = len(prior_sessions)
    if n == 0:
        return [0.0] * SESSION_SLOTS
    out = []
    for k in range(SESSION_SLOTS):
        tot = 0.0
        for s in prior_sessions:
            op = s["open"]
            if op > 0:
                tot += abs(s["bars"][k]["c"] / op - 1.0)
        out.append(tot / float(n))
    return out


def compute_realized_daily_vol(prior_sessions):
    """Causal realized daily close-to-close return std dev over prior_sessions."""
    rets = []
    for s in prior_sessions:
        pc = s["prev_close"]
        if pc and pc > 0:
            rets.append(s["close"] / pc - 1.0)
    if len(rets) < 2:
        return 0.01  # fallback 1% daily vol
    sd = statistics.stdev(rets)
    return max(0.002, sd)


def run_backtest(sessions, symbol="INDEX", capital=1000000.0, lookback=14, vm=1.0,
                 checkpoint_min=15, use_vwap=True, long_only=False, target_vol=0.02,
                 max_leverage=3.0, instrument="mis", slippage_bps=3.0, flat_by="15:15",
                 min_slot=3, max_trades_day=2, stop_mode="checkpoint"):
    """Strictly causal Noise Area + VWAP Momentum backtest across ordered NSE sessions."""
    if len(sessions) <= lookback:
        raise IMError("need > %d full sessions (got %d)" % (lookback, len(sessions)))
    if checkpoint_min <= 0 or checkpoint_min % 5 != 0:
        raise IMError("--checkpoint-min must be a positive multiple of 5 (e.g. 5, 15, 30)")
    flat_t = _parse_hhmm(flat_by)
    flat_slot = ((flat_t.hour * 60 + flat_t.minute) - (9 * 60 + 15)) // 5 - 1
    flat_slot = max(min_slot, min(SESSION_SLOTS - 1, flat_slot))
    cp_step = checkpoint_min // 5
    slip_frac = float(slippage_bps) / 10000.0

    equity = float(capital)
    peak_equity = equity
    max_dd_pct = 0.0
    trades = []
    day_rows = []
    has_real_volume_days = 0

    for idx in range(lookback, len(sessions)):
        prior = sessions[idx - lookback:idx]  # strictly prior completed sessions (ZERO look-ahead)
        sess = sessions[idx]
        sigma = compute_causal_sigma(prior)
        realized_vol = compute_realized_daily_vol(prior)
        lev = min(float(max_leverage), float(target_vol) / realized_vol) if target_vol > 0 else float(max_leverage)
        lev = max(0.25, lev)

        day_open = sess["open"]
        prev_close = sess["prev_close"]
        hi_anchor = max(day_open, prev_close)
        lo_anchor = min(day_open, prev_close)

        bars = sess["bars"]
        tot_day_vol = sum(b["v"] for b in bars[:flat_slot + 1])
        use_vol_vwap = tot_day_vol > 0
        if use_vol_vwap:
            has_real_volume_days += 1

        cum_pv = 0.0
        cum_v = 0.0
        cum_tp = 0.0
        pos = None  # {side, entry_px, qty, entered_at, entered_slot}
        day_trades = 0
        day_start_eq = equity

        for k in range(flat_slot + 1):
            b = bars[k]
            tp = (b["h"] + b["l"] + b["c"]) / 3.0
            if use_vol_vwap:
                cum_pv += tp * b["v"]
                cum_v += b["v"]
                vwap = (cum_pv / cum_v) if cum_v > 0 else b["c"]
            else:
                cum_tp += tp
                vwap = cum_tp / float(k + 1)

            upper = hi_anchor * (1.0 + float(vm) * sigma[k])
            lower = lo_anchor * (1.0 - float(vm) * sigma[k])
            trail_long = max(upper, vwap) if use_vwap else upper
            trail_short = min(lower, vwap) if use_vwap else lower

            # Hard EOD flatten at flat_slot
            if k == flat_slot:
                if pos is not None:
                    tr, equity = _close_pos(pos, b["c"], b["end"], "flat_by", slip_frac, instrument, equity)
                    trades.append(tr)
                    pos = None
                break

            if k < min_slot:
                continue

            is_cp = ((k + 1) % cp_step == 0)

            # Evaluate exit on open position
            if pos is not None:
                should_exit = False
                exit_px = b["c"]
                reason = "trail"
                if stop_mode == "bar" or is_cp:
                    if pos["side"] == "LONG" and b["c"] < trail_long:
                        should_exit = True
                    elif pos["side"] == "SHORT" and b["c"] > trail_short:
                        should_exit = True
                if should_exit:
                    tr, equity = _close_pos(pos, exit_px, b["end"], reason, slip_frac, instrument, equity)
                    trades.append(tr)
                    pos = None

            # Evaluate entry at checkpoints while flat
            if pos is None and is_cp and day_trades < max_trades_day:
                long_sig = (b["c"] > upper) and (not use_vwap or b["c"] > vwap)
                short_sig = (not long_only) and (b["c"] < lower) and (not use_vwap or b["c"] < vwap)
                if long_sig or short_sig:
                    side = "LONG" if long_sig else "SHORT"
                    raw_px = b["c"]
                    fill_px = raw_px * (1.0 + slip_frac) if side == "LONG" else raw_px * (1.0 - slip_frac)
                    notional = equity * lev
                    qty = int(notional // fill_px)
                    if qty > 0:
                        pos = {
                            "date": sess["date"],
                            "symbol": symbol,
                            "side": side,
                            "entry_px": round(fill_px, 4),
                            "raw_entry_px": round(raw_px, 4),
                            "qty": qty,
                            "leverage": round(lev, 2),
                            "entered_at": b["end"].strftime("%H:%M"),
                            "entered_slot": k,
                        }
                        day_trades += 1

        day_pnl = round(equity - day_start_eq, 2)
        day_ret = (equity / day_start_eq - 1.0) if day_start_eq > 0 else 0.0
        if equity > peak_equity:
            peak_equity = equity
        dd_pct = ((peak_equity - equity) / peak_equity * 100.0) if peak_equity > 0 else 0.0
        if dd_pct > max_dd_pct:
            max_dd_pct = dd_pct
        day_rows.append({
            "date": sess["date"],
            "trades": day_trades,
            "net_pnl_inr": day_pnl,
            "return_pct": round(day_ret * 100.0, 3),
            "equity_inr": round(equity, 2),
            "drawdown_pct": round(dd_pct, 2),
            "leverage_cap": round(lev, 2),
        })

    return _summarize(symbol, capital, equity, max_dd_pct, trades, day_rows,
                      has_real_volume_days, {
                          "lookback": lookback, "vm": vm, "checkpoint_min": checkpoint_min,
                          "use_vwap": use_vwap, "long_only": long_only,
                          "target_vol": target_vol, "max_leverage": max_leverage,
                          "instrument": instrument, "slippage_bps": slippage_bps,
                          "flat_by": flat_by, "max_trades_day": max_trades_day,
                      })


def _close_pos(pos, raw_exit_px, end_dt, reason, slip_frac, instrument, equity):
    side = pos["side"]
    fill_exit = raw_exit_px * (1.0 - slip_frac) if side == "LONG" else raw_exit_px * (1.0 + slip_frac)
    qty = pos["qty"]
    if side == "LONG":
        gross_no_slip = (raw_exit_px - pos["raw_entry_px"]) * qty
        gross_after_slip = (fill_exit - pos["entry_px"]) * qty
    else:
        gross_no_slip = (pos["raw_entry_px"] - raw_exit_px) * qty
        gross_after_slip = (pos["entry_px"] - fill_exit) * qty
    slip_cost = round(gross_no_slip - gross_after_slip, 2)
    ch = indian_round_trip_charges(pos["entry_px"], fill_exit, qty, side=side, instrument=instrument)
    net_pnl = round(gross_after_slip - ch["total"], 2)
    new_eq = round(equity + net_pnl, 2)
    tr = {
        "date": pos["date"],
        "symbol": pos["symbol"],
        "side": side,
        "qty": qty,
        "leverage": pos["leverage"],
        "entered_at": pos["entered_at"],
        "exited_at": end_dt.strftime("%H:%M"),
        "entry_px": round(pos["entry_px"], 2),
        "exit_px": round(fill_exit, 2),
        "reason": reason,
        "gross_pnl_inr": round(gross_no_slip, 2),
        "slippage_inr": slip_cost,
        "charges_inr": ch["total"],
        "net_pnl_inr": net_pnl,
    }
    return tr, new_eq


def _summarize(symbol, initial_cap, final_eq, max_dd_pct, trades, day_rows, vol_days, params):
    n_days = len(day_rows)
    net_pnl = round(final_eq - initial_cap, 2)
    gross_pnl = round(sum(t["gross_pnl_inr"] for t in trades), 2)
    tot_charges = round(sum(t["charges_inr"] for t in trades), 2)
    tot_slip = round(sum(t["slippage_inr"] for t in trades), 2)
    avg_daily_net = round(net_pnl / n_days, 2) if n_days else 0.0
    total_ret_pct = round((final_eq / initial_cap - 1.0) * 100.0, 2) if initial_cap > 0 else 0.0

    rets = [d["return_pct"] / 100.0 for d in day_rows]
    if len(rets) >= 2:
        mean_r = sum(rets) / len(rets)
        sd_r = statistics.stdev(rets)
        sharpe = round((mean_r / sd_r) * math.sqrt(248.0), 2) if sd_r > 1e-12 else 0.0
        downside = [r for r in rets if r < 0]
        ds_sd = math.sqrt(sum(r * r for r in downside) / len(rets)) if downside else 0.0
        sortino = round((mean_r / ds_sd) * math.sqrt(248.0), 2) if ds_sd > 1e-12 else 0.0
    else:
        sharpe, sortino = 0.0, 0.0

    ann_ret_pct = round(((final_eq / initial_cap) ** (248.0 / max(1, n_days)) - 1.0) * 100.0, 2) if final_eq > 0 else -100.0
    calmar = round(ann_ret_pct / max_dd_pct, 2) if max_dd_pct > 0.01 else 0.0

    wins = [t["net_pnl_inr"] for t in trades if t["net_pnl_inr"] > 0]
    losses = [-t["net_pnl_inr"] for t in trades if t["net_pnl_inr"] <= 0]
    win_rate = round(100.0 * len(wins) / len(trades), 1) if trades else 0.0
    pf = round(sum(wins) / sum(losses), 2) if sum(losses) > 0 else (99.0 if wins else 0.0)

    longs = [t for t in trades if t["side"] == "LONG"]
    shorts = [t for t in trades if t["side"] == "SHORT"]

    # Walk-forward stability check: 1st half vs 2nd half net P&L
    mid = n_days // 2
    h1_pnl = round(sum(d["net_pnl_inr"] for d in day_rows[:mid]), 2)
    h2_pnl = round(sum(d["net_pnl_inr"] for d in day_rows[mid:]), 2)

    return {
        "schema": "day-trader-index-momentum/v1",
        "symbol": symbol,
        "params": params,
        "sessions_tested": n_days,
        "date_range": [day_rows[0]["date"], day_rows[-1]["date"]] if day_rows else [],
        "real_volume_vwap_days": vol_days,
        "initial_capital_inr": round(initial_cap, 2),
        "final_equity_inr": round(final_eq, 2),
        "gross_pnl_inr": gross_pnl,
        "slippage_inr": tot_slip,
        "charges_inr": tot_charges,
        "net_pnl_inr": net_pnl,
        "total_return_pct": total_ret_pct,
        "annualized_return_pct": ann_ret_pct,
        "avg_daily_net_inr": avg_daily_net,
        "sharpe": sharpe,
        "sortino": sortino,
        "max_drawdown_pct": round(max_dd_pct, 2),
        "calmar": calmar,
        "trades_count": len(trades),
        "win_rate_pct": win_rate,
        "profit_factor": pf,
        "long_trades": len(longs),
        "long_net_inr": round(sum(t["net_pnl_inr"] for t in longs), 2),
        "short_trades": len(shorts),
        "short_net_inr": round(sum(t["net_pnl_inr"] for t in shorts), 2),
        "half1_net_inr": h1_pnl,
        "half2_net_inr": h2_pnl,
        "trades": trades,
        "days": day_rows,
    }


def _fmt_inr(val, decimals=2, signed=False):
    fmt = "{:+,.%df}" % decimals if signed else "{:,.%df}" % decimals
    return fmt.format(float(val))


def format_summary_text(res):
    p = res["params"]
    dr = "%s .. %s" % (res["date_range"][0], res["date_range"][1]) if res["date_range"] else "n/a"
    lines = [
        "=== Sleeve A: Index Noise Area + VWAP Momentum (%s) ===" % res["symbol"],
        "Window      : %s (%d sessions | real-volume VWAP: %d/%d days)" % (
            dr, res["sessions_tested"], res["real_volume_vwap_days"], res["sessions_tested"]),
        "Config      : capital=INR %s | %s | max_lev=%.1fx | VM=%.2f | cp=%dm | vwap=%s | %s | slip=%.1fbps" % (
            _fmt_inr(res["initial_capital_inr"], 0), p["instrument"].upper(), p["max_leverage"], p["vm"],
            p["checkpoint_min"], "on" if p["use_vwap"] else "off",
            "long-only" if p["long_only"] else "long+short", p["slippage_bps"]),
        "Net P&L     : INR %s (%+.2f%%) | Avg/session: INR %s" % (
            _fmt_inr(res["net_pnl_inr"], 2, True), res["total_return_pct"],
            _fmt_inr(res["avg_daily_net_inr"], 2, True)),
        "Breakdown   : Gross INR %s | Charges INR %s | Slippage INR %s" % (
            _fmt_inr(res["gross_pnl_inr"], 2, True), _fmt_inr(res["charges_inr"]),
            _fmt_inr(res["slippage_inr"])),
        "Risk Metrics: Sharpe=%.2f | Sortino=%.2f | MaxDD=%.2f%% | Calmar=%.2f | PF=%.2f | Win=%.1f%% (%d trades)" % (
            res["sharpe"], res["sortino"], res["max_drawdown_pct"], res["calmar"],
            res["profit_factor"], res["win_rate_pct"], res["trades_count"]),
        "Sides/Split : Long %d (INR %s) | Short %d (INR %s) | H1 INR %s | H2 INR %s" % (
            res["long_trades"], _fmt_inr(res["long_net_inr"], 2, True),
            res["short_trades"], _fmt_inr(res["short_net_inr"], 2, True),
            _fmt_inr(res["half1_net_inr"], 2, True), _fmt_inr(res["half2_net_inr"], 2, True)),
    ]
    return "\n".join(lines)


# ---------------------------------------------------------------- CLI

def cmd_fetch(a):
    os.makedirs(a.out, exist_ok=True)
    syms = [normalize_symbol(s) for s in re.split(r"[,\s]+", a.symbols) if s.strip()]
    if not syms:
        raise IMError("provide --symbols NIFTYBEES,BANKBEES")
    saved = []
    for i, sym in enumerate(syms):
        if i and a.pause:
            _sleep(a.pause)
        doc = fetch_yahoo_60d_5m(sym)
        fname = "%s.json.gz" % sym.replace("^", "IDX_")
        out_p = os.path.join(a.out, fname)
        with gzip.open(out_p, "wt", encoding="utf-8") as fh:
            json.dump(doc, fh, separators=(",", ":"))
        _, sess = load_yahoo_sessions(out_p)
        saved.append({"symbol": sym, "path": out_p, "full_sessions": len(sess),
                      "range": [sess[0]["date"], sess[-1]["date"]] if sess else []})
    if a.json:
        print(json.dumps(saved, indent=2))
    else:
        for row in saved:
            print("Saved %-10s -> %s (%d full 5m sessions: %s)" % (
                row["symbol"], row["path"], row["full_sessions"],
                " .. ".join(row["range"]) if row["range"] else "none"))
    return 0


def _load_input(a):
    if a.csv:
        return load_csv_sessions(a.csv, symbol_hint=a.symbol or os.path.basename(a.csv).split(".")[0])
    if a.data:
        sym, sess = load_yahoo_sessions(a.data)
        return (normalize_symbol(a.symbol) if a.symbol else sym), sess
    raise IMError("provide --data <yahoo.json.gz> or --csv <ohlcv.csv>")


def cmd_run(a):
    sym, sessions = _load_input(a)
    res = run_backtest(
        sessions, symbol=sym, capital=a.capital, lookback=a.lookback, vm=a.vm,
        checkpoint_min=a.checkpoint_min, use_vwap=not a.no_vwap, long_only=a.long_only,
        target_vol=a.target_vol, max_leverage=a.max_leverage, instrument=a.instrument,
        slippage_bps=a.slippage_bps, flat_by=a.flat_by, max_trades_day=a.max_trades_day,
        stop_mode=a.stop_mode,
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
    """Run a clean matrix across VM, checkpoint, instrument, and leverage to inspect robustness."""
    sym, sessions = _load_input(a)
    configs = [
        ("MIS 1x  | cp=15m | VM=1.0 | L+S", dict(instrument="mis", max_leverage=1.0, checkpoint_min=15, vm=1.0, long_only=False)),
        ("MIS 1x  | cp=30m | VM=1.0 | L+S", dict(instrument="mis", max_leverage=1.0, checkpoint_min=30, vm=1.0, long_only=False)),
        ("MIS 3x  | cp=15m | VM=1.0 | L+S", dict(instrument="mis", max_leverage=3.0, checkpoint_min=15, vm=1.0, long_only=False)),
        ("MIS 3x  | cp=30m | VM=1.0 | L+S", dict(instrument="mis", max_leverage=3.0, checkpoint_min=30, vm=1.0, long_only=False)),
        ("MIS 3x  | cp=15m | VM=1.2 | L+S", dict(instrument="mis", max_leverage=3.0, checkpoint_min=15, vm=1.2, long_only=False)),
        ("FUT 3x  | cp=15m | VM=1.0 | L+S", dict(instrument="futures", max_leverage=3.0, checkpoint_min=15, vm=1.0, long_only=False, flat_by="15:25")),
        ("FUT 3x  | cp=30m | VM=1.0 | L+S", dict(instrument="futures", max_leverage=3.0, checkpoint_min=30, vm=1.0, long_only=False, flat_by="15:25")),
        ("FUT 3x  | cp=15m | VM=1.0 | L-only", dict(instrument="futures", max_leverage=3.0, checkpoint_min=15, vm=1.0, long_only=True, flat_by="15:25")),
    ]
    rows = []
    for label, kw in configs:
        r = run_backtest(
            sessions, symbol=sym, capital=a.capital, lookback=a.lookback,
            target_vol=a.target_vol, slippage_bps=a.slippage_bps, **kw
        )
        rows.append((label, r))
    if a.json:
        print(json.dumps([{"label": lb, "summary": {k: v for k, v in r.items() if k not in ("trades", "days")}}
                          for lb, r in rows], indent=2))
    else:
        print("Sleeve A Robustness Sweep (%s | Capital INR %s | Slippage %.1f bps | %d sessions)" % (
            sym, _fmt_inr(a.capital, 0), a.slippage_bps, rows[0][1]["sessions_tested"]))
        print("%-34s | %3s | %5s | %9s | %8s | %6s | %6s | %5s | %9s | %9s" % (
            "Config", "Tr", "Win%", "Net PnL", "Avg/Day", "Sharpe", "MaxDD", "PF", "H1 Net", "H2 Net"))
        print("-" * 116)
        for lb, r in rows:
            print("%-34s | %3d | %4.1f%% | %+9.0f | %+8.0f | %6.2f | %5.2f%% | %5.2f | %+9.0f | %+9.0f" % (
                lb, r["trades_count"], r["win_rate_pct"], r["net_pnl_inr"], r["avg_daily_net_inr"],
                r["sharpe"], r["max_drawdown_pct"], r["profit_factor"], r["half1_net_inr"], r["half2_net_inr"]))
    return 0


def build_parser():
    ap = argparse.ArgumentParser(description="Sleeve A: NSE Index Noise Area + VWAP Momentum Simulator.")
    sub = ap.add_subparsers(dest="cmd")

    p = sub.add_parser("fetch", help="download 60d 5m Yahoo .NS charts (e.g. NIFTYBEES,BANKBEES)")
    p.add_argument("--symbols", default="NIFTYBEES,BANKBEES")
    p.add_argument("--out", default=os.path.join("trader", "sim", "index"))
    p.add_argument("--pause", type=float, default=PAUSE)
    p.add_argument("--json", action="store_true")

    for name, help_txt in (("run", "run single backtest"), ("sweep", "run robustness matrix")):
        p = sub.add_parser(name, help=help_txt)
        p.add_argument("--data", help="Yahoo v8 5m chart JSON (.json or .json.gz)")
        p.add_argument("--csv", help="5m OHLCV CSV file (e.g. Kite Historical API multi-year export)")
        p.add_argument("--symbol", help="override symbol label")
        p.add_argument("--capital", type=float, default=1000000.0, help="starting capital in INR (default 10L)")
        p.add_argument("--lookback", type=int, default=14, help="Noise Area lookback sessions (default 14)")
        p.add_argument("--target-vol", type=float, default=0.02, help="target daily volatility (default 0.02)")
        p.add_argument("--slippage-bps", type=float, default=3.0, help="per-leg slippage in bps (default 3.0)")
        p.add_argument("--json", action="store_true")
        if name == "run":
            p.add_argument("--vm", type=float, default=1.0, help="Noise Area Volatility Multiplier (default 1.0)")
            p.add_argument("--checkpoint-min", type=int, default=15, help="evaluation interval in minutes (default 15)")
            p.add_argument("--no-vwap", action="store_true", help="disable VWAP confirmation & trailing stop")
            p.add_argument("--long-only", action="store_true", help="disable short entries")
            p.add_argument("--max-leverage", type=float, default=3.0, help="max intraday leverage cap (default 3.0)")
            p.add_argument("--instrument", choices=["mis", "futures"], default="mis")
            p.add_argument("--flat-by", default="15:15", help="EOD flatten time IST (default 15:15)")
            p.add_argument("--max-trades-day", type=int, default=2)
            p.add_argument("--stop-mode", choices=["checkpoint", "bar"], default="checkpoint")
            p.add_argument("--out", help="write full JSON result to path")
    return ap


def main(argv=None):
    ap = build_parser()
    a = ap.parse_args(argv)
    if not a.cmd:
        ap.print_help()
        return 2
    try:
        return {"fetch": cmd_fetch, "run": cmd_run, "sweep": cmd_sweep}[a.cmd](a)
    except IMError as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
