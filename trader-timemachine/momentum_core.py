#!/usr/bin/env python3
"""Core Sleeve: 10-Year NSE Cross-Sectional Momentum (CNC Delivery, INR 0 Brokerage).
Standard library only (Python 3.8+).

Implements the peer-reviewed, NSE-adapted risk-managed cross-sectional momentum
portfolio combining:
  - Jegadeesh & Titman (1993) / Carhart (1997) cross-sectional momentum
  - NSE Nifty200 Momentum 30 methodology (volatility-adjusted Sharpe momentum)
  - Barroso & Santa-Clara (2015, JFE) volatility-managed momentum sizing
  - Faber (2007) Nifty 50 200-DMA regime filter with idle cash parked in
    LiquidBees / T-Bill ETF (~6.0%/yr net yield) during bear markets

Uses split/bonus/dividend-adjusted Yahoo .NS daily closes (`range=10y&interval=1d`)
with strictly causal signals (decision at close[t], execution at open[t+1] or
close[t] with realistic slippage), exact 2026 Indian CNC statutory charges
(0.10% STT on BOTH buy & sell, 0.015% buy stamp, NSE txn, SEBI, 18% GST,
INR 15.34 DP charge per scrip sold, INR 0 Zerodha CNC brokerage), and strict
In-Sample vs Out-of-Sample walk-forward evaluation.

    python3 momentum_core.py fetch --universe /tmp/trader-sim/nifty500.txt --limit 150 --out /tmp/trader-sim/mom10y
    python3 momentum_core.py run --dir /tmp/trader-sim/mom10y --capital 1000000
    python3 momentum_core.py sweep --dir /tmp/trader-sim/mom10y --capital 1000000
    python3 momentum_core.py today --dir /tmp/trader-sim/mom10y --capital 1000000

Survivorship-bias notice (per SSRN 7600719):
  Backtesting today's NSE index constituents over 10 years introduces survivorship
  bias (typically +4% to +7%/yr vs historical point-in-time constituents). Every
  report prints both raw net CAGR and a conservative survivorship-haircut view.

Paper-only research & diagnostic tool. Education and tooling, not financial advice.
"""

import argparse
import collections
import datetime
import gzip
import json
import math
import os
import re
import shutil
import statistics
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

UA = "Mozilla/5.0 (compatible; day-trader-skill/2.0-nse; +https://github.com/rkcreations88/day-trader-skill)"
HOSTS = ("query2", "query1")
PAUSE = 0.20
BACKOFF = 5.0
EPOCH = datetime.datetime(1970, 1, 1)
IST_OFFSET = datetime.timedelta(hours=5, minutes=30)

# 2026 Zerodha NSE Equity Delivery (CNC) rate card (INR 0 brokerage)
CNC_STT_RATE = 0.001        # 0.10% on BOTH buy and sell
CNC_STAMP_BUY = 0.00015     # 0.015% on buy only
NSE_TXN_RATE = 0.0000307    # 0.00307% on buy & sell
SEBI_RATE = 0.000001        # INR 10 / crore
GST_RATE = 0.18             # 18% on brokerage + exchange txn + SEBI
DP_CHARGE_INR = 15.34       # flat CDSL + Zerodha + GST per scrip on sell day
REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def default_cache_root():
    """Persistent local chart cache (survives macOS /tmp reboots without bloating git)."""
    env_dir = os.environ.get("DAY_TRADER_CACHE_DIR", "").strip()
    if env_dir:
        return os.path.expanduser(env_dir)
    xdg = os.environ.get("XDG_CACHE_HOME", "").strip()
    base = os.path.expanduser(xdg) if xdg else os.path.join(os.path.expanduser("~"), ".cache")
    return os.path.join(base, "day-trader-skill")


# Distinct universe modes so Core-150 and Full Nifty 500 stay cleanly separated
MODES = {
    "core150": {
        "label": "Core-150 (150 large/upper-mid NSE stocks)",
        "cache_subdir": "mom10y",
        "default_universe": os.path.join(REPO_ROOT, "docs", "universes", "nse150.txt"),
        "limit": 150,
        "top_n": 15,
        "keep_rank": 25,
        "min_adv_cr": 5.0,
        "max_ann_vol": 0.75,
        "slippage_bps": 10.0,
        "survivorship_haircut_pct": 5.0,
    },
    "nifty500": {
        "label": "Full Nifty 500 (~500 NSE stocks, mid/small-cap liquidity guard)",
        "cache_subdir": "mom10y-500",
        "default_universe": os.path.join(REPO_ROOT, "docs", "universes", "nifty500.txt"),
        "limit": 0,  # 0 = fetch all symbols in universe file
        "top_n": 20,
        "keep_rank": 35,
        "min_adv_cr": 10.0,
        "max_ann_vol": 0.70,
        "slippage_bps": 15.0,
        "survivorship_haircut_pct": 6.0,
    },
}


def resolve_mode_defaults(mode):
    key = str(mode or "core150").strip().lower()
    if key not in MODES:
        raise MomError("unknown --mode %r (choose: %s)" % (mode, ", ".join(sorted(MODES.keys()))))
    cfg = dict(MODES[key])
    cfg["default_dir"] = os.path.join(default_cache_root(), cfg["cache_subdir"])
    return key, cfg


class MomError(Exception):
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


def _paise(x):
    return math.floor(float(x) * 100.0 + 0.5 + 1e-9) / 100.0


def _fmt_inr(val, decimals=2, signed=False):
    fmt = "{:+,.%df}" % decimals if signed else "{:,.%df}" % decimals
    return fmt.format(float(val))


def indian_cnc_leg_charges(side, value_inr):
    """Exact 2026 Zerodha NSE Equity Delivery (CNC) single-leg charges in INR."""
    val = _paise(abs(float(value_inr)))
    if val <= 0:
        return 0.0
    side_u = str(side).upper()
    brok = 0.0
    stt = _paise(CNC_STT_RATE * val)
    txn = _paise(NSE_TXN_RATE * val)
    sebi = _paise(SEBI_RATE * val)
    stamp = _paise(CNC_STAMP_BUY * val) if side_u == "BUY" else 0.0
    dp = DP_CHARGE_INR if side_u == "SELL" else 0.0
    gst = _paise(GST_RATE * (brok + txn + sebi))
    return _paise(brok + stt + txn + sebi + stamp + gst + dp)


# ---------------------------------------------------------------- Yahoo 10y daily fetch & load

_urlopen = urllib.request.urlopen
_sleep = time.sleep


def _http_get(url, timeout=25):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
    with _urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "replace")


def fetch_yahoo_daily(sym, rng="10y"):
    ysym = to_yahoo(sym)
    path = "/v8/finance/chart/%s?range=%s&interval=1d" % (urllib.parse.quote(ysym, safe="."), rng)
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
                raise MomError("Yahoo HTTP %d for %s" % (exc.code, ysym))
            except (urllib.error.URLError, OSError, ValueError) as exc:
                last_err = str(getattr(exc, "reason", exc))
                break
    raise MomError("Yahoo fetch failed for %s: %s" % (ysym, last_err))


