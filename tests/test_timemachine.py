import datetime
import gzip
import io
import json
import os
import random
import tempfile
import unittest
import urllib.error
from contextlib import redirect_stdout, redirect_stderr

from _load import load, FIX

tm = load("trader-timemachine", "timemachine")
TM_FIX = os.path.join(FIX, "trader-timemachine", "RELIANCE-60d5m.json.gz")
with gzip.open(TM_FIX, "rt", encoding="utf-8") as _fh:
    TEXT = _fh.read()

NOW_UTC = tm.parse_now("2026-12-11 10:35")
PLAN = {
    "exchange": "NSE", "symbol": "RELIANCE", "side": "buy", "date": "2026-12-11", "setup": "orb",
    "entry": 1285.50, "entry_time": "10:00 AM", "entry_bar": 8, "interval": "5m",
    "opening_range": {"high": 1284.00, "low": 1272.00, "minutes": 15},
    "stop": 1278.00, "stop_rule": "or_mid", "target": 1293.00, "target_r": 1.0, "flat_by": "15:15",
}


def make_short_nse_chart(sym="RELIANCE.NS", n_sessions=15):
    rng = random.Random(42)
    days = []
    d = datetime.date(2026, 12, 11)
    while len(days) < n_sessions + 1:
        if d.weekday() < 5:
            days.append(d)
        d -= datetime.timedelta(days=1)
    days.sort()
    stamps, o, h, l, c, v = [], [], [], [], [], []
    px = 1280.0
    for di, day in enumerate(days):
        bars = 75 if di < len(days) - 1 else 15
        for slot in range(bars):
            local = datetime.datetime.combine(day, datetime.time(9, 15)) + datetime.timedelta(minutes=5 * slot)
            utc = tm.ist_to_utc(local)
            stamps.append(int((utc - tm.EPOCH).total_seconds()))
            if di == len(days) - 1 and slot == 8:
                op, hi, lo, cl = 1283.5, 1287.0, 1283.0, 1285.5
            else:
                step = rng.uniform(-0.004, 0.0042)
                op = px
                cl = round(px * (1 + step), 2)
                hi = round(max(op, cl) * (1 + rng.uniform(0.0005, 0.002)), 2)
                lo = round(min(op, cl) * (1 - rng.uniform(0.0005, 0.002)), 2)
                px = cl
            o.append(op); h.append(hi); l.append(lo); c.append(cl); v.append(100000)
    return json.dumps({
        "chart": {
            "result": [{
                "meta": {"currency": "INR", "symbol": sym, "dataGranularity": "5m",
                         "regularMarketTime": stamps[-1] + 300},
                "timestamp": stamps,
                "indicators": {"quote": [{"open": o, "high": h, "low": l, "close": c, "volume": v}]},
            }],
            "error": None,
        }
    })


def run(argv):
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = tm.main(argv)
    return code, out.getvalue(), err.getvalue()


class NseTimeMachine(unittest.TestCase):
    def test_75_bar_ist_session_replays_determinism_and_history(self):
        self.assertEqual(tm.SESSION_BARS, 75)
        self.assertEqual(tm.OPEN_MIN, 9 * 60 + 15)
        self.assertEqual(tm.CLOSE_MIN, 15 * 60 + 30)
        p = tm.normalize_plan(PLAN)
        doc1 = tm.time_machine(TEXT, p, NOW_UTC, replays=1000, seed=19, until="15:15")
        doc2 = tm.time_machine(TEXT, p, NOW_UTC, replays=1000, seed=19, until="15:15")
        doc3 = tm.time_machine(TEXT, p, NOW_UTC, replays=1000, seed=7, until="15:15")
        self.assertEqual(doc1["mc"], doc2["mc"])
        self.assertNotEqual(doc1["mc"]["p_target"], doc3["mc"]["p_target"])
        self.assertEqual(doc1["exchange"], "NSE")
        self.assertEqual(doc1["mc"]["pool_sessions"], 26)
        self.assertEqual(doc1["mc"]["until"], "15:15")
        # bar 8 closes 10:00 AM, bar 71 closes 15:15 -> 63 bars left
        self.assertEqual(doc1["mc"]["bars_left"], 63)
        self.assertAlmostEqual(doc1["mc"]["p_target"] + doc1["mc"]["p_stop"] + doc1["mc"]["p_neither"], 1.0, places=4)
        # History replay runs on all 26 prior full sessions
        self.assertEqual(doc1["history"]["sessions"], 26)
        self.assertGreaterEqual(doc1["history"]["triggered"], 1)

        txt = "\n".join(tm.report(doc1))
        self.assertIn("NSE RELIANCE buy", txt)
        self.assertIn("IST", txt)
        self.assertIn("seed 19", txt)

    def test_yahoo_null_closing_bars_are_filled_not_dropped(self):
        # live .NS data nulls the 15:15-15:25 bars on most days; those sessions must still count
        doc = json.loads(make_short_nse_chart(n_sessions=25))
        res = doc["chart"]["result"][0]
        q = res["indicators"]["quote"][0]
        for i, ts in enumerate(res["timestamp"]):
            local = tm.to_ist(tm.EPOCH + datetime.timedelta(seconds=ts))
            if local.strftime("%H:%M") in ("15:15", "15:20", "15:25"):
                for col in ("open", "high", "low", "close"):
                    q[col][i] = None
        out = tm.time_machine(json.dumps(doc), tm.normalize_plan(PLAN), NOW_UTC, replays=200, seed=19,
                              until="15:15")
        self.assertEqual(out["mc"]["pool_sessions"], 25)
        self.assertEqual(out["data"]["short_sessions_left_out"], [])
        self.assertEqual(len(out["data"]["sessions_with_filled_bars"]), 25)
        self.assertEqual(out["data"]["sessions_with_filled_bars"][0]["bars_filled"], 3)
        self.assertIn("Filled 75 missing Yahoo bar(s) in 25 session(s)", "\n".join(tm.report(out)))

    def test_nse_tick_rounding_and_yahoo_url(self):
        self.assertEqual(tm.tick_away(1278.02, True), 1278.0)
        self.assertEqual(tm.tick_away(1278.17, True), 1278.1)  # ₹0.10 tick for ₹1,000-5,000
        self.assertEqual(tm.tick_away(1278.17, False), 1278.2)
        self.assertEqual(tm.tick_near(612.33), 612.35)  # ₹0.05 for ₹250-1,000
        self.assertEqual(tm.tick_near(6120.4), 6120.5)  # ₹0.50 for ₹5,000-10,000
        self.assertEqual(tm.tick_away(120.129, True), 120.12)
        self.assertIn("M%26M.NS", tm.chart_url("M&M"))

    def test_plan_guards_ticker_mismatch_and_non_orb_skips_history(self):
        # Fewer than 20 full sessions refused
        short_text = make_short_nse_chart(n_sessions=15)
        with self.assertRaises(tm.TMError) as cm:
            tm.time_machine(short_text, tm.normalize_plan(PLAN), NOW_UTC, replays=100)
        self.assertIn("only 15 full NSE session(s)", str(cm.exception))

        # Wrong ticker in chart data refused
        wrong_plan = dict(PLAN, symbol="TCS")
        with self.assertRaises(tm.TMError) as cm2:
            tm.time_machine(TEXT, tm.normalize_plan(wrong_plan), NOW_UTC, replays=100)
        self.assertIn("RELIANCE", str(cm2.exception))

        # Entry outside its bar is flagged with a warning
        off_plan = dict(PLAN, entry=1310.0, stop=1300.0, target=1320.0)
        doc_off = tm.time_machine(TEXT, tm.normalize_plan(off_plan), NOW_UTC, replays=200, until="15:15")
        self.assertTrue(any("outside" in n.lower() for n in doc_off["warnings"]))

        # Level setup skips ORB history replay
        lvl_plan = dict(PLAN, setup="level", opening_range=None, stop_rule="pct")
        doc_lvl = tm.time_machine(TEXT, tm.normalize_plan(lvl_plan), NOW_UTC, replays=200, until="15:15")
        self.assertIsNone(doc_lvl["history"]["rule"])
        self.assertIn("skipped", doc_lvl["history"]["note"])

    def test_verdict_thresholds_at_1r_and_2r(self):
        # At 2R, break-even win rate is 33.3% (1/(1+2)), so 42% target / 58% stop leans toward target
        v2 = tm.verdict({"p_target": 0.42, "p_stop": 0.58, "p_neither": 0.0, "r_at_target": 2.0})
        self.assertIn("Leans toward the target", v2)

        # Near coin-flip at 1R
        v1 = tm.verdict({"p_target": 0.50, "p_stop": 0.50, "p_neither": 0.0, "r_at_target": 1.0})
        self.assertIn("coin flip", v1)

        # 8% target, 2% stop, 90% timeout, avg -0.20R must NOT claim "Strongly toward the target"
        v_neg = tm.verdict({"p_target": 0.08, "p_stop": 0.02, "p_neither": 0.90,
                            "avg_R": -0.20, "r_at_target": 1.0, "until": "15:15"})
        self.assertIn("Negative expectancy across all replays", v_neg)
        self.assertIn("conditional", v_neg)
        self.assertNotIn("Strongly toward the target", v_neg)
        self.assertNotIn("Leans toward the target", v_neg)

    def test_history_enforces_entry_window_volume_filter_and_gap_non_fill(self):
        # Late breakout at 15:10 (slot 70) is ignored under default 15:00 cutoff even when --until is 15:15
        bars_late = [{"o": 100.0, "h": 101.0, "l": 99.0, "c": 100.0, "v": 1000} for _ in range(75)]
        bars_late[70] = {"o": 100.5, "h": 103.0, "l": 100.0, "c": 102.0, "v": 5000}
        rule = {"or_minutes": 15, "stop_rule": "or_mid", "target_r": 1.0,
                "no_entries_before": "09:30", "no_entries_after": "15:00", "min_volume_x": 1.5}
        h_late = tm.history_replay([("2026-12-10", bars_late)], rule, 71)
        self.assertEqual(h_late["triggered"], 0)

        # Thin-volume breakout at 09:35 (slot 3, 0.8x range avg) is rejected when min_volume_x=1.5
        bars_thin = [{"o": 100.0, "h": 101.0, "l": 99.0, "c": 100.0, "v": 1000} for _ in range(75)]
        bars_thin[3] = {"o": 100.5, "h": 103.0, "l": 100.0, "c": 102.0, "v": 800}
        self.assertEqual(tm.history_replay([("2026-12-10", bars_thin)], rule, 71)["triggered"], 0)

        # Bar gapping and staying below SL limit leaves stop unfilled until flatten (realizes -5R, not -1R)
        bars_gap = [{"o": 100.0, "h": 101.0, "l": 99.0, "c": 100.0, "v": 1000} for _ in range(75)]
        bars_gap[3] = {"o": 100.5, "h": 110.5, "l": 100.0, "c": 110.0, "v": 2000}  # entry=110, or_mid stop=100, risk=10
        for j in range(4, 72):
            bars_gap[j] = {"o": 60.0, "h": 62.0, "l": 58.0, "c": 60.0, "v": 1000}  # well below SL limit 99.90
        h_gap = tm.history_replay([("2026-12-10", bars_gap)], rule, 71)
        self.assertEqual((h_gap["triggered"], h_gap["stop"], h_gap["stop_unfilled"]), (1, 1, 1))
        self.assertEqual(h_gap["trades"][0]["R"], -5.0)

        # Simulate also prices unfilled gap past SL limit at flatten close (-5R) instead of -1R
        pool = [[(1.0, 1.0, 1.0, 1.0)] for _ in range(75)]
        pool[4] = [(0.5, 0.52, 0.48, 0.5)]  # 1000 -> 500, well below stop 990 / SL limit 989, then flat at 500
        mc_gap = tm.simulate(pool, 1000.0, 990.0, 1010.0, 3, 10, replays=50, seed=1, window=0)
        self.assertEqual(mc_gap["p_stop"], 1.0)
        self.assertEqual(mc_gap["p_stop_unfilled"], 1.0)
        self.assertLess(mc_gap["avg_R"], -40.0)

    def test_network_429_retry_and_query1_fallback(self):
        saved = (tm._get, tm._sleep)
        try:
            calls, sleeps = [], []
            codes = [429, 429, 200]

            def fake(url, timeout=20):
                calls.append(url.split("/")[2])
                c = codes.pop(0)
                if c != 200:
                    raise urllib.error.HTTPError(url, c, "rate", {}, io.BytesIO(b""))
                return '{"chart":{"result":[]}}'

            tm._get = fake
            tm._sleep = sleeps.append
            self.assertIn("chart", tm.fetch_chart("RELIANCE"))
            self.assertEqual(calls, ["query2.finance.yahoo.com", "query2.finance.yahoo.com", "query1.finance.yahoo.com"])
            self.assertEqual(sleeps, [tm.BACKOFF, tm.PAUSE])
        finally:
            tm._get, tm._sleep = saved

    def test_cli_run_from_gz_fixture_and_chart(self):
        with tempfile.TemporaryDirectory() as d:
            pf = os.path.join(d, "plan.json")
            out_f = os.path.join(d, "tm.json")
            with open(pf, "w", encoding="utf-8") as fh:
                json.dump(PLAN, fh)
            rc, out, err = run(["run", "--plan", pf, "--offline", TM_FIX, "--now", "2026-12-11 10:35",
                                "--until", "15:15", "--replays", "500", "--write", out_f])
            self.assertEqual(rc, 0, err)
            self.assertIn("Wrote", out)
            rc2, chart_out, err2 = run(["chart", "--from", out_f])
            self.assertEqual(rc2, 0, err2)
            self.assertIn("* median", chart_out)
            self.assertIn("NSE RELIANCE", chart_out)

    def test_defaults_until_to_plan_flat_by_preserves_atr_rule_and_fills_opening_target_gap(self):
        # 1. Omitting --until honors plan["flat_by"] ("15:15") instead of simulating through 15:30 IST
        p = tm.normalize_plan(PLAN)
        doc_fb = tm.time_machine(TEXT, p, NOW_UTC, replays=200, seed=19)
        self.assertEqual(doc_fb["mc"]["until"], "15:15")

        # 2. stop_rule="atr" stays "atr" in plan output and runs dynamic ATR(14) stop in history_replay
        p_atr = tm.normalize_plan(dict(PLAN, stop_rule="atr", stop_param=1.5))
        doc_atr = tm.time_machine(TEXT, p_atr, NOW_UTC, replays=200, seed=19)
        self.assertEqual(doc_atr["plan"]["stop_rule"], "atr")
        self.assertEqual(doc_atr["history"]["rule"]["stop_rule"], "atr")
        self.assertIn("ATR(14)", "\n".join(tm.report(doc_atr)))

        # 3. Bar opening at/above target (op >= target) fills resting SELL LIMIT target before intrabar pullback
        oc, ex_px, _, _ = tm._eval_bar_step(1300.0, 1302.0, 1275.0, 1280.0,
                                            1278.0, 1276.7, 1293.0, True, None, None, False, False)
        self.assertEqual((oc, ex_px), ("target", 1300.0))


