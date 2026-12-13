import datetime
import gzip
import io
import json
import os
import shutil
import tempfile
import unittest
import urllib.error
from contextlib import redirect_stdout, redirect_stderr

from _load import load, ROOT, FIX

alerts = load("trader-alerts", "alerts")
QDIR = os.path.join(FIX, "trader-alerts")
DT = datetime.datetime


def ist(text):
    return alerts.parse_now(text)


def run(argv):
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = alerts.main(argv)
    return code, out.getvalue(), err.getvalue()


SAMPLE_PLAN = {
    "symbol": "RELIANCE",
    "date": "2026-12-11",
    "entry": 1285.5,
    "stop": 1278.0,
    "stop_label": "opening-range midpoint",
    "target": 1293.0,
    "target_label": "1R (one times the risk)",
    "flat_by": "15:15",
}


class Calendar(unittest.TestCase):
    def test_nse_holidays_are_weekdays_and_ist_fixed(self):
        for d in alerts.NSE_HOLIDAYS:
            self.assertLess(datetime.date.fromisoformat(d).weekday(), 5, d)
        self.assertIn("2026-01-26", alerts.NSE_HOLIDAYS)
        self.assertIn("2026-10-02", alerts.NSE_HOLIDAYS)
        self.assertIn("2026-12-25", alerts.NSE_HOLIDAYS)
        # Fixed UTC+05:30 IST (no DST)
        self.assertEqual(ist("2026-12-11 09:15"), DT(2026, 12, 11, 3, 45))
        self.assertEqual(ist("2026-07-01 09:15"), DT(2026, 7, 1, 3, 45))

    def test_nse_market_status(self):
        st = alerts.market_status(ist("2026-12-11 10:00"))
        self.assertTrue(st["open"])
        self.assertEqual(st["exchange"], "NSE")
        self.assertFalse(alerts.market_status(ist("2026-12-11 09:14"))["open"])
        self.assertEqual(alerts.market_status(ist("2026-12-11 09:14"))["next_open"], "2026-12-11 09:15")
        after = alerts.market_status(ist("2026-12-11 15:30"))
        self.assertFalse(after["open"])
        self.assertEqual(after["next_open"], "2026-12-14 09:15")
        hol = alerts.market_status(ist("2026-10-02 11:00"))
        self.assertFalse(hol["open"])
        self.assertIn("Gandhi Jayanti", hol["reason"])
        self.assertFalse(alerts.market_status(ist("2028-03-01 10:00"))["calendar_known"])


class QuotesAndNetwork(unittest.TestCase):
    def setUp(self):
        self.saved = (alerts._urlopen, alerts._sleep)

    def tearDown(self):
        alerts._urlopen, alerts._sleep = self.saved

    def test_yahoo_ns_urls_and_fixtures(self):
        self.assertEqual(alerts.yahoo_url("RELIANCE"),
                         "https://query2.finance.yahoo.com/v8/finance/chart/RELIANCE.NS?range=1d&interval=1d")
        self.assertIn("M%26M.NS", alerts.yahoo_url("M&M"))
        q, errs = alerts.get_quotes(["RELIANCE", "TCS", "INFY", "ICICIBANK", "SBIN", "ZZZZ"], "yahoo", QDIR)
        self.assertEqual(sorted(q), ["ICICIBANK", "INFY", "RELIANCE", "SBIN", "TCS"])
        self.assertEqual(q["RELIANCE"]["price"], 1285.5)
        self.assertEqual(q["INFY"]["price"], 1950.0)
        self.assertEqual(q["RELIANCE"]["currency"], "INR")
        self.assertEqual(len(errs), 1)

    def test_offline_gz_and_403_not_retried(self):
        with tempfile.TemporaryDirectory() as d:
            with open(os.path.join(QDIR, "yahoo-RELIANCE.json"), encoding="utf-8") as src:
                raw = src.read()
            with gzip.open(os.path.join(d, "yahoo-RELIANCE.json.gz"), "wt", encoding="utf-8") as gz:
                gz.write(raw)
            q, errs = alerts.get_quotes(["RELIANCE"], "yahoo", d)
            self.assertEqual(errs, [])
            self.assertEqual(q["RELIANCE"]["price"], 1285.5)

        calls = []

        def fake_403(req, timeout=None):
            calls.append(req.full_url)
            raise urllib.error.HTTPError(req.full_url, 403, "forbidden", {}, io.BytesIO(b""))

        alerts._urlopen = fake_403
        q2, errs2 = alerts.get_quotes(["RELIANCE"])
        self.assertEqual(q2, {})
        self.assertEqual(len(calls), 1)
        self.assertIn("HTTP 403", errs2[0])

    def test_429_retry_and_query1_fallback(self):
        with open(os.path.join(QDIR, "yahoo-RELIANCE.json"), encoding="utf-8") as fh:
            body = fh.read()
        codes = [429, 429, 200]
        calls, sleeps = [], []

        def fake(req, timeout=None):
            calls.append(req.full_url.split("/")[2])
            c = codes.pop(0)
            if c != 200:
                raise urllib.error.HTTPError(req.full_url, c, "x", {}, io.BytesIO(b""))
            return io.BytesIO(body.encode("utf-8"))

        alerts._urlopen = fake
        alerts._sleep = sleeps.append
        q, errs = alerts.get_quotes(["RELIANCE"])
        self.assertEqual(errs, [])
        self.assertEqual(q["RELIANCE"]["price"], 1285.5)
        self.assertEqual(calls, ["query2.finance.yahoo.com", "query2.finance.yahoo.com", "query1.finance.yahoo.com"])
        self.assertEqual(sleeps, [alerts.BACKOFF])