def parse_yahoo_daily(doc, fallback_sym=""):
    """Parse Yahoo v8 daily chart -> (symbol, {date_iso: {o, c, raw_c, v}}).
    Uses adjclose factor so stock splits, bonuses, and dividends never create fake gaps."""
    res = ((doc.get("chart") or {}).get("result") or []) if isinstance(doc, dict) else []
    if not res:
        return normalize_symbol(fallback_sym), {}
    r0 = res[0] or {}
    sym = normalize_symbol((r0.get("meta") or {}).get("symbol") or fallback_sym)
    stamps = r0.get("timestamp") or []
    ind = r0.get("indicators") or {}
    q = (ind.get("quote") or [{}])[0] or {}
    adj_arr = ((ind.get("adjclose") or [{}])[0] or {}).get("adjclose") or []
    o_a = q.get("open") or []
    c_a = q.get("close") or []
    v_a = q.get("volume") or []

    out = {}
    for i, ts in enumerate(stamps):
        if ts is None or i >= len(c_a) or c_a[i] is None:
            continue
        raw_c = float(c_a[i])
        if raw_c <= 0:
            continue
        adj_c = float(adj_arr[i]) if (i < len(adj_arr) and adj_arr[i] is not None and float(adj_arr[i]) > 0) else raw_c
        factor = adj_c / raw_c
        raw_o = float(o_a[i]) if (i < len(o_a) and o_a[i] is not None and float(o_a[i]) > 0) else raw_c
        adj_o = raw_o * factor
        vol = int(v_a[i]) if (i < len(v_a) and v_a[i] is not None) else 0
        d_iso = to_ist(utc_of(ts)).date().isoformat()
        out[d_iso] = {"o": adj_o, "c": adj_c, "raw_c": raw_c, "v": max(0, vol)}
    return sym, out


def load_daily_dir(folder):
    """Load all daily .json(.gz) files -> (stocks_dict, bench_dict).
    stocks_dict: {SYM: {date: bar}}, bench_dict: {date: bar} for ^NSEI."""
    if not os.path.isdir(folder):
        raise MomError("folder not found: %s" % folder)
    stocks = {}
    bench = {}
    for name in sorted(os.listdir(folder)):
        if not name.endswith((".json", ".json.gz")) or name == "manifest.json":
            continue
        p = os.path.join(folder, name)
        if not os.path.isfile(p):
            continue
        opener = gzip.open if name.endswith(".gz") else open
        try:
            with opener(p, "rt", encoding="utf-8") as fh:
                doc = json.load(fh)
        except (OSError, ValueError):
            continue
        sym, series = parse_yahoo_daily(doc, fallback_sym=name.split(".")[0])
        if not series:
            continue
        if sym == "^NSEI" or name.startswith("IDX_NSEI"):
            bench = series
        elif not sym.startswith("^"):
            stocks[sym] = series
    if not stocks:
        raise MomError("no stock daily files found in %s" % folder)
    return stocks, bench


# ---------------------------------------------------------------- causal momentum scoring