replay = load("trader-timemachine", "replay")


def _make_replay_fixture_dir(base_dir):
    """Build a 100% offline 5-day + 22-prior-session synthetic fixture folder (5m, daily, pulse)."""
    days = []
    d = datetime.date(2026, 12, 11)
    while len(days) < 27:
        if d.weekday() < 5 and d.isoformat() not in replay.NSE_HOLIDAYS:
            days.append(d)
        d -= datetime.timedelta(days=1)
    days.sort()
    replay_days = days[-5:]  # Mon..Fri: 2026-12-07 .. 2026-12-11

    # 5m chart for RELIANCE:
    # - Prior 22 days: steady random walk (gives >=20 full sessions for timemachine)
    # - Day 0 (Mon): ORB breakout at 09:35, intrabar wick below stop at 09:45 while closing above stop
    # - Day 1 (Tue): ORB breakout at 09:35, rallies to hit 2R target cleanly at 10:00
    # - Day 2 (Wed): ORB breakout at 09:35, drifts sideways until 15:15 flat_by exit
    # - Day 3 (Thu): no ORB breakout
    # - Day 4 (Fri): ORB breakout at 09:35, clean close below stop at 09:50 (verifies multi-day dated stop rings!)
    rng = random.Random(7)
    stamps, o, h, l, c, v = [], [], [], [], [], []
    px = 1280.0
    for di, day in enumerate(days):
        is_replay = day in replay_days
        r_idx = replay_days.index(day) if is_replay else -1
        for slot in range(75):
            local = datetime.datetime.combine(day, datetime.time(9, 15)) + datetime.timedelta(minutes=5 * slot)
            ts = replay.ts_of(replay.ist_to_utc(local))
            stamps.append(ts)
            if not is_replay:
                step = rng.uniform(-0.0025, 0.0028)
                op = round(px, 2)
                cl = round(px * (1 + step), 2)
                hi = round(max(op, cl) * 1.0015, 2)
                lo = round(min(op, cl) * 0.9985, 2)
                px = cl
            else:
                # Opening range bars 0, 1, 2: [1270..1280], mid = 1275
                if slot in (0, 1, 2):
                    op, hi, lo, cl = 1274.0, 1280.0, 1270.0, 1276.0
                elif r_idx == 0:  # Mon: trigger @ 1285 (bar 3, closes 09:35), stop=1275, target=1305
                    if slot == 3:
                        op, hi, lo, cl = 1277.0, 1286.0, 1276.0, 1285.0
                    elif slot == 5:  # 09:40-09:45: wick below 1275 stop, close above stop -> missed by close-only alerts!
                        op, hi, lo, cl = 1284.0, 1285.0, 1273.5, 1282.0
                    else:
                        op, hi, lo, cl = 1283.0, 1286.0, 1281.0, 1284.0
                elif r_idx == 1:  # Tue: trigger @ 1285, target 1305 hit at slot 8
                    if slot == 3:
                        op, hi, lo, cl = 1277.0, 1286.0, 1276.0, 1285.0
                    elif slot >= 8:
                        op, hi, lo, cl = 1304.0, 1309.0, 1303.0, 1308.0
                    else:
                        op, hi, lo, cl = 1286.0, 1295.0, 1284.0, 1292.0
                elif r_idx == 2:  # Wed: trigger @ 1285, stays in [1279..1295] through 15:15 flat_by
                    if slot == 3:
                        op, hi, lo, cl = 1277.0, 1286.0, 1276.0, 1285.0
                    else:
                        op, hi, lo, cl = 1286.0, 1290.0, 1282.0, 1287.0
                elif r_idx == 3:  # Thu: stays below OR high 1280 all day
                    op, hi, lo, cl = 1275.0, 1278.0, 1272.0, 1274.0
                else:  # Fri: trigger @ 1285, clean close below stop 1275 at slot 6
                    if slot == 3:
                        op, hi, lo, cl = 1277.0, 1286.0, 1276.0, 1285.0
                    elif slot >= 6:
                        op, hi, lo, cl = 1276.0, 1277.0, 1271.0, 1272.0
                    else:
                        op, hi, lo, cl = 1283.0, 1284.0, 1279.0, 1280.0
            o.append(op); h.append(hi); l.append(lo); c.append(cl); v.append(50000)

    doc_5m = {
        "chart": {
            "result": [{
                "meta": {"currency": "INR", "symbol": "RELIANCE.NS", "dataGranularity": "5m",
                         "regularMarketPrice": c[-1], "regularMarketTime": stamps[-1] + 300,
                         "previousClose": 1275.0},
                "timestamp": stamps,
                "indicators": {"quote": [{"open": o, "high": h, "low": l, "close": c, "volume": v}]},
            }],
            "error": None,
        }
    }
    os.makedirs(os.path.join(base_dir, "5m"), exist_ok=True)
    os.makedirs(os.path.join(base_dir, "daily"), exist_ok=True)
    os.makedirs(os.path.join(base_dir, "pulse"), exist_ok=True)
    replay._write_json(os.path.join(base_dir, "5m", "RELIANCE.json.gz"), doc_5m, compress=True)

    # Daily chart (40 trading days) with a 20d breakout setup
    ddays = []
    dd = datetime.date(2026, 12, 11)
    while len(ddays) < 40:
        if dd.weekday() < 5 and dd.isoformat() not in replay.NSE_HOLIDAYS:
            ddays.append(dd)
        dd -= datetime.timedelta(days=1)
    ddays.sort()
    d_stamps, d_c, d_v = [], [], []
    for i, day in enumerate(ddays):
        d_stamps.append(replay.ts_of(replay.ist_to_utc(datetime.datetime.combine(day, datetime.time(9, 15)))))
        d_c.append(round(1200.0 + i * 2.5, 2))
        d_v.append(1200000)
    doc_daily = {
        "chart": {
            "result": [{
                "meta": {"currency": "INR", "symbol": "RELIANCE.NS", "dataGranularity": "1d",
                         "regularMarketPrice": d_c[-1], "regularMarketVolume": 1200000,
                         "regularMarketTime": d_stamps[-1], "chartPreviousClose": 1195.0},
                "timestamp": d_stamps,
                "indicators": {"quote": [{"open": d_c, "high": d_c, "low": d_c, "close": d_c, "volume": d_v}]},
            }],
            "error": None,
        }
    }
    replay._write_json(os.path.join(base_dir, "daily", "RELIANCE.json.gz"), doc_daily, compress=True)

    # Pulse charts
    for psym, base_px in (("^NSEI", 24500.0), ("^NSEBANK", 52000.0), ("^INDIAVIX", 14.5)):
        p_c = [round(base_px + (i % 5) * 0.5, 2) for i in range(len(d_stamps))]
        doc_p = {
            "chart": {
                "result": [{
                    "meta": {"currency": "INR", "symbol": psym, "dataGranularity": "1d",
                             "regularMarketPrice": p_c[-1], "regularMarketTime": d_stamps[-1],
                             "chartPreviousClose": base_px},
                    "timestamp": d_stamps,
                    "indicators": {"quote": [{"open": p_c, "high": p_c, "low": p_c, "close": p_c, "volume": [0] * len(p_c)}]},
                }],
                "error": None,
            }
        }
        replay._write_json(os.path.join(base_dir, "pulse", "%s.json.gz" % replay.safe_fname(psym)), doc_p, compress=True)
    return [d.isoformat() for d in replay_days]


