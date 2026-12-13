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
        for r in ("yes", "Yes.", "YES", "y", "yes 40 RELIANCE", "yes 1278"):
            self.assertTrue(ticket.parse_yes(r, o, ["RELIANCE", "TCS"])[0], r)
        for r in ("", "sure", "ok", "yes to all", "yes TCS", "yes 50 RELIANCE", "yes?", "no", "yes, wait"):
            self.assertFalse(ticket.parse_yes(r, o, ["RELIANCE", "TCS"])[0], r)

    def test_max_loss_uses_the_sl_limit_not_the_trigger(self):
        o = sample_order()
        sl = o["stop_loss"]
        self.assertEqual((sl["order_type"], sl["trigger_price"]), ("SL", 1278.0))
        self.assertLess(sl["price"], 1278.0)
        gross, net, stop = ticket.max_loss(o)
        self.assertEqual(stop, 1278.0)
        self.assertEqual(gross, round(40 * (1285.5 - sl["price"]), 2))
        self.assertGreater(gross, o["plan"]["max_loss"])
        self.assertGreater(net, gross)
        self.assertIn("if the SL fills at its", ticket.plain(o))
        # an SL-M leg has no limit: the trigger is the reference
        slm = dict(o, stop_loss=dict(sl, order_type="SL-M"))
        self.assertEqual(ticket.max_loss(slm)[0], 300.0)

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
        self.assertIn("BUY 40 NSE:RELIANCE (MIS)", text)
        self.assertIn("est. round-trip charges", text)
        self.assertIn("DO NOT call live Kite" if "DO NOT" in text else "live Kite MCP tools will NOT be called", text)

        # Explicit yes required
        self.assertEqual(run(self.args("approve", "--index", "1", "--reply", "sure"))[0], 1)
        code, text, _ = run(self.args("approve", "--index", "1", "--reply", "yes"))
        self.assertEqual(code, 0)
        self.assertIn("DO NOT call live Kite MCP order tools", text)

        # Record simulated paper fill
        code, text, _ = run(self.args("result", "--index", "1", "--status", "placed",
                                      "--filled-qty", "40", "--filled-price", "1285.50",
                                      "--portfolio", self.pf, now="2026-12-11 10:01"))
        self.assertEqual(code, 0)
        with open(self.pf, encoding="utf-8") as fh:
            pf = json.load(fh)
        self.assertEqual(pf["currency"], "INR")
        self.assertEqual(pf["cash"], 48580.0)
        self.assertEqual(pf["positions"][0]["shares"], 40)

        # Flatten before 15:15 IST
        late = "2026-12-11 15:15"
        code, text, _ = run(["flatten", "--symbol", "RELIANCE", "--orders", self.orders, "--portfolio", self.pf,
                             "--plan", self.none, "--config", self.cfg, "--now", late])
        self.assertEqual(code, 0)
        self.assertIn("Cancel any open SL or Target SELL orders", text)
        self.assertEqual(self.run_risk(now=late), 0)
        self.assertEqual(run(self.args("approve", "--index", "1", "--reply", "yes sell 40 RELIANCE", now=late))[0], 0)
        self.assertEqual(run(self.args("result", "--index", "1", "--status", "placed",
                                       "--filled-qty", "40", "--filled-price", "1293.00",
                                       "--portfolio", self.pf, now="2026-12-11 15:16"))[0], 0)
        with open(self.pf, encoding="utf-8") as fh:
            pf2 = json.load(fh)
        self.assertEqual(pf2["positions"], [])
        self.assertEqual(pf2["cash"], 100300.0)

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
                                         "--filled-qty", "40", "--filled-price", "1285.50",
                                         "--portfolio", self.pf))
        self.assertEqual(rc_ok, 0, err_ok)


if __name__ == "__main__":
    unittest.main()
