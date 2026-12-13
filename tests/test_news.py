import datetime
import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout

from _load import FIX, load

news = load("trader-news", "news")
DIR = os.path.join(FIX, "trader-news")
NOW = "2026-12-11T04:30:00+00:00"  # 10:00 IST


def raw(name):
    with open(os.path.join(DIR, name), "rb") as fh:
        return fh.read()


def run(args):
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = news.main(args)
    return code, out.getvalue(), err.getvalue()


class Feeds(unittest.TestCase):
    def test_yahoo_india_rss(self):
        items = news.parse_rss(raw("yahoo-RELIANCE.xml"), "RELIANCE")
        self.assertEqual(len(items), 2)
        self.assertEqual(items[0]["source"], "Yahoo India")
        self.assertEqual(items[0]["time"], datetime.datetime(2026, 12, 11, 3, 30, tzinfo=datetime.timezone.utc))

    def test_nse_announcements_and_board_meetings_match_company_and_symbol(self):
        watch = {"RELIANCE": "Reliance Industries Limited"}
        ann = news.parse_nse_rss(raw("nse-announcements.xml"), watch, "NSE Filing", "filing")
        self.assertEqual(len(ann), 1)
        self.assertEqual(ann[0]["touches"], ["RELIANCE"])
        self.assertTrue(ann[0]["important"])
        self.assertEqual(news.to_ist(ann[0]["time"]).strftime("%H:%M"), "09:05")

        bm = news.parse_nse_rss(raw("nse-board-meetings.xml"), watch, "NSE Board", "board_meeting")
        self.assertEqual(len(bm), 1)
        self.assertTrue(bm[0]["important"])

        # Empty or suffix-only titles ("India Limited" -> "") must not match watched symbols
        blank = (
            b'<rss version="2.0"><channel>'
            b'<item><title>India Limited</title><link>https://nsearchives.nseindia.com/corporate/X_1.pdf</link>'
            b'<pubDate>11-Dec-2026 09:05:00</pubDate><description>General</description></item>'
            b'<item><title></title><link>https://nsearchives.nseindia.com/corporate/Y_1.pdf</link>'
            b'<pubDate>11-Dec-2026 09:06:00</pubDate><description>General</description></item>'
            b'</channel></rss>'
        )
        self.assertEqual(news.parse_nse_rss(blank, watch, "NSE Filing", "filing"), [])

    def test_ist_conversion_and_symbols(self):
        utc = datetime.datetime(2026, 12, 11, 3, 45, tzinfo=datetime.timezone.utc)
        self.assertEqual(news.to_ist(utc).strftime("%H:%M"), "09:15")
        self.assertEqual(news.yahoo_symbol("RELIANCE"), "RELIANCE.NS")
        self.assertEqual(news.yahoo_symbol("M&M.NS"), "M&M.NS")
        self.assertEqual(news.normalize_symbol("NSE:RELIANCE"), "RELIANCE")


class CheckCli(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state = os.path.join(self.tmp.name, "state", "news.json")
        self.univ = os.path.join(self.tmp.name, "universe.txt")
        with open(self.univ, "w", encoding="utf-8") as fh:
            fh.write("RELIANCE|Reliance Industries Limited\nTCS|Tata Consultancy Services Limited\n")
        self.base = ["--offline", DIR, "--state", self.state, "--now", NOW,
                     "--universe", self.univ,
                     "--portfolio", os.path.join(self.tmp.name, "none.json"),
                     "--watchlist", os.path.join(self.tmp.name, "none.json"),
                     "--plan", os.path.join(self.tmp.name, "none.json")]

    def tearDown(self):
        self.tmp.cleanup()

    def test_new_items_moves_and_pulse_once(self):
        code, out, err = run(["--tickers", "RELIANCE", "--hours", "12", "--pulse"] + self.base)
        self.assertEqual(code, 0, err)
        self.assertIn("Market Pulse: Nifty 50", out)
        self.assertIn("India VIX 14.25", out)
        self.assertIn("MOVING", out)
        self.assertIn("IST", out)
        self.assertIn("NSE Filing", out)
        self.assertIn("NSE Board", out)
        self.assertNotIn("\u2014", out)

        code2, out2, _ = run(["--tickers", "RELIANCE", "--hours", "12"] + self.base)
        self.assertEqual(code2, 1)
        self.assertIn("Nothing new.", out2)

    def test_india_tags(self):
        items = [{"id": "x", "source": "Yahoo India", "kind": "headline", "ticker": "RELIANCE",
                  "title": "SEBI approves order win; RBI MPC keeps repo rate steady; ASM notice cleared",
                  "summary": "", "link": "", "time": None}]
        tags = news.tag(items, {"RELIANCE": None})[0]["tags"]
        for t in ("deal", "regulatory", "macro", "circuit"):
            self.assertIn(t, tags)

    def test_no_tickers_returns_2(self):
        code, _, err = run(self.base)
        self.assertEqual(code, 2)
        self.assertIn("no NSE symbols", err)

    def test_dedupe_merges_touches_and_prunes_after_30_days(self):
        t = datetime.datetime(2026, 12, 11, 4, 0, tzinfo=datetime.timezone.utc)
        a = {"id": "rss:1", "link": "https://example/1", "title": "Reliance and TCS sign cloud pact",
             "touches": ["RELIANCE"], "time": t}
        b = {"id": "rss:2", "link": "https://example/1", "title": "Reliance and TCS sign cloud pact",
             "touches": ["TCS"], "time": t}
        out = news.dedupe([a, b])
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]["touches"], ["RELIANCE", "TCS"])

        st = {"seen": {"old": "2026-10-01T00:00:00+00:00"}}
        news.remember([a], st, t)
        self.assertNotIn("old", st["seen"])
        self.assertIn(news.fingerprint(a), st["seen"])

    def test_watchlist_plan_portfolio_discovery_and_flags(self):
        wl = os.path.join(self.tmp.name, "wl.json")
        pl = os.path.join(self.tmp.name, "plan.json")
        pf = os.path.join(self.tmp.name, "pf.json")
        with open(wl, "w", encoding="utf-8") as fh:
            json.dump({"hits": [{"symbol": "RELIANCE"}]}, fh)
        with open(pl, "w", encoding="utf-8") as fh:
            json.dump({"symbol": "TCS"}, fh)
        with open(pf, "w", encoding="utf-8") as fh:
            json.dump({"positions": [{"tradingsymbol": "INFY"}]}, fh)
        watch = news.watch_from_files(pf, wl, pl, self.univ)
        self.assertEqual(sorted(watch), ["INFY", "RELIANCE", "TCS"])
        self.assertEqual(watch["RELIANCE"], "Reliance Industries Limited")

        # --no-nse --no-moves --dry-run does not create state file
        code, out, err = run(["--tickers", "RELIANCE", "--hours", "12", "--no-nse", "--no-moves",
                              "--dry-run", "--json"] + self.base)
        self.assertEqual(code, 0, err)
        doc = json.loads(out)
        self.assertEqual(doc["moves"], [])
        self.assertTrue(all(i["source"] == "Yahoo India" for i in doc["items"]))
        self.assertFalse(os.path.exists(self.state))

        # --all replays previously seen items
        run(["--tickers", "RELIANCE", "--hours", "12"] + self.base)
        code_all, out_all, _ = run(["--tickers", "RELIANCE", "--hours", "12", "--all", "--json"] + self.base)
        self.assertEqual(code_all, 1)  # exit 1 because nothing is NEW
        self.assertGreaterEqual(len(json.loads(out_all)["items"]), 2)