def run_replay_cli(argv):
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = replay.main(argv)
    return code, out.getvalue(), err.getvalue()


class HistoricalReplaySimulator(unittest.TestCase):
    def test_fetch_offline_bundle_and_zero_lookahead_guard(self):
        with tempfile.TemporaryDirectory() as d:
            raw_dir = os.path.join(d, "raw")
            bdir = os.path.join(d, "bundle")
            expected_days = _make_replay_fixture_dir(raw_dir)
            rc, out, err = run_replay_cli([
                "fetch", "--symbols", "RELIANCE", "--offline", raw_dir,
                "--days", "5", "--now", "2026-12-11 16:00", "--out", bdir, "--json",
            ])
            self.assertEqual(rc, 0, err)
            manifest = json.loads(out)
            self.assertEqual(manifest["sessions"], expected_days)
            self.assertEqual(manifest["symbols"], ["RELIANCE"])
            self.assertEqual(len(manifest["pulse_symbols"]), 3)

            feed = replay.SnapshotFeed(bdir)
            t_utc = replay.parse_now("2026-12-07 09:35")
            fdir = os.path.join(d, "feed")
            snap = feed.materialize_tick(t_utc, fdir, interval="5m")
            self.assertEqual(feed.verify_no_lookahead(snap["written"], t_utc), [])

            # Inject a future bar timestamp and confirm look-ahead guard catches it
            p_intra = os.path.join(snap["intraday_dir"], "RELIANCE.json")
            doc = replay._read_json_maybe_gz(p_intra)
            doc["chart"]["result"][0]["timestamp"].append(replay.ts_of(t_utc) + 600)
            replay._write_json(p_intra, doc)
            violations = feed.verify_no_lookahead([(p_intra, "5m")], t_utc)
            self.assertTrue(violations)
            self.assertIn("bar end", violations[0])

    def test_refuses_live_config_paper_false(self):
        with tempfile.TemporaryDirectory() as d:
            raw_dir = os.path.join(d, "raw")
            bdir = os.path.join(d, "bundle")
            rdir = os.path.join(d, "run")
            _make_replay_fixture_dir(raw_dir)
            replay.build_bundle(["RELIANCE"], bdir, days=5, offline_dir=raw_dir,
                                now_utc=replay.parse_now("2026-12-11 16:00"))
            live_cfg = os.path.join(d, "live.json")
            with open(live_cfg, "w", encoding="utf-8") as fh:
                json.dump({"budget": 100000, "paper": False}, fh)
            rc, _, err = run_replay_cli(["run", "--bundle", bdir, "--out", rdir, "--config", live_cfg])
            self.assertEqual(rc, 2)
            self.assertIn("paper", err.lower())

    def test_five_day_auto_replay_surfaces_issues_and_reconciles_eod(self):
        with tempfile.TemporaryDirectory() as d:
            raw_dir = os.path.join(d, "raw")
            bdir = os.path.join(d, "bundle")
            rdir = os.path.join(d, "run")
            _make_replay_fixture_dir(raw_dir)
            replay.build_bundle(["RELIANCE"], bdir, days=5, offline_dir=raw_dir,
                                now_utc=replay.parse_now("2026-12-11 16:00"))

            summary = replay.run_replay(
                bundle_dir=bdir, run_dir=rdir, speed=0.0, mode="auto",
                target_rule="2R", tm_replays=200, quiet=True,
            )
            self.assertEqual(summary["metrics"]["sessions_replayed"], 5)
            self.assertEqual(summary["metrics"]["trades_entered"], 4)
            self.assertEqual(summary["metrics"]["trades_exited"], 4)
            self.assertEqual(summary["issue_counts"]["CRITICAL"], 0)
            self.assertGreater(summary["metrics"]["daily_hits"], 0)

            # Verify all three exit reasons occurred across the 4 traded days
            reasons = summary["metrics"]["exits_by_reason"]
            self.assertEqual(reasons["stop"], 2)     # Mon (intrabar wick) + Fri (clean close stop)
            self.assertEqual(reasons["target"], 1)   # Tue (2R target hit)
            self.assertEqual(reasons["flat_by"], 1)  # Wed (15:15 flat_by)

            # Verify zero open MIS positions at EOD on every day
            for ds in summary["metrics"]["day_summaries"]:
                self.assertEqual(ds["open_positions"], {})

            # Verify Monday's close-only alert miss was flagged as HIGH / execution
            issues_doc = replay._read_json_maybe_gz(os.path.join(rdir, "issues.json"))
            titles = [it["title"] for it in issues_doc["issues"]]
            self.assertTrue(any("Intrabar stop breach missed" in t for t in titles), titles)

            # Verify report CLI filters by --min-severity
            rc_rep, rep_out, err_rep = run_replay_cli(["report", "--run", rdir, "--min-severity", "HIGH"])
            self.assertEqual(rc_rep, 0, err_rep)
            self.assertIn("1-Week Historical Replay Report", rep_out)
            self.assertIn("Intrabar stop breach missed", rep_out)
            self.assertTrue(os.path.isfile(os.path.join(rdir, "events.jsonl")))
            self.assertTrue(os.path.isfile(os.path.join(rdir, "report.md")))

    def test_configurable_speed_pacing_and_interactive_mode(self):
        with tempfile.TemporaryDirectory() as d:
            raw_dir = os.path.join(d, "raw")
            bdir = os.path.join(d, "bundle")
            rdir = os.path.join(d, "run")
            expected_days = _make_replay_fixture_dir(raw_dir)
            replay.build_bundle(["RELIANCE"], bdir, days=5, offline_dir=raw_dir,
                                now_utc=replay.parse_now("2026-12-11 16:00"))

            sleeps = []
            # Scripted interactive responses: Mon trigger -> decline ("n"), Tue trigger -> approve ("y"),
            # Tue exit -> switch to auto ("c") so the session finishes automatically.
            answers = iter(["n", "y", "c"])
            summary = replay.run_replay(
                bundle_dir=bdir, run_dir=rdir, dates=expected_days[:2], speed=60.0, mode="interactive",
                target_rule="2R", skip_timemachine=True, quiet=True,
                input_fn=lambda _p: next(answers, "y"),
                sleep_fn=sleeps.append,
            )
            # 2 days * 75 5m ticks = 150 sleeps of 300/60 = 5.0 seconds each
            self.assertEqual(len(sleeps), 150)
            self.assertTrue(all(abs(s - 5.0) < 1e-9 for s in sleeps))
            # Mon declined, Tue entered & exited at target
            self.assertEqual(summary["metrics"]["trades_entered"], 1)
            self.assertEqual(summary["metrics"]["trades_exited"], 1)
            self.assertEqual(summary["metrics"]["exits_by_reason"]["target"], 1)

    def test_stale_trigger_rejected_and_strategy_filters_gate_entries(self):
        with tempfile.TemporaryDirectory() as d:
            raw_dir = os.path.join(d, "raw")
            bdir = os.path.join(d, "bundle")
            expected_days = _make_replay_fixture_dir(raw_dir)
            # Add a second symbol TCS that ALSO breaks out at 09:35 on Mon (so while RELIANCE is open
            # 09:35..09:45, TCS's 09:35 trigger becomes stale by 09:50 and MUST NOT be chased!)
            rel_doc = replay._read_json_maybe_gz(os.path.join(raw_dir, "5m", "RELIANCE.json.gz"))
            tcs_doc = json.loads(json.dumps(rel_doc))
            tcs_doc["chart"]["result"][0]["meta"]["symbol"] = "TCS.NS"
            replay._write_json(os.path.join(raw_dir, "5m", "TCS.json.gz"), tcs_doc, compress=True)
            replay.build_bundle(["RELIANCE", "TCS"], bdir, days=5, offline_dir=raw_dir,
                                now_utc=replay.parse_now("2026-12-11 16:00"))

            # 1. Stale trigger rejection: on Mon, RELIANCE enters at 09:35 and stops out at 09:45;
            #    TCS's 09:35 breakout is 15 min stale at 09:50 and must be skipped as stale_trigger.
            r1 = os.path.join(d, "run_stale")
            s1 = replay.run_replay(
                bundle_dir=bdir, run_dir=r1, dates=[expected_days[0]], speed=0.0, mode="auto",
                target_rule="2R", skip_timemachine=True, quiet=True,
            )
            self.assertEqual(s1["metrics"]["trades_entered"], 1)
            self.assertGreaterEqual(s1["metrics"]["filtered_out"].get("stale_trigger", 0), 1)

            # 2. min_stop_pct filter: RELIANCE stop is (1285-1275)/1285 = 0.78%; setting min_stop_pct=1.0 skips it
            r2 = os.path.join(d, "run_stop")
            s2 = replay.run_replay(
                bundle_dir=bdir, run_dir=r2, dates=[expected_days[1]], speed=0.0, mode="auto",
                target_rule="2R", min_stop_pct=1.0, skip_timemachine=True, quiet=True,
            )
            self.assertEqual(s2["metrics"]["trades_entered"], 0)
            self.assertGreaterEqual(s2["metrics"]["filtered_out"].get("narrow_stop", 0), 1)

            # 3. max_vix filter: fixture India VIX is ~14.5+; setting max_vix=12.0 pauses entries all day
            r3 = os.path.join(d, "run_vix")
            s3 = replay.run_replay(
                bundle_dir=bdir, run_dir=r3, dates=[expected_days[1]], speed=0.0, mode="auto",
                target_rule="2R", max_vix=12.0, skip_timemachine=True, quiet=True,
            )
            self.assertEqual(s3["metrics"]["trades_entered"], 0)
            self.assertEqual(s3["metrics"]["filtered_out"].get("pulse_vix"), 1)

    def test_rank_by_turnover_nifty_green_gate_and_breakeven_ratchet(self):
        with tempfile.TemporaryDirectory() as d:
            raw_dir = os.path.join(d, "raw")
            bdir = os.path.join(d, "bundle")
            expected_days = _make_replay_fixture_dir(raw_dir)

            # Add ZOMATO (alphabetically AFTER RELIANCE) with 10x volume on Day 1 (Tue) and
            # a Day 4 (Fri) path that hits +1.2R on slot 5 then reverses below entry on slot 6.
            rel_doc = replay._read_json_maybe_gz(os.path.join(raw_dir, "5m", "RELIANCE.json.gz"))
            zom_doc = json.loads(json.dumps(rel_doc))
            zom_doc["chart"]["result"][0]["meta"]["symbol"] = "ZOMATO.NS"
            q = zom_doc["chart"]["result"][0]["indicators"]["quote"][0]
            q["volume"] = [500000 for _ in q["volume"]]  # 10x RELIANCE volume
            # On Day 4 (last 75 bars), slot 5 reaches 1297 (+1.2R above 1285 with 1275 stop),
            # slot 6 opens at 1292 and closes at 1282 (below breakeven 1285, above initial stop 1275)
            base_idx = len(q["close"]) - 75
            q["open"][base_idx + 5] = 1286.0
            q["high"][base_idx + 5] = 1297.0
            q["low"][base_idx + 5] = 1285.0
            q["close"][base_idx + 5] = 1295.0
            q["open"][base_idx + 6] = 1292.0
            q["high"][base_idx + 6] = 1293.0
            q["low"][base_idx + 6] = 1281.0
            q["close"][base_idx + 6] = 1282.0
            replay._write_json(os.path.join(raw_dir, "5m", "ZOMATO.json.gz"), zom_doc, compress=True)

            # Intraday 5m ^NSEI pulse: Tue green (+0.4%), Fri red (-0.5%)
            nsei_stamps = list(rel_doc["chart"]["result"][0]["timestamp"])
            nsei_o, nsei_h, nsei_l, nsei_c = [], [], [], []
            for ts in nsei_stamps:
                day_iso = replay.to_ist(replay.utc_of(ts)).date().isoformat()
                if day_iso == expected_days[4]:  # Fri: red below 09:15 open
                    nsei_o.append(24600.0); nsei_h.append(24610.0); nsei_l.append(24450.0); nsei_c.append(24480.0)
                else:  # green above 09:15 open
                    nsei_o.append(24500.0); nsei_h.append(24620.0); nsei_l.append(24490.0); nsei_c.append(24600.0)
            nsei_5m = {
                "chart": {
                    "result": [{
                        "meta": {"currency": "INR", "symbol": "^NSEI", "dataGranularity": "5m",
                                 "regularMarketPrice": nsei_c[-1], "regularMarketTime": nsei_stamps[-1] + 300,
                                 "previousClose": 24500.0},
                        "timestamp": nsei_stamps,
                        "indicators": {"quote": [{"open": nsei_o, "high": nsei_h, "low": nsei_l,
                                                  "close": nsei_c, "volume": [0] * len(nsei_stamps)}]},
                    }],
                    "error": None,
                }
            }
            replay._write_json(os.path.join(raw_dir, "pulse", "IDX_NSEI.json.gz"), nsei_5m, compress=True)
            replay.build_bundle(["RELIANCE", "ZOMATO"], bdir, days=5, offline_dir=raw_dir,
                                now_utc=replay.parse_now("2026-12-11 16:00"))

            # 1. rank_by="turnover" picks ZOMATO over RELIANCE on Tue despite alphabetical order
            r1 = os.path.join(d, "run_rank")
            s1 = replay.run_replay(
                bundle_dir=bdir, run_dir=r1, dates=[expected_days[1]], speed=0.0, mode="auto",
                target_rule="2R", max_trades_per_day=1, rank_by="turnover",
                require_nifty_green=True, skip_timemachine=True, quiet=True,
            )
            self.assertEqual(s1["metrics"]["trades_entered"], 1)
            self.assertEqual(s1["metrics"]["trades"][0]["symbol"], "ZOMATO")

            # 2. require_nifty_green blocks all entries on red Fri
            r2 = os.path.join(d, "run_red")
            s2 = replay.run_replay(
                bundle_dir=bdir, run_dir=r2, dates=[expected_days[4]], speed=0.0, mode="auto",
                target_rule="2R", require_nifty_green=True, skip_timemachine=True, quiet=True,
            )
            self.assertEqual(s2["metrics"]["trades_entered"], 0)
            self.assertGreater(s2["metrics"]["filtered_out"].get("nifty_red", 0), 0)

            # 3. breakeven_at=1.0 on Fri (without nifty gate): ZOMATO hits +1.2R on slot 5, ratchets stop to 1285,
            #    then exits at breakeven (0R) on slot 6 instead of -1R stop!
            r3 = os.path.join(d, "run_be")
            s3 = replay.run_replay(
                bundle_dir=bdir, run_dir=r3, dates=[expected_days[4]], speed=0.0, mode="auto",
                target_rule="2R", max_trades_per_day=1, rank_by="turnover",
                breakeven_at=1.0, skip_timemachine=True, quiet=True,
            )
            self.assertEqual(s3["metrics"]["trades_entered"], 1)
            self.assertEqual(s3["metrics"]["exits_by_reason"]["breakeven"], 1)
            self.assertEqual(s3["metrics"]["trades"][0]["exit_reason"], "breakeven")
            self.assertGreaterEqual(s3["metrics"]["trades"][0]["gross_pnl_inr"], -1e-6)
            # Breakeven stop synced to alerts.json so alerts.py rings on close <= 1285 without false HIGH issue
            self.assertEqual(s3["issue_counts"].get("HIGH", 0), 0)
            adoc = replay._read_json_safe(os.path.join(r3, "trader", "alerts.json"), {})
            stop_rules = [r for r in (adoc.get("rules") or []) if r.get("id") == "zomato-plan-stop"]
            self.assertEqual(len(stop_rules), 1)
            self.assertAlmostEqual(stop_rules[0]["price"], s3["metrics"]["trades"][0]["entry_price"], places=2)

    def test_max_trades_per_day_zero_blocks_all_entries(self):
        with tempfile.TemporaryDirectory() as d:
            raw_dir = os.path.join(d, "raw")
            bdir = os.path.join(d, "bundle")
            _make_replay_fixture_dir(raw_dir)
            replay.build_bundle(["RELIANCE"], bdir, days=5, offline_dir=raw_dir,
                                now_utc=replay.parse_now("2026-12-11 16:00"))
            summary = replay.run_replay(
                bundle_dir=bdir, run_dir=os.path.join(d, "run"), speed=0.0, mode="auto",
                target_rule="2R", skip_timemachine=True, quiet=True, max_trades_per_day=0,
            )
            self.assertEqual(summary["metrics"]["sessions_replayed"], 5)
            self.assertEqual(summary["metrics"]["trades_entered"], 0)


