import datetime
import io
import json
import os
import tempfile
import unittest
import urllib.error
from contextlib import redirect_stdout, redirect_stderr

from _load import load, FIX

scan = load("trader-scanner", "scan")
SDIR = os.path.join(FIX, "trader-scanner")
DT = datetime.datetime
D = datetime.date


def run(argv):
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = scan.main(argv)
    return code, out.getvalue(), err.getvalue()


def ts(ist_text):
    utc = scan.ist_to_utc(DT.strptime(ist_text, "%Y-%m-%d %H:%M:%S" if ist_text.count(":") == 2 else "%Y-%m-%d %H:%M"))
    return int((utc - DT(1970, 1, 1)).total_seconds())


def bars_series(day, closes, highs=None, lows=None, start="09:15", vol=50000):
    t0 = DT.strptime(day + " " + start, "%Y-%m-%d %H:%M")
    t = [ts((t0 + datetime.timedelta(minutes=5 * i)).strftime("%Y-%m-%d %H:%M")) for i in range(len(closes))]
    return {
        "t": t,
        "c": list(closes),
        "h": list(highs or [c + 1.0 if c is not None else None for c in closes]),
        "l": list(lows or [c - 1.0 if c is not None else None for c in closes]),
        "o": None,
        "v": [vol] * len(closes),
        "meta": {"regularMarketPrice": closes[-1], "regularMarketVolume": vol * len(closes)},
    }


class NseUniverseAndPulse(unittest.TestCase):
    def test_equity_l_csv_filters_to_eq_stocks(self):
        with open(os.path.join(SDIR, "EQUITY_L.csv"), encoding="utf-8") as fh:
            kept, counts = scan.build_universe(fh.read())
        syms = [s for s, _ in kept]
        self.assertEqual(syms, ["BAJAJ-AUTO", "HDFCBANK", "ICICIBANK", "INFY", "M&M", "RELIANCE", "TCS"])
        self.assertNotIn("TESTBE", syms)
        self.assertNotIn("TESTSME", syms)
        self.assertNotIn("NIFTYBEES", syms)
        self.assertNotIn("EMBASSY", syms)

    def test_nifty50_nifty500_universe_and_pulse_cli(self):
        with tempfile.TemporaryDirectory() as d:
            out_u = os.path.join(d, "u50.txt")
            code, text, err = run(["universe", "--index", "nifty50", "--offline", SDIR, "--out", out_u])
            self.assertEqual(code, 0, err)
            self.assertIn("Kept 5 NSE EQ-series stocks", text)
            with open(out_u, encoding="utf-8") as fh:
                self.assertIn("M&M|Mahindra & Mahindra Ltd.", fh.read())

            out_500 = os.path.join(d, "u500.txt")
            code5, text5, err5 = run(["universe", "--index", "nifty500", "--offline", SDIR, "--out", out_500])
            self.assertEqual(code5, 0, err5)
            self.assertIn("Kept 8 NSE EQ-series stocks", text5)

        code, text, err = run(["pulse", "--offline", os.path.join(SDIR, "pulse.json"), "--now", "2026-12-11 09:05"])
        self.assertEqual(code, 0, err)
        self.assertIn("Nifty 50", text)
        # 1-day move vs the last close (24,610), not chartPreviousClose from before the 5d range (24,400)
        self.assertIn("(+0.98% vs prev close)", text)
        self.assertIn("Bank Nifty", text)
        self.assertIn("India VIX", text)
        self.assertIn("normal", text)

    def test_vix_regime_bands(self):
        self.assertIn("low", scan.vix_regime(11.5))
        self.assertEqual(scan.vix_regime(15.0), "normal")
        self.assertIn("elevated", scan.vix_regime(22.0))
        self.assertIn("high", scan.vix_regime(27.5))
        self.assertEqual(scan.vix_regime(None), "unknown")

    def test_yahoo_ns_url_encoding_for_special_nse_symbols(self):
        self.assertEqual(scan.to_yahoo("RELIANCE"), "RELIANCE.NS")
        self.assertEqual(scan.to_yahoo("M&M"), "M&M.NS")
        self.assertEqual(scan.to_yahoo("^NSEI"), "^NSEI")
        self.assertIn("M%26M.NS", scan.chart_path("M&M", "1d", "5m"))
        self.assertIn("M%26M.NS", scan.spark_path(["RELIANCE", "M&M"], "3mo", "1d"))


