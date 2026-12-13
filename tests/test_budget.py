import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout, redirect_stderr

from _load import load, ROOT, FIX

size = load("trader-budget", "size")

CFG = os.path.join(ROOT, "trader-budget", "config.example.json")
TARGETS = os.path.join(ROOT, "trader-budget", "targets.example.json")
PLAN_FIX = os.path.join(FIX, "trader-budget", "plan-reliance.json")
TOP5_FIX = os.path.join(FIX, "trader-budget", "nifty50-top5.json")
NOW = "2026-12-11 10:00"
TODAY = "2026-12-11"
PRICES = {"HDFCBANK": 1750.0, "RELIANCE": 1285.5, "ICICIBANK": 1320.0, "INFY": 1950.0, "TCS": 4120.0}

with open(PLAN_FIX, encoding="utf-8") as _fh:
    SAMPLE_PLAN = json.load(_fh)


def cfg(**over):
    with open(CFG, encoding="utf-8") as fh:
        c = json.load(fh)
    c.update(over)
    return c


def plan(**over):
    p = dict(SAMPLE_PLAN)
    p.update(over)
    return p


def run(argv):
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = size.main(argv)
    return code, out.getvalue(), err.getvalue()


class NseSizingAndCharges(unittest.TestCase):
    def test_exact_indian_mis_and_cnc_charges(self):
        # 50 shares RELIANCE bought at 1285.50, sold at 1293.00 (MIS)
        ch = size.indian_charges(1285.50, 1293.00, 50, "MIS")
        # buy_val = 64275, sell_val = 64650, turnover = 128925
        # brokerage = min(20, 19.2825) + min(20, 19.395) = 38.68
        # stt = 0.025% * 64650 = 16.16
        # exchange_txn = 0.00307% * 128925 = 3.96
        # sebi = 0.0001% * 128925 = 0.13
        # stamp = 0.003% * 64275 = 1.93
        # gst = 18% * (38.68 + 3.96 + 0.13) = 7.70
        self.assertEqual(ch["brokerage"], 38.68)
        self.assertEqual(ch["stt"], 16.16)
        self.assertEqual(ch["exchange_txn"], 3.96)
        self.assertEqual(ch["sebi"], 0.13)
        self.assertEqual(ch["stamp"], 1.93)
        self.assertEqual(ch["gst"], 7.70)
        self.assertEqual(ch["dp"], 0.0)
        self.assertEqual(ch["total"], 68.56)
        # BSE transaction fee is 0.00375%: 128925 x 0.0000375 = 4.83
        self.assertEqual(size.indian_charges(1285.50, 1293.00, 50, "MIS", "BSE")["exchange_txn"], 4.83)
        self.assertGreater(ch["breakeven"], 1285.50)

        cnc = size.indian_charges(1285.50, 1293.00, 50, "CNC")
        self.assertEqual(cnc["brokerage"], 0.0)
        self.assertEqual(cnc["stt"], 128.93)  # 0.1% both sides
        self.assertEqual(cnc["dp"], 15.34)  # Zerodha DP charge on the delivery sell
        self.assertEqual(cnc["total"], round(sum(cnc[k] for k in ("stt", "exchange_txn", "sebi", "stamp", "gst",
                                                                   "dp")), 2))

    def test_reliance_sizes_in_inr_with_net_rr_and_kite_legs(self):
        # ₹1,00,000 budget, ₹1,000 max loss -> SL limit 1276.70 gives ₹8.80/sh worst SL-limit risk
        # (max loss allows 113 shares), position cap 75% (₹75,000) / ₹1,285.50 = 58 shares (binds!)
        s = size.size_trade(plan(), cfg(), today=TODAY)
        self.assertEqual(s["qty"], 58)
        self.assertEqual(s["bound_by"], "position cap")
        self.assertEqual(s["stop_limit"], 1276.7)
        self.assertEqual(s["trigger_max_loss"], 435.0)
        self.assertEqual(s["max_loss"], 510.4)
        self.assertGreater(s["net_max_loss"], s["max_loss"])
        self.assertLess(s["net_reward_risk"], s["reward_risk"])

        # Smaller max loss (₹300) binds on worst SL-limit risk: floor(300 / 8.80) = 34 shares (₹299.20 <= ₹300)
        s2 = size.size_trade(plan(), cfg(max_loss_per_trade_inr=300), today=TODAY)
        self.assertEqual((s2["qty"], s2["bound_by"], s2["max_loss"]), (34, "max loss", 299.2))

        order = size.kite_order(s2)
        self.assertEqual(order["exchange"], "NSE")
        self.assertEqual(order["tradingsymbol"], "RELIANCE")
        self.assertEqual(order["transaction_type"], "BUY")
        self.assertEqual(order["quantity"], 34)
        self.assertEqual(order["product"], "MIS")
        self.assertEqual(order["order_type"], "MARKET")
        self.assertEqual(order["stop_loss"]["order_type"], "SL")
        self.assertEqual(order["stop_loss"]["trigger_price"], 1278.0)
        self.assertEqual(order["stop_loss"]["price"], 1276.7)
        self.assertEqual(order["take_profit"]["order_type"], "LIMIT")
        self.assertEqual(order["take_profit"]["price"], 1293.0)
        self.assertIn("charges", order)
        rep = size.plan_report(s2, order)
        self.assertIn("Conditional max loss if SL fills at limit", rep)
        self.assertIn("does not fill", rep)

    def test_refusals_zero_shares_and_stale_day(self):
        s = size.size_trade(plan(stop=100.0), cfg(max_loss_per_trade_inr=500), today=TODAY)
        self.assertEqual(s["qty"], 0)
        self.assertIsNone(size.kite_order(s))
        with self.assertRaises(size.SizeError):
            size.size_trade(plan(), cfg(), today="2026-12-14")
        with self.assertRaises(size.SizeError):
            size.size_trade(plan(), cfg(blocked=["RELIANCE"]), today=TODAY)

    def test_cli_plan_and_cnc_weights_mode(self):
        with tempfile.TemporaryDirectory() as d:
            pfile = os.path.join(d, "plan.json")
            with open(pfile, "w", encoding="utf-8") as fh:
                json.dump(SAMPLE_PLAN, fh)
            out = os.path.join(d, "orders.json")
            code, text, err = run(["--plan", pfile, "--config", CFG, "--portfolio", os.path.join(d, "none"),
                                   "--now", NOW, "--write", out])
            self.assertEqual(code, 0, err)
            self.assertIn("Exact Indian MIS round-trip charges", text)
            self.assertIn("NOT OCO", text)
            self.assertNotIn("\u2014", text)
            with open(out, encoding="utf-8") as fh:
                doc = json.load(fh)
            self.assertEqual(doc["exchange"], "NSE")
            self.assertEqual(doc["currency"], "INR")
            self.assertEqual(doc["orders"][0]["tradingsymbol"], "RELIANCE")

            # CNC whole-share weights split using fixture
            pr_file = os.path.join(d, "prices.json")
            with open(pr_file, "w", encoding="utf-8") as fh:
                json.dump({"prices": PRICES}, fh)
            code2, text2, err2 = run(["--targets", TOP5_FIX, "--config", CFG, "--prices", pr_file,
                                      "--now", NOW, "--json"])
            self.assertEqual(code2, 0, err2)
            j = json.loads(text2)
            self.assertTrue(all(o["product"] == "CNC" and o["exchange"] == "NSE" for o in j["orders"]))
            self.assertTrue(all(isinstance(o["quantity"], int) and o["quantity"] > 0 for o in j["orders"]))

    def test_all_four_limits_can_bind_plus_limit_order_and_fresh_price(self):
        # 1. max loss binds on worst SL-limit risk (1285.50 - 1276.70 = 8.80 -> 34 shares)
        s_loss = size.size_trade(plan(), cfg(max_loss_per_trade_inr=300), today=TODAY)
        self.assertEqual((s_loss["bound_by"], s_loss["qty"]), ("max loss", 34))
        # 2. position cap binds
        s_pos = size.size_trade(plan(), cfg(max_position_pct=20, max_order_inr=75000), today=TODAY)
        self.assertEqual(s_pos["bound_by"], "position cap")
        self.assertEqual(s_pos["qty"], int(20000 // 1285.5))
        # 3. max order binds
        s_ord = size.size_trade(plan(), cfg(max_order_inr=10000), today=TODAY)
        self.assertEqual(s_ord["bound_by"], "max order")
        self.assertEqual(s_ord["qty"], int(10000 // 1285.5))
        # 4. portfolio cash binds
        s_cash = size.size_trade(plan(), cfg(), cash=25000.0, today=TODAY)
        self.assertEqual(s_cash["bound_by"], "cash")
        self.assertEqual(s_cash["qty"], int((25000.0 - 10000.0) // 1285.5))

        # LIMIT order rounds to the ₹0.10 NSE tick of the ₹1,000-5,000 band and emits LIMIT order_type
        s_lim = size.size_trade(plan(), cfg(max_loss_per_trade_inr=300), limit=1285.07, today=TODAY)
        o_lim = size.kite_order(s_lim)
        self.assertEqual(o_lim["order_type"], "LIMIT")
        self.assertEqual(o_lim["price"], 1285.1)
        self.assertEqual(s_lim["tick_size"], 0.1)
        sl_price = o_lim["stop_loss"]["price"]
        self.assertAlmostEqual(round(sl_price * 10) / 10.0, sl_price, places=6)
        self.assertLess(sl_price, o_lim["stop_loss"]["trigger_price"])

        # Higher fresh price widens risk/share (trigger 10.0, SL-limit 11.3) and shrinks size to 26 shares
        s_hi = size.size_trade(plan(), cfg(max_loss_per_trade_inr=300), price=1288.0, today=TODAY)
        self.assertEqual(s_hi["risk_per_share"], 10.0)
        self.assertEqual(s_hi["worst_risk_per_share"], 11.3)
        self.assertEqual(s_hi["qty"], 26)

        # Min order INR & min_reward_risk refusals
        s_min = size.size_trade(plan(), cfg(min_order_inr=50000, max_order_inr=10000), today=TODAY)
        self.assertIsNotNone(s_min["refusal"])
        self.assertIn("minimum order", s_min["refusal"])
        s_rr = size.size_trade(plan(target=1290.0), cfg(min_reward_risk=1.5), today=TODAY)
        self.assertIsNotNone(s_rr["refusal"])
        self.assertIn("reward:risk", s_rr["refusal"])

    def test_weights_mode_blocked_top_and_missing_prices(self):
        rows = size.parse_weights(size.read_json(TOP5_FIX, "targets"))
        res = size.size(rows, cfg(blocked=["TCS"], max_position_pct=35), prices=PRICES, top=3)
        syms = [p["symbol"] for p in res["positions"]]
        self.assertNotIn("TCS", syms)
        self.assertLessEqual(len(syms), 3)
        with self.assertRaises(size.SizeError):
            size.size(rows, cfg(), prices={"RELIANCE": 1285.5})  # missing prices for others

    def test_portfolio_equity_alignment_with_risk_and_bse_tick_overrides(self):
        risk_mod = load("trader-risk", "check")
        t_now = risk_mod.parse_now(NOW)
        p_simple = {"symbol": "RELIANCE", "side": "buy", "date": TODAY, "entry_time": "10:00 AM",
                    "entry": 1000.0, "stop": 950.0, "target": 1100.0}
        c_wide = cfg(budget=100000, cash_buffer_pct=10, max_position_pct=75, max_loss_per_trade_inr=50000)

        # 1. Appreciated account (cash ₹50k + ₹100k TCS CNC = ₹150k total -> ₹15k buffer -> max ₹35k = 35 shares)
        pf_up = {"cash": 50000.0, "positions": [
            {"tradingsymbol": "TCS", "product": "CNC", "shares": 25,
             "lots": [{"shares": 25, "cost": 100000.0, "product": "CNC"}]}
        ]}
        pmap = {"RELIANCE": 1000.0, "TCS": 4000.0}
        s_up = size.size_trade(p_simple, c_wide, today=TODAY, portfolio=pf_up, prices=pmap)
        self.assertEqual(s_up["qty"], 35)
        r_up = risk_mod.check([size.kite_order(s_up)], c_wide, portfolio=pf_up, prices=pmap,
                              price_times={k: t_now for k in pmap}, now=t_now)
        self.assertEqual(r_up["results"][0]["verdict"], "PASS", r_up["results"][0]["reasons"])

        # 2. Drawdown account (cash ₹60k, no holdings -> 75% position cap = ₹45k = 45 shares)
        pf_dn = {"cash": 60000.0, "positions": []}
        s_dn = size.size_trade(p_simple, c_wide, today=TODAY, portfolio=pf_dn, prices=pmap)
        self.assertEqual(s_dn["qty"], 45)
        r_dn = risk_mod.check([size.kite_order(s_dn)], c_wide, portfolio=pf_dn, prices=pmap,
                              price_times={k: t_now for k in pmap}, now=t_now)
        self.assertEqual(r_dn["results"][0]["verdict"], "PASS", r_dn["results"][0]["reasons"])

        # 3. Existing RELIANCE holding (₹30k held on ₹100k total -> remaining 75% cap = ₹45k = 45 shares)
        pf_same = {"cash": 70000.0, "positions": [
            {"tradingsymbol": "RELIANCE", "product": "CNC", "shares": 30,
             "lots": [{"shares": 30, "cost": 30000.0, "product": "CNC"}]}
        ]}
        s_same = size.size_trade(p_simple, c_wide, today=TODAY, portfolio=pf_same, prices=pmap)
        self.assertEqual(s_same["qty"], 45)
        r_same = risk_mod.check([size.kite_order(s_same)], c_wide, portfolio=pf_same, prices=pmap,
                                price_times={k: t_now for k in pmap}, now=t_now)
        self.assertEqual(r_same["results"][0]["verdict"], "PASS", r_same["results"][0]["reasons"])

        # 4. BSE exchange & monthly tick_size override propagate to charges and Kite legs
        s_bse = size.size_trade(dict(p_simple, entry=985.04, stop=975.04, target=1005.04),
                                cfg(exchange="BSE", max_loss_per_trade_inr=50000), today=TODAY, tick_size=0.10)
        o_bse = size.kite_order(s_bse)
        self.assertEqual(o_bse["exchange"], "BSE")
        self.assertEqual(o_bse["stop_loss"]["exchange"], "BSE")
        self.assertEqual(s_bse["entry"], 985.0)
        self.assertEqual(s_bse["tick_size"], 0.10)


if __name__ == "__main__":
    unittest.main()
