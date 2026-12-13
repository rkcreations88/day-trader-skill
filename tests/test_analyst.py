import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout

from _load import FIX, ROOT, load

facts = load("trader-analyst", "facts")
DIR = os.path.join(FIX, "trader-analyst")


def load_ts(sym):
    with open(os.path.join(DIR, "timeseries-%s.json" % sym), encoding="utf-8") as fh:
        return json.load(fh)


def run(args):
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = facts.main(args)
    return code, out.getvalue(), err.getvalue()


class IndianFiscalAndMetrics(unittest.TestCase):
    def test_indian_fiscal_quarters(self):
        self.assertEqual(facts.indian_fiscal("2026-06-30"), "Q1 FY27")
        self.assertEqual(facts.indian_fiscal("2026-09-30"), "Q2 FY27")
        self.assertEqual(facts.indian_fiscal("2026-12-31"), "Q3 FY27")
        self.assertEqual(facts.indian_fiscal("2026-03-31"), "Q4 FY26")

    def test_reliance_quarterly_analysis_in_inr_crores(self):
        res = facts.analyse(load_ts("RELIANCE"), "RELIANCE", quarters=6, name="Reliance Industries Limited")
        q0 = res["rows"][0]
        self.assertEqual(q0["end"], "2026-09-30")
        self.assertEqual(q0["fiscal"], "Q2 FY27")
        self.assertEqual(q0["revenue"], 3306010000000.0)
        self.assertEqual(q0["net_income"], 255480000000.0)
        self.assertEqual(q0["revenue_yoy"], 14.8)
        self.assertEqual(q0["net_income_yoy"], 24.6)
        self.assertEqual(q0["gross_margin"], 27.1)
        self.assertEqual(q0["operating_margin"], 12.5)
        self.assertEqual(q0["net_margin"], 7.7)
        self.assertIn("revenue", res["ttm"])
        self.assertEqual(res["ttm"]["revenue"], 12290690000000.0)

    def test_bank_without_gross_or_operating_margin(self):
        res = facts.analyse(load_ts("HDFCBANK"), "HDFCBANK", quarters=4, name="HDFC Bank Limited")
        q0 = res["rows"][0]
        self.assertEqual(q0["fiscal"], "Q1 FY26")
        self.assertIsNone(q0["gross_margin"])
        self.assertIsNone(q0["operating_margin"])
        self.assertEqual(q0["net_margin"], 19.0)
        self.assertEqual(len(res["annual"]), 2)
        self.assertEqual(res["annual"][0]["fy"], "FY26")

    def test_one_offs_flagged(self):
        result = {"symbol": "TEST", "rows": [
            {"end": "2026-09-30", "fiscal": "Q2 FY27", "revenue": 1e10, "net_income": 5e9,
             "operating_income": 2e9, "eps_diluted": 10.0, "revenue_yoy": 10.0,
             "net_income_yoy": 200.0, "eps_yoy": 200.0, "gross_margin": None,
             "operating_margin": 20.0, "net_margin": 50.0}]}
        self.assertTrue(any("above operating profit" in l for l in facts.changes(result)))


class Cli(unittest.TestCase):
    def test_cli_text_json_and_metrics_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            ufile = os.path.join(tmp, "universe.txt")
            with open(ufile, "w", encoding="utf-8") as fh:
                fh.write("RELIANCE|Reliance Industries Limited\nHDFCBANK|HDFC Bank Limited\n")
            mpath = os.path.join(tmp, "metrics.json")
            code, out, err = run(["RELIANCE", "HDFCBANK", "--offline", DIR, "--universe", ufile,
                                  "--metrics", mpath, "--today", "2026-12-12"])
            self.assertEqual(code, 0, err)
            self.assertIn("INR Crores", out)
            self.assertIn("Q2 FY27", out)
            self.assertIn("NSE Board Meeting:", out)
            self.assertIn("NSE Financial Result filing:", out)
            self.assertNotIn("\u2014", out)
            with open(mpath, encoding="utf-8") as fh:
                data = json.load(fh)
            self.assertEqual(data["exchange"], "NSE")
            self.assertEqual(data["currency"], "INR")
            syms = [r["symbol"] for r in data["companies"]]
            self.assertEqual(syms, ["HDFCBANK", "RELIANCE"])
            # HDFCBANK's Yahoo data stops at Q1 FY26 (2025-06-30): flagged; RELIANCE (Q2 FY27) is current
            self.assertIn("STALE: Yahoo's figures stop at Q1 FY26", out)
            self.assertEqual(out.count("STALE:"), 1)
            stale = {r["symbol"]: r["stale_note"] for r in data["companies"]}
            self.assertIsNotNone(stale["HDFCBANK"])
            self.assertIsNone(stale["RELIANCE"])

            code2, out2, err2 = run(["RELIANCE", "--offline", DIR, "--json", "--quarters", "4"])
            self.assertEqual(code2, 0, err2)
            j = json.loads(out2)
            self.assertEqual(len(j[0]["result"]["rows"]), 4)

    def test_infy_derived_gross_profit_eps_and_no_filings(self):
        res = facts.analyse(load_ts("INFY"), "INFY", quarters=5, name="Infosys Limited")
        q0 = res["rows"][0]
        self.assertEqual(q0["fiscal"], "Q2 FY27")
        # Gross profit derived from revenue - cost of revenue
        self.assertAlmostEqual(q0["gross_profit"], 438200000000.0 - 301500000000.0)
        self.assertIsNotNone(q0["gross_margin"])
        # EPS derived from net_income / diluted_shares (72.8B / 4.15B = 17.54)
        self.assertEqual(q0["eps_diluted"], 17.54)
        self.assertIn("eps_diluted", res["ttm"])

        code, out, err = run(["INFY", "--offline", DIR, "--no-filings"])
        self.assertEqual(code, 0, err)
        self.assertNotIn("NSE Announcement:", out)
        self.assertIn("17.54", out)

        # With filings enabled, matches INFY announcement from nse-announcements.xml
        code2, out2, err2 = run(["INFY", "--offline", DIR])
        self.assertEqual(code2, 0, err2)
        self.assertIn("NSE Announcement:", out2)

        # Unknown offline ticker returns exit 2
        code3, _, err3 = run(["UNKNOWN", "--offline", DIR])
        self.assertEqual(code3, 2)
        self.assertIn("UNKNOWN", err3)

        # Suffix-only or empty RSS title must not match unrelated companies
        self.assertFalse(facts._rss_matches("India Limited", "General", "https://example/X_1.pdf",
                                            "RELIANCE", "Reliance Industries Limited"))
        self.assertFalse(facts._rss_matches("", "General", "https://example/X_1.pdf",
                                            "RELIANCE", "Reliance Industries Limited"))

    def test_metrics_example_has_all_five_nse_blue_chips(self):
        with open(os.path.join(ROOT, "trader-analyst", "metrics.example.json"), encoding="utf-8") as fh:
            doc = json.load(fh)
        self.assertEqual(doc["exchange"], "NSE")
        self.assertEqual(doc["currency"], "INR")
        syms = sorted(r["symbol"] for r in doc["companies"])
        self.assertEqual(syms, ["HDFCBANK", "ICICIBANK", "INFY", "RELIANCE", "TCS"])



