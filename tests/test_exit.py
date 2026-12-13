import io
import json
import os
import shutil
import tempfile
import unittest
from contextlib import redirect_stdout, redirect_stderr
from decimal import Decimal

from _load import load, ROOT, FIX

exitp = load("trader-exit", "exit")
entryp = load("trader-entry", "entry")
REL_5M = os.path.join(FIX, "trader-entry", "RELIANCE-2026-12-11-5m.json")


def run(mod, argv):
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = mod.main(argv)
    return code, out.getvalue(), err.getvalue()


def c(entry_px, stop, target="2R", oh=1284.0, ol=1272.0, atr=None, n=None):
    sr, sp = exitp.parse_stop(stop)
    tr, tp = exitp.parse_target(target)
    return exitp.compute(entry_px, sr, sp, tr, tp, oh, ol, atr, n)


class NseTicksAndMath(unittest.TestCase):
    def test_nse_tick_rounding_by_price_band(self):
        # ₹1,000-5,000 -> ₹0.10 tick (NSE bands since Apr 2025); stop rounds DOWN away from entry
        p = c(1285.50, "or-mid", "1R", 1284.03, 1272.00)
        # midpoint = 1278.015 -> floor to ₹0.10 tick = 1278.00
        self.assertEqual(p["stop"], Decimal("1278.00"))
        self.assertEqual(p["risk"], Decimal("7.50"))
        self.assertEqual(p["target"], Decimal("1293.00"))
        self.assertEqual(p["tick_size"], Decimal("0.10"))

        # entry just over ₹1,000: stop below ₹1,000 still uses the entry's ₹0.10 grid
        p3 = c(1001.00, "pct:0.3", "2R", None, None)
        self.assertEqual(p3["tick_size"], Decimal("0.10"))
        self.assertEqual(p3["stop"], Decimal("997.90"))
        self.assertEqual(p3["target"], Decimal("1007.20"))

        # ₹250-1,000 -> ₹0.05, ₹5,000-10,000 -> ₹0.50
        self.assertEqual(c(612.33, "pct:1", "2R", None, None)["tick_size"], Decimal("0.05"))
        p4 = c(6120.40, "pct:1", "2R", None, None)
        self.assertEqual(p4["tick_size"], Decimal("0.50"))
        self.assertEqual(p4["entry"], Decimal("6120.50"))
        self.assertEqual(p4["stop"] % Decimal("0.50"), 0)

        # Below ₹250 -> ₹0.01 tick
        p2 = c(120.18, "price:118.019", "1R", None, None)
        self.assertEqual(p2["tick_size"], Decimal("0.01"))
        self.assertEqual(p2["stop"], Decimal("118.01"))
        self.assertEqual(p2["risk"], Decimal("2.17"))
        self.assertEqual(p2["target"], Decimal("122.35"))

    def test_other_stops_and_refusals(self):
        p = c(1285.50, "or-low", "2R")
        self.assertEqual((p["stop"], p["risk"], p["target"]),
                         (Decimal("1272.00"), Decimal("13.50"), Decimal("1312.50")))
        p = c(1285.50, "pct:1", "1.5R")
        self.assertEqual(p["stop"], Decimal("1272.60"))  # 1272.645 floored to 0.05 tick
        with self.assertRaises(exitp.PlanError):
            c(1285.50, "price:1285.50")
        with self.assertRaises(exitp.PlanError):
            c(1285.50, "price:1285.30")  # < 0.05% risk