class NetworkFallback(unittest.TestCase):
    def setUp(self):
        self.saved = (scan.http_get, scan.SLEEP)

    def tearDown(self):
        scan.http_get, scan.SLEEP = self.saved

    def test_429_falls_back_then_waits_once(self):
        calls, sleeps = [], []
        codes = [429, 429, 200]

        def fake_get(url, timeout=20):
            calls.append(url.split("/")[2])
            c = codes.pop(0)
            if c != 200:
                raise urllib.error.HTTPError(url, c, "rate", {}, io.BytesIO(b""))
            return '{"spark":{"result":[]}}'

        scan.http_get = fake_get
        scan.SLEEP = sleeps.append
        body = scan.yahoo_get("/v7/finance/spark?symbols=RELIANCE.NS")
        self.assertIn("spark", body)
        self.assertEqual(calls, ["query2.finance.yahoo.com", "query1.finance.yahoo.com", "query2.finance.yahoo.com"])
        self.assertEqual(sleeps, [scan.BACKOFF])

    def test_5xx_goes_to_query1_without_waiting(self):
        calls, sleeps = [], []

        def fake_get(url, timeout=20):
            calls.append(url.split("/")[2])
            if len(calls) == 1:
                raise urllib.error.HTTPError(url, 503, "err", {}, io.BytesIO(b""))
            return '{"chart":{"result":[]}}'

        scan.http_get = fake_get
        scan.SLEEP = sleeps.append
        self.assertIn("chart", scan.yahoo_get("/v8/finance/chart/RELIANCE.NS"))
        self.assertEqual(calls, ["query2.finance.yahoo.com", "query1.finance.yahoo.com"])
        self.assertEqual(sleeps, [])


