import io
import json
import os
import shutil
import tempfile
import unittest
from contextlib import redirect_stdout, redirect_stderr

from _load import load, ROOT

ticket = load("trader-broker", "ticket")
check = load("trader-risk", "check")
size = load("trader-budget", "size")

CFG_PATH = os.path.join(ROOT, "trader-budget", "config.example.json")
NOW = "2026-12-11 10:00"
TODAY = "2026-12-11"


def sample_order():
    with open(CFG_PATH, encoding="utf-8") as fh:
        c = json.load(fh)
    c["max_loss_per_trade_inr"] = 300
    plan = {
        "symbol": "RELIANCE", "side": "buy", "product": "MIS", "date": TODAY, "setup": "orb",
        "entry": 1285.50, "entry_time": "10:00 AM", "stop": 1278.00, "target": 1293.00,
        "stop_label": "opening-range midpoint", "target_label": "1R", "flat_by": "15:15",
    }
    return size.kite_order(size.size_trade(plan, c, today=TODAY))


def run(argv):
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = ticket.main(argv)
    return code, out.getvalue(), err.getvalue()


class ExplicitYesAndConfig(unittest.TestCase):
    def test_explicit_yes_rules(self):
        o = sample_order()
        for r in ("yes", "Yes.", "YES", "y", "yes 34 RELIANCE", "yes 1278"):
            self.assertTrue(ticket.parse_yes(r, o, ["RELIANCE", "TCS"])[0], r)
        for r in ("", "sure", "ok", "yes to all", "yes TCS", "yes 50 RELIANCE", "yes?", "no", "yes, wait"):
            self.assertFalse(ticket.parse_yes(r, o, ["RELIANCE", "TCS"])[0], r)

    def test_max_loss_uses_the_sl_limit_not_the_trigger(self):
        o = sample_order()
        sl = o["stop_loss"]
        self.assertEqual(o["quantity"], 34)
        self.assertEqual((sl["order_type"], sl["trigger_price"]), ("SL", 1278.0))
        self.assertLess(sl["price"], 1278.0)
        gross, net, stop = ticket.max_loss(o)
        self.assertEqual(stop, 1278.0)
        self.assertEqual(gross, round(34 * (1285.5 - sl["price"]), 2))
        self.assertEqual(gross, o["plan"]["max_loss"])
        self.assertLessEqual(gross, 300.0)
        self.assertGreater(net, gross)
        self.assertIn("if the SL fills at its", ticket.plain(o))
        # an SL-M leg has no limit: the trigger is the reference (34 x 7.50 = 255.0)
        slm = dict(o, stop_loss=dict(sl, order_type="SL-M"))
        self.assertEqual(ticket.max_loss(slm)[0], 255.0)

    def test_flatten_sells_only_the_matching_product_and_ignores_another_symbols_plan(self):
        with tempfile.TemporaryDirectory() as d:
            pf_path, orders, plan_path = (os.path.join(d, f) for f in ("pf.json", "orders.json", "plan.json"))
            cfg = {"budget": 200000, "product": "MIS"}
            ticket.apply_fill(pf_path, cfg, "RELIANCE", "BUY", 10, 1280.0, "2026-12-01", "CNC")
            ticket.apply_fill(pf_path, cfg, "RELIANCE", "BUY", 40, 1285.5, TODAY, "MIS")
            with open(plan_path, "w", encoding="utf-8") as fh:
                json.dump({"symbol": "TCS", "product": "CNC", "flat_by": "15:00"}, fh)
            cfg_path = os.path.join(d, "config.json")
            with open(cfg_path, "w", encoding="utf-8") as fh:
                json.dump(cfg, fh)
            code, text, err = run(["flatten", "--symbol", "RELIANCE", "--orders", orders, "--portfolio", pf_path,
                                   "--plan", plan_path, "--config", cfg_path, "--now", "2026-12-11 15:10"])
            self.assertEqual(code, 0, err)
            with open(orders, encoding="utf-8") as fh:
                o = json.load(fh)["orders"][0]
            self.assertEqual((o["product"], o["quantity"]), ("MIS", 40))
            self.assertIn("flat by 15:15", text)  # TCS plan's flat_by is not used either
            self.assertIn("Leaves 10 CNC shares untouched", text)

            # selling the MIS fill consumes the MIS lot, not the older CNC lot
            pf = ticket.apply_fill(pf_path, cfg, "RELIANCE", "SELL", 40, 1290.0, TODAY, "MIS")
            self.assertEqual([(l["product"], l["shares"]) for l in pf["positions"][0]["lots"]], [("CNC", 10)])

    def test_desktop_config_points_to_zerodha_kite_mcp(self):
        with open(os.path.join(ROOT, "trader-broker", "claude_desktop_config.example.json"), encoding="utf-8") as fh:
            srv = json.load(fh)["mcpServers"]["kite"]
        self.assertEqual(srv["command"], "npx")
        self.assertIn("https://mcp.kite.trade/mcp", srv["args"])