class Cli(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.cwd = os.getcwd()
        os.chdir(self.d)
        os.mkdir("trader")

    def tearDown(self):
        os.chdir(self.cwd)
        shutil.rmtree(self.d)

    def test_plan_cli_ist_and_flat_by_1515(self):
        code, text, err = run(exitp, [
            "plan", "--symbol", "RELIANCE.NS", "--entry", "1285.50",
            "--or-high", "1284.00", "--or-low", "1272.00",
            "--time", "10:00 AM", "--entry-bar", "8", "--date", "2026-12-11",
            "--stop", "or-mid", "--target", "1R", "--now", "2026-12-11 10:01", "--write",
        ])
        self.assertEqual(code, 0, err)
        self.assertIn("NSE exit plan: RELIANCE long (MIS)", text)
        self.assertIn("Flat by       15:15 IST", text)
        self.assertIn("Est. MIS cost", text)
        with open(os.path.join("trader", "plan.json"), encoding="utf-8") as fh:
            p = json.load(fh)
        self.assertEqual(p["exchange"], "NSE")
        self.assertEqual(p["symbol"], "RELIANCE")
        self.assertEqual(p["stop"], 1278.0)
        self.assertEqual(p["target"], 1293.0)
        self.assertEqual(p["flat_by"], "15:15")

        # Past NSE 15:30 close refused
        c_bad, _, err_bad = run(exitp, [
            "plan", "--symbol", "RELIANCE", "--entry", "1285.50", "--stop", "pct:1",
            "--date", "2026-12-11", "--flat-by", "15:45", "--now", "2026-12-11 10:01",
        ])
        self.assertEqual(c_bad, 1)
        self.assertIn("after the 3:30 PM NSE close", err_bad)

        # Past broker MIS square-off (15:25) emits warning
        c_warn, out_warn, _ = run(exitp, [
            "plan", "--symbol", "RELIANCE", "--entry", "1285.50", "--stop", "pct:1",
            "--date", "2026-12-11", "--flat-by", "15:25", "--now", "2026-12-11 10:01", "--json",
        ])
        self.assertEqual(c_warn, 0)
        self.assertTrue(any("15:20" in w for w in json.loads(out_warn)["warnings"]))

    def test_entry_to_plan_atr_show_and_refusals(self):
        # End-to-end: trader-entry writes trader/entry.json -> trader-exit reads it
        rc_e, _, err_e = run(entryp, ["check", "RELIANCE", "--offline", REL_5M, "--min-volume-x", "1.5",
                                      "--now", "2026-12-11 10:00", "--write", "trader/entry.json"])
        self.assertEqual(rc_e, 0, err_e)

        # ATR stop from offline 5m NSE bars carries entry window and min_volume_x into plan.json
        rc_atr, out_atr, err_atr = run(exitp, [
            "plan", "--from", "trader/entry.json", "--stop", "atr:1.5", "--target", "2R",
            "--offline", REL_5M, "--now", "2026-12-11 10:01", "--write", "trader/plan.json", "--json",
        ])
        self.assertEqual(rc_atr, 0, err_atr)
        doc = json.loads(out_atr)
        self.assertGreater(doc["atr"], 0)
        self.assertEqual(doc["atr_bars"], 9)  # bars 0..8
        self.assertLess(doc["stop"], doc["entry"])
        self.assertEqual(doc["reward_risk"], 2.0)
        self.assertEqual((doc["no_entries_before"], doc["no_entries_after"], doc["min_volume_x"]),
                         ("09:30", "15:00", 1.5))

        # show subcommand on current day and next day (stale note)
        rc_s, out_s, err_s = run(exitp, ["show", "--plan", "trader/plan.json", "--now", "2026-12-11 10:05"])
        self.assertEqual(rc_s, 0, err_s)
        self.assertIn("NSE exit plan: RELIANCE long (MIS)", out_s)
        rc_s2, out_s2, _ = run(exitp, ["show", "--plan", "trader/plan.json", "--now", "2026-12-14 10:05"])
        self.assertEqual(rc_s2, 0)
        self.assertIn("not today", out_s2)

        # Missing plan returns 1
        rc_miss, _, _ = run(exitp, ["show", "--plan", "trader/nope.json"])
        self.assertEqual(rc_miss, 1)

        # Short side refused; level setup without --stop refused; min_reward_risk warns
        rc_short, _, err_short = run(exitp, ["plan", "--symbol", "RELIANCE", "--entry", "1285.5",
                                             "--side", "short", "--stop", "pct:1"])
        self.assertEqual(rc_short, 1)
        self.assertIn("longs only", err_short)

        rc_lvl, _, err_lvl = run(exitp, ["plan", "--symbol", "RELIANCE", "--entry", "1285.5", "--setup", "level"])
        self.assertEqual(rc_lvl, 1)
        self.assertIn("give --stop", err_lvl)

        rc_rr, out_rr, _ = run(exitp, ["plan", "--symbol", "RELIANCE", "--entry", "1285.5",
                                       "--stop", "pct:1", "--target", "0.5R",
                                       "--date", "2026-12-11", "--now", "2026-12-11 10:01", "--json"])
        self.assertEqual(rc_rr, 0)
        self.assertTrue(any("min_reward_risk" in w for w in json.loads(out_rr)["warnings"]))

        # --entry on a triggered entry.json preserves entry_time & entry_bar for timemachine,
        # --tick-size overrides monthly NSE tick, and multi-session chart supplies 14-bar ATR at 09:20
        tm_mod = load("trader-timemachine", "timemachine")
        rc_adj, out_adj, err_adj = run(exitp, [
            "plan", "--from", "trader/entry.json", "--entry", "985.04", "--stop", "price:975.04",
            "--target", "2R", "--tick-size", "0.10", "--now", "2026-12-11 10:01", "--json",
        ])
        self.assertEqual(rc_adj, 0, err_adj)
        adj_doc = json.loads(out_adj)
        self.assertEqual((adj_doc["entry_time"], adj_doc["entry_bar"], adj_doc["tick_size"], adj_doc["entry"]),
                         ("10:00 AM", 8, 0.1, 985.0))
        self.assertEqual(tm_mod.normalize_plan(adj_doc)["entry_bar"], 8)

        # Multi-session chart at 09:20 IST (only 1 bar today) uses prior-session bars for 14-bar ATR
        t_prev = entryp.ts_of(entryp.parse_now("2026-12-10 14:00"))
        stamps = [t_prev + 300 * i for i in range(15)] + [entryp.ts_of(entryp.parse_now("2026-12-11 09:15"))]
        multi = json.dumps({"chart": {"result": [{
            "meta": {"symbol": "RELIANCE.NS", "regularMarketTime": stamps[-1] + 300},
            "timestamp": stamps,
            "indicators": {"quote": [{"open": [1280.0] * 16, "high": [1282.0] * 16,
                                      "low": [1278.0] * 16, "close": [1280.0] * 16, "volume": [1000] * 16}]},
        }]}})
        with open("trader/multi.json", "w", encoding="utf-8") as fh:
            fh.write(multi)
        rc_m, out_m, err_m = run(exitp, [
            "plan", "--symbol", "RELIANCE", "--entry", "1285.5", "--time", "9:20 AM", "--entry-bar", "0",
            "--date", "2026-12-11", "--stop", "atr:1.5", "--offline", "trader/multi.json",
            "--now", "2026-12-11 09:21", "--json",
        ])
        self.assertEqual(rc_m, 0, err_m)
        self.assertEqual(json.loads(out_m)["atr_bars"], 14)

    def test_skill_doc_has_safety(self):
        with open(os.path.join(ROOT, "trader-exit", "SKILL.md"), encoding="utf-8") as fh:
            text = fh.read()
        self.assertTrue(text.startswith("---\nname: trader-exit\n"))
        self.assertNotIn("\u2014", text)


if __name__ == "__main__":
    unittest.main()