im = load("trader-timemachine", "index_momentum")


class IndexMomentumSleeveA(unittest.TestCase):
    def _make_sessions(self, n_prior=16):
        """Build n_prior calm sessions (0.3% intraday move) + 1 strong UP trend day + 1 strong DOWN trend day."""
        days = []
        d = datetime.date(2026, 10, 1)
        while len(days) < n_prior + 2:
            if d.weekday() < 5:
                days.append(d)
            d += datetime.timedelta(days=1)
        raw = []
        for di, day in enumerate(days):
            for slot in range(75):
                ist = datetime.datetime.combine(day, datetime.time(9, 15)) + datetime.timedelta(minutes=5 * slot)
                if di < n_prior:
                    # Calm noise: +-0.25% drift
                    px = 260.0 * (1.0 + 0.0025 * (slot / 74.0) * (1 if di % 2 == 0 else -1))
                elif di == n_prior:
                    # Strong UP trend day (+2.5% above open, breaks Noise Area cleanly)
                    px = 260.0 * (1.0 + 0.025 * (slot / 74.0))
                else:
                    # Strong DOWN trend day (-2.5% below open, triggers SHORT cleanly)
                    px = 266.0 * (1.0 - 0.025 * (slot / 74.0))
                raw.append((ist, round(px, 2), round(px * 1.0005, 2), round(px * 0.9995, 2), round(px, 2), 100000))
        return im._group_into_sessions(raw)

    def test_causal_noise_area_long_short_and_charges(self):
        sessions = self._make_sessions(16)
        self.assertEqual(len(sessions), 18)
        # Verify causal sigma excludes future sessions
        sig14 = im.compute_causal_sigma(sessions[:14])
        self.assertLess(sig14[30], 0.005)  # calm prior days only

        res = im.run_backtest(
            sessions, symbol="NIFTYBEES", capital=1000000.0, lookback=14, vm=1.0,
            checkpoint_min=15, use_vwap=True, long_only=False, target_vol=0.02,
            max_leverage=2.0, instrument="mis", slippage_bps=2.0, flat_by="15:15",
        )
        self.assertEqual(res["sessions_tested"], 4)
        self.assertGreaterEqual(res["long_trades"], 1)
        self.assertGreaterEqual(res["short_trades"], 1)
        self.assertGreater(res["net_pnl_inr"], 0.0)
        self.assertGreater(res["real_volume_vwap_days"], 0)

        # Futures charges on INR 10L notional must be strictly cheaper than equity MIS
        ch_mis = im.indian_round_trip_charges(250.0, 255.0, 4000, side="LONG", instrument="mis")
        ch_fut = im.indian_round_trip_charges(250.0, 255.0, 4000, side="LONG", instrument="futures")
        self.assertLess(ch_fut["total"], ch_mis["total"])
        self.assertEqual(ch_mis["brokerage"], 40.0)
        self.assertEqual(ch_fut["brokerage"], 40.0)

    def test_csv_loader_and_cli_sweep(self):
        sessions = self._make_sessions(16)
        with tempfile.TemporaryDirectory() as d:
            csv_p = os.path.join(d, "nifty_5m.csv")
            with open(csv_p, "w", encoding="utf-8") as fh:
                fh.write("timestamp,open,high,low,close,volume\n")
                for s in sessions:
                    for b in s["bars"]:
                        fh.write("%s,%.2f,%.2f,%.2f,%.2f,%d\n" % (
                            b["start"].strftime("%Y-%m-%d %H:%M:%S+05:30"),
                            b["o"], b["h"], b["l"], b["c"], b["v"]))
            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                rc = im.main(["sweep", "--csv", csv_p, "--symbol", "NIFTY", "--capital", "1000000"])
            self.assertEqual(rc, 0, err.getvalue())
            self.assertIn("Sleeve A Robustness Sweep", out.getvalue())
            self.assertIn("FUT 3x", out.getvalue())

    def test_causal_vwap_twap_fallback_when_early_bars_have_zero_volume(self):
        sessions = self._make_sessions(16)
        # Zero out early volume on the UP trend day, keeping volume only on late slots (50+)
        up_sess = sessions[16]
        for k, b in enumerate(up_sess["bars"]):
            if k < 50:
                b["v"] = 0
        res = im.run_backtest(
            sessions, symbol="NIFTYBEES", capital=1000000.0, lookback=14, vm=1.0,
            checkpoint_min=15, use_vwap=True, long_only=True, target_vol=0.02,
            max_leverage=2.0, instrument="mis", slippage_bps=2.0, flat_by="15:15",
        )
        # Must still trigger LONG early via causal TWAP fallback (before slot 50 volume arrives)
        up_trades = [t for t in res["trades"] if t["date"] == up_sess["date"]]
        self.assertGreaterEqual(len(up_trades), 1)
        self.assertLess(up_trades[0]["entered_at"], "13:00")


