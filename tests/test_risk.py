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
        self.assertEqual(r["max_loss"], 352.0)  # 40 shares x (1285.50 - 1276.70 SL limit)
        self.assertEqual(r["max_loss"], ticket.max_loss(o)[0])
        self.assertGreater(r["net_max_loss"], 352.0)
        self.assertIn("NOT OCO", warnings(res))
        self.assertEqual(check.fingerprint(o), ticket.fingerprint(o))
        self.assertEqual(check.KITE_FIELDS, ticket.KITE_FIELDS)
        self.assertEqual(check.PLAN_RISK_FIELDS, ticket.PLAN_RISK_FIELDS)
        self.assertNotEqual(check.fingerprint(dict(o, quantity=41)), check.fingerprint(o))
        # Changing any risk-relevant plan field invalidates the shared fingerprint
        for field, val in (("entry", 1290.0), ("stop", 1200.0), ("target", 1310.0)):
            changed = dict(o, plan=dict(o["plan"], **{field: val}))
            self.assertNotEqual(check.fingerprint(changed), check.fingerprint(o), field)
            self.assertEqual(check.fingerprint(changed), ticket.fingerprint(changed), field)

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

        o_late = reliance_order()
        o_late["plan"] = dict(o_late["plan"], entry_time="3:00 PM")
        res_vwap = check.check([o_late], cfg(), now=at("2026-12-11 15:00"))
        self.assertEqual(verdicts(res_vwap), ["PASS"])
        self.assertIn("closing VWAP", " ".join(res_vwap["warnings"]))
        self.assertIn("within 15 minutes of your flat_by 15:15", " ".join(res_vwap["warnings"]))

        # flat_by blocks entries even when no_entries_after is set later than it
        res_flat = check.check([o_late], cfg(no_entries_after="15:25"), now=at("2026-12-11 15:16"))
        self.assertIn("at or past your flat_by 15:15", reasons(res_flat))

        # 2026-01-15 Maharashtra Election holiday is blocked; 2026-02-01 Budget Sunday session is open
        self.assertIn("Municipal Corporation Election", reasons(
            check.check([reliance_order()], cfg(), now=at("2026-01-15 10:00"))))
        self.assertEqual(verdicts(check.check([reliance_order()], cfg(), now=at("2026-02-01 10:00"))), ["PASS"])
        # Config extra_holidays and special_sessions overrides work
        self.assertIn("rain holiday", reasons(check.check(
            [reliance_order()], cfg(extra_holidays={"2026-12-11": "rain holiday"}), now=at(NOW))))
        self.assertEqual(verdicts(check.check(
            [reliance_order()], cfg(special_sessions=["2026-12-12"]), now=at("2026-12-12 10:00"))), ["PASS"])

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

        # Stale price (>15m old) ignored with warning when today's plan entry is present
        stale_t = datetime.datetime(2026, 12, 11, 3, 50, 0)  # 09:20 IST (40m before 10:00)
        res_st = check.check([reliance_order()], cfg(max_loss_per_trade_inr=360),
                             prices={"RELIANCE": 1350.0}, now=at(NOW), price_times={"RELIANCE": stale_t})
        self.assertEqual(verdicts(res_st), ["PASS"])
        self.assertIn("older than 15 minutes", warnings(res_st))

        # Live account ("paper": false) emits top-level warning
        res_live = check.check([reliance_order()], cfg(paper=False), now=at(NOW))
        self.assertTrue(any("LIVE account" in w for w in res_live["warnings"]))

        # Short entry (allow_short: true) uses BUY SL limit (1294.0) for worst loss and STT on sell leg (ref)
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
        expected_ch = check.indian_charges(1294.0, 1285.5, 40, "MIS")["total"]
        self.assertEqual(res_short["results"][0]["max_loss"], 340.0)
        self.assertEqual(res_short["results"][0]["net_max_loss"], round(340.0 + expected_ch, 2))

        # A CNC (delivery) short is blocked even with allow_short: only MIS can short in India
        res_cnc = check.check([dict(short_ord, product="CNC")], cfg(allow_short=True), now=at(NOW))
        self.assertEqual(verdicts(res_cnc), ["BLOCK"])
        self.assertIn("CNC", reasons(res_cnc))

    def test_sl_limit_gates_trade_and_daily_loss(self):
        # Entry ₹1,000 x 50 shares with SL trigger ₹990 (₹500 at trigger) and SL limit ₹970 (₹1,500 worst fill)
        o = {
            "variety": "regular", "exchange": "NSE", "tradingsymbol": "RELIANCE",
            "transaction_type": "BUY", "quantity": 50, "product": "MIS",
            "order_type": "LIMIT", "validity": "DAY", "price": 1000.0,
            "stop_loss": {"order_type": "SL", "trigger_price": 990.0, "price": 970.0},
            "take_profit": {"order_type": "LIMIT", "price": 1020.0},
            "plan": {"entry": 1000.0, "stop": 990.0, "target": 1020.0},
        }
        res = check.check([o], cfg(max_loss_per_trade_inr=1000), now=at(NOW))
        self.assertEqual(verdicts(res), ["BLOCK"])
        self.assertEqual(res["results"][0]["max_loss"], 1500.0)
        self.assertEqual(res["results"][0]["max_loss"], ticket.max_loss(o)[0])
        self.assertIn("SL limit ₹970", reasons(res))

        # Two orders whose triggers fit ₹2,000 daily loss (₹500 + ₹500) but SL limits total ₹3,000 > ₹2,500
        o2 = dict(o, tradingsymbol="TCS")
        res_daily = check.check([o, o2], cfg(budget=200000, max_order_inr=100000, max_position_pct=100,
                                             max_loss_per_trade_inr=1600, max_daily_loss_inr=2500), now=at(NOW))
        self.assertEqual(verdicts(res_daily), ["PASS", "BLOCK"])
        self.assertIn("daily loss:", reasons(res_daily, 1))

        # SELL SL limit above trigger is rejected
        bad_sl = dict(o, stop_loss={"order_type": "SL", "trigger_price": 990.0, "price": 995.0})
        res_bad = check.check([bad_sl], cfg(max_loss_per_trade_inr=2000), now=at(NOW))
        self.assertEqual(verdicts(res_bad), ["BLOCK"])
        self.assertIn("cannot be above trigger", reasons(res_bad))

    def test_holdings_matched_by_exchange_and_product_for_exits(self):
        # Holding 50 CNC shares does NOT make an MIS sell an exit (would open an intraday short on Kite)
        pf_cnc = {"cash": 100000.0, "positions": [
            {"tradingsymbol": "RELIANCE", "exchange": "NSE", "shares": 50,
             "lots": [{"shares": 50, "product": "CNC", "cost": 50000.0}]}
        ]}
        sell_mis = {"variety": "regular", "exchange": "NSE", "tradingsymbol": "RELIANCE",
                    "transaction_type": "SELL", "quantity": 50, "product": "MIS",
                    "order_type": "MARKET", "validity": "DAY"}
        res_mis = check.check([sell_mis], cfg(), portfolio=pf_cnc, prices={"RELIANCE": 1000.0}, now=at(NOW))
        self.assertEqual(verdicts(res_mis), ["BLOCK"])
        self.assertEqual(res_mis["results"][0]["kind"], "entry")
        self.assertIn("short", reasons(res_mis))
        self.assertIn("CNC", reasons(res_mis))

        # Matching CNC sell on NSE IS an exit and passes even past entry window
        sell_cnc = dict(sell_mis, product="CNC")
        res_cnc = check.check([sell_cnc], cfg(), portfolio=pf_cnc, prices={"RELIANCE": 1000.0},
                              now=at("2026-12-11 15:15"))
        self.assertEqual(verdicts(res_cnc), ["PASS"])
        self.assertEqual(res_cnc["results"][0]["kind"], "exit")

        # Selling on BSE when held on NSE is not treated as closing the NSE position
        sell_bse = dict(sell_cnc, exchange="BSE")
        res_bse = check.check([sell_bse], cfg(), portfolio=pf_cnc, prices={"RELIANCE": 1000.0}, now=at(NOW))
        self.assertEqual(verdicts(res_bse), ["BLOCK"])
        self.assertEqual(res_bse["results"][0]["kind"], "entry")

        # Earlier BUY CNC in the same batch does not grant exit exemption to a later SELL MIS
        buy_cnc = {"variety": "regular", "exchange": "NSE", "tradingsymbol": "TCS",
                   "transaction_type": "BUY", "quantity": 10, "product": "CNC",
                   "order_type": "LIMIT", "validity": "DAY", "price": 4000.0,
                   "stop_loss": {"order_type": "SL", "trigger_price": 3960.0, "price": 3955.0},
                   "take_profit": {"order_type": "LIMIT", "price": 4060.0}}
        sell_tcs_mis = {"variety": "regular", "exchange": "NSE", "tradingsymbol": "TCS",
                        "transaction_type": "SELL", "quantity": 10, "product": "MIS",
                        "order_type": "MARKET", "validity": "DAY"}
        res_batch = check.check([buy_cnc, sell_tcs_mis], cfg(budget=200000), prices={"TCS": 4000.0}, now=at(NOW))
        self.assertEqual(verdicts(res_batch), ["PASS", "BLOCK"])
        self.assertEqual(res_batch["results"][1]["kind"], "entry")

    def test_stale_quote_blocks_market_entry_but_allows_reducing_exit(self):
        now = at(NOW)
        old_quote = {"RELIANCE": now - datetime.timedelta(days=1)}
        mkt_buy = {"variety": "regular", "exchange": "NSE", "tradingsymbol": "RELIANCE",
                   "transaction_type": "BUY", "quantity": 50, "product": "MIS",
                   "order_type": "MARKET", "validity": "DAY",
                   "plan": {"stop": 990.0, "target": 1030.0}}
        res_buy = check.check([mkt_buy], cfg(budget=100000), prices={"RELIANCE": 1000.0},
                              price_times=old_quote, now=now)
        self.assertEqual(verdicts(res_buy), ["BLOCK"])
        self.assertIsNone(res_buy["results"][0]["entry_ref"])
        self.assertIn("stale", reasons(res_buy))

        # True position-reducing exit still passes with only a stale quote
        pf = {"cash": 50000.0, "positions": [
            {"tradingsymbol": "RELIANCE", "exchange": "NSE", "shares": 50,
             "lots": [{"shares": 50, "product": "MIS", "cost": 50000.0}]}
        ]}
        mkt_exit = {"variety": "regular", "exchange": "NSE", "tradingsymbol": "RELIANCE",
                    "transaction_type": "SELL", "quantity": 50, "product": "MIS",
                    "order_type": "MARKET", "validity": "DAY"}
        res_exit = check.check([mkt_exit], cfg(), portfolio=pf, prices={"RELIANCE": 1000.0},
                               price_times=old_quote, now=at("2026-12-11 15:15"))
        self.assertEqual(verdicts(res_exit), ["PASS"])
        self.assertEqual(res_exit["results"][0]["kind"], "exit")
        self.assertEqual(res_exit["results"][0]["entry_ref_from"], "stale price")

    def test_stale_same_day_plan_entry_blocks_market_order_and_weekly_fno_tick_and_realized_loss(self):
        # 1. Morning plan.entry (10:00 AM) cannot approve a live MARKET BUY at 14:30 IST without a fresh quote
        o = reliance_order()
        o["plan"] = dict(o["plan"], date=TODAY, entry_time="9:35 AM")
        now_pm = at("2026-12-11 14:30")
        res_stale = check.check([o], cfg(), prices={"RELIANCE": 1350.0},
                                price_times={"RELIANCE": at("2026-12-11 10:00")}, now=now_pm)
        self.assertEqual(verdicts(res_stale), ["BLOCK"])
        self.assertIn("older than 15 minutes", reasons(res_stale))
        # With a fresh 14:28 quote below stop (₹1,270 < ₹1,278), stale plan.entry does not mask stop breach
        res_below = check.check([o], cfg(), prices={"RELIANCE": 1270.0},
                                price_times={"RELIANCE": at("2026-12-11 14:28")}, now=now_pm)
        self.assertEqual(verdicts(res_below), ["BLOCK"])
        self.assertIn("must be below entry", reasons(res_below))

        # 2. Kite Oct/Nov/Dec weekly low-strike options & NFO/BFO exchanges
        for sym in ("IDEA26D178CE", "YESBANK26O0820PE", "SUZLON26N1265CE"):
            res_w = check.check([reliance_order(tradingsymbol=sym)], cfg(), now=at(NOW))
            self.assertEqual(verdicts(res_w), ["BLOCK"], sym)
            self.assertIn("NSE F&O contract", reasons(res_w))
        fno_nfo = {"variety": "regular", "exchange": "NFO", "tradingsymbol": "NIFTY26DEC25000CE",
                   "transaction_type": "BUY", "quantity": 75, "product": "NRML", "order_type": "LIMIT",
                   "price": 150.0, "validity": "DAY",
                   "stop_loss": {"order_type": "SL", "trigger_price": 140.0, "price": 138.0},
                   "take_profit": {"order_type": "LIMIT", "price": 175.0}}
        self.assertEqual(verdicts(check.check([fno_nfo], cfg(allow_options=False), now=at(NOW))), ["BLOCK"])
        res_nfo_ok = check.check([fno_nfo], cfg(allow_options=True, max_loss_per_trade_inr=2000), now=at(NOW))
        self.assertEqual(verdicts(res_nfo_ok), ["PASS"], res_nfo_ok["results"][0]["reasons"])

        # 3. Off-tick SL/LIMIT prices blocked; config tick_sizes override enforced
        off_tick = reliance_order(order_type="LIMIT", price=1285.53)
        self.assertIn("NSE tick multiple", reasons(check.check([off_tick], cfg(), now=at(NOW))))
        pullback = {"variety": "regular", "exchange": "NSE", "tradingsymbol": "PULLBACK",
                    "transaction_type": "BUY", "quantity": 10, "product": "MIS", "order_type": "LIMIT",
                    "price": 985.05, "validity": "DAY",
                    "stop_loss": {"order_type": "SL", "trigger_price": 975.05, "price": 974.0},
                    "take_profit": {"order_type": "LIMIT", "price": 1005.05}}
        self.assertIn("NSE tick multiple", reasons(
            check.check([pullback], cfg(tick_sizes={"PULLBACK": 0.10}), now=at(NOW))))

        # 4. Realized intraday loss from filled records gates Trade #2; cancelled entry frees slot
        st_loss = {"orders": [
            {"date": TODAY, "status": "placed", "fingerprint": "fp1", "index": 1, "symbol": "TCS",
             "side": "BUY", "qty": 50, "kind": "entry", "max_loss": 400.0},
            {"date": TODAY, "status": "filled", "symbol": "TCS", "side": "BUY", "qty": 50, "price": 4000.0},
            {"date": TODAY, "status": "filled", "symbol": "TCS", "side": "SELL", "qty": 50, "price": 3920.0},
        ]}
        res_rl = check.check([reliance_order()], cfg(max_daily_loss_inr=3000), state=st_loss, now=at(NOW))
        self.assertEqual(verdicts(res_rl), ["BLOCK"])
        self.assertEqual(res_rl["today"]["loss_at_risk"], 4000.0)
        self.assertIn("daily loss:", reasons(res_rl))

        st_canc = {"orders": [
            {"date": TODAY, "status": "placed", "fingerprint": "fp-rel", "index": 1, "symbol": "RELIANCE",
             "side": "BUY", "qty": 40, "kind": "entry", "max_loss": 2900.0},
            {"date": TODAY, "status": "cancelled", "fingerprint": "fp-rel", "index": 1, "symbol": "RELIANCE",
             "side": "BUY"},
        ]}
        res_canc = check.check([reliance_order()], cfg(max_daily_loss_inr=3000), state=st_canc, now=at(NOW))
        self.assertEqual(verdicts(res_canc), ["PASS"], res_canc["results"][0]["reasons"])


if __name__ == "__main__":
    unittest.main()
