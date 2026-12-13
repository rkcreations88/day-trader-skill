import datetime
import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout, redirect_stderr

from _load import load, ROOT, FIX

check = load("trader-risk", "check")
ticket = load("trader-broker", "ticket")
size = load("trader-budget", "size")

CFG_PATH = os.path.join(ROOT, "trader-budget", "config.example.json")
ORDERS_FIX = os.path.join(FIX, "trader-risk", "orders-reliance.json")
NOW = "2026-12-11 10:00"
TODAY = "2026-12-11"
QUOTE_TIME = datetime.datetime(2026, 12, 11, 4, 25, 0)  # 09:55 IST


def at(text):
    return check.parse_now(text)


def cfg(**over):
    with open(CFG_PATH, encoding="utf-8") as fh:
        c = json.load(fh)
    c.update(over)
    return c


def reliance_order(**over):
    with open(ORDERS_FIX, encoding="utf-8") as fh:
        o = json.load(fh)["orders"][0]
    o.update(over)
    return o


def placed(sym, side="BUY", day=TODAY, max_loss=300.0, kind=None, status="placed"):
    r = {"symbol": sym, "tradingsymbol": sym, "side": side, "status": status, "date": day,
         "at": day + "T10:05:00+05:30"}
    if max_loss is not None:
        r["max_loss"] = max_loss
    if kind:
        r["kind"] = kind
    return r


def verdicts(res):
    return [r["verdict"] for r in res["results"]]


def reasons(res, i=0):
    return " | ".join(res["results"][i]["reasons"])


def warnings(res, i=0):
    return " | ".join(res["results"][i]["warnings"])