class PaperAndLiveFlow(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.orders = os.path.join(self.d, "orders.json")
        with open(self.orders, "w", encoding="utf-8") as fh:
            json.dump({"orders": [sample_order()]}, fh)
        self.cfg = os.path.join(self.d, "config.json")
        shutil.copy(CFG_PATH, self.cfg)
        self.risk = os.path.join(self.d, "state", "risk.json")
        self.state = os.path.join(self.d, "state", "broker.json")
        self.pf = os.path.join(self.d, "portfolio.json")
        self.none = os.path.join(self.d, "none")

    def tearDown(self):
        shutil.rmtree(self.d)

    def args(self, *extra, **kw):
        return list(extra) + ["--orders", self.orders, "--config", self.cfg, "--risk", self.risk,
                              "--state", self.state, "--now", kw.get("now", NOW)]

    def run_risk(self, now=NOW):
        with redirect_stdout(io.StringIO()):
            return check.main(["--orders", self.orders, "--config", self.cfg, "--portfolio", self.pf,
                               "--prices", self.none, "--state", self.state, "--now", now, "--out", self.risk])

    def test_paper_ledger_three_gate_flow_and_flatten(self):
        # Not ready before risk check
        self.assertEqual(run(self.args("show"))[0], 1)
        self.assertEqual(run(self.args("approve", "--index", "1", "--reply", "yes"))[0], 1)

        # Risk passes
        self.assertEqual(self.run_risk(), 0)
        code, text, _ = run(self.args("show", "--index", "1"))
        self.assertEqual(code, 0)
        self.assertIn("LOCAL PAPER LEDGER", text)
        self.assertIn("BUY 34 NSE:RELIANCE (MIS)", text)
        self.assertIn("est. round-trip charges", text)
        self.assertIn("DO NOT call live Kite" if "DO NOT" in text else "live Kite MCP tools will NOT be called", text)

        # Explicit yes required
        self.assertEqual(run(self.args("approve", "--index", "1", "--reply", "sure"))[0], 1)
        code, text, _ = run(self.args("approve", "--index", "1", "--reply", "yes"))
        self.assertEqual(code, 0)
        self.assertIn("DO NOT call live Kite MCP order tools", text)

        # Record simulated paper fill (cash debits gross cost + Zerodha 2026 MIS buy-leg charges)
        code, text, _ = run(self.args("result", "--index", "1", "--status", "placed",
                                      "--filled-qty", "34", "--filled-price", "1285.50",
                                      "--portfolio", self.pf, now="2026-12-11 10:01"))
        self.assertEqual(code, 0)
        with open(self.pf, encoding="utf-8") as fh:
            pf = json.load(fh)
        buy_ch = ticket.leg_charges("BUY", 1285.50, 34, "MIS", "NSE")["total"]
        self.assertEqual(pf["currency"], "INR")
        self.assertEqual(pf["cash"], round(100000.0 - 34 * 1285.50 - buy_ch, 2))
        self.assertEqual(pf["positions"][0]["shares"], 34)

        # Flatten before 15:15 IST
        late = "2026-12-11 15:15"
        code, text, _ = run(["flatten", "--symbol", "RELIANCE", "--orders", self.orders, "--portfolio", self.pf,
                             "--plan", self.none, "--config", self.cfg, "--now", late])
        self.assertEqual(code, 0)
        self.assertIn("Cancel any open SL or Target SELL orders", text)
        self.assertEqual(self.run_risk(now=late), 0)
        self.assertEqual(run(self.args("approve", "--index", "1", "--reply", "yes sell 34 RELIANCE", now=late))[0], 0)
        self.assertEqual(run(self.args("result", "--index", "1", "--status", "placed",
                                       "--filled-qty", "34", "--filled-price", "1293.00",
                                       "--portfolio", self.pf, now="2026-12-11 15:16"))[0], 0)
        sell_ch = ticket.leg_charges("SELL", 1293.00, 34, "MIS", "NSE")["total"]
        rt_ch = size.indian_charges(1285.50, 1293.00, 34, "MIS", "NSE")["total"]
        self.assertAlmostEqual(buy_ch + sell_ch, rt_ch, delta=0.02)
        with open(self.pf, encoding="utf-8") as fh:
            pf2 = json.load(fh)
        self.assertEqual(pf2["positions"], [])
        self.assertEqual(pf2["cash"], round(100000.0 + 34 * (1293.00 - 1285.50) - buy_ch - sell_ch, 2))

    def test_live_kite_mode_prints_place_order_json(self):
        with open(self.cfg, encoding="utf-8") as fh:
            c = json.load(fh)
        c["paper"] = False
        with open(self.cfg, "w", encoding="utf-8") as fh:
            json.dump(c, fh)
        self.assertEqual(self.run_risk(), 0)
        code, text, _ = run(self.args("show", "--index", "1"))
        self.assertEqual(code, 0)
        self.assertIn("LIVE ACCOUNT, REAL MONEY", text)
        self.assertIn("Kite place_order", text)
        self.assertIn("NOT OCO", text)

        # JSON mode outputs clean Kite place_order tool_input without why/plan
        c_j, out_j, _ = run(self.args("show", "--index", "1", "--json"))
        self.assertEqual(c_j, 0)
        j = json.loads(out_j)
        self.assertEqual(j["tool"], "place_order")
        self.assertNotIn("why", j["tool_input"])
        self.assertNotIn("plan", j["tool_input"])
        self.assertIn("stop_loss", j["exit_legs"])

    def test_edited_order_stale_risk_decline_and_fifo_fill(self):
        self.assertEqual(self.run_risk(), 0)

        # Editing quantity invalidates the fingerprint -> NOT READY
        with open(self.orders, encoding="utf-8") as fh:
            doc = json.load(fh)
        doc["orders"][0]["quantity"] = 41
        with open(self.orders, "w", encoding="utf-8") as fh:
            json.dump(doc, fh)
        c_ed, out_ed, _ = run(self.args("show", "--index", "1"))
        self.assertEqual(c_ed, 1)
        self.assertIn("NOT READY", out_ed)

        # Restore original order and test yesterday's risk check rejected
        doc["orders"][0]["quantity"] = 40
        with open(self.orders, "w", encoding="utf-8") as fh:
            json.dump(doc, fh)
        c_old, out_old, _ = run(self.args("show", "--index", "1", now="2026-12-14 10:00"))
        self.assertEqual(c_old, 1)
        self.assertIn("not today", out_old)

        # Result without prior approval refused
        self.assertEqual(run(self.args("result", "--index", "1", "--status", "placed"))[0], 1)

        # Decline is logged and marks order DONE
        c_dec, out_dec, _ = run(self.args("decline", "--index", "1", "--reply", "no"))
        self.assertEqual(c_dec, 0)
        self.assertIn("Nothing was sent", out_dec)
        self.assertEqual(run(self.args("show", "--index", "1"))[0], 1)

        # log subcommand prints today's decisions
        c_log, out_log, _ = run(["log", "--state", self.state, "--now", NOW])
        self.assertEqual(c_log, 0)
        self.assertIn("declined", out_log)

        # FIFO lot relief on fill sell
        ticket.apply_fill(self.pf, {"budget": 100000}, "RELIANCE", "BUY", 10, 1280.0, "2026-12-10")
        ticket.apply_fill(self.pf, {"budget": 100000}, "RELIANCE", "BUY", 10, 1290.0, "2026-12-11")
        pf = ticket.apply_fill(self.pf, {"budget": 100000}, "RELIANCE", "SELL", 12, 1300.0, "2026-12-11")
        pos = pf["positions"][0]
        self.assertEqual(pos["shares"], 8)
        self.assertEqual(len(pos["lots"]), 1)
        self.assertEqual(pos["lots"][0]["date"], "2026-12-11")
        self.assertEqual(pos["lots"][0]["shares"], 8)

    def test_failed_apply_fill_does_not_mutate_broker_state(self):
        self.assertEqual(self.run_risk(), 0)
        self.assertEqual(run(self.args("approve", "--index", "1", "--reply", "yes"))[0], 0)
        # Invalid fractional filled-qty fails apply_fill -> broker state stays "approved" so retry succeeds
        rc_bad, _, err_bad = run(self.args("result", "--index", "1", "--status", "placed",
                                           "--filled-qty", "10.5", "--filled-price", "1285.50",
                                           "--portfolio", self.pf))
        self.assertEqual(rc_bad, 1)
        self.assertIn("whole shares", err_bad)
        rc_ok, _, err_ok = run(self.args("result", "--index", "1", "--status", "placed",
                                         "--filled-qty", "34", "--filled-price", "1285.50",
                                         "--portfolio", self.pf))
        self.assertEqual(rc_ok, 0, err_ok)

    def test_risk_pass_bound_to_mode_config_freshness_window_plan_and_account(self):
        # 1. Changing plan.stop invalidates fingerprint (plan-only stop order)
        o_plan = dict(sample_order())
        o_plan["plan"] = dict(o_plan["plan"], entry_time="2:55 PM")
        o_plan.pop("stop_loss", None)
        with open(self.orders, "w", encoding="utf-8") as fh:
            json.dump({"orders": [o_plan]}, fh)
        self.assertEqual(self.run_risk(now="2026-12-11 14:55"), 0)
        o_plan_wider = dict(o_plan, plan=dict(o_plan["plan"], stop=1200.0))
        with open(self.orders, "w", encoding="utf-8") as fh:
            json.dump({"orders": [o_plan_wider]}, fh)
        rc_pl, out_pl, _ = run(self.args("show", "--index", "1", now="2026-12-11 14:56"))
        self.assertEqual(rc_pl, 1)
        self.assertIn("NOT READY", out_pl)

        # Restore order; verify paper PASS cannot be reused in LIVE mode
        with open(self.orders, "w", encoding="utf-8") as fh:
            json.dump({"orders": [o_plan]}, fh)
        self.assertEqual(run(self.args("show", "--index", "1", now="2026-12-11 14:56"))[0], 0)
        with open(self.cfg, encoding="utf-8") as fh:
            c = json.load(fh)
        c["paper"] = False
        with open(self.cfg, "w", encoding="utf-8") as fh:
            json.dump(c, fh)
        rc_mode, out_mode, _ = run(self.args("show", "--index", "1", now="2026-12-11 14:56"))
        self.assertEqual(rc_mode, 1)
        self.assertIn("paper mode, but config is now LIVE", out_mode)

        # Restore paper=True; verify risk PASS expires past no_entries_after (15:01 IST, even <15m after 14:55)
        c["paper"] = True
        with open(self.cfg, "w", encoding="utf-8") as fh:
            json.dump(c, fh)
        rc_win, out_win, _ = run(self.args("show", "--index", "1", now="2026-12-11 15:01"))
        self.assertEqual(rc_win, 1)
        self.assertIn("entry window closed", out_win)

        # Risk PASS older than 15 minutes rejected even inside entry window
        with open(self.orders, "w", encoding="utf-8") as fh:
            json.dump({"orders": [sample_order()]}, fh)
        self.assertEqual(self.run_risk(now="2026-12-11 10:00"), 0)
        rc_stale, out_stale, _ = run(self.args("show", "--index", "1", now="2026-12-11 10:20"))
        self.assertEqual(rc_stale, 1)
        self.assertIn("minutes old", out_stale)

        # Portfolio mutation after risk check invalidates readiness until check.py runs again
        ticket.apply_fill(self.pf, {"budget": 100000}, "TCS", "BUY", 10, 4000.0, TODAY, "MIS")
        rc_pf, out_pf, _ = run(self.args("show", "--index", "1", now="2026-12-11 10:05"))
        self.assertEqual(rc_pf, 1)
        self.assertIn("portfolio state changed", out_pf)

    def test_mis_sell_never_eats_cnc_lots_short_fills_work_and_cancelled_status_supported(self):
        # 1. MIS sell with allow_short=False refuses when only CNC shares are held, leaving CNC intact
        ticket.apply_fill(self.pf, {"budget": 100000, "allow_short": False}, "RELIANCE", "BUY", 20, 1280.0, TODAY, "CNC")
        with self.assertRaises(ticket.TicketError) as cm:
            ticket.apply_fill(self.pf, {"budget": 100000, "allow_short": False}, "RELIANCE", "SELL", 20, 1290.0, TODAY, "MIS")
        self.assertIn("another product", str(cm.exception))
        with open(self.pf, encoding="utf-8") as fh:
            pf_intact = json.load(fh)
        self.assertEqual([(l["product"], l["shares"]) for l in pf_intact["positions"][0]["lots"]], [("CNC", 20)])

        # 2. With allow_short=True, MIS sell opens an MIS short without touching CNC, and MIS buy covers it
        pf_short = ticket.apply_fill(self.pf, {"budget": 100000, "allow_short": True},
                                     "RELIANCE", "SELL", 15, 1290.0, TODAY, "MIS")
        self.assertEqual(sorted((l["product"], l["shares"]) for l in pf_short["positions"][0]["lots"]),
                         [("CNC", 20), ("MIS", -15)])
        pf_cov = ticket.apply_fill(self.pf, {"budget": 100000, "allow_short": True},
                                   "RELIANCE", "BUY", 15, 1275.0, TODAY, "MIS")
        self.assertEqual([(l["product"], l["shares"]) for l in pf_cov["positions"][0]["lots"]], [("CNC", 20)])

        # 3. Placed order transitioned to cancelled via result --status cancelled
        self.assertEqual(self.run_risk(now=NOW), 0)
        self.assertEqual(run(self.args("approve", "--index", "1", "--reply", "yes"))[0], 0)
        self.assertEqual(run(self.args("result", "--index", "1", "--status", "placed"))[0], 0)
        self.assertEqual(run(self.args("result", "--index", "1", "--status", "cancelled"))[0], 0)
        # Re-checking risk allows placing RELIANCE again because cancelled placement was released
        self.assertEqual(self.run_risk(now="2026-12-11 10:02"), 0)


if __name__ == "__main__":
    unittest.main()