class NseFetching(unittest.TestCase):
    def test_nse_gets_browser_headers_and_dropped_connections_become_facts_errors(self):
        import http.client
        import unittest.mock as mock
        seen = []

        def fake_urlopen(req, timeout=None):
            seen.append(req)
            raise http.client.RemoteDisconnected("Remote end closed connection without response")

        with mock.patch.object(facts.urllib.request, "urlopen", fake_urlopen):
            with self.assertRaises(facts.FactsError):
                facts.Fetcher(pause=0).get_bytes(facts.NSE_FIN_RSS, "x")
        self.assertIn("Chrome/", seen[0].get_header("User-agent"))



class CompanyMatching(unittest.TestCase):
    def test_rss_match_needs_the_same_company(self):
        self.assertFalse(facts._rss_matches("Bank of India", "", "", "SBIN", "State Bank of India"))
        self.assertTrue(facts._rss_matches("State Bank of India", "", "", "SBIN", "State Bank of India"))
        self.assertTrue(facts._rss_matches("Infosys Ltd", "", "", "INFY", "Infosys Limited"))
        # Word ticker OIL does not match ONGC's crude-oil description; LT matches without universe.txt
        self.assertFalse(facts._rss_matches("Oil and Natural Gas Corporation Limited",
                                            "Crude oil output rose", "https://example/ONGC_1.pdf", "OIL", None))
        self.assertTrue(facts._rss_matches("Larsen & Toubro Limited", "Results", "", "LT", None))

    def test_spliced_revenue_yoy_and_stale_ttm_eps_are_not_mixed(self):
        doc_mix = {"timeseries": {"result": [
            {"meta": {"type": ["quarterlyOperatingRevenue"]}, "quarterlyOperatingRevenue": [
                {"asOfDate": "2026-09-30", "reportedValue": {"raw": 100e7}, "currencyCode": "INR"},
                {"asOfDate": "2026-06-30", "reportedValue": {"raw": 95e7}},
                {"asOfDate": "2026-03-31", "reportedValue": {"raw": 90e7}},
                {"asOfDate": "2025-12-31", "reportedValue": {"raw": 85e7}},
            ]},
            {"meta": {"type": ["quarterlyTotalRevenue"]}, "quarterlyTotalRevenue": [
                {"asOfDate": "2025-09-30", "reportedValue": {"raw": 200e7}},
            ]},
            {"meta": {"type": ["quarterlyNetIncome"]}, "quarterlyNetIncome": [
                {"asOfDate": "2026-09-30", "reportedValue": {"raw": 20e7}},
                {"asOfDate": "2026-06-30", "reportedValue": {"raw": 19e7}},
                {"asOfDate": "2026-03-31", "reportedValue": {"raw": 18e7}},
                {"asOfDate": "2025-12-31", "reportedValue": {"raw": 17e7}},
            ]},
            {"meta": {"type": ["quarterlyDilutedEPS"]}, "quarterlyDilutedEPS": [
                {"asOfDate": "2026-03-31", "reportedValue": {"raw": 10.0}},
                {"asOfDate": "2025-12-31", "reportedValue": {"raw": 10.0}},
                {"asOfDate": "2025-09-30", "reportedValue": {"raw": 10.0}},
                {"asOfDate": "2025-06-30", "reportedValue": {"raw": 10.0}},
            ]},
        ]}}
        res = facts.analyse(doc_mix, "TESTBANK")
        self.assertIsNone(res["rows"][0]["revenue_yoy"])
        self.assertNotIn("eps_diluted", res["ttm"])
        self.assertIsNone(facts.metrics_row("TESTBANK", res)["eps_ttm"])


if __name__ == "__main__":
    unittest.main()
