import contextlib
import io
import json
import os
import tempfile
import unittest

from _load import FIX, load

ins = load("trader-insiders", "insiders")
IDIR = os.path.join(FIX, "trader-insiders")
UNIV = os.path.join(IDIR, "universe.txt")


def run(argv):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = ins.main(argv)
    return code, out.getvalue(), err.getvalue()


class InsidersTest(unittest.TestCase):
    def test_parse_deals_and_filters_from_fixtures(self):
        rows, _ = ins.load_deals("all", IDIR)
        self.assertEqual(len(rows), 6)
        # Sorted by value descending: RELIANCE 64.28 Cr > TCS 41.20 Cr > HDFCBANK 35.00 Cr > SBIN 33.82 Cr > ICICIBANK 19.80 Cr > SMALLCO 0.05 Cr
        self.assertEqual(rows[0]["symbol"], "RELIANCE")
        self.assertEqual(rows[0]["value_cr"], 64.28)
        big = ins.filter_deals(rows, min_value_cr=20.0)
        self.assertEqual([r["symbol"] for r in big], ["RELIANCE", "TCS", "HDFCBANK", "SBIN"])
        by_client = ins.filter_deals(rows, client="singapore")
        self.assertEqual([r["symbol"] for r in by_client], ["HDFCBANK"])
        sells = ins.filter_deals(rows, side="SELL")
        self.assertEqual([r["symbol"] for r in sells], ["TCS"])

        # CLI bulk-only and block-only
        rc_b, out_b, err_b = run(["deals", "--type", "block", "--offline", IDIR, "--json"])
        self.assertEqual(rc_b, 0, err_b)
        self.assertEqual([d["symbol"] for d in json.loads(out_b)["deals"]], ["HDFCBANK", "ICICIBANK"])

    def test_parse_pit_and_sast_filings_with_universe_mapping(self):
        _, n2s = ins.universe_maps(UNIV)
        rows, _ = ins.load_filings("all", IDIR, n2s)
        self.assertEqual(len(rows), 3)
        pits = [r for r in rows if r["kind"] == "pit"]
        sasts = [r for r in rows if r["kind"] == "sast"]
        self.assertEqual(sorted(r["symbol"] for r in pits), ["INFY", "RELIANCE"])
        self.assertEqual(sasts[0]["symbol"], "HDFCBANK")
        self.assertIn("LIFE INSURANCE", sasts[0]["acquirer"])

        # CLI filtering by --type and --company
        rc, out, err = run(["filings", "--type", "sast", "--company", "life insurance",
                            "--offline", IDIR, "--universe", UNIV])
        self.assertEqual(rc, 0, err)
        self.assertIn("HDFCBANK", out)
        self.assertNotIn("INFY", out)

    def test_parse_participant_oi_flows_and_fii_regimes(self):
        doc = ins.load_flows(offline=IDIR)
        self.assertEqual(doc["as_of"], "2026-12-11")
        self.assertEqual(doc["participants"]["FII"]["fut_index_net"], 40000)
        self.assertEqual(doc["fii_index_long_pct"], 60.0)
        self.assertIn("net long", doc["fii_regime"])

        rc, out, err = run(["flows", "--date", "2026-12-11", "--offline", IDIR])
        self.assertEqual(rc, 0, err)
        self.assertIn("FII Index Futures Regime", out)
        self.assertIn("60.0%", out)

        # Verify extreme short (<25%) and crowded long (>=70%) regimes
        def oi_csv(fii_l, fii_s):
            return (
                '"Participant wise Open Interest in Equity Derivatives as on Dec 11, 2026"\n'
                "Client Type,Future Index Long,Future Index Short,Future Stock Long,Future Stock Short,"
                "Option Index Call Long,Option Index Put Long,Option Index Call Short,Option Index Put Short\n"
                "FII,%d,%d,100,100,100,100,100,100\n" % (fii_l, fii_s)
            ).encode("utf-8")

        self.assertIn("crowded long", ins.parse_participant_oi(oi_csv(75000, 25000))["fii_regime"])
        self.assertIn("heavily short", ins.parse_participant_oi(oi_csv(20000, 80000))["fii_regime"])
        self.assertIn("neutral", ins.parse_participant_oi(oi_csv(50000, 50000))["fii_regime"])

    def test_new_command_tracks_state_dry_run_and_watched_marker(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = os.path.join(tmp, "state.json")
            pf = os.path.join(tmp, "portfolio.json")
            with open(pf, "w", encoding="utf-8") as fh:
                json.dump({"positions": [{"tradingsymbol": "RELIANCE", "shares": 40}]}, fh)

            # --dry-run does not create state file, flags watched RELIANCE with '*'
            rc_d, out_d, err_d = run(["new", "--offline", IDIR, "--state", state, "--universe", UNIV,
                                      "--portfolio", pf, "--dry-run"])
            self.assertEqual(rc_d, 0, err_d)
            self.assertIn("* 2026-12-11  BULK  RELIANCE", out_d)
            self.assertFalse(os.path.exists(state))

            # Real run writes state + rolling deal_history
            rc1, out1, err1 = run(["new", "--offline", IDIR, "--state", state, "--universe", UNIV,
                                   "--portfolio", pf, "--json"])
            self.assertEqual(rc1, 0, err1)
            j1 = json.loads(out1)
            self.assertEqual(len(j1["new_deals"]), 6)
            self.assertEqual(len(j1["new_filings"]), 3)
            self.assertTrue(any(d["symbol"] == "RELIANCE" and d["watched"] for d in j1["new_deals"]))
            with open(state, encoding="utf-8") as fh:
                st = json.load(fh)
            self.assertEqual(len(st["deal_history"]), 6)

            # Second run sees nothing new -> exit 1
            rc2, out2, _ = run(["new", "--offline", IDIR, "--state", state, "--universe", UNIV, "--json"])
            self.assertEqual(rc2, 1)
            j2 = json.loads(out2)
            self.assertEqual(j2["new_deals"], [])
            self.assertEqual(j2["new_filings"], [])

    def test_regression_seen_chronological_trim_invalid_date_oi_sort_and_short_company(self):
        # 1. seen trims oldest entries chronologically, never evicting new block:* entries
        with tempfile.TemporaryDirectory() as tmp:
            state = os.path.join(tmp, "state.json")
            with open(state, "w", encoding="utf-8") as fh:
                json.dump({"seen": ["sast:old-%04d" % i for i in range(5000)]}, fh)
            rc1, _, err1 = run(["new", "--offline", IDIR, "--state", state, "--universe", UNIV, "--json"])
            self.assertEqual(rc1, 0, err1)
            rc2, out2, _ = run(["new", "--offline", IDIR, "--state", state, "--universe", UNIV, "--json"])
            self.assertEqual(rc2, 1)
            self.assertEqual(json.loads(out2)["new_deals"], [])

        # 2. invalid --date exits cleanly with InsiderError (exit 1, no traceback)
        rc_bad, _, err_bad = run(["flows", "--date", "11-12-2026", "--offline", IDIR])
        self.assertEqual(rc_bad, 1)
        self.assertIn("YYYY-MM-DD", err_bad)

        # 3. offline participant OI picks Dec 11 over Jan 28 despite '28' > '11'
        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(IDIR, "fao_participant_oi_11122026.csv"), encoding="utf-8") as fh:
                dec_csv = fh.read()
            jan_csv = dec_csv.replace("Dec 11, 2026", "Jan 28, 2026")
            with open(os.path.join(tmp, "fao_participant_oi_28012026.csv"), "w", encoding="utf-8") as fh:
                fh.write(jan_csv)
            with open(os.path.join(tmp, "fao_participant_oi_11122026.csv"), "w", encoding="utf-8") as fh:
                fh.write(dec_csv)
            doc = ins.load_flows(offline=tmp)
            self.assertEqual(doc["as_of"], "2026-12-11")

        # 4. short stripped company name ("IT India Ltd" -> "it") must not match unrelated "titan"
        xml = (
            b'<rss version="2.0"><channel><item>'
            b'<title>IT India Ltd</title>'
            b'<link>https://nsearchives.nseindia.com/corporate/xbrl/IT_9999.xml</link>'
            b'<pubDate>11-Dec-2026 16:00</pubDate>'
            b'<description>Equity</description>'
            b'</item></channel></rss>'
        )
        rows = ins.parse_disclosure_rss(xml, "pit", {"titan company": "TITAN", "reliance": "RELIANCE"})
        self.assertIsNone(rows[0]["symbol"])



