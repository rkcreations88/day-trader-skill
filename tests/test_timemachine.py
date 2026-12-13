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


if __name__ == "__main__":
    unittest.main()