class RulesAndCli(unittest.TestCase):
    def test_plan_rules_and_flat_by_1515_ist(self):
        rules = alerts.rules_from_plan(SAMPLE_PLAN)
        self.assertEqual([r["id"] for r in rules],
                         ["reliance-plan-stop", "reliance-plan-target", "reliance-flat-by"])
        self.assertEqual(rules[2]["at"], "15:15")
        q, _ = alerts.get_quotes(["RELIANCE", "TCS"], "yahoo", QDIR)
        now = ist("2026-12-11 15:15")
        rings, st = alerts.evaluate(rules, q, alerts.market_status(now), {}, now)
        self.assertEqual([r["id"] for r in rings], ["reliance-flat-by"])
        self.assertIn("15:15 IST", rings[0]["message"])
        self.assertIn("cancel pending SL/target legs first", rings[0]["message"])
        # Does not ring twice
        rings2, _ = alerts.evaluate(rules, q, alerts.market_status(ist("2026-12-11 15:16")), st, ist("2026-12-11 15:16"))
        self.assertEqual(rings2, [])

    def test_example_rules_valid(self):
        with open(os.path.join(ROOT, "trader-alerts", "alerts.example.json"), encoding="utf-8") as fh:
            for r in json.load(fh)["rules"]:
                alerts.validate(r)

    def test_cli_clock_quote_and_check(self):
        self.assertEqual(run(["clock", "--now", "2026-12-11 10:00"])[0], 0)
        code, text, _ = run(["clock", "--now", "2026-12-25 10:00"])
        self.assertEqual(code, 1)
        self.assertIn("Christmas", text)

        with tempfile.TemporaryDirectory() as d:
            rules_p = os.path.join(d, "alerts.json")
            state_p = os.path.join(d, "state.json")
            prices_p = os.path.join(d, "prices.json")
            plan_p = os.path.join(d, "plan.json")
            with open(plan_p, "w", encoding="utf-8") as fh:
                json.dump(SAMPLE_PLAN, fh)
            self.assertEqual(run(["add", "--from-plan", "--plan", plan_p, "--rules", rules_p, "--state", state_p])[0], 0)
            self.assertEqual(run(["add", "--opening-bell", "--rules", rules_p])[0], 0)
            c1, out1, _ = run(["check", "--rules", rules_p, "--state", state_p, "--prices-out", prices_p,
                               "--offline", QDIR, "--now", "2026-12-11 10:00"])
            self.assertEqual(c1, 0)
            self.assertIn("Opening bell: NSE is open", out1)
            with open(prices_p, encoding="utf-8") as fh:
                pdoc = json.load(fh)
            self.assertEqual(pdoc["currency"], "INR")
            self.assertEqual(pdoc["prices"]["RELIANCE"], 1285.5)

            # list & reset CLI + quote --holdings merge
            c_ls, out_ls, _ = run(["list", "--rules", rules_p, "--state", state_p])
            self.assertEqual(c_ls, 0)
            self.assertIn("reliance-plan-stop", out_ls)
            c_rst, _, _ = run(["reset", "opening-bell", "--state", state_p])
            self.assertEqual(c_rst, 0)

            pf_p = os.path.join(d, "portfolio.json")
            with open(pf_p, "w", encoding="utf-8") as fh:
                json.dump({"cash": 50000, "positions": [{"tradingsymbol": "INFY", "shares": 10}]}, fh)
            c_q, _, err_q = run(["quote", "--holdings", "--portfolio", pf_p, "--plan", plan_p,
                                 "--offline", QDIR, "--write", prices_p, "--now", "2026-12-11 10:05"])
            self.assertEqual(c_q, 0, err_q)
            with open(prices_p, encoding="utf-8") as fh:
                pdoc2 = json.load(fh)
            self.assertIn("INFY", pdoc2["prices"])
            self.assertIn("RELIANCE", pdoc2["prices"])

    def test_stop_target_rearm_and_pct_move_directions(self):
        q, _ = alerts.get_quotes(["RELIANCE", "INFY", "SBIN"], "yahoo", QDIR)
        now = ist("2026-12-11 10:00")
        ms = alerts.market_status(now)
        rules = [
            {"id": "rel-target", "symbol": "RELIANCE", "type": "target", "price": 1285.0},
            {"id": "rel-stop-rearm", "symbol": "RELIANCE", "type": "stop", "price": 1290.0, "rearm": True},
            # INFY is 1950 vs prev 1885 (+3.45%)
            {"id": "infy-up", "symbol": "INFY", "type": "pct_move", "pct": 3.0, "direction": "up"},
            # SBIN is 845.5 vs prev 860 (-1.69%)
            {"id": "sbin-down", "symbol": "SBIN", "type": "pct_move", "pct": 1.5, "direction": "down"},
        ]
        rings, st = alerts.evaluate(rules, q, ms, {}, now)
        self.assertEqual(sorted(r["id"] for r in rings),
                         ["infy-up", "rel-stop-rearm", "rel-target", "sbin-down"])
        # Second pass at same prices: non-rearm target & pct_move stay quiet
        rings2, _ = alerts.evaluate(rules, q, ms, st, ist("2026-12-11 10:05"))
        self.assertEqual(rings2, [])
        # Price moves above stop (rearms), then drops back -> rings again
        q_hi = dict(q, RELIANCE=dict(q["RELIANCE"], price=1295.0))
        _, st2 = alerts.evaluate(rules, q_hi, ms, st, ist("2026-12-11 10:10"))
        rings3, _ = alerts.evaluate(rules, q, ms, st2, ist("2026-12-11 10:15"))
        self.assertEqual([r["id"] for r in rings3], ["rel-stop-rearm"])

    def test_preopen_and_prior_day_quotes_do_not_disarm_rules_and_shared_calendar_matches(self):
        rule = [{"id": "rel-stop", "symbol": "RELIANCE", "type": "stop", "price": 1278.0, "date": "2026-12-11"}]
        q_yest = {"RELIANCE": {"symbol": "RELIANCE", "price": 1275.0, "prev_close": 1280.0,
                               "time": "2026-12-10T10:00:00Z"}}
        # Pre-open at 09:05 IST: neither rings nor disarms
        t_pre = ist("2026-12-11 09:05")
        rings_pre, st_pre = alerts.evaluate(rule, q_yest, alerts.market_status(t_pre), {}, t_pre)
        self.assertEqual(rings_pre, [])
        self.assertEqual(st_pre["rung"], {})

        # Open at 09:20 IST but Yahoo still serving yesterday's regularMarketTime: still neither rings nor disarms
        t_stale = ist("2026-12-11 09:20")
        rings_stale, st_stale = alerts.evaluate(rule, q_yest, alerts.market_status(t_stale), st_pre, t_stale)
        self.assertEqual(rings_stale, [])
        self.assertEqual(st_stale["rung"], {})

        # Current-session quote at 10:15 IST rings properly
        q_today = {"RELIANCE": {"symbol": "RELIANCE", "price": 1276.0, "prev_close": 1275.0,
                                "time": "2026-12-11T04:45:00Z"}}
        t_live = ist("2026-12-11 10:15")
        rings_live, _ = alerts.evaluate(rule, q_today, alerts.market_status(t_live), st_stale, t_live)
        self.assertEqual([r["id"] for r in rings_live], ["rel-stop"])

        # Shared NSE calendar across all 6 market-hours modules + 2026-01-15 holiday & 2026-02-01 Budget Sunday
        self.assertFalse(alerts.market_status(ist("2026-01-15 10:00"))["open"])
        self.assertTrue(alerts.market_status(ist("2026-02-01 10:00"))["open"])
        for folder, mod_name in (("trader-scanner", "scan"), ("trader-entry", "entry"), ("trader-exit", "exit"),
                                 ("trader-risk", "check"), ("trader-broker", "ticket")):
            m = load(folder, mod_name)
            self.assertEqual(m.NSE_HOLIDAYS, alerts.NSE_HOLIDAYS, mod_name)

    def test_dated_plan_stop_rings_again_on_later_trading_day(self):
        # Day 1: Monday stop rings and records rung["reliance-plan-stop"]
        r_mon = alerts.rules_from_plan(dict(SAMPLE_PLAN, date="2026-12-07", stop=1278.0, target=1293.0))
        t_mon = ist("2026-12-07 11:00")
        q_mon = {"RELIANCE": {"symbol": "RELIANCE", "price": 1277.0, "prev_close": 1280.0,
                              "time": "2026-12-07T05:30:00Z"}}
        rings_mon, st = alerts.evaluate(r_mon, q_mon, alerts.market_status(t_mon), {}, t_mon)
        self.assertEqual([r["id"] for r in rings_mon], ["reliance-plan-stop"])

        # Same day: stays quiet
        rings_mon2, st = alerts.evaluate(r_mon, q_mon, alerts.market_status(ist("2026-12-07 11:05")), st,
                                         ist("2026-12-07 11:05"))
        self.assertEqual(rings_mon2, [])

        # Day 2: Wednesday new plan for same symbol MUST ring again (same rule id, new date)
        r_wed = alerts.rules_from_plan(dict(SAMPLE_PLAN, date="2026-12-09", stop=1280.0, target=1296.0))
        t_wed = ist("2026-12-09 10:30")
        q_wed = {"RELIANCE": {"symbol": "RELIANCE", "price": 1279.0, "prev_close": 1285.0,
                              "time": "2026-12-09T05:00:00Z"}}
        rings_wed, _ = alerts.evaluate(r_wed, q_wed, alerts.market_status(t_wed), st, t_wed)
        self.assertEqual([r["id"] for r in rings_wed], ["reliance-plan-stop"])

    def test_offline_multibar_chart_slices_quote_causally_to_now(self):
        # Multi-bar 5m chart where meta.regularMarketPrice is future (1310.0 at 15:30)
        t0 = int((ist("2026-12-11 09:15") - DT(1970, 1, 1)).total_seconds())
        chart = {
            "chart": {
                "result": [{
                    "meta": {
                        "currency": "INR", "symbol": "RELIANCE.NS", "dataGranularity": "5m",
                        "regularMarketPrice": 1310.0, "regularMarketTime": t0 + 75 * 300,
                        "previousClose": 1270.0,
                    },
                    "timestamp": [t0, t0 + 300, t0 + 600],
                    "indicators": {"quote": [{
                        "open": [1275.0, 1280.0, 1284.0],
                        "high": [1281.0, 1285.0, 1315.0],
                        "low": [1274.0, 1279.0, 1283.0],
                        "close": [1280.0, 1284.0, 1310.0],
                        "volume": [10000, 12000, 15000],
                    }]},
                }],
                "error": None,
            }
        }
        with tempfile.TemporaryDirectory() as d:
            with open(os.path.join(d, "yahoo-RELIANCE.json"), "w", encoding="utf-8") as fh:
                json.dump(chart, fh)
            # At 09:25 IST, only 09:15 (closes 09:20) and 09:20 (closes 09:25) are closed; 09:25 bar (1310) is future
            q, errs = alerts.get_quotes(["RELIANCE"], "yahoo", d, now_utc=ist("2026-12-11 09:25"))
            self.assertEqual(errs, [])
            self.assertEqual(q["RELIANCE"]["price"], 1284.0)
            self.assertEqual(q["RELIANCE"]["high"], 1285.0)
            self.assertEqual(q["RELIANCE"]["low"], 1274.0)
            self.assertEqual(q["RELIANCE"]["prev_close"], 1270.0)


if __name__ == "__main__":
    unittest.main()