class NseFetching(unittest.TestCase):
    def test_download_sends_browser_headers_and_wraps_read_timeouts(self):
        import unittest.mock as mock
        seen = []

        def fake_urlopen(req, timeout=None):
            seen.append(req)
            raise TimeoutError("The read operation timed out")

        with mock.patch.object(ins.urllib.request, "urlopen", fake_urlopen):
            with self.assertRaises(ins.InsiderError):
                ins.download(ins.BULK_URL)
        self.assertIn("Chrome/", seen[0].get_header("User-agent"))



class CompanyMatching(unittest.TestCase):
    def test_filings_map_and_filter_by_exact_company_or_whole_symbol(self):
        rss = ("<rss><channel>"
               "<item><title>Bank of India</title><description>x</description><link>a</link></item>"
               "<item><title>State Bank of India</title><description>x</description><link>b</link></item>"
               "<item><title>Voltas Limited</title><description>x</description><link>c</link></item>"
               "</channel></rss>").encode("utf-8")
        name_to_sym = {ins._norm_company("State Bank of India"): "SBIN"}
        rows = ins.parse_disclosure_rss(rss, "pit", name_to_sym)
        self.assertEqual([r["symbol"] for r in rows], [None, "SBIN", None])
        self.assertEqual([r["company"] for r in ins.filter_filings(rows, symbols=["SBIN"])],
                         ["State Bank of India"])
        self.assertEqual(ins.filter_filings(rows, symbols=["LT"]), [])
        self.assertEqual([r["company"] for r in ins.filter_filings(rows, symbols=["VOLTAS"])],
                         ["Voltas Limited"])

        # Built-in NSE blue-chip fallback resolves TCS, SBIN, and LT even when universe.txt is absent
        _, default_n2s = ins.universe_maps(os.path.join(IDIR, "does-not-exist.txt"))
        rss_blue = ("<rss><channel>"
                    "<item><title>Tata Consultancy Services Limited</title><description>x</description><link>a</link></item>"
                    "<item><title>Larsen &amp; Toubro Limited</title><description>x</description><link>b</link></item>"
                    "</channel></rss>").encode("utf-8")
        rows_blue = ins.parse_disclosure_rss(rss_blue, "pit", default_n2s)
        self.assertEqual([r["symbol"] for r in ins.filter_filings(rows_blue, symbols=["TCS", "LT"])], ["TCS", "LT"])


if __name__ == "__main__":
    unittest.main()
