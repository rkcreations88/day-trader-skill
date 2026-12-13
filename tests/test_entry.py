import datetime
import io
import json
import os
import tempfile
import unittest
import urllib.error
from contextlib import redirect_stdout, redirect_stderr

from _load import load, ROOT, FIX

entry = load("trader-entry", "entry")
EDIR = os.path.join(FIX, "trader-entry")
DT = datetime.datetime


def ist(text):
    return entry.parse_now(text)


def load_fix(name, sym="RELIANCE"):
    with open(os.path.join(EDIR, name), encoding="utf-8") as fh:
        return entry.parse_chart(fh.read(), sym)


def run(argv):
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = entry.main(argv)
    return code, out.getvalue(), err.getvalue()


class NseEntryRules(unittest.TestCase):
    def test_orb_triggers_on_first_closed_bar_above_range_high(self):
        ch = load_fix("RELIANCE-2026-12-11-5m.json")
        self.assertEqual(ch["symbol"], "RELIANCE")

        # 09:57 IST: 09:55 bar (bar 8) is still forming
        r_wait = entry.evaluate(ch, ist("2026-12-11 09:57"))
        self.assertEqual(r_wait["status"], "waiting")
        self.assertEqual(r_wait["forming"]["bar_start"], "09:55")

        # 10:00 IST: 09:55 bar closed at 1285.5 > 1284.0 range high
        r_trig = entry.evaluate(ch, ist("2026-12-11 10:00"))
        self.assertEqual(r_trig["status"], "triggered")
        self.assertEqual(r_trig["exchange"], "NSE")
        self.assertEqual(r_trig["opening_range"]["high"], 1284.0)
        self.assertEqual(r_trig["opening_range"]["low"], 1272.0)
        self.assertEqual(r_trig["trigger"]["time"], "10:00 AM")
        self.assertEqual(r_trig["trigger"]["bar_start"], "09:55")
        self.assertEqual(r_trig["trigger"]["bar_index"], 8)
        self.assertEqual(r_trig["trigger"]["price"], 1285.5)

    def test_volume_confirmation_and_level_setup(self):
        ch = load_fix("RELIANCE-2026-12-11-5m.json")
        # avg range vol = (200k+180k+160k)/3 = 180k; bar 8 vol = 350k (~1.94x)
        r_ok = entry.evaluate(ch, ist("2026-12-11 10:05"), min_volume_x=1.5)
        self.assertEqual(r_ok["status"], "triggered")
        self.assertGreater(r_ok["trigger"]["volume_x"], 1.9)

        # Require 3.0x volume -> bar 8 rejected as thin
        r_thin = entry.evaluate(ch, ist("2026-12-11 10:00"), min_volume_x=3.0)
        self.assertEqual(r_thin["status"], "waiting")
        self.assertIn("under your 3.00x", r_thin["reason"])

        # Level setup above 1283.0 triggers on 09:45 bar (closes 1283.5 at 09:50 AM)
        r_lvl = entry.evaluate(ch, ist("2026-12-11 10:00"), setup="level", level=1283.0)
        self.assertEqual(r_lvl["status"], "triggered")
        self.assertEqual(r_lvl["trigger"]["bar_start"], "09:45")

    def test_one_minute_wick_and_equal_close_do_not_trigger(self):
        ch = load_fix("RELIANCE-1m-synthetic.json")
        # Bar 15 wicks to 1285.0 but closes 1283.5; bars 16 & 17 close AT 1284.0 -> still waiting at 09:33
        r_wait = entry.evaluate(ch, ist("2026-12-11 09:33"), interval="1m")
        self.assertEqual(r_wait["status"], "waiting")
        # Bar 18 (09:33) closes 1285.5 > 1284.0 -> triggers at 9:34 AM
        r_trig = entry.evaluate(ch, ist("2026-12-11 09:34"), interval="1m")
        self.assertEqual(r_trig["status"], "triggered")
        self.assertEqual(r_trig["trigger"]["time"], "9:34 AM")
        self.assertEqual(r_trig["trigger"]["bar_index"], 18)

    def test_pre_open_forming_holiday_and_expiry_ist(self):
        ch = load_fix("RELIANCE-2026-12-11-5m.json")
        self.assertEqual(entry.evaluate(ch, ist("2026-12-11 09:10"))["phase"], "pre-open")
        self.assertEqual(entry.evaluate(ch, ist("2026-12-11 09:25"))["phase"], "forming")
        r_hol = entry.evaluate(ch, ist("2026-10-02 10:00"))
        self.assertEqual(r_hol["status"], "no-data")
        self.assertIn("Gandhi Jayanti", r_hol["reason"])

        # No breakout expires at 15:00 IST default cutoff
        flat = dict(ch, bars=[dict(b, c=1280.0, h=1281.0) for b in ch["bars"]], data_time=None)
        r_exp = entry.evaluate(flat, ist("2026-12-11 15:00"))
        self.assertEqual(r_exp["status"], "expired")
        self.assertIn("15:00", r_exp["reason"])

    def test_network_429_retry_and_query1_fallback(self):
        saved = (entry._open_url, entry._sleep)
        try:
            calls, sleeps = [], []
            codes = [429, 429, 200]

            def fake(url, timeout=20):
                calls.append(url.split("/")[2])
                c = codes.pop(0)
                if c != 200:
                    raise urllib.error.HTTPError(url, c, "rate", {}, io.BytesIO(b""))
                return '{"chart":{"result":[]}}'

            entry._open_url = fake
            entry._sleep = sleeps.append
            self.assertIn("chart", entry.yahoo_get("/v8/finance/chart/RELIANCE.NS"))
            self.assertEqual(calls, ["query2.finance.yahoo.com", "query2.finance.yahoo.com", "query1.finance.yahoo.com"])
            self.assertEqual(sleeps, [entry.BACKOFF])
        finally:
            entry._open_url, entry._sleep = saved

    def test_cli_check_watch_and_watchlist(self):
        self.assertIn("M%26M.NS", entry.chart_path("M&M", "1d", "5m"))
        cf = os.path.join(EDIR, "RELIANCE-2026-12-11-5m.json")
        with tempfile.TemporaryDirectory() as d:
            out_e = os.path.join(d, "entry.json")
            code, text, err = run(["check", "RELIANCE.NS", "--offline", cf, "--now", "2026-12-11 10:00", "--write", out_e])
            self.assertEqual(code, 0, err)
            self.assertIn("IST", text)
            self.assertIn("TRIGGERED 10:00 AM", text)
            with open(out_e, encoding="utf-8") as fh:
                doc = json.load(fh)
            self.assertEqual(doc["exchange"], "NSE")
            self.assertEqual(doc["symbol"], "RELIANCE")
            self.assertEqual(doc["status"], "triggered")

            # Simulated watch replay from 09:20 triggers at 10:00 and writes entry
            out_w = os.path.join(d, "watch_entry.json")
            rc_w, txt_w, err_w = run(["watch", "RELIANCE", "--offline", cf, "--now", "2026-12-11 09:20",
                                      "--until", "10:10", "--out", out_w])
            self.assertEqual(rc_w, 0, err_w)
            self.assertIn("TRIGGERED", txt_w)
            self.assertTrue(os.path.isfile(out_w))

            # Watchlist subcommand reads symbols from watchlist.json
            wl_file = os.path.join(d, "watchlist.json")
            with open(wl_file, "w", encoding="utf-8") as fh:
                json.dump({"hits": [{"symbol": "RELIANCE"}]}, fh)
            # Folder offline expects RELIANCE.json
            rel_link = os.path.join(d, "RELIANCE.json")
            with open(cf, encoding="utf-8") as src, open(rel_link, "w", encoding="utf-8") as dst:
                dst.write(src.read())
            rc_l, txt_l, err_l = run(["watchlist", "--watchlist", wl_file, "--offline", d,
                                      "--now", "2026-12-11 10:00"])
            self.assertEqual(rc_l, 0, err_l)
            self.assertIn("RELIANCE", txt_l)
            self.assertIn("triggered", txt_l.lower())

    def test_incomplete_opening_range_never_marks_complete_or_triggers(self):
        # Missing 09:20 bar (only 09:15 and 09:25 present) + 09:30 breakout bar -> no-data, not triggered
        def mk_bar(hm, o, h, lo, c):
            return {"t": entry.ts_of(ist("2026-12-11 " + hm)), "o": o, "h": h, "l": lo, "c": c, "v": 100000}

        partial = {"symbol": "RELIANCE", "bars": [
            mk_bar("09:15", 99.0, 100.0, 98.0, 99.5),
            mk_bar("09:25", 99.5, 101.0, 98.5, 100.0),
            mk_bar("09:30", 101.0, 103.0, 100.5, 102.5),
        ]}
        res = entry.evaluate(partial, ist("2026-12-11 10:00"))
        self.assertEqual(res["status"], "no-data")
        self.assertFalse(res["opening_range"]["complete"])
        self.assertIn("09:20", res["reason"])

        # Missing usable high/low in Yahoo quote JSON on an opening-range bar -> no-data
        raw = json.dumps({"chart": {"result": [{
            "meta": {"symbol": "RELIANCE.NS"},
            "timestamp": [entry.ts_of(ist("2026-12-11 " + hm)) for hm in ("09:15", "09:20", "09:25", "09:30")],
            "indicators": {"quote": [{
                "open": [99.0, 99.5, 100.0, 101.0],
                "high": [100.0, None, 101.0, 103.0],
                "low": [98.0, None, 99.0, 100.5],
                "close": [99.5, 105.0, 100.0, 102.5],
                "volume": [100000, 100000, 100000, 150000],
            }]},
        }]}})
        ch_null_hl = entry.parse_chart(raw, "RELIANCE")
        res_hl = entry.evaluate(ch_null_hl, ist("2026-12-11 10:00"))
        self.assertEqual(res_hl["status"], "no-data")
        self.assertFalse(res_hl["opening_range"]["complete"])

    def test_skill_md_has_no_em_dash(self):
        with open(os.path.join(ROOT, "trader-entry", "SKILL.md"), encoding="utf-8") as fh:
            text = fh.read()
        self.assertTrue(text.startswith("---\nname: trader-entry\n"))
        self.assertNotIn("\u2014", text)


if __name__ == "__main__":
    unittest.main()