sip = load("trader-timemachine", "stocks_in_play")


class StocksInPlaySleeveB(unittest.TestCase):
    def _make_universe(self, n_prior=15):
        days = []
        d = datetime.date(2026, 10, 1)
        while len(days) < n_prior + 2:
            if d.weekday() < 5:
                days.append(d)
            d += datetime.timedelta(days=1)

        def build_stock(sym, mode):
            raw = []
            for di, day in enumerate(days):
                for slot in range(75):
                    ist = datetime.datetime.combine(day, datetime.time(9, 15)) + datetime.timedelta(minutes=5 * slot)
                    if di < n_prior:
                        # Volatile prior days (~2% daily TR) with normal bar0 vol = 20,000
                        drift = 0.012 if slot > 35 else -0.012
                        px = 500.0 * (1.0 + drift * (1 if di % 2 == 0 else -1))
                        vol = 20000
                    elif di == n_prior:
                        if mode == "up_catalyst":
                            # 4x RVOL green bar0, breaks high and trends +5% to EOD
                            if slot == 0:
                                raw.append((ist, 500.0, 505.0, 499.0, 504.0, 80000))
                                continue
                            px = 504.0 + 25.0 * (slot / 74.0)
                            vol = 30000
                        elif mode == "down_catalyst":
                            # 3x RVOL red bar0, breaks low and trends -5% to EOD
                            if slot == 0:
                                raw.append((ist, 500.0, 501.0, 495.0, 496.0, 60000))
                                continue
                            px = 496.0 - 25.0 * (slot / 74.0)
                            vol = 30000
                        else:
                            # Quiet stock: RVOL = 0.8x -> must be filtered out
                            px = 500.0
                            vol = 16000 if slot == 0 else 15000
                    else:
                        px = 500.0
                        vol = 15000
                    raw.append((ist, round(px, 2), round(px * 1.002, 2), round(px * 0.998, 2), round(px, 2), vol))
            return {s["date"]: s for s in sip._group_sessions(raw)}

        return {
            "BULL": build_stock("BULL", "up_catalyst"),
            "BEAR": build_stock("BEAR", "down_catalyst"),
            "QUIET": build_stock("QUIET", "quiet"),
        }

    def test_causal_rvol_long_short_5m_orb_and_combine(self):
        univ = self._make_universe(15)
        res = sip.run_backtest(
            univ, capital=1000000.0, lookback=14, min_price=100.0, min_adv=100000,
            min_atr_pct=1.0, min_rvol=2.0, max_positions=5, risk_pct=0.005,
            max_leverage=3.0, stop_mode="atr", stop_atr_frac=0.15, entry_mode="breakout",
            slippage_bps=3.0,
        )
        # QUIET (RVOL 0.8x) skipped; BULL (LONG) & BEAR (SHORT) both triggered & won big
        syms = sorted(t["symbol"] for t in res["trades"])
        self.assertEqual(syms, ["BEAR", "BULL"])
        self.assertEqual(res["long_trades"], 1)
        self.assertEqual(res["short_trades"], 1)
        self.assertGreater(res["long_net_inr"], 0.0)
        self.assertGreater(res["short_net_inr"], 0.0)
        self.assertGreater(res["best_trade_r"], 3.0)

        # Test Sleeve A + Sleeve B portfolio combiner
        fake_a = {
            "initial_capital_inr": 1000000.0,
            "days": [
                {"date": res["days"][0]["date"], "net_pnl_inr": 10000.0},
                {"date": res["days"][1]["date"], "net_pnl_inr": -4000.0},
                {"date": res["days"][2]["date"], "net_pnl_inr": 6000.0},
            ],
        }
        comb = sip.combine_sleeves(fake_a, res, weight_a=0.5, weight_b=0.5, capital=1000000.0)
        self.assertEqual(comb["sessions_overlapping"], 3)
        self.assertGreater(comb["net_pnl_inr"], 0.0)

    def test_combine_sleeves_avoids_double_compounding_and_actual_entry_sizing(self):
        # 1. Sleeve A doubles on day 1 (10L -> 20L, +100%) then earns +1% on day 2 (+20k on 20L).
        #    100% Sleeve A must compound to 20.2L (+1% on day 2), NOT 20.4L (+2% double-counted).
        doc_a = {
            "initial_capital_inr": 1000000.0,
            "days": [
                {"date": "2026-10-01", "net_pnl_inr": 1000000.0, "equity_inr": 2000000.0, "return_pct": 100.0},
                {"date": "2026-10-02", "net_pnl_inr": 20000.0, "equity_inr": 2020000.0, "return_pct": 1.0},
            ],
        }
        doc_b = {
            "initial_capital_inr": 1000000.0,
            "days": [
                {"date": "2026-10-01", "net_pnl_inr": 0.0, "equity_inr": 1000000.0, "return_pct": 0.0},
                {"date": "2026-10-02", "net_pnl_inr": 0.0, "equity_inr": 1000000.0, "return_pct": 0.0},
            ],
        }
        comb = sip.combine_sleeves(doc_a, doc_b, weight_a=1.0, weight_b=0.0, capital=1000000.0)
        self.assertAlmostEqual(comb["final_equity_inr"], 2020000.0, places=1)

        # 2. Actual fill-price / risk sizing under entry_mode="close" + stop_mode="or5":
        #    confirmation bar closes far above or_high -> qty must still respect risk_pct and max_leverage
        univ = self._make_universe(15)
        bull_dates = sorted(univ["BULL"].keys())
        cat_sess = univ["BULL"][bull_dates[15]]
        # bar0: open=500, high=505, low=499, close=504 (or5 range = 6)
        # bar1 closes at 529 -> true or5 risk = 529 - 499 = 30 (5x wider than or5 range!)
        cat_sess["bars"][1]["c"] = 529.0
        cat_sess["bars"][1]["h"] = 530.0
        res = sip.run_backtest(
            {"BULL": univ["BULL"]}, capital=1000000.0, lookback=14, min_price=100.0,
            min_adv=100000, min_atr_pct=1.0, min_rvol=2.0, max_positions=2, risk_pct=0.005,
            max_leverage=1.0, stop_mode="or5", entry_mode="close", slippage_bps=0.0,
        )
        self.assertEqual(len(res["trades"]), 1)
        tr = res["trades"][0]
        actual_risk = tr["qty"] * abs(tr["entry_px"] - tr["stop_px"])
        actual_notional = tr["qty"] * tr["entry_px"]
        self.assertLessEqual(actual_risk, 5000.0 + 1e-6)
        self.assertLessEqual(actual_notional, 500000.0 + 1e-6)

    def test_breakout_entries_wait_for_slot1_rvol_when_ranking_mixes_or_widths(self):
        univ = self._make_universe(15)
        kw = dict(capital=1000000.0, lookback=14, min_price=100.0, min_adv=100000,
                  min_atr_pct=1.0, min_rvol=1.4, max_positions=5, risk_pct=0.005,
                  max_leverage=3.0, stop_mode="atr", stop_atr_frac=0.15, entry_mode="breakout",
                  slippage_bps=0.0)
        # Alone, BULL (5m ORB) breaks out during slot 1 (09:20-09:25).
        alone = sip.run_backtest({"BULL": univ["BULL"], "QUIET": univ["QUIET"]}, **kw)
        self.assertEqual([t["entered_at"] for t in alone["trades"]], ["09:25"])
        # BEAR's slot-0 volume is missing, so its RVOL comes from slot 1 (known at 09:25).
        # Ranking BULL against BEAR uses that volume, so BULL may not fill before 09:25.
        for sess in univ["BEAR"].values():
            sess["bars"][0]["v"] = 0
        mixed = sip.run_backtest(univ, **kw)
        entered = {t["symbol"]: t["entered_at"] for t in mixed["trades"]}
        self.assertEqual(sorted(entered), ["BEAR", "BULL"])
        self.assertTrue(all(v >= "09:30" for v in entered.values()), entered)


val = load("trader-timemachine", "validate")


