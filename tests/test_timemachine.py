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


if __name__ == "__main__":
    unittest.main()
