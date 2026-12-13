"""Zero-look-ahead SnapshotFeed that materializes causal --offline charts at time t."""

import os

from lib.nse_common import CLOSE_TIME, normalize_symbol, to_ist, to_yahoo, utc_of
from lib.replay_util import (
    STEP_SECONDS, ReplayError, find_offline_file, fmt_ist, parse_v8_bars,
    read_json_maybe_gz, safe_fname, ts_of, write_json,
)


def build_v8_doc(symbol, gran, bars, prev_close, now_ts):
    """Build a strictly causal Yahoo v8 chart JSON from already-filtered bars."""
    ysym = to_yahoo(symbol)
    if bars:
        last = bars[-1]
        last_day = to_ist(utc_of(last["t"])).date()
        day_bars = [b for b in bars if to_ist(utc_of(b["t"])).date() == last_day]
        reg_price = last["c"]
        day_high, day_low, day_vol = max(b["h"] for b in day_bars), min(b["l"] for b in day_bars), sum(b["v"] for b in day_bars)
        step = STEP_SECONDS.get(gran, 0)
        reg_time = min(now_ts, last["t"] + step) if step else min(now_ts, last["t"])
    else:
        reg_price, day_high, day_low, day_vol, reg_time = prev_close, None, None, 0, now_ts
    return {
        "chart": {
            "result": [{
                "meta": {
                    "currency": "INR", "symbol": ysym, "exchangeName": "NSI",
                    "dataGranularity": gran, "regularMarketPrice": reg_price,
                    "regularMarketDayHigh": day_high, "regularMarketDayLow": day_low,
                    "regularMarketVolume": day_vol, "regularMarketTime": reg_time,
                    "previousClose": prev_close, "chartPreviousClose": prev_close,
                },
                "timestamp": [b["t"] for b in bars],
                "indicators": {"quote": [{
                    "open": [b["o"] for b in bars], "high": [b["h"] for b in bars],
                    "low": [b["l"] for b in bars], "close": [b["c"] for b in bars],
                    "volume": [b["v"] for b in bars],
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
        self.manifest = read_json_maybe_gz(mpath)
        self.symbols = list(self.manifest.get("symbols") or [])
        self.bars_5m, self.bars_1m, self.bars_daily, self.pulse = {}, {}, {}, {}
        self._by_day, self._prev_close = {}, {}
        for ns in self.symbols:
            p5 = find_offline_file(os.path.join(bundle_dir, "5m"), ["%s.json.gz" % ns, "%s.json" % ns])
            if p5:
                self.bars_5m[ns] = parse_v8_bars(read_json_maybe_gz(p5))
                self._index_intraday("5m", ns, self.bars_5m[ns])
            p1 = find_offline_file(os.path.join(bundle_dir, "1m"), ["%s.json.gz" % ns, "%s.json" % ns])
            if p1:
                self.bars_1m[ns] = parse_v8_bars(read_json_maybe_gz(p1))
                self._index_intraday("1m", ns, self.bars_1m[ns])
            pd = find_offline_file(os.path.join(bundle_dir, "daily"), ["%s.json.gz" % ns, "%s.json" % ns])
            if pd:
                self.bars_daily[ns] = parse_v8_bars(read_json_maybe_gz(pd))
        for psym in self.manifest.get("pulse_symbols") or []:
            fn = safe_fname(psym)
            pp = find_offline_file(os.path.join(bundle_dir, "pulse"), ["%s.json.gz" % fn, "%s.json" % fn])
            if pp:
                self.pulse[psym] = parse_v8_bars(read_json_maybe_gz(pp))
                if self.pulse[psym]["granularity"] in STEP_SECONDS:
                    self._index_intraday(self.pulse[psym]["granularity"], psym, self.pulse[psym])

    def intraday_nifty_green(self, now_utc):
        parsed = self.pulse.get("^NSEI")
        if not parsed:
            return None, "no ^NSEI pulse in bundle"
        gran = parsed["granularity"]
        if gran not in STEP_SECONDS:
            return None, "^NSEI pulse is not intraday (%s)" % (gran or "unknown")
        step, now_ts, today = STEP_SECONDS[gran], ts_of(now_utc), to_ist(now_utc).date()
        closed = [b for b in (self._by_day.get((gran, "^NSEI")) or {}).get(today, ()) if b["t"] + step <= now_ts]
        if not closed:
            return None, "no closed ^NSEI bar yet at %s" % fmt_ist(now_utc)
        day_open, last_c = closed[0]["o"], closed[-1]["c"]
        pct = ((last_c / day_open) - 1.0) * 100.0 if day_open > 0 else 0.0
        return (last_c > day_open), "Nifty %.2f vs open %.2f (%+.2f%%)" % (last_c, day_open, pct)

    def _index_intraday(self, interval, sym, parsed):
        by_d = {}
        for b in parsed["bars"]:
            by_d.setdefault(to_ist(utc_of(b["t"])).date(), []).append(b)
        prev_map = {}
        last_c = parsed["meta"].get("previousClose") or parsed["meta"].get("chartPreviousClose")
        for d in sorted(by_d):
            prev_map[d] = last_c
            if by_d[d]:
                last_c = by_d[d][-1]["c"]
        self._by_day[(interval, sym)] = by_d
        self._prev_close[(interval, sym)] = prev_map

    def _causal_intraday(self, parsed, now_utc, interval):
        step, now_ts = STEP_SECONDS[interval], ts_of(now_utc)
        return [b for b in parsed["bars"] if b["t"] + step <= now_ts]

    def _causal_daily(self, parsed, now_utc):
        now_ist = to_ist(now_utc)
        today, today_done = now_ist.date(), now_ist.time() >= CLOSE_TIME
        return [b for b in parsed["bars"]
                if not (to_ist(utc_of(b["t"])).date() > today or (to_ist(utc_of(b["t"])).date() == today and not today_done))]

    def bar_at(self, sym, now_utc, interval="5m"):
        want_start = ts_of(now_utc) - STEP_SECONDS[interval]
        day = to_ist(utc_of(want_start)).date()
        for b in (self._by_day.get((interval, sym)) or {}).get(day, ()):
            if b["t"] == want_start:
                return b
        return None

    def sub_1m_bars(self, sym, start_utc, end_utc):
        s_ts, e_ts, day = ts_of(start_utc), ts_of(end_utc), to_ist(start_utc).date()
        return [b for b in (self._by_day.get(("1m", sym)) or {}).get(day, ()) if b["t"] >= s_ts and b["t"] + 60 <= e_ts]

    def materialize_premarket(self, now_utc, feed_dir):
        now_ts, today = ts_of(now_utc), to_ist(now_utc).date()
        daily_dir, pulse_dir = os.path.join(feed_dir, "daily"), os.path.join(feed_dir, "pulse")
        os.makedirs(daily_dir, exist_ok=True); os.makedirs(pulse_dir, exist_ok=True)
        daily_written = []
        for ns, parsed in self.bars_daily.items():
            bars = self._causal_daily(parsed, now_utc)
            if not bars:
                continue
            prev = bars[-2]["c"] if len(bars) >= 2 else (parsed["meta"].get("chartPreviousClose") or bars[-1]["c"])
            p = os.path.join(daily_dir, "%s.json" % ns)
            write_json(p, build_v8_doc(ns, "1d", bars, prev, now_ts))
            daily_written.append(p)
        pulse_bundle = {}
        for psym, parsed in self.pulse.items():
            gran = parsed["granularity"] or "5m"
            bars = self._causal_intraday(parsed, now_utc, gran) if gran in STEP_SECONDS else self._causal_daily(parsed, now_utc)
            if bars:
                prev = _prior_session_close(bars, today, parsed["meta"].get("chartPreviousClose"))
                pulse_bundle[psym] = build_v8_doc(psym, gran, bars, prev, now_ts)
        pulse_path = os.path.join(pulse_dir, "pulse.json")
        if pulse_bundle:
            write_json(pulse_path, pulse_bundle)
        return {"daily_dir": daily_dir, "daily_count": len(daily_written),
                "pulse_path": pulse_path if pulse_bundle else None}

    def materialize_tick(self, now_utc, feed_dir, interval="5m", symbols=None):
        now_ts, today = ts_of(now_utc), to_ist(now_utc).date()
        intra_dir, tm_dir, alerts_dir = (os.path.join(feed_dir, k) for k in ("intraday", "tm5m", "alerts"))
        for d in (intra_dir, tm_dir, alerts_dir):
            os.makedirs(d, exist_ok=True)
        written, step = [], STEP_SECONDS[interval]
        for ns in (symbols or self.symbols):
            src_i = self.bars_1m.get(ns) if interval == "1m" else self.bars_5m.get(ns)
            if src_i:
                today_bars = [b for b in (self._by_day.get((interval, ns)) or {}).get(today, ()) if b["t"] + step <= now_ts]
                previ = (self._prev_close.get((interval, ns)) or {}).get(
                    today, src_i["meta"].get("previousClose") or src_i["meta"].get("chartPreviousClose"))
                doci = build_v8_doc(ns, interval, today_bars, previ, now_ts)
                p_in, p_al = os.path.join(intra_dir, "%s.json" % ns), os.path.join(alerts_dir, "yahoo-%s.json" % ns)
                write_json(p_in, doci); write_json(p_al, doci)
                written.extend([(p_in, interval), (p_al, interval)])
        return {"intraday_dir": intra_dir, "tm_dir": tm_dir, "alerts_dir": alerts_dir, "written": written}

    def materialize_tm5m(self, sym, now_utc, tm_dir):
        ns = normalize_symbol(sym)
        src_5m = self.bars_5m.get(ns)
        if not src_5m:
            return None
        os.makedirs(tm_dir, exist_ok=True)
        now_ts, today = ts_of(now_utc), to_ist(now_utc).date()
        c5 = self._causal_intraday(src_5m, now_utc, "5m")
        prev5 = _prior_session_close(c5, today, src_5m["meta"].get("previousClose") or src_5m["meta"].get("chartPreviousClose"))
        p_tm = os.path.join(tm_dir, "%s-60d5m.json" % ns)
        write_json(p_tm, build_v8_doc(ns, "5m", c5, prev5, now_ts))
        return p_tm

    def verify_no_lookahead(self, written, now_utc):
        now_ts, violations = ts_of(now_utc), []
        for path, gran in written:
            doc = read_json_maybe_gz(path)
            r0 = ((doc.get("chart") or {}).get("result") or [{}])[0]
            rmt = (r0.get("meta") or {}).get("regularMarketTime")
            if isinstance(rmt, (int, float)) and int(rmt) > now_ts:
                violations.append("%s: meta.regularMarketTime %d > now %d" % (os.path.basename(path), int(rmt), now_ts))
            stamps = r0.get("timestamp") or []
            if stamps:
                max_end = max(int(t) for t in stamps if t is not None) + STEP_SECONDS.get(gran, 0)
                if max_end > now_ts:
                    violations.append("%s: bar end %d > now %d" % (os.path.basename(path), max_end, now_ts))
        return violations