class NseRiskChecks(unittest.TestCase):
    def test_reliance_order_passes_and_shares_fingerprint(self):
        o = reliance_order()
        res = check.check([o], cfg(), now=at(NOW))
        r = res["results"][0]
        self.assertEqual(r["verdict"], "PASS", r["reasons"])
        self.assertEqual((r["exchange"], r["symbol"], r["side"], r["product"]), ("NSE", "RELIANCE", "BUY", "MIS"))
        self.assertEqual(r["max_loss"], 300.0)
        self.assertGreater(r["net_max_loss"], 300.0)
        self.assertIn("NOT OCO", warnings(res))
        self.assertEqual(check.fingerprint(o), ticket.fingerprint(o))
        self.assertEqual(check.KITE_FIELDS, ticket.KITE_FIELDS)
        self.assertNotEqual(check.fingerprint(dict(o, quantity=41)), check.fingerprint(o))

    def test_loss_limit_and_charges_net_rr_warning(self):
        o = reliance_order(quantity=140)
        res = check.check([o], cfg(max_order_inr=500000, max_position_pct=100, budget=500000), now=at(NOW))
        self.assertEqual(verdicts(res), ["BLOCK"])
        self.assertIn("max loss per trade", reasons(res))

        res_ok = check.check([reliance_order()], cfg(), now=at(NOW))
        self.assertEqual(verdicts(res_ok), ["PASS"])
        self.assertIn("pull net R:R down", warnings(res_ok))

    def test_nse_fno_blocked_by_default(self):
        for fno in ("NIFTY26DEC25000CE", "BANKNIFTY26DEC52000PE", "RELIANCE26DECFUT"):
            o = reliance_order(tradingsymbol=fno)
            res = check.check([o], cfg(), now=at(NOW))
            self.assertEqual(verdicts(res), ["BLOCK"], fno)
            self.assertIn("NSE F&O contract", reasons(res))

    def test_fractional_shares_blocked_on_nse(self):
        o = reliance_order(quantity=10.5)
        res = check.check([o], cfg(), now=at(NOW))
        self.assertEqual(verdicts(res), ["BLOCK"])
        self.assertIn("whole shares only", reasons(res))

    def test_ist_window_and_nse_holidays(self):
        for ts, want in (
            ("2026-12-11 09:29", "no new entries before 09:30 IST"),
            ("2026-12-11 15:01", "no new entries after 15:00 IST"),
            ("2026-12-11 09:00", "NSE is closed"),
            ("2026-12-12 10:00", "weekend"),
            ("2026-10-02 10:00", "Mahatma Gandhi Jayanti"),
            ("2026-12-25 10:00", "Christmas"),
        ):
            res = check.check([reliance_order()], cfg(), now=at(ts))
            self.assertIn(want, reasons(res), ts)

        res_vwap = check.check([reliance_order()], cfg(), now=at("2026-12-11 15:00"))
        self.assertEqual(verdicts(res_vwap), ["PASS"])
        self.assertIn("closing VWAP", " ".join(res_vwap["warnings"]))
        self.assertIn("within 15 minutes of your flat_by 15:15", " ".join(res_vwap["warnings"]))

        # flat_by blocks entries even when no_entries_after is set later than it
        res_flat = check.check([reliance_order()], cfg(no_entries_after="15:25"), now=at("2026-12-11 15:16"))
        self.assertIn("at or past your flat_by 15:15", reasons(res_flat))

    def test_daily_loss_and_trade_count_limits(self):
        st = {"orders": [placed("TCS", max_loss=1000.0), placed("INFY", max_loss=1000.0),
                         placed("SBIN", max_loss=1000.0)]}
        res = check.check([reliance_order()], cfg(), state=st, now=at(NOW))
        self.assertEqual(verdicts(res), ["BLOCK"])
        self.assertIn("trades: 3 entries placed today", reasons(res))
        self.assertIn("daily loss:", reasons(res))

    def test_exit_never_blocked_by_window_or_day_limits(self):
        pf = {"cash": 50000.0, "positions": [{"tradingsymbol": "RELIANCE", "shares": 40,
                                              "lots": [{"date": TODAY, "shares": 40, "cost": 51420.0}]}]}
        sell = {"variety": "regular", "exchange": "NSE", "tradingsymbol": "RELIANCE",
                "transaction_type": "SELL", "quantity": 40, "product": "MIS",
                "order_type": "MARKET", "validity": "DAY"}
        res = check.check([sell], cfg(blocked=["RELIANCE"]), portfolio=pf, now=at("2026-12-11 15:15"))
        self.assertEqual(verdicts(res), ["PASS"])
        self.assertEqual(res["results"][0]["kind"], "exit")

    def test_fresh_higher_price_raises_risk_and_cli_writes_risk_json(self):
        res = check.check([reliance_order()], cfg(max_loss_per_trade_inr=300),
                          prices={"RELIANCE": 1290.0}, now=at("2026-12-11 10:00"),
                          price_times={"RELIANCE": QUOTE_TIME})
        self.assertEqual(verdicts(res), ["BLOCK"])
        self.assertIn("max loss per trade", reasons(res))

        with tempfile.TemporaryDirectory() as d:
            op = os.path.join(d, "orders.json")
            out = os.path.join(d, "risk.json")
            with open(op, "w", encoding="utf-8") as fh:
                json.dump({"orders": [reliance_order()]}, fh)
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = check.main(["--orders", op, "--config", CFG_PATH, "--portfolio", os.path.join(d, "none"),
                                 "--prices", os.path.join(d, "none"), "--state", os.path.join(d, "none"),
                                 "--now", NOW, "--out", out])
            self.assertEqual(rc, 0)
            self.assertIn("PASS  #1 BUY NSE:RELIANCE 40 shares (MIS), entry", buf.getvalue())
            self.assertTrue(os.path.isfile(out))

    def test_stop_required_plan_only_warning_and_wrong_side(self):
        # Missing stop blocked when require_stop is true
        o_nostop = reliance_order()
        o_nostop.pop("stop_loss", None)
        o_nostop["plan"] = {"entry": 1285.5, "target": 1293.0}
        res = check.check([o_nostop], cfg(), now=at(NOW))
        self.assertEqual(verdicts(res), ["BLOCK"])
        self.assertIn("no stop", reasons(res))

        # Plan-only stop passes with warning to place SL order after entry
        o_plan = reliance_order()
        o_plan.pop("stop_loss", None)
        res_p = check.check([o_plan], cfg(), now=at(NOW))
        self.assertEqual(verdicts(res_p), ["PASS"])
        self.assertIn("plan only", warnings(res_p))

        # Stop above entry for BUY blocked
        o_bad = reliance_order()
        o_bad["stop_loss"] = dict(o_bad["stop_loss"], trigger_price=1290.0)
        res_b = check.check([o_bad], cfg(), now=at(NOW))
        self.assertEqual(verdicts(res_b), ["BLOCK"])
        self.assertIn("must be below entry", reasons(res_b))

    def test_duplicates_shorts_stale_price_and_live_warning(self):
        # Duplicate in same batch blocked
        res_dup = check.check([reliance_order(), reliance_order()], cfg(max_position_pct=100, budget=200000),
                              now=at(NOW))
        self.assertEqual(verdicts(res_dup), ["PASS", "BLOCK"])
        self.assertIn("duplicate", reasons(res_dup, 1))

        # Already placed today blocked
        res_prev = check.check([reliance_order()], cfg(), state={"orders": [placed("RELIANCE", "BUY")]}, now=at(NOW))
        self.assertEqual(verdicts(res_prev), ["BLOCK"])
        self.assertIn("already placed today", reasons(res_prev))

        # Uncovered short sell blocked by default
        sell = {"variety": "regular", "exchange": "NSE", "tradingsymbol": "RELIANCE",
                "transaction_type": "SELL", "quantity": 10, "product": "MIS",
                "order_type": "MARKET", "validity": "DAY"}
        res_sh = check.check([sell], cfg(), now=at(NOW))
        self.assertEqual(verdicts(res_sh), ["BLOCK"])
        self.assertIn("short selling is off", reasons(res_sh))

        # Stale price (>15m old) ignored with warning instead of inflating risk
        stale_t = datetime.datetime(2026, 12, 11, 3, 50, 0)  # 09:20 IST (40m before 10:00)
        res_st = check.check([reliance_order()], cfg(max_loss_per_trade_inr=300),
                             prices={"RELIANCE": 1350.0}, now=at(NOW), price_times={"RELIANCE": stale_t})
        self.assertEqual(verdicts(res_st), ["PASS"])
        self.assertIn("older than 15 minutes", warnings(res_st))

        # Live account ("paper": false) emits top-level warning
        res_live = check.check([reliance_order()], cfg(paper=False), now=at(NOW))
        self.assertTrue(any("LIVE account" in w for w in res_live["warnings"]))

        # Short entry (allow_short: true) passes (stop, ref) to indian_charges so STT hits sell leg (ref)
        short_ord = {
            "variety": "regular", "exchange": "NSE", "tradingsymbol": "RELIANCE",
            "transaction_type": "SELL", "quantity": 40, "product": "MIS",
            "order_type": "LIMIT", "validity": "DAY", "price": 1285.5,
            "stop_loss": {"trigger_price": 1293.0, "price": 1294.0},
            "take_profit": {"price": 1278.0},
            "plan": {"entry": 1285.5, "stop": 1293.0, "target": 1278.0},
        }
        res_short = check.check([short_ord], cfg(allow_short=True), now=at(NOW))
        self.assertEqual(verdicts(res_short), ["PASS"], res_short["results"][0]["reasons"])
        expected_ch = check.indian_charges(1293.0, 1285.5, 40, "MIS")["total"]
        self.assertEqual(res_short["results"][0]["net_max_loss"], round(300.0 + expected_ch, 2))

        # A CNC (delivery) short is blocked even with allow_short: only MIS can short in India
        res_cnc = check.check([dict(short_ord, product="CNC")], cfg(allow_short=True), now=at(NOW))
        self.assertEqual(verdicts(res_cnc), ["BLOCK"])
        self.assertIn("CNC", reasons(res_cnc))


if __name__ == "__main__":
    unittest.main()