class Phase3WalkForwardAndData(unittest.TestCase):
    def test_import_csv_resamples_1m_date_time_columns_to_5m(self):
        with tempfile.TemporaryDirectory() as d:
            src = os.path.join(d, "kaggle_1m.csv")
            out_gz = os.path.join(d, "BANKNIFTY.csv.gz")
            with open(src, "w", encoding="utf-8") as fh:
                fh.write("Symbol,Date,Time,Open,High,Low,Close,Volume\n")
                # 5 one-minute bars from 09:15 to 09:19 -> one 5m bar 09:15 (O=100, H=108, L=99, C=106, V=5000)
                rows = [
                    ("BANKNIFTY", "11-12-2026", "09:15:00", 100, 102, 99, 101, 1000),
                    ("BANKNIFTY", "11-12-2026", "09:16:00", 101, 104, 100, 103, 1000),
                    ("BANKNIFTY", "11-12-2026", "09:17:00", 103, 108, 102, 107, 1000),
                    ("BANKNIFTY", "11-12-2026", "09:18:00", 107, 107, 104, 105, 1000),
                    ("BANKNIFTY", "11-12-2026", "09:19:00", 105, 106, 104, 106, 1000),
                    # Different symbol filtered out
                    ("NIFTY", "11-12-2026", "09:15:00", 24000, 24010, 23990, 24005, 9999),
                    # After-hours bar ignored
                    ("BANKNIFTY", "11-12-2026", "15:35:00", 200, 205, 195, 200, 1000),
                ]
                for r in rows:
                    fh.write("%s,%s,%s,%s,%s,%s,%s,%s\n" % r)
            info = val.import_csv_source(src, out_gz, symbol_filter="BANKNIFTY")
            self.assertTrue(info["resampled_from_sub5m"])
            self.assertEqual(info["bars_5m"], 1)
            self.assertEqual(info["sessions"], 1)
            with gzip.open(out_gz, "rt", encoding="utf-8") as fh:
                lines = fh.read().strip().splitlines()
            self.assertEqual(len(lines), 2)
            self.assertIn("2026-12-11 09:15:00+05:30,100.0000,108.0000,99.0000,106.0000,5000", lines[1])

    def test_kite_and_upstox_chunked_downloaders_and_env_guard(self):
        saved_open, saved_sleep = val._urlopen, val._sleep
        saved_env = {k: os.environ.get(k) for k in ("KITE_API_KEY", "KITE_ACCESS_TOKEN", "UPSTOX_ACCESS_TOKEN")}
        try:
            for k in saved_env:
                os.environ.pop(k, None)
            with tempfile.TemporaryDirectory() as d:
                with self.assertRaises(val.ValError):
                    val.download_kite_5m("BANKBEES", "2026-01-01", "2026-02-01", os.path.join(d, "k.csv.gz"))
                with self.assertRaises(val.ValError):
                    val.download_upstox_5m("NSE_EQ|INF204K01560", "2026-01-01", "2026-02-01", os.path.join(d, "u.csv.gz"))

                os.environ["KITE_API_KEY"] = "testkey"
                os.environ["KITE_ACCESS_TOKEN"] = "testtok"
                os.environ["UPSTOX_ACCESS_TOKEN"] = "upstoxtok"
                urls = []

                def fake_open(req, timeout=30):
                    urls.append(req.full_url)
                    if "/instruments/NSE" in req.full_url:
                        body = "instrument_token,tradingsymbol\n12345,BANKBEES\n"
                    elif "api.kite.trade" in req.full_url:
                        body = json.dumps({"data": {"candles": [
                            ["2026-01-05T09:15:00+0530", 520.0, 522.0, 519.0, 521.0, 10000]
                        ]}})
                    else:
                        body = json.dumps({"data": {"candles": [
                            ["2026-01-05T09:15:00+05:30", 520.0, 522.0, 519.0, 521.0, 10000, 0]
                        ]}})
                    return io.BytesIO(body.encode("utf-8"))

                val._urlopen = fake_open
                val._sleep = lambda _s: None
                rk = val.download_kite_5m("BANKBEES", "2026-01-01", "2026-04-15", os.path.join(d, "k.csv.gz"))
                self.assertEqual(rk["chunks"], 2)  # 105 days -> two 90-day chunks
                self.assertEqual(rk["bars_5m"], 1)

                ru = val.download_upstox_5m("NSE_EQ|INF204K01560", "2026-01-01", "2026-02-15", os.path.join(d, "u.csv.gz"))
                self.assertEqual(ru["chunks"], 2)  # 46 days -> two 28-day chunks
                self.assertEqual(ru["bars_5m"], 1)
        finally:
            val._urlopen, val._sleep = saved_open, saved_sleep
            for k, v in saved_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    def test_promotion_gates_and_walkforward_verdicts(self):
        # 1. PROMOTE: all gates green
        g_ok = val.evaluate_promotion_gates({
            "sessions_tested": 120, "trades_count": 90, "sharpe": 1.85,
            "profit_factor": 1.55, "max_drawdown_pct": 8.2,
            "half1_net_inr": 45000.0, "half2_net_inr": 52000.0,
        })
        self.assertEqual(g_ok["verdict"], "PROMOTE")

        # 2. HOLD: great performance, but sample size too small (<60 sessions)
        g_hold = val.evaluate_promotion_gates({
            "sessions_tested": 20, "trades_count": 18, "sharpe": 2.9,
            "profit_factor": 1.8, "max_drawdown_pct": 3.0,
            "half1_net_inr": 20000.0, "half2_net_inr": 25000.0,
        })
        self.assertEqual(g_hold["verdict"], "HOLD")

        # 3. REJECT: negative H2 or low Sharpe
        g_rej = val.evaluate_promotion_gates({
            "sessions_tested": 150, "trades_count": 100, "sharpe": 0.4,
            "profit_factor": 1.05, "max_drawdown_pct": 18.0,
            "half1_net_inr": 30000.0, "half2_net_inr": -15000.0,
        })
        self.assertEqual(g_rej["verdict"], "REJECT")

        # 4. End-to-end Sleeve A walkforward + merge-yahoo offline
        with tempfile.TemporaryDirectory() as d:
            # Copy RELIANCE fixture as BANKBEES.json.gz to exercise merge-yahoo & walkforward offline
            with open(TM_FIX, "rb") as src, open(os.path.join(d, "BANKBEES.json.gz"), "wb") as dst:
                dst.write(src.read())
            arch = os.path.join(d, "archive")
            rep = val.merge_yahoo_archive(["BANKBEES"], arch, offline_dir=d)
            self.assertEqual(len(rep), 1)
            self.assertGreaterEqual(rep[0]["sessions"], 20)
            # Re-merging same data adds 0 duplicate bars
            rep2 = val.merge_yahoo_archive(["BANKBEES"], arch, offline_dir=d)
            self.assertEqual(rep2[0]["added"], 0)

            out_wf = os.path.join(d, "wf")
            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                val.main(["walkforward", "--sleeve", "a", "--csv", rep[0]["path"],
                          "--capital", "1000000", "--folds", "3", "--out", out_wf])
            self.assertIn("Phase 3 Walk-Forward Validation Report", out.getvalue())
            self.assertTrue(os.path.isfile(os.path.join(out_wf, "walkforward.json")))
            self.assertTrue(os.path.isfile(os.path.join(out_wf, "walkforward.md")))

    def test_csv_date_order_headerless_symbol_time_col_and_cli_errors(self):
        with tempfile.TemporaryDirectory() as d:
            # 1. US MM/DD/YYYY file: 01/12/2026 + 01/15/2026 must both parse in January (never Dec 1)
            us_csv = os.path.join(d, "us_mdy.csv")
            with open(us_csv, "w", encoding="utf-8") as fh:
                fh.write("Date,Time,Open,High,Low,Close,Volume\n")
                fh.write("01/12/2026,09:15:00,100,101,99,100,1000\n")
                fh.write("01/15/2026,09:15:00,102,103,101,102,1000\n")
            bars_us = val.read_any_csv_bars(us_csv)
            dates_us = sorted({dt.date().isoformat() for dt in bars_us})
            self.assertEqual(dates_us, ["2026-01-12", "2026-01-15"])

            # 2. Headerless Amibroker file whose ticker contains "time" (NSE stock TIMETECHNO)
            ami_txt = os.path.join(d, "TIMETECHNO.txt")
            with open(ami_txt, "w", encoding="utf-8") as fh:
                fh.write("TIMETECHNO,20261211,09:15,400,405,399,404,2500\n")
            bars_ami = val.read_any_csv_bars(ami_txt, symbol_filter="TIMETECHNO")
            self.assertEqual(len(bars_ami), 1)

            # 3. Single-column TradingView-style epoch "time" CSV
            tv_csv = os.path.join(d, "tv.csv")
            # 2026-12-11 09:15:00 IST = 2026-12-11 03:45:00 UTC
            ts_0915 = int((datetime.datetime(2026, 12, 11, 3, 45) - datetime.datetime(1970, 1, 1)).total_seconds())
            with open(tv_csv, "w", encoding="utf-8") as fh:
                fh.write("time,open,high,low,close,volume\n")
                fh.write("%d,24000,24050,23990,24040,1200\n" % ts_0915)
            bars_tv = val.read_any_csv_bars(tv_csv)
            self.assertEqual(len(bars_tv), 1)
            self.assertEqual(list(bars_tv.keys())[0], datetime.datetime(2026, 12, 11, 9, 15))

            # 4. CLI main() returns exit code 2 cleanly on bad dates and sibling IMError
            out, err = io.StringIO(), io.StringIO()
            saved_tok = os.environ.get("UPSTOX_ACCESS_TOKEN")
            os.environ["UPSTOX_ACCESS_TOKEN"] = "dummy"
            try:
                with redirect_stdout(out), redirect_stderr(err):
                    rc_bad_dt = val.main([
                        "download-upstox", "--instrument-key", "NSE_EQ|TEST",
                        "--from", "not-a-date", "--to", "2026-01-01", "--out", os.path.join(d, "x.csv.gz"),
                    ])
                self.assertEqual(rc_bad_dt, 2)
                self.assertIn("YYYY-MM-DD", err.getvalue())
            finally:
                if saved_tok is None:
                    os.environ.pop("UPSTOX_ACCESS_TOKEN", None)
                else:
                    os.environ["UPSTOX_ACCESS_TOKEN"] = saved_tok

            empty_csv = os.path.join(d, "empty.csv")
            with open(empty_csv, "w", encoding="utf-8") as fh:
                fh.write("timestamp,open,high,low,close,volume\n")
            out2, err2 = io.StringIO(), io.StringIO()
            with redirect_stdout(out2), redirect_stderr(err2):
                rc_im = val.main(["walkforward", "--sleeve", "a", "--csv", empty_csv])
            self.assertEqual(rc_im, 2)
            self.assertIn("error:", err2.getvalue())

    def test_missing_sibling_module_reports_clean_error_only_when_needed(self):
        saved_dir, saved_mods = val.SKILL_DIR, dict(val._MODS)
        with tempfile.TemporaryDirectory() as d:
            src = os.path.join(d, "bars.csv")
            with open(src, "w", encoding="utf-8") as fh:
                fh.write("timestamp,open,high,low,close,volume\n2026-12-11 09:15:00,1,2,0.5,1.5,10\n")
            val.SKILL_DIR = d
            val._MODS.clear()
            try:
                err = io.StringIO()
                with redirect_stdout(io.StringIO()), redirect_stderr(err):
                    rc_wf = val.main(["walkforward", "--sleeve", "a", "--csv", src])
                self.assertEqual(rc_wf, 2)
                self.assertIn("error: missing module", err.getvalue())

                with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                    rc_imp = val.main(["import-csv", "--in", src, "--out", os.path.join(d, "o.csv.gz")])
                self.assertEqual(rc_imp, 0)
            finally:
                val.SKILL_DIR = saved_dir
                val._MODS.clear()
                val._MODS.update(saved_mods)