class NseOrbAndDaily(unittest.TestCase):
    def test_daily_fixture_all_five_setups_and_liquidity_filter(self):
        data, failed = scan.load_offline(os.path.join(SDIR, "daily-spark-nse.json"))
        self.assertEqual(failed, {})
        hits, counts, last = scan.scan_daily(
            data, sorted(data), scan.parse_now("2026-12-11 08:45"), 20.0, 500000
        )
        by_sym = {h["symbol"]: h["setups"] for h in hits}
        self.assertIn("breakout_20d", by_sym["RELIANCE"])
        self.assertIn("reclaim_ma20", by_sym["TCS"])
        self.assertIn("bull_flag", by_sym["INFY"])
        self.assertIn("oversold", by_sym["HDFCBANK"])
        self.assertIn("oversold_bounce", by_sym["ICICIBANK"])
        self.assertNotIn("SBIN", by_sym)  # filtered out by min_volume 500,000
        self.assertEqual(counts["illiquid"], 1)
        self.assertEqual(last, D(2026, 12, 10))

        # CLI offline daily run writes watchlist JSON
        with tempfile.TemporaryDirectory() as d:
            out_w = os.path.join(d, "watchlist.json")
            rc, txt, err = run(["daily", "--offline", os.path.join(SDIR, "daily-spark-nse.json"),
                                "--now", "2026-12-11 08:45", "--out", out_w])
            self.assertEqual(rc, 0, err)
            self.assertIn("NSE daily scan", txt)
            with open(out_w, encoding="utf-8") as fh:
                wdoc = json.load(fh)
            self.assertEqual(wdoc["exchange"], "NSE")
            self.assertEqual(len(wdoc["hits"]), 5)

    def test_orb_stage1_stage2_confirmation_and_max_confirm_cap(self):
        stage1, _ = scan.load_offline(os.path.join(SDIR, "orb-5m-nse.json"))
        v8_rel, _ = scan.load_offline(os.path.join(SDIR, "RELIANCE-5m.json"))
        # TCS has high=4125 in range so closes (max 4122) do NOT confirm in stage 2
        tcs_v8 = bars_series(
            "2026-12-11",
            [4115.0, 4118.0, 4116.0, 4117.0, 4120.0, 4119.0, 4121.0, 4120.5, 4122.0, 4121.0],
            highs=[4125.0, 4122.0, 4120.0, 4119.0, 4122.0, 4121.0, 4123.0, 4122.0, 4124.0, 4123.0],
            lows=[4110.0] * 10,
        )
        day, cutoff = scan.orb_window(scan.parse_now("2026-12-11 10:00"), None, 15, datetime.time(15, 0))
        confirmed = []

        def confirm(sym):
            confirmed.append(sym)
            return v8_rel["RELIANCE"] if sym == "RELIANCE" else tcs_v8

        hits, counts, failed = scan.scan_orb(stage1, ["RELIANCE", "TCS", "SBIN"], day, cutoff, 15, 20.0, 0,
                                             confirm=confirm)
        self.assertEqual(failed, {})
        self.assertEqual(counts["candidates"], 2)  # RELIANCE & TCS pass stage 1; SBIN does not
        self.assertEqual(sorted(confirmed), ["RELIANCE", "TCS"])
        self.assertEqual([h["symbol"] for h in hits], ["RELIANCE"])
        self.assertEqual(hits[0]["at"], "10:00 AM")
        self.assertEqual(hits[0]["or_high"], 1284.0)
        self.assertEqual(hits[0]["or_low"], 1272.0)

        # --max-confirm 1 caps stage 2 to the single most traded candidate
        hits_cap, counts_cap, _ = scan.scan_orb(stage1, ["RELIANCE", "TCS", "SBIN"], day, cutoff, 15, 20.0, 0,
                                                confirm=confirm, max_confirm=1)
        self.assertEqual(counts_cap["confirmed"], 1)
        self.assertEqual(counts_cap["unconfirmed"], 1)

        # Spark omits per-bar volume: inflated afternoon regularMarketVolume must not pass or steal max_confirm
        thin_spark = {
            "t": stage1["RELIANCE"]["t"],
            "c": [100.0, 100.2, 100.4, 100.1, 100.3, 100.5, 100.6, 100.7, 105.0, 105.5],
            "o": None, "h": None, "l": None, "v": None,
            "meta": {"regularMarketPrice": 105.5, "regularMarketVolume": 99000000},  # huge afternoon snapshot
        }
        thin_v8 = bars_series("2026-12-11",
                              [100.0, 100.2, 100.4, 100.1, 100.3, 100.5, 100.6, 100.7, 105.0, 105.5],
                              vol=500)  # only 4,500 shares through 10:00 (< min_volume 100,000)
        s1_mix = {"THIN": thin_spark, "RELIANCE": stage1["RELIANCE"]}
        hits_liq, counts_liq, _ = scan.scan_orb(
            s1_mix, ["THIN", "RELIANCE"], day, cutoff, 15, 20.0, 100000,
            confirm=lambda sym: thin_v8 if sym == "THIN" else v8_rel["RELIANCE"],
            max_confirm=1,
        )
        self.assertEqual([h["symbol"] for h in hits_liq], ["RELIANCE"])
        self.assertEqual(counts_liq["illiquid"], 1)

    def test_missing_bar_unusable_and_live_tick_dropped(self):
        # Drop the 09:20 bar -> unusable
        s = bars_series("2026-12-11", [1278.0, 1280.0, 1282.0, 1286.0])
        s["t"].pop(1); s["c"].pop(1); s["h"].pop(1); s["l"].pop(1); s["v"].pop(1)
        day, cutoff = scan.orb_window(scan.parse_now("2026-12-11 09:35"), None, 15, datetime.time(15, 0))
        hits, counts, _ = scan.scan_orb({"RELIANCE": s}, ["RELIANCE"], day, cutoff, 15, 20.0, 0)
        self.assertEqual(hits, [])
        self.assertEqual(counts["unusable"], 1)

        # Off-grid live tick (09:37:12) is ignored
        s2 = bars_series("2026-12-11", [1278.0, 1280.0, 1282.0, 1281.0])
        s2["t"].append(ts("2026-12-11 09:37:12"))
        s2["c"].append(1350.0); s2["h"].append(1350.0); s2["l"].append(1350.0); s2["v"].append(100)
        bars = scan.session_bars(s2, day, DT(2026, 12, 11, 9, 40))
        self.assertEqual(len(bars), 4)

    def test_orb_window_guards_and_cli(self):
        with self.assertRaises(scan.ScanError) as cm:
            scan.orb_window(scan.parse_now("2026-12-11 09:30"), None, 15, datetime.time(15, 0))
        self.assertIn("9:35 AM", str(cm.exception))
        with self.assertRaises(scan.ScanError) as cm:
            scan.orb_window(scan.parse_now("2026-10-02 10:00"), None, 15, datetime.time(15, 0))
        self.assertIn("Gandhi Jayanti", str(cm.exception))
        with self.assertRaises(scan.ScanError) as cm:
            scan.orb_window(scan.parse_now("2026-12-11 15:05"), None, 15, datetime.time(15, 0))
        self.assertIn("expired", str(cm.exception))

        # Offline v8 orb CLI
        rc, txt, err = run(["orb", "--offline", os.path.join(SDIR, "RELIANCE-5m.json"),
                            "--now", "2026-12-11 10:00", "--no-write"])
        self.assertEqual(rc, 0, err)
        self.assertIn("RELIANCE", txt)
        self.assertIn("10:00 AM", txt)

    def test_in_progress_daily_bar_dropped_before_1530_ist(self):
        data, _ = scan.load_offline(os.path.join(SDIR, "daily-spark-nse.json"))
        # At 10:00 IST on 2026-12-10, 2026-12-10's daily bar is still in progress and must be dropped
        bars = scan.daily_closes(data["RELIANCE"], scan.parse_now("2026-12-10 10:00"))
        self.assertEqual(bars[-1][0], D(2026, 12, 9))
        bars_after = scan.daily_closes(data["RELIANCE"], scan.parse_now("2026-12-10 15:30"))
        self.assertEqual(bars_after[-1][0], D(2026, 12, 10))

    def test_daily_emits_level_for_entry_watchlist_and_survives_morning_volume_reset(self):
        entry_mod = load("trader-entry", "entry")
        data, _ = scan.load_offline(os.path.join(SDIR, "daily-spark-nse.json"))
        # Simulate 09:16 IST when Yahoo resets regularMarketVolume to early morning prints (12,000)
        morning = {k: dict(v, meta=dict(v["meta"], regularMarketVolume=12000)) for k, v in data.items()}
        hits, counts, _ = scan.scan_daily(morning, ["RELIANCE", "INFY"], scan.parse_now("2026-12-11 09:16"), 20.0, 500000)
        self.assertEqual(len(hits), 2)
        self.assertTrue(all(isinstance(h.get("level"), float) and h["level"] > 0 for h in hits))

        # End-to-end handoff: trader-scanner daily watchlist -> trader-entry watchlist --setup level
        with tempfile.TemporaryDirectory() as d:
            wl_path = os.path.join(d, "watchlist.json")
            with open(wl_path, "w", encoding="utf-8") as fh:
                json.dump({"hits": [h for h in hits if h["symbol"] == "RELIANCE"]}, fh)
            with open(os.path.join(FIX, "trader-entry", "RELIANCE-2026-12-11-5m.json"), encoding="utf-8") as src, \
                    open(os.path.join(d, "RELIANCE.json"), "w", encoding="utf-8") as dst:
                dst.write(src.read())
            out_e, err_e = io.StringIO(), io.StringIO()
            with redirect_stdout(out_e), redirect_stderr(err_e):
                rc = entry_mod.main(["watchlist", "--setup", "level", "--watchlist", wl_path,
                                     "--offline", d, "--now", "2026-12-11 10:00"])
            self.assertNotIn("needs a level", out_e.getvalue() + err_e.getvalue())
            self.assertIn("RELIANCE", out_e.getvalue())

    def test_historical_pulse_and_daily_do_not_leak_future_meta(self):
        # Pulse with future meta.regularMarketPrice on 2026-12-11 when --now is 2026-12-09 09:05 IST
        s_nsei = {
            "t": [ts("2026-12-07 09:15"), ts("2026-12-08 09:15"), ts("2026-12-09 09:15"), ts("2026-12-11 09:15")],
            "c": [24000.0, 24200.0, 24500.0, 25500.0],
            "o": None, "h": None, "l": None, "v": None,
            "meta": {"regularMarketPrice": 25500.0, "previousClose": 24500.0,
                     "regularMarketTime": ts("2026-12-11 15:30")},
        }
        s_vix = {
            "t": [ts("2026-12-07 09:15"), ts("2026-12-08 09:15"), ts("2026-12-09 09:15"), ts("2026-12-11 09:15")],
            "c": [12.0, 12.5, 18.0, 26.0],
            "o": None, "h": None, "l": None, "v": None,
            "meta": {"regularMarketPrice": 26.0, "previousClose": 18.0,
                     "regularMarketTime": ts("2026-12-11 15:30")},
        }
        rows, vix_val, regime = scan.build_pulse({"^NSEI": s_nsei, "^INDIAVIX": s_vix},
                                                 now_utc=scan.parse_now("2026-12-09 09:05"))
        nsei_row = [r for r in rows if r["symbol"] == "^NSEI"][0]
        self.assertEqual(nsei_row["price"], 24200.0)
        self.assertEqual(nsei_row["prev_close"], 24000.0)
        self.assertEqual(vix_val, 12.5)
        self.assertIn("low", regime)

        # Daily scan with spark (no per-bar volume) and future meta.regularMarketTime must not pass via future meta volume
        data, _ = scan.load_offline(os.path.join(SDIR, "daily-spark-nse.json"))
        future_meta = {
            k: dict(v, v=None, meta=dict(v["meta"], regularMarketVolume=9000000,
                                         regularMarketTime=ts("2026-12-15 15:30")))
            for k, v in data.items()
        }
        hits, counts, _ = scan.scan_daily(future_meta, ["RELIANCE"], scan.parse_now("2026-12-10 09:05"), 20.0, 500000)
        self.assertEqual(hits, [])
        self.assertEqual(counts["illiquid"], 1)



class NseHeaders(unittest.TestCase):
    def test_nse_archive_gets_browser_user_agent_yahoo_keeps_ours(self):
        import unittest.mock as mock
        seen = []

        def fake_urlopen(req, timeout=None):
            seen.append(req)
            raise urllib.error.URLError("offline")

        with mock.patch.object(scan.urllib.request, "urlopen", fake_urlopen):
            for url in (scan.NSE_UNIVERSE_URLS["nifty50"][1], "https://query2.finance.yahoo.com/x"):
                with self.assertRaises(urllib.error.URLError):
                    scan.http_get(url)
        self.assertIn("Chrome/", seen[0].get_header("User-agent"))
        self.assertIn("day-trader-skill", seen[1].get_header("User-agent"))


if __name__ == "__main__":
    unittest.main()