class NseFetching(unittest.TestCase):
    def test_nse_gets_browser_headers_and_timeouts_become_news_errors(self):
        import unittest.mock as mock
        seen = []

        def fake_urlopen(req, timeout=None):
            seen.append(req)
            raise TimeoutError("The read operation timed out")

        with mock.patch.object(news.urllib.request, "urlopen", fake_urlopen):
            f = news.Fetcher(pause=0)
            with self.assertRaises(news.NewsError):
                f.get(news.NSE_ANN_RSS, "x")
            with self.assertRaises(news.NewsError):
                f.get(news.YAHOO % "RELIANCE.NS", "y")
        self.assertIn("Chrome/", seen[0].get_header("User-agent"))
        self.assertIn("day-trader-skill", seen[1].get_header("User-agent"))



class CompanyMatching(unittest.TestCase):
    def test_similar_bank_names_do_not_cross_match(self):
        watch = {"SBIN": "State Bank of India", "BANDHANBNK": "Bandhan Bank Limited",
                 "RELIANCE": "Reliance Industries Limited"}
        self.assertEqual(news._match_nse_symbol("Bank of India", "", "", watch), [])
        self.assertEqual(news._match_nse_symbol("Indian Bank", "", "", watch), [])
        self.assertEqual(news._match_nse_symbol("State Bank of India", "", "", watch), ["SBIN"])
        self.assertEqual(news._match_nse_symbol("Reliance Industries Ltd.", "", "", watch), ["RELIANCE"])

    def test_word_tickers_do_not_false_match_descriptions_and_lt_matches_without_universe(self):
        # OIL / IDEA / FACT must not match ONGC's free-text announcement mentioning "crude oil", "idea", "fact"
        watch = {"OIL": None, "IDEA": None, "FACT": None, "LT": None}
        self.assertEqual(news._match_nse_symbol(
            "Oil and Natural Gas Corporation Limited",
            "Crude oil output rose; good idea in fact",
            "https://nsearchives.nseindia.com/corporate/ONGC_1.pdf",
            watch,
        ), [])
        # Two-letter Nifty 50 ticker LT matches Larsen & Toubro Limited even without universe.txt
        self.assertEqual(news._match_nse_symbol("Larsen & Toubro Limited", "Order win", "", watch), ["LT"])

    def test_unshown_items_outside_hours_stay_unseen_when_window_widens(self):
        with tempfile.TemporaryDirectory() as d:
            st_file = os.path.join(d, "news_state.json")
            xml_dir = os.path.join(d, "fix")
            os.makedirs(xml_dir)
            with open(os.path.join(xml_dir, "yahoo-RELIANCE.xml"), "w", encoding="utf-8") as fh:
                fh.write('<rss version="2.0"><channel><item><title>20h old</title>'
                         '<link>https://example/20h</link><guid>g20</guid>'
                         '<pubDate>Thu, 10 Dec 2026 08:30:00 +0000</pubDate>'
                         '<description>d</description></item></channel></rss>')
            base = ["--offline", xml_dir, "--state", st_file, "--now", NOW, "--no-nse", "--no-moves",
                    "--tickers", "RELIANCE"]
            # 6h check finds nothing and must not mark the 20h item as seen
            c6, _, _ = run(base + ["--hours", "6"])
            self.assertEqual(c6, 1)
            # Widening to 48h surfaces the 20h item as new (exit 0)
            c48, out48, _ = run(base + ["--hours", "48"])
            self.assertEqual(c48, 0)
            self.assertIn("20h old", out48)


if __name__ == "__main__":
    unittest.main()