mc = load("trader-timemachine", "momentum_core")


class MomentumCoreCnc(unittest.TestCase):
    def _make_daily_universe(self, n_days=420):
        """Build 420 trading days: bull phase (0..320) then sharp bear phase (320..420)."""
        days = []
        d = datetime.date(2024, 1, 1)
        while len(days) < n_days:
            if d.weekday() < 5:
                days.append(d.isoformat())
            d += datetime.timedelta(days=1)

        bench = {}
        stocks = {"LEADER": {}, "STEADY": {}, "LAGGARD": {}}
        b_px = 20000.0
        pxs = {"LEADER": 500.0, "STEADY": 400.0, "LAGGARD": 300.0}
        for i, d_iso in enumerate(days):
            in_bear = i >= 320
            b_ret = -0.010 if in_bear else 0.0015
            b_px = round(b_px * (1.0 + b_ret), 2)
            bench[d_iso] = {"o": b_px, "c": b_px, "raw_c": b_px, "v": 0}
            for sym, bull_r in (("LEADER", 0.0028), ("STEADY", 0.0015), ("LAGGARD", -0.001)):
                r = (-0.012 if in_bear else bull_r) + (0.0005 if i % 2 == 0 else -0.0004)
                op = pxs[sym]
                cl = round(op * (1.0 + r), 2)
                pxs[sym] = cl
                stocks[sym][d_iso] = {"o": op, "c": cl, "raw_c": cl, "v": 500000}
        return stocks, bench

    def test_cnc_charges_adjclose_parsing_and_regime_cash_parking(self):
        # 1. Exact 2026 Indian CNC charges: INR 0 brokerage, 0.1% STT both legs, 0.015% buy stamp, INR 15.34 sell DP
        buy_ch = mc.indian_cnc_leg_charges("BUY", 100000.0)
        sell_ch = mc.indian_cnc_leg_charges("SELL", 100000.0)
        self.assertAlmostEqual(buy_ch, 118.74, places=1)   # 100 STT + 15 stamp + 3.07 txn + 0.10 SEBI + 0.57 GST
        self.assertAlmostEqual(sell_ch, 119.08, places=1)  # 100 STT + 3.07 txn + 0.10 SEBI + 0.57 GST + 15.34 DP

        # 2. Yahoo adjclose factor prevents fake split crashes
        doc = {
            "chart": {"result": [{
                "meta": {"symbol": "RELIANCE.NS"},
                "timestamp": [1704153600],
                "indicators": {
                    "quote": [{"open": [2000.0], "close": [2020.0], "volume": [1000000]}],
                    "adjclose": [{"adjclose": [1010.0]}],
                },
            }]}
        }
        sym, ser = mc.parse_yahoo_daily(doc)
        self.assertEqual(sym, "RELIANCE")
        bar = list(ser.values())[0]
        self.assertAlmostEqual(bar["o"], 1000.0, places=2)
        self.assertAlmostEqual(bar["c"], 1010.0, places=2)

        # 3. Regime filter (200-DMA -> LiquidBees cash) protects capital during bear crash
        stocks, bench = self._make_daily_universe(420)
        res_guard = mc.run_backtest(
            stocks, bench, capital=1000000.0, top_n=2, keep_rank=2, rebalance_days=10,
            lookback_long=60, lookback_short=30, skip_days=2, stock_sma=50,
            regime_sma=80, bear_exposure=0.0, cash_yield_pct=6.0, min_adv_cr=1.0, slippage_bps=5.0,
        )
        res_unhedged = mc.run_backtest(
            stocks, bench, capital=1000000.0, top_n=2, keep_rank=2, rebalance_days=10,
            lookback_long=60, lookback_short=30, skip_days=2, stock_sma=0,
            regime_sma=0, bear_exposure=1.0, cash_yield_pct=6.0, min_adv_cr=1.0, slippage_bps=5.0,
        )
        self.assertGreater(res_guard["bear_regime_days"], 10)
        self.assertLess(res_guard["max_drawdown_pct"], res_unhedged["max_drawdown_pct"])
        self.assertGreater(res_guard["final_equity_inr"], res_unhedged["final_equity_inr"])

        # 4. Negative-index / invalid lookback guard prevents future look-ahead
        dates, _bc, mat = mc._prepare_arrays(stocks, bench)
        self.assertEqual(
            mc.score_universe_at(80, mat, lookback_long=40, lookback_short=120, skip_days=5, stock_sma=20, min_adv_cr=1.0),
            [],
        )
        self.assertEqual(
            mc.score_universe_at(200, mat, lookback_long=60, lookback_short=30, skip_days=-5, stock_sma=20, min_adv_cr=1.0),
            [],
        )
        with self.assertRaises(mc.MomError):
            mc.run_backtest(stocks, bench, lookback_long=60, lookback_short=30, skip_days=-1)

    def test_nifty500_mode_defaults_and_seed_dir_fetch(self):
        # Mode preset separation: core150 vs nifty500
        k150, d150 = mc.resolve_mode_defaults("core150")
        k500, d500 = mc.resolve_mode_defaults("nifty500")
        self.assertEqual(k150, "core150")
        self.assertEqual(k500, "nifty500")
        self.assertEqual(d150["limit"], 150)
        self.assertEqual(d500["limit"], 0)
        self.assertNotEqual(d150["default_dir"], d500["default_dir"])
        self.assertGreater(d500["min_adv_cr"], d150["min_adv_cr"])
        self.assertGreater(d500["slippage_bps"], d150["slippage_bps"])
        self.assertEqual(d500["survivorship_haircut_pct"], 6.0)

        # Backtest records mode and applies mode survivorship haircut
        stocks, bench = self._make_daily_universe(420)
        res500 = mc.run_backtest(
            stocks, bench, capital=1000000.0, top_n=2, keep_rank=2, rebalance_days=10,
            lookback_long=60, lookback_short=30, skip_days=2, stock_sma=50,
            regime_sma=80, bear_exposure=0.0, cash_yield_pct=6.0, min_adv_cr=1.0,
            slippage_bps=15.0, mode="nifty500",
        )
        self.assertEqual(res500["mode"], "nifty500")
        self.assertAlmostEqual(res500["survivorship_adjusted_cagr_pct"], res500["cagr_pct"] - 6.0, places=2)
        self.assertIn("[NIFTY500]", mc.format_report_text(res500))

        # fetch --mode nifty500 --seed-dir copies cached files without network calls and fetches only missing symbols
        saved_open, saved_sleep = mc._urlopen, mc._sleep
        fetched_urls = []
        try:
            def fake_open(req, timeout=25):
                fetched_urls.append(req.full_url)
                body = json.dumps({"chart": {"result": [{
                    "meta": {"symbol": "NEWCO.NS"},
                    "timestamp": [1704153600],
                    "indicators": {
                        "quote": [{"open": [100.0], "close": [101.0], "volume": [10000]}],
                        "adjclose": [{"adjclose": [101.0]}],
                    },
                }]}})
                return io.BytesIO(body.encode("utf-8"))

            mc._urlopen = fake_open
            mc._sleep = lambda _s: None
            with tempfile.TemporaryDirectory() as d:
                seed_d = os.path.join(d, "seed150")
                out_d = os.path.join(d, "out500")
                os.makedirs(seed_d)
                for fn in ("IDX_NSEI.json.gz", "RELIANCE.json.gz"):
                    with gzip.open(os.path.join(seed_d, fn), "wt", encoding="utf-8") as fh:
                        json.dump({"chart": {"result": []}}, fh)
                univ_f = os.path.join(d, "u500.txt")
                with open(univ_f, "w", encoding="utf-8") as fh:
                    fh.write("RELIANCE|Reliance\nNEWCO|NewCo\n")
                out, err = io.StringIO(), io.StringIO()
                with redirect_stdout(out), redirect_stderr(err):
                    rc = mc.main([
                        "fetch", "--mode", "nifty500", "--universe", univ_f,
                        "--seed-dir", seed_d, "--out", out_d, "--pause", "0", "--json",
                    ])
                self.assertEqual(rc, 0, err.getvalue())
                rep = json.loads(out.getvalue())
                self.assertEqual(rep["mode"], "nifty500")
                self.assertEqual(rep["seeded"], 2)
                self.assertEqual(rep["fetched"], 1)
                self.assertEqual(len(fetched_urls), 1)
                self.assertIn("NEWCO.NS", fetched_urls[0])
                self.assertTrue(os.path.isfile(os.path.join(out_d, "RELIANCE.json.gz")))
                self.assertTrue(os.path.isfile(os.path.join(out_d, "NEWCO.json.gz")))
        finally:
            mc._urlopen, mc._sleep = saved_open, saved_sleep

    def test_incremental_update_split_refresh_and_portfolio_hysteresis(self):
        def _chart(sym, rows):
            # rows: [(ts, o, h, l, c, v, adj)]
            return {
                "chart": {
                    "result": [{
                        "meta": {"symbol": sym + ".NS"},
                        "timestamp": [r[0] for r in rows],
                        "indicators": {
                            "quote": [{
                                "open": [r[1] for r in rows], "high": [r[2] for r in rows],
                                "low": [r[3] for r in rows], "close": [r[4] for r in rows],
                                "volume": [r[5] for r in rows],
                            }],
                            "adjclose": [{"adjclose": [r[6] for r in rows]}],
                        },
                    }],
                    "error": None,
                }
            }

        # 1. Incremental merge appends new day cleanly when overlapping adjclose matches
        old_doc = _chart("RELIANCE", [
            (1704153600, 100, 102, 99, 101, 1000, 101.0),
            (1704240000, 101, 103, 100, 102, 1100, 102.0),
        ])
        fresh_ok = _chart("RELIANCE", [
            (1704240000, 101, 103, 100, 102, 1100, 102.0),
            (1704326400, 102, 105, 101, 104, 1200, 104.0),
        ])
        merged, needs_full = mc.merge_yahoo_daily_docs(old_doc, fresh_ok)
        self.assertFalse(needs_full)
        _, ser = mc.parse_yahoo_daily(merged)
        self.assertEqual(len(ser), 3)

        # 2. Retroactive 2-for-1 split on overlapping date triggers full 10y refresh
        fresh_split = _chart("RELIANCE", [
            (1704240000, 101, 103, 100, 102, 1100, 51.0),
            (1704326400, 51, 53, 50, 52, 2400, 52.0),
        ])
        merged2, needs_full2 = mc.merge_yahoo_daily_docs(old_doc, fresh_split)
        self.assertIsNone(merged2)
        self.assertTrue(needs_full2)

        # 3. fetch --update preserves dropped held stock via --portfolio and auto-refreshes split stock
        saved_open, saved_sleep = mc._urlopen, mc._sleep
        calls = []
        try:
            def fake_open(req, timeout=25):
                url = req.full_url
                calls.append(url)
                if "SPLITCO.NS" in url and "range=1mo" in url:
                    doc = fresh_split
                elif "SPLITCO.NS" in url:
                    doc = _chart("SPLITCO", [
                        (1704153600, 50, 51, 49, 50.5, 2000, 50.5),
                        (1704240000, 50.5, 51.5, 50, 51.0, 2200, 51.0),
                        (1704326400, 51, 53, 50, 52, 2400, 52.0),
                    ])
                else:
                    doc = fresh_ok
                return io.BytesIO(json.dumps(doc).encode("utf-8"))

            mc._urlopen = fake_open
            mc._sleep = lambda _s: None
            with tempfile.TemporaryDirectory() as d:
                out_d = os.path.join(d, "cache")
                os.makedirs(out_d)
                for fn in ("IDX_NSEI.json.gz", "RELIANCE.json.gz", "SPLITCO.json.gz"):
                    with gzip.open(os.path.join(out_d, fn), "wt", encoding="utf-8") as fh:
                        json.dump(old_doc, fh)
                univ_f = os.path.join(d, "u.txt")
                with open(univ_f, "w", encoding="utf-8") as fh:
                    fh.write("RELIANCE|Reliance\nSPLITCO|SplitCo\n")
                pf_f = os.path.join(d, "portfolio.json")
                with open(pf_f, "w", encoding="utf-8") as fh:
                    json.dump({"positions": [
                        {"tradingsymbol": "DROPPEDCO", "qty": 10},
                        {"tradingsymbol": "LIQUIDBEES", "qty": 50},
                    ]}, fh)
                out, err = io.StringIO(), io.StringIO()
                with redirect_stdout(out), redirect_stderr(err):
                    rc = mc.main([
                        "fetch", "--mode", "nifty500", "--universe", univ_f,
                        "--portfolio", pf_f, "--update", "--out", out_d, "--pause", "0", "--json",
                    ])
                self.assertEqual(rc, 0, err.getvalue())
                rep = json.loads(out.getvalue())
                self.assertEqual(rep["held_preserved"], ["DROPPEDCO"])
                self.assertEqual(rep["split_refreshed"], 1)
                self.assertEqual(rep["updated"], 2)  # ^NSEI + RELIANCE
                self.assertTrue(os.path.isfile(os.path.join(out_d, "DROPPEDCO.json.gz")))
        finally:
            mc._urlopen, mc._sleep = saved_open, saved_sleep

    def test_cnc_rebalance_pipeline_and_whole_share_simulation(self):
        # 1. Diff current portfolio -> SELL exit first, then BUY new leader + LIQUIDBEES parking
        pf = {
            "exchange": "NSE", "currency": "INR", "cash": 400000.0,
            "positions": [{
                "tradingsymbol": "OLDCO", "ticker": "OLDCO", "exchange": "NSE", "shares": 100,
                "lots": [{"id": "OLDCO-1", "date": "2026-11-01", "shares": 100, "cost": 600000.0, "product": "CNC"}],
            }],
            "charges_paid": 0.0,
        }
        prices = {"OLDCO": 6000.0, "LEADER": 500.0, "STEADY": 400.0, "LIQUIDBEES": 1000.0}
        orders, meta = mc.build_rebalance_orders(
            pf, {"LEADER": 0.12, "STEADY": 0.12}, prices,
            cash_buffer_pct=1.0, deadband_pct=1.5, park_liquidbees=True,
        )
        self.assertEqual(orders[0]["transaction_type"], "SELL")
        self.assertEqual(orders[0]["tradingsymbol"], "OLDCO")
        self.assertEqual(orders[0]["quantity"], 100)
        buy_syms = [o["tradingsymbol"] for o in orders if o["transaction_type"] == "BUY"]
        self.assertIn("LEADER", buy_syms)
        self.assertIn("STEADY", buy_syms)
        self.assertIn("LIQUIDBEES", buy_syms)

        # 2. Full 3-gate pipeline: trader-risk PASS -> trader-broker explicit per-order 'yes' vs declined 'yes to all'
        with tempfile.TemporaryDirectory() as ws:
            cfg = mc.build_cnc_rebalance_config(1000000.0)
            mc._write_json_file(os.path.join(ws, "portfolio.json"), pf)
            replies = {"OLDCO": "yes", "LEADER": "yes", "STEADY": "yes to all", "LIQUIDBEES": "no"}
            res = mc.execute_rebalance_pipeline(
                ws, orders, prices, cfg, "2026-12-11 09:20",
                execute_paper=True,
                approve_fn=lambda o, _txt: replies.get(o["tradingsymbol"], "no"),
                slippage_bps=0.0,
            )
            self.assertEqual(res["risk_block"], 0)
            self.assertEqual(len(res["executed"]), 2)  # OLDCO sell + LEADER buy
            # 'yes to all' MUST be declined by ticket.py's explicit single-order guard!
            decl_syms = {d["symbol"] for d in res["declined"]}
            self.assertIn("STEADY", decl_syms)
            self.assertIn("LIQUIDBEES", decl_syms)
            held_after = mc._extract_cnc_holdings(res["portfolio"])
            self.assertNotIn("OLDCO", held_after)
            self.assertGreater(held_after.get("LEADER", 0), 0)
            self.assertGreater(res["portfolio"]["charges_paid"], 0.0)

            # 3. Hard paper-only lock: refuses --execute-paper when paper=false
            live_cfg = dict(cfg, paper=False)
            mc._write_json_file(os.path.join(ws, "config.json"), live_cfg)
            with self.assertRaises(mc.MomError):
                mc.execute_rebalance_pipeline(ws, orders, prices, live_cfg, "2026-12-11 09:20", execute_paper=True)

        # 4. Whole-share CNC rebalance simulation through real trader-risk + trader-broker
        stocks, bench = self._make_daily_universe(420)
        sim = mc.run_rebalance_simulation(
            stocks, bench, capital=1000000.0, mode="core150", top_n=2, keep_rank=2,
            rebalance_days=15, lookback_long=60, lookback_short=30, skip_days=2,
            stock_sma=50, regime_sma=80, bear_exposure=0.0, cash_yield_pct=6.0,
            min_adv_cr=1.0, slippage_bps=5.0,
        )
        pa = sim["pipeline_audit"]
        self.assertTrue(pa["whole_share_cnc"])
        self.assertGreater(pa["fills_executed"], 0)
        self.assertEqual(pa["risk_block"], 0)
        self.assertEqual(pa["orders_proposed"], pa["risk_pass"])
        self.assertGreater(sim["charges_inr"], 0.0)

        # 5. Hybrid C: +-1% hysteresis band around 200-DMA + weekly off-cycle shield check
        b_series = [100.0] * 100 + [99.5, 98.5, 100.5, 101.5]
        # At 99.5 (-0.5%): stays BULL inside +-1% band
        b1, _, _ = mc.evaluate_regime_band(b_series, 100, regime_sma=50, band_pct=1.0, prev_in_bear=False)
        self.assertFalse(b1)
        # At 98.5 (-1.5%): crosses below -1% band -> flips BEAR
        b2, _, _ = mc.evaluate_regime_band(b_series, 101, regime_sma=50, band_pct=1.0, prev_in_bear=False)
        self.assertTrue(b2)
        # At 100.5 (+0.5%): stays BEAR inside +-1% band
        b3, _, _ = mc.evaluate_regime_band(b_series, 102, regime_sma=50, band_pct=1.0, prev_in_bear=True)
        self.assertTrue(b3)
        # At 101.5 (+1.5%): crosses above +1% band -> flips back to BULL
        b4, _, _ = mc.evaluate_regime_band(b_series, 103, regime_sma=50, band_pct=1.0, prev_in_bear=True)
        self.assertFalse(b4)

        sim_hyb = mc.run_rebalance_simulation(
            stocks, bench, capital=1000000.0, mode="core150", top_n=2, keep_rank=2,
            rebalance_days=21, lookback_long=60, lookback_short=30, skip_days=2,
            stock_sma=50, regime_sma=80, bear_exposure=0.0, cash_yield_pct=6.0,
            min_adv_cr=1.0, slippage_bps=5.0, regime_check_days=5, regime_band_pct=1.0,
        )
        self.assertEqual(sim_hyb["pipeline_audit"]["risk_block"], 0)
        self.assertGreaterEqual(sim_hyb["pipeline_audit"]["shield_triggers"], 1)


if __name__ == "__main__":
    unittest.main()