def _prepare_arrays(stocks, bench):
    """Align all symbols onto a master sorted NSE trading-date calendar."""
    if bench:
        dates = sorted(bench.keys())
    else:
        dc = {}
        for ser in stocks.values():
            for d in ser:
                dc[d] = dc.get(d, 0) + 1
        thresh = max(1, len(stocks) // 4)
        dates = sorted(d for d, cnt in dc.items() if cnt >= thresh)

    n = len(dates)
    idx_map = {d: i for i, d in enumerate(dates)}

    bench_c = [None] * n
    for d, b in bench.items():
        if d in idx_map:
            bench_c[idx_map[d]] = b["c"]
    # Forward-fill occasional single missing benchmark day cleanly
    last_b = None
    for i in range(n):
        if bench_c[i] is not None:
            last_b = bench_c[i]
        elif last_b is not None:
            bench_c[i] = last_b

    mat = {}  # sym -> (closes[], opens[], raw_closes[], vols[])
    for sym, ser in stocks.items():
        cs = [None] * n
        os_ = [None] * n
        rcs = [None] * n
        vs = [0] * n
        for d, b in ser.items():
            if d in idx_map:
                ix = idx_map[d]
                cs[ix] = b["c"]
                os_[ix] = b["o"]
                rcs[ix] = b["raw_c"]
                vs[ix] = b["v"]
        mat[sym] = (cs, os_, rcs, vs)
    return dates, bench_c, mat


def score_universe_at(idx, mat, lookback_long=126, lookback_short=63, skip_days=5,
                      score_mode="sharpe", stock_sma=100, min_price=50.0,
                      min_adv_cr=5.0, max_ann_vol=0.75):
    """Strictly causal ranking using ONLY data at index <= idx.
    Returns list of dicts sorted best-first: [{symbol, score, ret_l, ann_vol, price}]."""
    if int(lookback_long) <= 0 or int(lookback_short) <= 0 or int(skip_days) < 0:
        return []
    need = max(int(lookback_long) + int(skip_days), int(lookback_short) + int(skip_days), int(stock_sma), 60) + 2
    if idx < need:
        return []
    out = []
    for sym, (cs, _os, rcs, vs) in mat.items():
        c_now = cs[idx]
        rc_now = rcs[idx]
        if c_now is None or rc_now is None or rc_now < float(min_price):
            continue
        # Liquidity filter: causal 20-day avg rupee turnover in Crores
        turnovers = []
        for j in range(idx - 19, idx + 1):
            if rcs[j] is not None and vs[j] > 0:
                turnovers.append(rcs[j] * vs[j])
        if len(turnovers) < 15:
            continue
        adv_cr = (sum(turnovers) / len(turnovers)) / 1e7
        if adv_cr < float(min_adv_cr):
            continue

        # Trend filter: stock above its own causal SMA
        if stock_sma > 0:
            s_vals = [cs[j] for j in range(idx - stock_sma + 1, idx + 1) if cs[j] is not None]
            if len(s_vals) < int(stock_sma * 0.9):
                continue
            if c_now < (sum(s_vals) / len(s_vals)):
                continue

        # Momentum returns (skipping most recent `skip_days` to avoid short-term reversal)
        i_end = idx - int(skip_days)
        i_long = i_end - int(lookback_long)
        i_short = i_end - int(lookback_short)
        if i_end < 0 or i_long < 0 or i_short < 0 or cs[i_end] is None or cs[i_long] is None or cs[i_short] is None:
            continue
        if cs[i_long] <= 0 or cs[i_short] <= 0:
            continue
        ret_l = cs[i_end] / cs[i_long] - 1.0
        ret_s = cs[i_end] / cs[i_short] - 1.0
        if ret_l <= 0.0:
            continue  # absolute momentum floor: never buy negative-trend stocks

        # Causal 60-day realized annualized volatility
        rets = []
        for j in range(idx - 59, idx + 1):
            if cs[j] is not None and cs[j - 1] is not None and cs[j - 1] > 0:
                rets.append(cs[j] / cs[j - 1] - 1.0)
        if len(rets) < 40:
            continue
        ann_vol = max(0.08, statistics.stdev(rets) * math.sqrt(248.0))
        if max_ann_vol > 0 and ann_vol > float(max_ann_vol):
            continue

        blend_ret = 0.5 * ret_l + 0.5 * ret_s
        if score_mode == "sharpe":
            score = blend_ret / ann_vol
        else:
            score = blend_ret

        out.append({
            "symbol": sym,
            "score": round(score, 4),
            "ret_long_pct": round(ret_l * 100.0, 2),
            "ret_short_pct": round(ret_s * 100.0, 2),
            "ann_vol_pct": round(ann_vol * 100.0, 1),
            "adv_cr": round(adv_cr, 1),
            "price": round(rc_now, 2),
            "adj_price": c_now,
        })
    out.sort(key=lambda r: (-r["score"], r["symbol"]))
    return out


# ---------------------------------------------------------------- simulation engine

def run_backtest(stocks, bench, capital=1000000.0, top_n=15, keep_rank=25,
                 rebalance_days=21, lookback_long=126, lookback_short=63, skip_days=5,
                 score_mode="sharpe", weighting="inv-vol", stock_sma=100,
                 regime_sma=200, bear_exposure=0.0, cash_yield_pct=6.0,
                 target_vol=0.0, min_price=50.0, min_adv_cr=5.0, max_ann_vol=0.75,
                 slippage_bps=10.0, start_date=None, end_date=None,
                 mode="core150", survivorship_haircut_pct=None):
    """Run strictly causal multi-year CNC cross-sectional momentum portfolio backtest.
    Signals computed at close[t]; rebalance orders execute at open[t+1] (zero look-ahead)."""
    mode_key, mode_cfg = resolve_mode_defaults(mode)
    if survivorship_haircut_pct is None:
        survivorship_haircut_pct = mode_cfg["survivorship_haircut_pct"]
    if int(lookback_long) <= 0 or int(lookback_short) <= 0 or int(skip_days) < 0:
        raise MomError("lookback_long/lookback_short must be > 0 and skip_days >= 0")
    dates, bench_c, mat = _prepare_arrays(stocks, bench)
    warmup = max(int(lookback_long) + int(skip_days), int(lookback_short) + int(skip_days),
                 int(stock_sma), int(regime_sma), 60) + 5
    if len(dates) <= warmup + 20:
        raise MomError("need > %d daily trading dates (got %d)" % (warmup + 20, len(dates)))

    s_idx = warmup
    if start_date:
        found = next((i for i, d in enumerate(dates) if d >= start_date), None)
        if found is None:
            raise MomError("--start-date %s is after last available date %s" % (start_date, dates[-1]))
        s_idx = max(warmup, found)
    e_idx = len(dates) - 1
    if end_date:
        found_e = [i for i, d in enumerate(dates) if d <= end_date]
        if not found_e:
            raise MomError("--end-date %s is before first available date" % end_date)
        e_idx = found_e[-1]
    if e_idx <= s_idx + 10:
        raise MomError("date window too short (%s .. %s)" % (dates[s_idx], dates[e_idx]))

    slip_frac = float(slippage_bps) / 10000.0
    daily_cash_rate = (1.0 + float(cash_yield_pct) / 100.0) ** (1.0 / 248.0) - 1.0

    cash = float(capital)
    holdings = {}  # sym -> shares (floating-adjusted to adjclose price scale; whole-share rounded on raw_c)
    last_known_px = {}
    tot_charges = 0.0
    tot_slip = 0.0
    tot_turnover = 0.0
    tot_trades = 0
    rebalance_count = 0
    bear_days = 0

    peak_eq = float(capital)
    max_dd = 0.0
    day_rows = []
    pending_targets = None  # {sym: target_weight} computed at close[t-1], executed at open[t]
    days_since_reb = rebalance_days  # trigger initial rebalance on first active day

    for i in range(s_idx, e_idx + 1):
        d_iso = dates[i]

        # 1. Idle cash earns LiquidBees / T-bill daily interest
        if cash > 0 and daily_cash_rate > 0:
            cash += cash * daily_cash_rate

        # 2. Execute pending rebalance at TODAY'S OPEN (strictly next-day execution -> zero look-ahead!)
        if pending_targets is not None:
            # Compute portfolio equity at today's open
            open_prices = {}
            for sym in set(holdings.keys()) | set(pending_targets.keys()):
                cs, os_, _rcs, _vs = mat[sym]
                px = os_[i] if os_[i] is not None else (cs[i] if cs[i] is not None else last_known_px.get(sym))
                if px is not None and px > 0:
                    open_prices[sym] = px
                    last_known_px[sym] = px

            eq_open = cash + sum(holdings[s] * open_prices.get(s, last_known_px.get(s, 0.0)) for s in holdings)

            # First execute SELLS (full exits or trims) to free up cash
            for sym in list(holdings.keys()):
                cur_sh = holdings[sym]
                px = open_prices.get(sym, last_known_px.get(sym, 0.0))
                if px <= 0:
                    continue
                tgt_w = pending_targets.get(sym, 0.0)
                tgt_val = eq_open * tgt_w
                cur_val = cur_sh * px
                if tgt_w == 0.0 or (cur_val - tgt_val) > eq_open * 0.015:
                    sell_val = cur_val if tgt_w == 0.0 else (cur_val - tgt_val)
                    sell_sh = cur_sh if tgt_w == 0.0 else (sell_val / px)
                    fill_px = px * (1.0 - slip_frac)
                    proceeds = sell_sh * fill_px
                    ch = indian_cnc_leg_charges("SELL", proceeds)
                    cash += proceeds - ch
                    tot_charges += ch
                    tot_slip += sell_sh * px * slip_frac
                    tot_turnover += proceeds
                    tot_trades += 1
                    rem = cur_sh - sell_sh
                    if rem <= 1e-6:
                        del holdings[sym]
                    else:
                        holdings[sym] = rem

            # Next execute BUYS (new additions or top-ups) using available cash
            for sym, tgt_w in sorted(pending_targets.items(), key=lambda kv: -kv[1]):
                if tgt_w <= 0:
                    continue
                px = open_prices.get(sym)
                if not px or px <= 0:
                    continue
                cur_sh = holdings.get(sym, 0.0)
                cur_val = cur_sh * px
                tgt_val = eq_open * tgt_w
                need_val = tgt_val - cur_val
                if need_val <= eq_open * 0.015:
                    continue
                fill_px = px * (1.0 + slip_frac)
                # Leave room for CNC buy charges (~0.12%)
                max_spend = max(0.0, cash * 0.998)
                spend = min(need_val, max_spend)
                if spend < 500.0:
                    continue
                buy_sh = spend / fill_px
                ch = indian_cnc_leg_charges("BUY", spend)
                if spend + ch > cash:
                    spend = max(0.0, cash - ch - 1.0)
                    buy_sh = spend / fill_px
                    ch = indian_cnc_leg_charges("BUY", spend)
                if buy_sh > 0 and spend + ch <= cash + 1e-6:
                    cash -= (spend + ch)
                    holdings[sym] = cur_sh + buy_sh
                    tot_charges += ch
                    tot_slip += buy_sh * px * slip_frac
                    tot_turnover += spend
                    tot_trades += 1

            pending_targets = None
            rebalance_count += 1

        # 3. Mark-to-market at TODAY'S CLOSE
        eq_val = 0.0
        for sym, sh in holdings.items():
            cs = mat[sym][0]
            px = cs[i] if cs[i] is not None else last_known_px.get(sym, 0.0)
            if px and px > 0:
                last_known_px[sym] = px
                eq_val += sh * px
        total_eq = cash + eq_val
        if total_eq > peak_eq:
            peak_eq = total_eq
        dd = ((peak_eq - total_eq) / peak_eq * 100.0) if peak_eq > 0 else 0.0
        if dd > max_dd:
            max_dd = dd

        # Causal market regime status at close[i]
        in_bear = False
        if regime_sma > 0 and bench_c[i] is not None and i >= regime_sma:
            b_win = [bench_c[j] for j in range(i - regime_sma + 1, i + 1) if bench_c[j] is not None]
            if len(b_win) >= int(regime_sma * 0.9) and bench_c[i] < (sum(b_win) / len(b_win)):
                in_bear = True
        if in_bear:
            bear_days += 1

        day_rows.append({
            "date": d_iso,
            "equity_inr": round(total_eq, 2),
            "cash_inr": round(cash, 2),
            "equity_exposure_pct": round((eq_val / total_eq * 100.0) if total_eq > 0 else 0.0, 1),
            "positions": len(holdings),
            "drawdown_pct": round(dd, 2),
            "bear_regime": in_bear,
            "bench_c": bench_c[i],
        })

        # 4. Schedule next-day rebalance if due (strictly using close[i] data!)
        days_since_reb += 1
        if days_since_reb >= int(rebalance_days) and i < e_idx:
            days_since_reb = 0
            exposure = float(bear_exposure) if in_bear else 1.0
            # Optional portfolio volatility scaling (Barroso & Santa-Clara 2015)
            if target_vol > 0 and len(day_rows) >= 22:
                p_rets = [day_rows[k]["equity_inr"] / day_rows[k - 1]["equity_inr"] - 1.0
                          for k in range(len(day_rows) - 20, len(day_rows))]
                p_vol = statistics.stdev(p_rets) * math.sqrt(248.0) if len(p_rets) >= 2 else 0.0
                if p_vol > float(target_vol):
                    exposure *= (float(target_vol) / p_vol)

            if exposure <= 0.01:
                pending_targets = {}
            else:
                ranked = score_universe_at(
                    i, mat, lookback_long=lookback_long, lookback_short=lookback_short,
                    skip_days=skip_days, score_mode=score_mode, stock_sma=stock_sma,
                    min_price=min_price, min_adv_cr=min_adv_cr, max_ann_vol=max_ann_vol,
                )
                # Hysteresis: keep current holdings still inside top `keep_rank`
                rank_idx = {r["symbol"]: rk + 1 for rk, r in enumerate(ranked)}
                by_sym = {r["symbol"]: r for r in ranked}
                chosen = []
                for sym in sorted(holdings.keys(), key=lambda s: rank_idx.get(s, 99999)):
                    if sym in rank_idx and rank_idx[sym] <= int(keep_rank) and len(chosen) < int(top_n):
                        chosen.append(by_sym[sym])
                chosen_set = {r["symbol"] for r in chosen}
                for r in ranked:
                    if len(chosen) >= int(top_n):
                        break
                    if r["symbol"] not in chosen_set:
                        chosen.append(r)
                        chosen_set.add(r["symbol"])

                if not chosen:
                    pending_targets = {}
                else:
                    if weighting == "inv-vol":
                        raw_w = [1.0 / max(10.0, r["ann_vol_pct"]) for r in chosen]
                    else:
                        raw_w = [1.0 for _ in chosen]
                    sw = sum(raw_w)
                    # Cap individual stock weight at 12% for diversification
                    pending_targets = {r["symbol"]: min(0.12, exposure * (w / sw))
                                       for r, w in zip(chosen, raw_w)}

    return _summarize(len(stocks), capital, day_rows, max_dd, tot_charges, tot_slip,
                      tot_turnover, tot_trades, rebalance_count, bear_days, {
                          "mode": mode_key,
                          "top_n": top_n, "keep_rank": keep_rank, "rebalance_days": rebalance_days,
                          "lookback_long": lookback_long, "lookback_short": lookback_short,
                          "skip_days": skip_days, "score_mode": score_mode, "weighting": weighting,
                          "stock_sma": stock_sma, "regime_sma": regime_sma,
                          "bear_exposure": bear_exposure, "cash_yield_pct": cash_yield_pct,
                          "target_vol": target_vol, "min_adv_cr": min_adv_cr,
                          "max_ann_vol": max_ann_vol, "slippage_bps": slippage_bps,
                          "survivorship_haircut_pct": float(survivorship_haircut_pct),
                      })


def _metrics_for_slice(rows):
    """Compute CAGR, Sharpe, Sortino, MaxDD, Calmar for a slice of day_rows."""
    if len(rows) < 2:
        return {"sessions": len(rows), "cagr_pct": 0.0, "sharpe": 0.0, "sortino": 0.0,
                "max_drawdown_pct": 0.0, "calmar": 0.0, "net_pnl_inr": 0.0, "total_return_pct": 0.0}
    start_e = rows[0]["equity_inr"]
    end_e = rows[-1]["equity_inr"]
    n = len(rows) - 1
    rets = [rows[k]["equity_inr"] / rows[k - 1]["equity_inr"] - 1.0 for k in range(1, len(rows))]
    mean_r = sum(rets) / len(rets)
    sd_r = statistics.stdev(rets) if len(rets) >= 2 else 0.0
    sharpe = (mean_r / sd_r) * math.sqrt(248.0) if sd_r > 1e-12 else 0.0
    down = [r for r in rets if r < 0]
    ds = math.sqrt(sum(r * r for r in down) / len(rets)) if down else 0.0
    sortino = (mean_r / ds) * math.sqrt(248.0) if ds > 1e-12 else 0.0
    peak = start_e
    mdd = 0.0
    for r in rows:
        e = r["equity_inr"]
        if e > peak:
            peak = e
        dd = (peak - e) / peak * 100.0 if peak > 0 else 0.0
        if dd > mdd:
            mdd = dd
    cagr = ((end_e / start_e) ** (248.0 / max(1, n)) - 1.0) * 100.0 if (start_e > 0 and end_e > 0) else -100.0
    calmar = (cagr / mdd) if mdd > 0.01 else 0.0
    return {
        "date_range": [rows[0]["date"], rows[-1]["date"]],
        "sessions": len(rows),
        "net_pnl_inr": round(end_e - start_e, 2),
        "total_return_pct": round((end_e / start_e - 1.0) * 100.0, 2) if start_e > 0 else 0.0,
        "cagr_pct": round(cagr, 2),
        "sharpe": round(sharpe, 2),
        "sortino": round(sortino, 2),
        "max_drawdown_pct": round(mdd, 2),
        "calmar": round(calmar, 2),
    }


def _summarize(n_syms, init_cap, day_rows, max_dd, tot_charges, tot_slip, tot_turnover,
               tot_trades, reb_cnt, bear_days, params):
    full = _metrics_for_slice(day_rows)
    n_days = len(day_rows)
    years = n_days / 248.0
    final_eq = day_rows[-1]["equity_inr"]
    avg_eq = sum(d["equity_inr"] for d in day_rows) / n_days
    ann_turnover = round((tot_turnover / max(1.0, avg_eq)) / max(0.1, years), 2)
    avg_exp = round(sum(d["equity_exposure_pct"] for d in day_rows) / n_days, 1)

    # Benchmark (^NSEI Buy & Hold) over exact same dates
    b_rows = [{"date": d["date"], "equity_inr": d["bench_c"]} for d in day_rows if d.get("bench_c")]
    bench_m = _metrics_for_slice(b_rows) if len(b_rows) >= 2 else None

    # Yearly breakdown
    by_yr = collections.OrderedDict()
    for d in day_rows:
        by_yr.setdefault(d["date"][:4], []).append(d)
    yearly = []
    prev_e = float(init_cap)
    prev_b = day_rows[0].get("bench_c")
    for yr, arr in by_yr.items():
        end_e = arr[-1]["equity_inr"]
        ret_y = (end_e / prev_e - 1.0) * 100.0 if prev_e > 0 else 0.0
        end_b = arr[-1].get("bench_c")
        bret = ((end_b / prev_b - 1.0) * 100.0) if (prev_b and end_b) else None
        peak_y = prev_e
        mdd_y = 0.0
        for row in arr:
            if row["equity_inr"] > peak_y:
                peak_y = row["equity_inr"]
            dd_y = (peak_y - row["equity_inr"]) / peak_y * 100.0 if peak_y > 0 else 0.0
            if dd_y > mdd_y:
                mdd_y = dd_y
        yearly.append({
            "year": yr, "sessions": len(arr),
            "return_pct": round(ret_y, 2),
            "net_pnl_inr": round(end_e - prev_e, 2),
            "max_dd_pct": round(mdd_y, 2),
            "bench_return_pct": round(bret, 2) if bret is not None else None,
            "bear_days": sum(1 for r in arr if r["bear_regime"]),
        })
        prev_e = end_e
        if end_b:
            prev_b = end_b

    # Strict IS (first half / <= 2021) vs OOS (second half / >= 2022)
    split_i = next((i for i, r in enumerate(day_rows) if r["date"] >= "2022-01-01"), n_days // 2)
    if split_i < 20 or split_i > n_days - 20:
        split_i = n_days // 2
    is_m = _metrics_for_slice(day_rows[:split_i])
    oos_m = _metrics_for_slice(day_rows[split_i:])

    # Conservative survivorship-bias haircut per SSRN 7600719 (5% Core-150 / 6% Full Nifty 500)
    haircut_pct = float(params.get("survivorship_haircut_pct", 5.0))
    surv_adj_cagr = round(full["cagr_pct"] - haircut_pct, 2)

    return {
        "schema": "day-trader-momentum-core/v1",
        "mode": params.get("mode", "core150"),
        "universe_size": n_syms,
        "params": params,
        "date_range": full["date_range"],
        "sessions": n_days,
        "years": round(years, 2),
        "initial_capital_inr": round(init_cap, 2),
        "final_equity_inr": final_eq,
        "net_pnl_inr": round(final_eq - init_cap, 2),
        "avg_daily_net_inr": round((final_eq - init_cap) / n_days, 2),
        "total_return_pct": round((final_eq / init_cap - 1.0) * 100.0, 2),
        "cagr_pct": full["cagr_pct"],
        "survivorship_adjusted_cagr_pct": surv_adj_cagr,
        "sharpe": full["sharpe"],
        "sortino": full["sortino"],
        "max_drawdown_pct": round(max_dd, 2),
        "calmar": full["calmar"],
        "avg_equity_exposure_pct": avg_exp,
        "bear_regime_days": bear_days,
        "rebalances": reb_cnt,
        "trades_count": tot_trades,
        "annual_turnover_x": ann_turnover,
        "charges_inr": round(tot_charges, 2),
        "slippage_inr": round(tot_slip, 2),
        "benchmark_nsei": bench_m,
        "in_sample": is_m,
        "out_of_sample": oos_m,
        "yearly": yearly,
        "days": day_rows,
    }


def format_report_text(res):
    p = res["params"]
    b = res.get("benchmark_nsei") or {}
    is_m = res["in_sample"]
    oos_m = res["out_of_sample"]
    haircut_pct = float(p.get("survivorship_haircut_pct", 5.0))
    mode_tag = str(res.get("mode") or p.get("mode") or "core150").upper()
    lines = [
        "=== Core Sleeve [%s]: 10-Year NSE Cross-Sectional Momentum (CNC, INR 0 Brokerage) ===" % mode_tag,
        "Window     : %s .. %s (%d sessions / %.1f yrs | %d stocks)" % (
            res["date_range"][0], res["date_range"][1], res["sessions"], res["years"], res["universe_size"]),
        "Config     : top=%d (keep=%d) | reb=%dd | %s | %s | stockSMA=%d | regimeSMA=%d (bear=%.0f%%) | ADV>=%.0fCr | cash=%.1f%% | slip=%.0fbps" % (
            p["top_n"], p["keep_rank"], p["rebalance_days"], p["score_mode"], p["weighting"],
            p["stock_sma"], p["regime_sma"], p["bear_exposure"] * 100,
            float(p.get("min_adv_cr", 5.0)), p["cash_yield_pct"], p["slippage_bps"]),
        "Equity     : INR %s -> INR %s (Net INR %s, %+.1f%%)" % (
            _fmt_inr(res["initial_capital_inr"], 0), _fmt_inr(res["final_equity_inr"], 0),
            _fmt_inr(res["net_pnl_inr"], 0, True), res["total_return_pct"]),
        "Returns    : CAGR=%+.2f%% (Survivorship-adjusted -%.0f%% haircut: %+.2f%%) | Avg/session: INR %s" % (
            res["cagr_pct"], haircut_pct, res["survivorship_adjusted_cagr_pct"], _fmt_inr(res["avg_daily_net_inr"], 0, True)),
        "Risk       : Sharpe=%.2f | Sortino=%.2f | MaxDD=%.2f%% | Calmar=%.2f | AvgExposure=%.1f%% | BearDays=%d" % (
            res["sharpe"], res["sortino"], res["max_drawdown_pct"], res["calmar"],
            res["avg_equity_exposure_pct"], res["bear_regime_days"]),
        "Costs      : Trades=%d (%d rebalances, %.1fx/yr turnover) | CNC Charges=INR %s | Slippage=INR %s" % (
            res["trades_count"], res["rebalances"], res["annual_turnover_x"],
            _fmt_inr(res["charges_inr"], 0), _fmt_inr(res["slippage_inr"], 0)),
    ]
    if b:
        lines.append("Benchmark  : ^NSEI Buy & Hold -> CAGR=%+.2f%% | Sharpe=%.2f | MaxDD=%.2f%% | Calmar=%.2f" % (
            b["cagr_pct"], b["sharpe"], b["max_drawdown_pct"], b["calmar"]))
    lines.append("IS vs OOS  : IS (%s..%s): CAGR=%+.1f%% Sh=%.2f DD=%.1f%% | OOS (%s..%s): CAGR=%+.1f%% Sh=%.2f DD=%.1f%%" % (
        is_m["date_range"][0][:4], is_m["date_range"][1][:4], is_m["cagr_pct"], is_m["sharpe"], is_m["max_drawdown_pct"],
        oos_m["date_range"][0][:4], oos_m["date_range"][1][:4], oos_m["cagr_pct"], oos_m["sharpe"], oos_m["max_drawdown_pct"]))
    lines.append("")
    lines.append("Year | Sessions | Strategy % |  Net P&L (INR) | Max DD |  ^NSEI % | Bear Days")
    lines.append("-----+----------+------------+----------------+--------+----------+----------")
    for y in res["yearly"]:
        bs = ("%+7.1f%%" % y["bench_return_pct"]) if y["bench_return_pct"] is not None else "    n/a"
        lines.append("%s | %8d | %+9.1f%% | %14s | %5.1f%% | %s | %9d" % (
            y["year"], y["sessions"], y["return_pct"], _fmt_inr(y["net_pnl_inr"], 0, True),
            y["max_dd_pct"], bs, y["bear_days"]))
    return "\n".join(lines)


# ---------------------------------------------------------------- CLI

def read_portfolio_symbols(portfolio_path):
    """Read currently held equity symbols (qty > 0) from trader/portfolio.json."""
    if not portfolio_path or not os.path.isfile(portfolio_path):
        return []
    try:
        with open(portfolio_path, encoding="utf-8") as fh:
            doc = json.load(fh)
    except (OSError, ValueError):
        return []
    out = []
    for p in (doc.get("positions") or []) if isinstance(doc, dict) else []:
        if not isinstance(p, dict):
            continue
        qty = p.get("qty", p.get("shares", p.get("quantity", 1)))
        try:
            if float(qty) <= 0:
                continue
        except (ValueError, TypeError):
            continue
        sym = normalize_symbol(str(p.get("tradingsymbol") or p.get("ticker") or p.get("symbol") or ""))
        if sym and not sym.startswith("^") and sym != "LIQUIDBEES" and sym not in out:
            out.append(sym)
    return out


def merge_yahoo_daily_docs(existing_doc, fresh_doc, adj_tol=0.005):
    """Incrementally merge a recent Yahoo v8 daily chart (e.g. range=1mo) into a cached 10y chart.
    Returns (merged_doc, needs_full_refresh). If overlapping adjclose values diverge by > adj_tol
    (stock split, bonus, or special dividend), returns (None, True) so the caller re-fetches 10y."""
    def _extract(doc):
        res = ((doc.get("chart") or {}).get("result") or []) if isinstance(doc, dict) else []
        if not res:
            return None, {}
        r0 = res[0] or {}
        stamps = r0.get("timestamp") or []
        ind = r0.get("indicators") or {}
        q = (ind.get("quote") or [{}])[0] or {}
        adj_a = ((ind.get("adjclose") or [{}])[0] or {}).get("adjclose") or []
        o_a, h_a, l_a, c_a, v_a = (q.get(k) or [] for k in ("open", "high", "low", "close", "volume"))
        by_day = {}
        for i, ts in enumerate(stamps):
            if ts is None or i >= len(c_a) or c_a[i] is None:
                continue
            d_iso = to_ist(utc_of(ts)).date().isoformat()
            by_day[d_iso] = (
                int(ts),
                o_a[i] if i < len(o_a) else None,
                h_a[i] if i < len(h_a) else None,
                l_a[i] if i < len(l_a) else None,
                c_a[i],
                v_a[i] if i < len(v_a) else None,
                adj_a[i] if i < len(adj_a) else None,
            )
        return r0.get("meta") or {}, by_day

    old_meta, old_days = _extract(existing_doc)
    new_meta, new_days = _extract(fresh_doc)
    if not old_days or not new_days:
        return None, True

    # Detect retroactive split / bonus / special-dividend adjustments on overlapping dates
    overlap = sorted(set(old_days) & set(new_days))
    for d in overlap:
        old_adj = old_days[d][6]
        new_adj = new_days[d][6]
        if old_adj is not None and new_adj is not None and float(old_adj) > 0 and float(new_adj) > 0:
            rel = abs(float(new_adj) - float(old_adj)) / float(old_adj)
            if rel > float(adj_tol):
                return None, True

    merged_days = dict(old_days)
    merged_days.update(new_days)
    ordered = [merged_days[d] for d in sorted(merged_days.keys())]
    meta = dict(old_meta)
    meta.update(new_meta)
    merged_doc = {
        "chart": {
            "result": [{
                "meta": meta,
                "timestamp": [row[0] for row in ordered],
                "indicators": {
                    "quote": [{
                        "open": [row[1] for row in ordered],
                        "high": [row[2] for row in ordered],
                        "low": [row[3] for row in ordered],
                        "close": [row[4] for row in ordered],
                        "volume": [row[5] for row in ordered],
                    }],
                    "adjclose": [{"adjclose": [row[6] for row in ordered]}],
                },
            }],
            "error": None,
        }
    }
    return merged_doc, False


def _read_syms(a, default_limit=150, default_universe=None):
    syms = []
    univ_path = a.universe or (default_universe if (not a.symbols and default_universe and os.path.isfile(default_universe)) else None)
    if a.symbols:
        for t in re.split(r"[,\s]+", a.symbols):
            if t.strip():
                syms.append(normalize_symbol(t))
    elif univ_path:
        if not os.path.isfile(univ_path):
            raise MomError("universe file not found: %s" % univ_path)
        with open(univ_path, encoding="utf-8") as fh:
            for ln in fh:
                ln = ln.strip()
                if ln and not ln.startswith("#"):
                    syms.append(normalize_symbol(ln.split("|")[0]))
    out = []
    for s in syms:
        if s and not s.startswith("^") and s not in out:
            out.append(s)
    lim = default_limit if a.limit is None else a.limit
    if lim and lim > 0:
        out = out[:lim]
    if not out:
        raise MomError("provide --symbols or --universe")
    return out


def cmd_fetch(a):
    mode_key, mcfg = resolve_mode_defaults(a.mode)
    out_dir = a.out or mcfg["default_dir"]
    os.makedirs(out_dir, exist_ok=True)
    syms = _read_syms(a, default_limit=mcfg["limit"], default_universe=mcfg.get("default_universe"))
    # Preserve currently held stocks even if they dropped out of Nifty 500 during an NSE rebalance
    held_extra = []
    for hsym in read_portfolio_symbols(getattr(a, "portfolio", None)):
        if hsym not in syms:
            syms.append(hsym)
            held_extra.append(hsym)
    all_targets = ["^NSEI"] + syms
    seed_dir = getattr(a, "seed_dir", None)
    do_update = bool(getattr(a, "update", False))
    upd_range = getattr(a, "update_range", "1mo") or "1mo"
    ok, seeded, updated, split_refreshed, failed = 0, 0, 0, 0, {}
    net_calls = 0
    for i, sym in enumerate(all_targets):
        fname = "%s.json.gz" % sym.replace("^", "IDX_")
        out_p = os.path.join(out_dir, fname)
        if not do_update and a.resume and os.path.isfile(out_p):
            ok += 1
            continue
        if not os.path.isfile(out_p) and seed_dir:
            seed_p = os.path.join(seed_dir, fname)
            if os.path.isfile(seed_p):
                shutil.copy2(seed_p, out_p)
                seeded += 1
                if not do_update:
                    ok += 1
                    continue
        if net_calls and a.pause:
            _sleep(a.pause)
        net_calls += 1
        try:
            if do_update and os.path.isfile(out_p):
                with gzip.open(out_p, "rt", encoding="utf-8") as fh:
                    existing_doc = json.load(fh)
                fresh_doc = fetch_yahoo_daily(sym, rng=upd_range)
                merged_doc, needs_full = merge_yahoo_daily_docs(existing_doc, fresh_doc)
                if needs_full:
                    if a.pause:
                        _sleep(a.pause)
                    net_calls += 1
                    merged_doc = fetch_yahoo_daily(sym, rng=a.range)
                    split_refreshed += 1
                else:
                    updated += 1
                with gzip.open(out_p, "wt", encoding="utf-8") as fh:
                    json.dump(merged_doc, fh, separators=(",", ":"))
                ok += 1
            else:
                doc = fetch_yahoo_daily(sym, rng=a.range)
                with gzip.open(out_p, "wt", encoding="utf-8") as fh:
                    json.dump(doc, fh, separators=(",", ":"))
                ok += 1
        except (MomError, OSError, ValueError) as exc:
            failed[sym] = str(exc)
        if not a.json and (i + 1) % 50 == 0:
            print("  [%s] progress %d/%d (%d ok, %d seeded, %d updated, %d failed)..." % (
                mode_key, i + 1, len(all_targets), ok, seeded, updated, len(failed)), file=sys.stderr)
    rep = {
        "mode": mode_key, "out": out_dir, "range": a.range, "requested": len(all_targets),
        "held_preserved": held_extra, "saved": ok, "seeded": seeded,
        "updated": updated, "split_refreshed": split_refreshed,
        "fetched": max(0, ok - seeded - updated - split_refreshed), "failed": failed,
    }
    if a.json:
        print(json.dumps(rep, indent=2))
    else:
        print("Mode [%s]: %d/%d daily charts -> %s (%d seeded, %d updated, %d split-refreshed, %d failed)." % (
            mode_key, ok, len(all_targets), out_dir, seeded, updated, split_refreshed, len(failed)))
    return 0 if ok > 1 else 1


def _pick(val, fallback):
    return fallback if val is None else val


def cmd_run(a):
    mode_key, mcfg = resolve_mode_defaults(a.mode)
    data_dir = a.dir or mcfg["default_dir"]
    stocks, bench = load_daily_dir(data_dir)
    res = run_backtest(
        stocks, bench, capital=a.capital,
        top_n=_pick(a.top_n, mcfg["top_n"]),
        keep_rank=_pick(a.keep_rank, mcfg["keep_rank"]),
        rebalance_days=a.rebalance_days, lookback_long=a.lookback_long,
        lookback_short=a.lookback_short, skip_days=a.skip_days, score_mode=a.score_mode,
        weighting=a.weighting, stock_sma=a.stock_sma, regime_sma=a.regime_sma,
        bear_exposure=a.bear_exposure, cash_yield_pct=a.cash_yield,
        target_vol=a.target_vol, min_price=a.min_price,
        min_adv_cr=_pick(a.min_adv_cr, mcfg["min_adv_cr"]),
        max_ann_vol=_pick(a.max_ann_vol, mcfg["max_ann_vol"]),
        slippage_bps=_pick(a.slippage_bps, mcfg["slippage_bps"]),
        start_date=a.start_date, end_date=a.end_date,
        mode=mode_key,
    )
    if a.out:
        d = os.path.dirname(a.out)
        if d:
            os.makedirs(d, exist_ok=True)
        with open(a.out, "w", encoding="utf-8") as fh:
            json.dump(res, fh, indent=2)
            fh.write("\n")
    if a.json:
        print(json.dumps({k: v for k, v in res.items() if k != "days"}, indent=2))
    else:
        print(format_report_text(res))
    return 0


def cmd_sweep(a):
    mode_key, mcfg = resolve_mode_defaults(a.mode)
    data_dir = a.dir or mcfg["default_dir"]
    slip_bps = _pick(a.slippage_bps, mcfg["slippage_bps"])
    min_adv = _pick(a.min_adv_cr, mcfg["min_adv_cr"])
    max_vol = _pick(a.max_ann_vol, mcfg["max_ann_vol"])
    stocks, bench = load_daily_dir(data_dir)
    if mode_key == "nifty500":
        configs = [
            ("Top 20 | inv-vol | 200DMA->cash | 21d", dict(top_n=20, keep_rank=35, weighting="inv-vol", regime_sma=200, bear_exposure=0.0, rebalance_days=21)),
            ("Top 20 | inv-vol | VolTgt 15%   | 21d", dict(top_n=20, keep_rank=35, weighting="inv-vol", regime_sma=200, bear_exposure=0.0, rebalance_days=21, target_vol=0.15)),
            ("Top 20 | inv-vol | 200DMA->half | 21d", dict(top_n=20, keep_rank=35, weighting="inv-vol", regime_sma=200, bear_exposure=0.5, rebalance_days=21)),
            ("Top 20 | equal   | 200DMA->cash | 21d", dict(top_n=20, keep_rank=35, weighting="equal",   regime_sma=200, bear_exposure=0.0, rebalance_days=21)),
            ("Top 20 | inv-vol | NO regime    | 21d", dict(top_n=20, keep_rank=35, weighting="inv-vol", regime_sma=0,   bear_exposure=1.0, rebalance_days=21)),
            ("Top 15 | inv-vol | 200DMA->cash | 21d", dict(top_n=15, keep_rank=25, weighting="inv-vol", regime_sma=200, bear_exposure=0.0, rebalance_days=21)),
            ("Top 15 | inv-vol | VolTgt 15%   | 21d", dict(top_n=15, keep_rank=25, weighting="inv-vol", regime_sma=200, bear_exposure=0.0, rebalance_days=21, target_vol=0.15)),
            ("Top 25 | inv-vol | 200DMA->cash | 21d", dict(top_n=25, keep_rank=40, weighting="inv-vol", regime_sma=200, bear_exposure=0.0, rebalance_days=21)),
            ("Top 30 | inv-vol | 200DMA->cash | 21d", dict(top_n=30, keep_rank=45, weighting="inv-vol", regime_sma=200, bear_exposure=0.0, rebalance_days=21)),
        ]
    else:
        configs = [
            ("Top 15 | inv-vol | 200DMA->cash | 21d", dict(top_n=15, keep_rank=25, weighting="inv-vol", regime_sma=200, bear_exposure=0.0, rebalance_days=21)),
            ("Top 15 | inv-vol | 200DMA->half | 21d", dict(top_n=15, keep_rank=25, weighting="inv-vol", regime_sma=200, bear_exposure=0.5, rebalance_days=21)),
            ("Top 15 | equal   | 200DMA->cash | 21d", dict(top_n=15, keep_rank=25, weighting="equal",   regime_sma=200, bear_exposure=0.0, rebalance_days=21)),
            ("Top 15 | inv-vol | NO regime    | 21d", dict(top_n=15, keep_rank=25, weighting="inv-vol", regime_sma=0,   bear_exposure=1.0, rebalance_days=21)),
            ("Top 10 | inv-vol | 200DMA->cash | 21d", dict(top_n=10, keep_rank=18, weighting="inv-vol", regime_sma=200, bear_exposure=0.0, rebalance_days=21)),
            ("Top 20 | inv-vol | 200DMA->cash | 21d", dict(top_n=20, keep_rank=30, weighting="inv-vol", regime_sma=200, bear_exposure=0.0, rebalance_days=21)),
            ("Top 15 | inv-vol | 200DMA->cash | 10d", dict(top_n=15, keep_rank=25, weighting="inv-vol", regime_sma=200, bear_exposure=0.0, rebalance_days=10)),
            ("Top 15 | inv-vol | VolTgt 15%   | 21d", dict(top_n=15, keep_rank=25, weighting="inv-vol", regime_sma=200, bear_exposure=0.0, rebalance_days=21, target_vol=0.15)),
        ]
    rows = []
    for lb, kw in configs:
        r = run_backtest(stocks, bench, capital=a.capital, cash_yield_pct=a.cash_yield,
                         min_adv_cr=min_adv, max_ann_vol=max_vol, slippage_bps=slip_bps,
                         mode=mode_key, **kw)
        rows.append((lb, r))
    if a.json:
        print(json.dumps([{"mode": mode_key, "label": lb, "cagr": r["cagr_pct"], "sharpe": r["sharpe"],
                           "max_dd": r["max_drawdown_pct"], "calmar": r["calmar"],
                           "oos_cagr": r["out_of_sample"]["cagr_pct"], "oos_sharpe": r["out_of_sample"]["sharpe"],
                           "oos_dd": r["out_of_sample"]["max_drawdown_pct"]} for lb, r in rows], indent=2))
    else:
        b = rows[0][1].get("benchmark_nsei") or {}
        print("10-Year CNC Momentum Sweep [%s] (%d stocks | INR %s | ADV>=%.0fCr | slip=%.0fbps | cash=%.1f%% | ^NSEI CAGR=%+.1f%% Sh=%.2f DD=%.1f%%)" % (
            mode_key.upper(), len(stocks), _fmt_inr(a.capital, 0), min_adv, slip_bps, a.cash_yield,
            b.get("cagr_pct", 0.0), b.get("sharpe", 0.0), b.get("max_drawdown_pct", 0.0)))
        print("%-38s | %6s | %5s | %6s | %5s | %7s | %6s | %6s | %5s" % (
            "Config", "CAGR", "Shrp", "MaxDD", "Calm", "OOS%", "OOSSh", "OOSDD", "Turn"))
        print("-" * 108)
        for lb, r in rows:
            oos = r["out_of_sample"]
            print("%-38s | %+5.1f%% | %5.2f | %5.1f%% | %5.2f | %+6.1f%% | %6.2f | %5.1f%% | %4.1fx" % (
                lb, r["cagr_pct"], r["sharpe"], r["max_drawdown_pct"], r["calmar"],
                oos["cagr_pct"], oos["sharpe"], oos["max_drawdown_pct"], r["annual_turnover_x"]))
    return 0


def cmd_today(a):
    mode_key, mcfg = resolve_mode_defaults(a.mode)
    data_dir = a.dir or mcfg["default_dir"]
    top_n = _pick(a.top_n, mcfg["top_n"])
    keep_rank = _pick(a.keep_rank, mcfg["keep_rank"])
    min_adv = _pick(a.min_adv_cr, mcfg["min_adv_cr"])
    max_vol = _pick(a.max_ann_vol, mcfg["max_ann_vol"])
    held = read_portfolio_symbols(getattr(a, "portfolio", None))
    stocks, bench = load_daily_dir(data_dir)
    dates, bench_c, mat = _prepare_arrays(stocks, bench)
    idx = len(dates) - 1
    in_bear = False
    b_sma = None
    if a.regime_sma > 0 and bench_c[idx] is not None and idx >= a.regime_sma:
        win = [bench_c[j] for j in range(idx - a.regime_sma + 1, idx + 1) if bench_c[j] is not None]
        if win:
            b_sma = sum(win) / len(win)
            in_bear = bench_c[idx] < b_sma
    ranked = score_universe_at(idx, mat, stock_sma=a.stock_sma, min_price=a.min_price,
                               min_adv_cr=min_adv, max_ann_vol=max_vol)
    rank_idx = {r["symbol"]: rk + 1 for rk, r in enumerate(ranked)}
    by_sym = {r["symbol"]: r for r in ranked}
    exposure = float(a.bear_exposure) if in_bear else 1.0

    # Apply the exact same keep_rank hysteresis as run_backtest when --portfolio is provided
    chosen = []
    if exposure > 0.01:
        for sym in sorted(held, key=lambda s: rank_idx.get(s, 99999)):
            if sym in rank_idx and rank_idx[sym] <= int(keep_rank) and len(chosen) < int(top_n):
                chosen.append((by_sym[sym], "KEEP", rank_idx[sym]))
        chosen_set = {r["symbol"] for r, _, _ in chosen}
        for r in ranked:
            if len(chosen) >= int(top_n):
                break
            if r["symbol"] not in chosen_set:
                chosen.append((r, "NEW", rank_idx[r["symbol"]]))
                chosen_set.add(r["symbol"])
    chosen_syms = {r["symbol"] for r, _, _ in chosen}
    exits = [sym for sym in held if sym not in chosen_syms]

    if a.weighting == "equal":
        raw_w = [1.0 for _ in chosen]
    else:
        raw_w = [1.0 / max(10.0, r["ann_vol_pct"]) for r, _, _ in chosen]
    sw = sum(raw_w) or 1.0
    allocs = []
    used = 0.0
    for (r, status, rk), w in zip(chosen, raw_w):
        wt = min(0.12, exposure * (w / sw))
        inr = a.capital * wt
        sh = int(inr // r["price"]) if r["price"] > 0 else 0
        actual = round(sh * r["price"], 2)
        used += actual
        allocs.append(dict(r, rank=rk, status=status, weight_pct=round(wt * 100.0, 2),
                           shares=sh, amount_inr=actual))
    liquid_inr = round(max(0.0, a.capital - used), 2)
    doc = {
        "mode": mode_key, "universe_size": len(stocks),
        "weighting": a.weighting, "keep_rank": keep_rank,
        "as_of": dates[idx], "regime": "BEAR (Nifty < 200-DMA)" if in_bear else "BULL (Nifty >= 200-DMA)",
        "nifty_close": round(bench_c[idx], 2) if bench_c[idx] else None,
        "nifty_200dma": round(b_sma, 2) if b_sma else None,
        "capital_inr": a.capital, "equity_allocated_inr": round(used, 2),
        "liquidbees_cash_inr": liquid_inr, "exits": exits, "picks": allocs,
    }
    if a.json:
        print(json.dumps(doc, indent=2))
    else:
        print("NSE Momentum Core [%s | %d stocks | %s] as of %s | Regime: %s (Nifty %s vs 200-DMA %s)" % (
            mode_key.upper(), len(stocks), a.weighting, doc["as_of"], doc["regime"],
            doc["nifty_close"], doc["nifty_200dma"]))
        print("Capital: INR %s | Equity: INR %s | LiquidBees Cash: INR %s" % (
            _fmt_inr(a.capital, 0), _fmt_inr(used, 0), _fmt_inr(liquid_inr, 0)))
        if exits:
            print("Exits (dropped out of keep_rank=%d / filters): %s" % (keep_rank, ", ".join(exits)))
        print("%-4s | %-12s | %-4s | %6s | %7s | %7s | %6s | %8s | %5s | %10s" % (
            "Rk", "Symbol", "Act", "Score", "6mRet%", "3mRet%", "Vol%", "Price", "Qty", "Amount INR"))
        print("-" * 96)
        for p in allocs:
            print("%4d | %-12s | %-4s | %6.2f | %+6.1f%% | %+6.1f%% | %5.1f%% | %8.2f | %5d | %10s" % (
                p["rank"], p["symbol"], p["status"], p["score"], p["ret_long_pct"], p["ret_short_pct"],
                p["ann_vol_pct"], p["price"], p["shares"], _fmt_inr(p["amount_inr"], 0)))
    return 0


def build_parser():
    ap = argparse.ArgumentParser(description="10-Year NSE Cross-Sectional Momentum (CNC Delivery, INR 0 Brokerage).")
    sub = ap.add_subparsers(dest="cmd")

    p = sub.add_parser("fetch", help="download or incrementally update 10y daily Yahoo .NS charts + ^NSEI benchmark")
    p.add_argument("--mode", choices=sorted(MODES.keys()), default="core150",
                   help="universe preset: core150 (150 cap) or nifty500 (full Nifty 500, separate cache)")
    p.add_argument("--symbols", help="comma/space separated NSE symbols")
    p.add_argument("--universe", help="universe.txt (defaults to committed docs/universes/ list for mode)")
    p.add_argument("--limit", type=int, default=None, help="max symbols (0 = all; defaults to mode preset)")
    p.add_argument("--range", default="10y")
    p.add_argument("--pause", type=float, default=PAUSE)
    p.add_argument("--resume", action="store_true", help="skip symbols already cached in --out")
    p.add_argument("--update", action="store_true",
                   help="incrementally append recent bars (--update-range) into cached 10y files; auto-refreshes 10y on splits")
    p.add_argument("--update-range", default="1mo", help="Yahoo range for --update incremental merges (default 1mo)")
    p.add_argument("--portfolio", help="optional trader/portfolio.json; preserves held symbols even if dropped from index")
    p.add_argument("--seed-dir", help="optional existing chart dir to copy cached symbols from before fetching")
    p.add_argument("--out", default=None, help="output dir (defaults to ~/.cache/day-trader-skill/<mode>)")
    p.add_argument("--json", action="store_true")

    for name, htxt in (("run", "run 10-year CNC momentum backtest"),
                       ("sweep", "run robustness matrix"),
                       ("today", "show current ranked top-N allocation")):
        p = sub.add_parser(name, help=htxt)
        p.add_argument("--mode", choices=sorted(MODES.keys()), default="core150",
                       help="universe preset: core150 (top=15, ADV>=5Cr, 10bps) or nifty500 (top=20, ADV>=10Cr, 15bps)")
        p.add_argument("--dir", default=None, help="directory of daily Yahoo .json.gz files (defaults to persistent mode cache)")
        p.add_argument("--capital", type=float, default=1000000.0)
        p.add_argument("--min-adv-cr", type=float, default=None, help="min 20d avg turnover in INR Crores (defaults to mode preset)")
        p.add_argument("--max-ann-vol", type=float, default=None, help="max 60d annualized stock vol (defaults to mode preset)")
        p.add_argument("--json", action="store_true")
        if name in ("run", "today"):
            p.add_argument("--top-n", type=int, default=None, help="target holdings count (defaults to mode preset)")
            p.add_argument("--keep-rank", type=int, default=None, help="hysteresis keep rank (defaults to mode preset)")
            p.add_argument("--weighting", choices=["inv-vol", "equal"], default="inv-vol")
            p.add_argument("--stock-sma", type=int, default=100)
            p.add_argument("--regime-sma", type=int, default=200)
            p.add_argument("--bear-exposure", type=float, default=0.0)
            p.add_argument("--min-price", type=float, default=50.0)
        if name == "today":
            p.add_argument("--portfolio", help="optional trader/portfolio.json to apply keep_rank hysteresis and show exits")
        if name in ("run", "sweep"):
            p.add_argument("--cash-yield", type=float, default=6.0, help="LiquidBees / T-bill annual yield %% (default 6.0)")
            p.add_argument("--slippage-bps", type=float, default=None, help="per-leg delivery slippage bps (defaults to mode preset)")
        if name == "run":
            p.add_argument("--rebalance-days", type=int, default=21)
            p.add_argument("--lookback-long", type=int, default=126)
            p.add_argument("--lookback-short", type=int, default=63)
            p.add_argument("--skip-days", type=int, default=5)
            p.add_argument("--score-mode", choices=["sharpe", "raw"], default="sharpe")
            p.add_argument("--target-vol", type=float, default=0.0, help="optional annual vol target (e.g. 0.15)")
            p.add_argument("--start-date", help="YYYY-MM-DD")
            p.add_argument("--end-date", help="YYYY-MM-DD")
            p.add_argument("--out", help="save JSON summary to path")
    return ap


def main(argv=None):
    ap = build_parser()
    a = ap.parse_args(argv)
    if not a.cmd:
        ap.print_help()
        return 2
    try:
        return {"fetch": cmd_fetch, "run": cmd_run, "sweep": cmd_sweep, "today": cmd_today}[a.cmd](a)
    except MomError as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
