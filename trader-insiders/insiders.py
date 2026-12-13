#!/usr/bin/env python3
"""NSE Institutional Flows, Bulk/Block Deals & SEBI Insider Disclosures for
trader-insiders (India). Standard library only, zero API keys.

Reads official public NSE & SEBI disclosure archives from
nsearchives.nseindia.com:
  - NSE Daily Bulk Deals (> 0.5% of listed shares):
    https://nsearchives.nseindia.com/content/equities/bulk.csv
  - NSE Daily Block Deals (institutional block window, min order ₹25 Cr since Dec 2025):
    https://nsearchives.nseindia.com/content/equities/block.csv
  - SEBI PIT Insider Trading Disclosures RSS (promoters/directors/KMP; insider -> company
    within 2 trading days, company -> exchange within 2 more, so up to ~4 after the trade):
    https://nsearchives.nseindia.com/content/RSS/Insider_Trading.xml
  - SEBI SAST Regulation 29 Substantial Acquisition RSS (>= 5% or +-2% change):
    https://nsearchives.nseindia.com/content/RSS/Sast_Regulation29.xml
  - NSE Participant-wise Derivatives Open Interest (FII, DII, Pro, Client):
    https://nsearchives.nseindia.com/content/nsccl/fao_participant_oi_<DDMMYYYY>.csv

    python3 insiders.py deals                          # today's NSE bulk & block deals
    python3 insiders.py deals --symbol RELIANCE --min-value-cr 10
    python3 insiders.py filings                        # latest SEBI PIT & SAST Reg 29 filings
    python3 insiders.py flows                          # latest FII/DII/Pro/Client participant OI
    python3 insiders.py flows --date 2026-12-11
    python3 insiders.py new                            # only deals & filings unseen since last check

State: `new` persists seen items and rolling deal history in
trader/state/insiders.json so each disclosure alerts once and daily CSV
snapshots accumulate over time. Flags any symbol present in
trader/portfolio.json or trader/watchlist.json.

Offline: --offline DIR reads bulk.csv, block.csv, Insider_Trading.xml,
Sast_Regulation29.xml, and fao_participant_oi_<DDMMYYYY>.csv (or
fao_participant_oi.csv) from DIR.

Public post-trade disclosures only, never inside information and never advice.
"""

import argparse
import csv
import datetime as _dt
import hashlib
import http.client
import io
import json
import os
import re
import sys
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET

BULK_URL = "https://nsearchives.nseindia.com/content/equities/bulk.csv"
BLOCK_URL = "https://nsearchives.nseindia.com/content/equities/block.csv"
PIT_RSS_URL = "https://nsearchives.nseindia.com/content/RSS/Insider_Trading.xml"
SAST_RSS_URL = "https://nsearchives.nseindia.com/content/RSS/Sast_Regulation29.xml"
PART_OI_URL = "https://nsearchives.nseindia.com/content/nsccl/fao_participant_oi_%s.csv"
# nsearchives.nseindia.com drops requests whose User-Agent is not a desktop browser.
NSE_HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,text/csv,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}
CRORE = 1e7
IST_OFFSET = _dt.timedelta(hours=5, minutes=30)

LEGAL_WORDS = {"limited", "ltd", "pvt", "private", "the"}


class InsiderError(Exception):
    pass


# ---------------------------------------------------------------- helpers

def normalize_symbol(sym):
    s = (sym or "").strip().upper()
    for pfx in ("NSE:", "BSE:", "NFO:", "BFO:"):
        if s.startswith(pfx):
            s = s[len(pfx):]
            break
    if s.endswith(".NS") or s.endswith(".BO"):
        s = s[:-3]
    return s


DEFAULT_NSE_NAMES = {
    "ADANIENT": "Adani Enterprises Limited",
    "ADANIPORTS": "Adani Ports and Special Economic Zone Limited",
    "APOLLOHOSP": "Apollo Hospitals Enterprise Limited",
    "ASIANPAINT": "Asian Paints Limited",
    "AXISBANK": "Axis Bank Limited",
    "BAJAJ-AUTO": "Bajaj Auto Limited",
    "BAJAJFINSV": "Bajaj Finserv Limited",
    "BAJFINANCE": "Bajaj Finance Limited",
    "BEL": "Bharat Electronics Limited",
    "BHARTIARTL": "Bharti Airtel Limited",
    "BPCL": "Bharat Petroleum Corporation Limited",
    "BRITANNIA": "Britannia Industries Limited",
    "CAMPUS": "Campus Activewear Limited",
    "CIPLA": "Cipla Limited",
    "CLEAN": "Clean Science and Technology Limited",
    "COALINDIA": "Coal India Limited",
    "DRREDDY": "Dr. Reddy's Laboratories Limited",
    "EICHERMOT": "Eicher Motors Limited",
    "FACT": "The Fertilisers and Chemicals Travancore Limited",
    "GRASIM": "Grasim Industries Limited",
    "HAL": "Hindustan Aeronautics Limited",
    "HCLTECH": "HCL Technologies Limited",
    "HDFCBANK": "HDFC Bank Limited",
    "HDFCLIFE": "HDFC Life Insurance Company Limited",
    "HEROMOTOCO": "Hero MotoCorp Limited",
    "HINDALCO": "Hindalco Industries Limited",
    "HINDUNILVR": "Hindustan Unilever Limited",
    "ICICIBANK": "ICICI Bank Limited",
    "IDEA": "Vodafone Idea Limited",
    "INDUSINDBK": "IndusInd Bank Limited",
    "INFY": "Infosys Limited",
    "ITC": "ITC Limited",
    "JSWSTEEL": "JSW Steel Limited",
    "KOTAKBANK": "Kotak Mahindra Bank Limited",
    "LT": "Larsen & Toubro Limited",
    "M&M": "Mahindra & Mahindra Limited",
    "MARUTI": "Maruti Suzuki India Limited",
    "NESTLEIND": "Nestle India Limited",
    "NTPC": "NTPC Limited",
    "OIL": "Oil India Limited",
    "ONGC": "Oil and Natural Gas Corporation Limited",
    "POWERGRID": "Power Grid Corporation of India Limited",
    "RELIANCE": "Reliance Industries Limited",
    "ROUTE": "Route Mobile Limited",
    "SBILIFE": "SBI Life Insurance Company Limited",
    "SBIN": "State Bank of India",
    "SHRIRAMFIN": "Shriram Finance Limited",
    "STAR": "Strides Pharma Science Limited",
    "SUNPHARMA": "Sun Pharmaceutical Industries Limited",
    "TATACONSUM": "Tata Consumer Products Limited",
    "TATAMOTORS": "Tata Motors Limited",
    "TATASTEEL": "Tata Steel Limited",
    "TCS": "Tata Consultancy Services Limited",
    "TECHM": "Tech Mahindra Limited",
    "TITAN": "Titan Company Limited",
    "TRENT": "Trent Limited",
    "ULTRACEMCO": "UltraTech Cement Limited",
    "WIPRO": "Wipro Limited",
}


def _norm_company(text):
    """Exact-match key for a company name: drop only legal-form words (Limited, Ltd, Pvt, The).

    Words like India, Indian, Bank or Industries are kept: "Bank of India", "State Bank of India"
    and "Indian Bank" are different companies.
    """
    s = (text or "").lower().replace("&", " and ")
    return " ".join(w for w in re.sub(r"[^a-z0-9]+", " ", s).split() if w not in LEGAL_WORDS)


def ist_today():
    return (_dt.datetime.now(_dt.timezone.utc).replace(tzinfo=None) + IST_OFFSET).date()


def parse_nse_date(text):
    """'11-DEC-2026' or '2026-12-11' -> '2026-12-11'."""
    t = (text or "").strip()
    if not t:
        return None
    for fmt in ("%d-%b-%Y", "%d-%B-%Y", "%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y"):
        try:
            return _dt.datetime.strptime(t, fmt).date().isoformat()
        except ValueError:
            pass
    return t


def _to_float(val):
    try:
        return float(str(val or "").replace(",", "").strip())
    except ValueError:
        return None


def _to_int(val):
    f = _to_float(val)
    return int(round(f)) if f is not None else None


def download(url, timeout=30):
    req = urllib.request.Request(url, headers=NSE_HEADERS)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.read()
    except urllib.error.HTTPError as exc:
        raise InsiderError("HTTP %s for %s" % (exc.code, url))
    except urllib.error.URLError as exc:
        raise InsiderError("could not reach %s: %s" % (url, exc.reason))
    except (http.client.HTTPException, OSError) as exc:
        raise InsiderError("could not read %s: %s" % (url, exc or type(exc).__name__))


def read_source(url, offline, fname):
    if offline:
        path = offline if os.path.isfile(offline) else os.path.join(offline, fname)
        if not os.path.isfile(path):
            raise InsiderError("offline: no file %s" % path)
        with open(path, "rb") as fh:
            return fh.read()
    return download(url)


def load_json(path):
    if path and os.path.isfile(path):
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    return None


def universe_maps(path="trader/universe.txt"):
    """({SYMBOL: name}, {norm_company: SYMBOL}) from trader/universe.txt (with NSE blue-chip fallback)."""
    sym_to_name, name_to_sym = {}, {}
    for sym, name in DEFAULT_NSE_NAMES.items():
        sym_to_name[sym] = name
        cn = _norm_company(name)
        if cn:
            name_to_sym[cn] = sym
    if path and os.path.isfile(path):
        with open(path, encoding="utf-8", errors="replace") as fh:
            for ln in fh:
                ln = ln.strip()
                if not ln or ln.startswith("#") or "|" not in ln:
                    continue
                sym, name = ln.split("|", 1)
                sym = normalize_symbol(sym)
                name = name.strip()
                if sym and name:
                    sym_to_name[sym] = name
                    cn = _norm_company(name)
                    if cn:
                        name_to_sym[cn] = sym
    return sym_to_name, name_to_sym


def watched_symbols(portfolio="trader/portfolio.json", watchlist="trader/watchlist.json"):
    """Set of NSE symbols the user holds or is watching."""
    out = set()
    pf = load_json(portfolio) or {}
    for p in pf.get("positions", []):
        sym = p.get("tradingsymbol") or p.get("ticker") or p.get("symbol")
        if sym:
            out.add(normalize_symbol(sym))
    wl = load_json(watchlist) or {}
    for h in wl.get("hits", []):
        sym = h.get("symbol") or h.get("ticker")
        if sym:
            out.add(normalize_symbol(sym))
    return out


# ---------------------------------------------------------------- bulk & block deals

def parse_deals_csv(data, kind):
    """Parse NSE bulk.csv or block.csv -> list of deal dicts."""
    text = data.decode("utf-8", "replace").lstrip("\ufeff")
    reader = csv.DictReader(io.StringIO(text))
    if not reader.fieldnames:
        raise InsiderError("%s CSV has no header" % kind)
    rows = []
    for raw in reader:
        r = {(k.strip().lower() if k else ""): (v.strip() if isinstance(v, str) else "") for k, v in raw.items()}
        sym = normalize_symbol(r.get("symbol") or "")
        if not sym:
            continue
        qty = _to_int(r.get("quantity traded"))
        price = _to_float(r.get("trade price / wght. avg. price"))
        val_inr = round(qty * price, 2) if (qty is not None and price is not None) else None
        val_cr = round(val_inr / CRORE, 2) if val_inr is not None else None
        side = (r.get("buy/sell") or "").upper()
        date_iso = parse_nse_date(r.get("date") or "")
        client = " ".join((r.get("client name") or "").split())
        sec_name = " ".join((r.get("security name") or "").split())
        remarks = (r.get("remarks") or "").strip()
        if remarks == "-":
            remarks = ""
        key_src = "%s|%s|%s|%s|%s|%s|%s" % (kind, date_iso, sym, client, side, qty, price)
        fp = hashlib.sha1(key_src.encode("utf-8")).hexdigest()[:16]
        rows.append({
            "id": "%s:%s" % (kind, fp),
            "kind": kind,
            "date": date_iso,
            "symbol": sym,
            "security": sec_name,
            "client": client,
            "side": side,
            "qty": qty,
            "price": round(price, 2) if price is not None else None,
            "value_inr": val_inr,
            "value_cr": val_cr,
            "remarks": remarks,
        })
    rows.sort(key=lambda d: (-(d["value_inr"] or 0.0), d["symbol"], d["client"]))
    return rows


def load_deals(deal_type="all", offline=None):
    rows, notes = [], []
    targets = []
    if deal_type in ("all", "bulk"):
        targets.append(("bulk", BULK_URL, "bulk.csv"))
    if deal_type in ("all", "block"):
        targets.append(("block", BLOCK_URL, "block.csv"))
    for kind, url, fname in targets:
        try:
            raw = read_source(url, offline, fname)
            rows += parse_deals_csv(raw, kind)
        except InsiderError as exc:
            if offline and "no file" in str(exc) and deal_type == "all":
                notes.append("skipped %s: %s" % (kind, exc))
            else:
                raise
    rows.sort(key=lambda d: (-(d["value_inr"] or 0.0), d["symbol"], d["client"]))
    return rows, notes


def filter_deals(rows, symbols=None, client=None, min_value_cr=None, side=None):
    want_syms = {normalize_symbol(s) for s in (symbols or []) if s}
    want_client = (client or "").strip().lower()
    want_side = (side or "").strip().upper()
    out = []
    for r in rows:
        if want_syms and r["symbol"] not in want_syms:
            continue
        if want_client and want_client not in r["client"].lower():
            continue
        if want_side and r["side"] != want_side:
            continue
        if min_value_cr is not None and (r["value_cr"] is None or r["value_cr"] < min_value_cr):
            continue
        out.append(r)
    return out


# ---------------------------------------------------------------- SEBI PIT & SAST RSS

def _local(tag):
    return tag.rsplit("}", 1)[-1]


def _text(el, name):
    for c in el.iter():
        if _local(c.tag) == name:
            return (c.text or "").strip()
    return ""


def parse_disclosure_rss(data, kind, name_to_sym=None):
    """Parse NSE Insider_Trading.xml (PIT) or Sast_Regulation29.xml (SAST)."""
    try:
        root = ET.fromstring(data)
    except ET.ParseError as exc:
        raise InsiderError("%s RSS is not valid XML: %s" % (kind, exc))
    name_to_sym = name_to_sym or {}
    out = []
    for it in root.iter("item"):
        company = _text(it, "title")
        desc = _text(it, "description")
        link = _text(it, "link")
        pub = _text(it, "pubDate")
        cn = _norm_company(company)
        sym = name_to_sym.get(cn)
        acquirer = ""
        m = re.search(r"ACQUIRER[^:]*:\s*(.+)$", desc, re.I)
        if m:
            acquirer = m.group(1).strip()
        key_src = "%s|%s|%s|%s" % (kind, company, pub, link)
        fp = hashlib.sha1(key_src.encode("utf-8")).hexdigest()[:16]
        out.append({
            "id": "%s:%s" % (kind, fp),
            "kind": kind,
            "regulation": "SEBI PIT (Insider Trading)" if kind == "pit" else "SEBI SAST Reg 29",
            "company": company,
            "symbol": sym,
            "acquirer": acquirer,
            "description": desc,
            "pub_date": pub,
            "link": link,
        })
    return out


def load_filings(filing_type="all", offline=None, name_to_sym=None):
    rows, notes = [], []
    targets = []
    if filing_type in ("all", "pit"):
        targets.append(("pit", PIT_RSS_URL, "Insider_Trading.xml"))
    if filing_type in ("all", "sast"):
        targets.append(("sast", SAST_RSS_URL, "Sast_Regulation29.xml"))
    for kind, url, fname in targets:
        try:
            raw = read_source(url, offline, fname)
            rows += parse_disclosure_rss(raw, kind, name_to_sym)
        except InsiderError as exc:
            if offline and "no file" in str(exc) and filing_type == "all":
                notes.append("skipped %s: %s" % (kind, exc))
            else:
                raise
    return rows, notes


def filter_filings(rows, symbols=None, company=None):
    want_syms = {normalize_symbol(s) for s in (symbols or []) if s}
    want_co = (company or "").strip().lower()
    out = []
    for r in rows:
        if want_syms:
            sym_ok = r.get("symbol") in want_syms or (
                not r.get("symbol") and any(re.search(r"(?<![A-Z0-9&])%s(?![A-Z0-9&])" % re.escape(s),
                                                      r["company"].upper()) for s in want_syms))
            if not sym_ok:
                continue
        if want_co and want_co not in r["company"].lower() and want_co not in (r.get("acquirer") or "").lower():
            continue
        out.append(r)
    return out


# ---------------------------------------------------------------- FII/DII Participant OI flows

def parse_participant_oi(data, source_date=None):
    """Parse NSE fao_participant_oi_<DDMMYYYY>.csv -> structured FII/DII/Pro/Client positioning."""
    text = data.decode("utf-8", "replace").lstrip("\ufeff")
    lines = [ln for ln in text.splitlines() if ln.strip()]
    if len(lines) < 3:
        raise InsiderError("participant OI CSV is too short")
    title_line = lines[0].replace('"', "").strip()
    m = re.search(r"as on\s+([A-Za-z]+\s+\d{1,2},?\s+\d{4})", title_line, re.I)
    as_of = source_date
    if m:
        raw_d = m.group(1).replace(",", "")
        for fmt in ("%b %d %Y", "%B %d %Y"):
            try:
                as_of = _dt.datetime.strptime(raw_d, fmt).date().isoformat()
                break
            except ValueError:
                pass
    reader = csv.DictReader(io.StringIO("\n".join(lines[1:])))
    participants = {}
    for raw in reader:
        r = {(k.strip() if k else ""): (v.strip() if isinstance(v, str) else "") for k, v in raw.items()}
        ctype = (r.get("Client Type") or "").strip()
        if not ctype or ctype.upper() == "TOTAL":
            continue
        fi_l = _to_int(r.get("Future Index Long")) or 0
        fi_s = _to_int(r.get("Future Index Short")) or 0
        fs_l = _to_int(r.get("Future Stock Long")) or 0
        fs_s = _to_int(r.get("Future Stock Short")) or 0
        oc_l = _to_int(r.get("Option Index Call Long")) or 0
        oc_s = _to_int(r.get("Option Index Call Short")) or 0
        op_l = _to_int(r.get("Option Index Put Long")) or 0
        op_s = _to_int(r.get("Option Index Put Short")) or 0
        tot_fi = fi_l + fi_s
        long_pct = round(100.0 * fi_l / tot_fi, 1) if tot_fi > 0 else None
        participants[ctype] = {
            "client_type": ctype,
            "fut_index_long": fi_l, "fut_index_short": fi_s, "fut_index_net": fi_l - fi_s,
            "fut_index_long_pct": long_pct,
            "fut_stock_long": fs_l, "fut_stock_short": fs_s, "fut_stock_net": fs_l - fs_s,
            "opt_index_call_net": oc_l - oc_s, "opt_index_put_net": op_l - op_s,
        }
    if not participants:
        raise InsiderError("no participant rows found in participant OI CSV")
    fii = participants.get("FII") or {}
    lp = fii.get("fut_index_long_pct")
    if lp is None:
        regime = "unknown"
    elif lp >= 70.0:
        regime = "FII crowded long (>=70%: strong trend, watch exhaustion)"
    elif lp >= 55.0:
        regime = "FII net long (constructive)"
    elif lp >= 45.0:
        regime = "FII neutral (45-55%)"
    elif lp >= 25.0:
        regime = "FII net short (cautious / sell-on-rise)"
    else:
        regime = "FII heavily short (<25%: high short-covering squeeze risk)"
    return {"as_of": as_of, "title": title_line, "participants": participants,
            "fii_index_long_pct": lp, "fii_regime": regime}


def _parse_iso_date(date_str):
    try:
        return _dt.date.fromisoformat(str(date_str).strip())
    except ValueError:
        raise InsiderError('--date wants YYYY-MM-DD, got %r' % date_str)


def _oi_file_sort_key(name):
    m = re.match(r"^fao_participant_oi_(\d{2})(\d{2})(\d{4})\.csv$", name)
    if m:
        return (int(m.group(3)), int(m.group(2)), int(m.group(1)), name)
    return (0, 0, 0, name)


def load_flows(date_str=None, offline=None):
    if offline:
        if os.path.isfile(offline):
            with open(offline, "rb") as fh:
                return parse_participant_oi(fh.read(), date_str)
        if date_str:
            d = _parse_iso_date(date_str)
            cands = ["fao_participant_oi_%s.csv" % d.strftime("%d%m%Y"), "fao_participant_oi.csv"]
        else:
            cands = sorted((f for f in os.listdir(offline) if f.startswith("fao_participant_oi") and f.endswith(".csv")),
                           key=_oi_file_sort_key, reverse=True)
        for name in cands:
            p = os.path.join(offline, name)
            if os.path.isfile(p):
                with open(p, "rb") as fh:
                    return parse_participant_oi(fh.read(), date_str)
        raise InsiderError("no fao_participant_oi*.csv found in %s" % offline)
    if date_str:
        d = _parse_iso_date(date_str)
        raw = download(PART_OI_URL % d.strftime("%d%m%Y"))
        return parse_participant_oi(raw, d.isoformat())
    # Walk back up to 10 days to find the latest published trading day's EOD file
    d = ist_today()
    last_err = None
    for _ in range(10):
        if d.weekday() < 5:
            try:
                raw = download(PART_OI_URL % d.strftime("%d%m%Y"))
                return parse_participant_oi(raw, d.isoformat())
            except InsiderError as exc:
                last_err = exc
        d -= _dt.timedelta(days=1)
    raise InsiderError("could not fetch recent NSE participant OI file (%s)" % last_err)


# ---------------------------------------------------------------- rendering

def _money_cr(v):
    return "-" if v is None else "\u20b9%s Cr" % "{:,.2f}".format(v)


def render_deals(rows, watch):
    if not rows:
        return "No matching NSE bulk or block deals.\n"
    out = ["NSE Bulk & Block Deals (%d row%s, largest value first):" % (len(rows), "" if len(rows) == 1 else "s")]
    for r in rows:
        mark = "* " if r["symbol"] in watch else "  "
        out.append("%s%s  %-5s %-12s %-4s %10s @ \u20b9%8.2f  (%s)  %s" % (
            mark, r["date"] or "-", r["kind"].upper(), r["symbol"], r["side"],
            "{:,}".format(r["qty"]) if r["qty"] is not None else "-",
            r["price"] or 0.0, _money_cr(r["value_cr"]), r["client"]))
    out.append("Public NSE post-trade disclosures (>0.5% equity or institutional block window), not advice.")
    return "\n".join(out) + "\n"


def render_filings(rows, watch):
    if not rows:
        return "No matching SEBI PIT / SAST Reg 29 disclosures.\n"
    out = ["SEBI Insider (PIT) & Substantial Acquisition (SAST Reg 29) Disclosures (%d):" % len(rows)]
    for r in rows:
        sym = r.get("symbol") or "-"
        mark = "* " if sym in watch else "  "
        extra = (" | Acquirer: " + r["acquirer"]) if r.get("acquirer") else (" | " + r["description"][:90])
        out.append("%s[%s] %-12s %-28s %s%s" % (mark, r["kind"].upper(), sym, r["company"][:28],
                                                r["pub_date"], extra))
        out.append("    %s" % r["link"])
    out.append("Public SEBI disclosures (filed after the trade: under PIT the insider has 2 trading days to tell "
               "the company and the company 2 more to tell NSE), not inside info.")
    return "\n".join(out) + "\n"


def render_flows(doc):
    out = ["NSE Derivatives Participant-wise Open Interest (as of %s):" % (doc.get("as_of") or "unknown")]
    out.append("%-8s %12s %12s %12s %8s %12s %12s %12s" % (
        "TYPE", "IDX FUT L", "IDX FUT S", "IDX FUT NET", "LONG %", "STK FUT NET", "IDX CALL NET", "IDX PUT NET"))
    for key in ("FII", "DII", "Pro", "Client"):
        p = doc["participants"].get(key)
        if not p:
            continue
        out.append("%-8s %12s %12s %+12s %7s%% %+12s %+12s %+12s" % (
            key,
            "{:,}".format(p["fut_index_long"]),
            "{:,}".format(p["fut_index_short"]),
            "{:,}".format(p["fut_index_net"]),
            ("%.1f" % p["fut_index_long_pct"]) if p["fut_index_long_pct"] is not None else "-",
            "{:,}".format(p["fut_stock_net"]),
            "{:,}".format(p["opt_index_call_net"]),
            "{:,}".format(p["opt_index_put_net"]),
        ))
    out.append("")
    out.append("FII Index Futures Regime: %s." % doc["fii_regime"])
    out.append("Source: NSE daily participant OI CSV (end-of-day positioning, not financial advice).")
    return "\n".join(out) + "\n"


# ---------------------------------------------------------------- commands

def cmd_deals(a):
    watch = watched_symbols(a.portfolio, a.watchlist)
    rows, notes = load_deals(a.type, a.offline)
    rows = filter_deals(rows, a.symbol, a.client, a.min_value_cr, a.side)
    for r in rows:
        r["watched"] = r["symbol"] in watch
    if a.json:
        print(json.dumps({"deals": rows[:a.limit] if a.limit else rows, "total": len(rows), "notes": notes}, indent=2))
    else:
        sys.stdout.write(render_deals(rows[:a.limit] if a.limit else rows, watch))
        for n in notes:
            print("note: " + n)
    return 0 if rows else 1


def cmd_filings(a):
    watch = watched_symbols(a.portfolio, a.watchlist)
    _, name_to_sym = universe_maps(a.universe)
    rows, notes = load_filings(a.type, a.offline, name_to_sym)
    rows = filter_filings(rows, a.symbol, a.company)
    for r in rows:
        r["watched"] = bool(r.get("symbol") and r["symbol"] in watch)
    if a.json:
        print(json.dumps({"filings": rows[:a.limit] if a.limit else rows, "total": len(rows), "notes": notes}, indent=2))
    else:
        sys.stdout.write(render_filings(rows[:a.limit] if a.limit else rows, watch))
        for n in notes:
            print("note: " + n)
    return 0 if rows else 1


def cmd_flows(a):
    doc = load_flows(a.date, a.offline)
    if a.json:
        print(json.dumps(doc, indent=2))
    else:
        sys.stdout.write(render_flows(doc))
    return 0


def cmd_new(a):
    watch = watched_symbols(a.portfolio, a.watchlist)
    _, name_to_sym = universe_maps(a.universe)
    state = load_json(a.state) or {}
    seen_list = list(state.get("seen") or [])
    seen = set(seen_list)
    history = list(state.get("deal_history") or [])
    deals, notes1 = load_deals("all", a.offline)
    deals = filter_deals(deals, a.symbol, a.client, a.min_value_cr, None)
    filings, notes2 = load_filings("all", a.offline, name_to_sym)
    filings = filter_filings(filings, a.symbol, a.client)
    new_deals = [d for d in deals if d["id"] not in seen]
    new_filings = [f for f in filings if f["id"] not in seen]
    for d in new_deals:
        d["watched"] = d["symbol"] in watch
    for f in new_filings:
        f["watched"] = bool(f.get("symbol") and f["symbol"] in watch)
    if a.json:
        print(json.dumps({"new_deals": new_deals, "new_filings": new_filings,
                          "notes": notes1 + notes2}, indent=2))
    else:
        if not new_deals and not new_filings:
            print("Nothing new since last check.")
        else:
            if new_deals:
                sys.stdout.write(render_deals(new_deals, watch))
            if new_filings:
                sys.stdout.write(render_filings(new_filings, watch))
        for n in notes1 + notes2:
            print("note: " + n)
    if not a.dry_run:
        for d in deals:
            if d["id"] not in seen:
                seen.add(d["id"])
                seen_list.append(d["id"])
                history.append(d)
        for f in filings:
            if f["id"] not in seen:
                seen.add(f["id"])
                seen_list.append(f["id"])
        state["seen"] = seen_list[-5000:]
        state["deal_history"] = history[-1000:]
        state["last_check"] = _dt.datetime.now(_dt.timezone.utc).replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")
        folder = os.path.dirname(a.state)
        if folder:
            os.makedirs(folder, exist_ok=True)
        with open(a.state, "w", encoding="utf-8") as fh:
            json.dump(state, fh, indent=2)
            fh.write("\n")
    return 0 if (new_deals or new_filings) else 1


def main(argv=None):
    ap = argparse.ArgumentParser(description="NSE Bulk/Block Deals, SEBI PIT/SAST Disclosures & FII/DII Flows (trader-insiders).")
    sub = ap.add_subparsers(dest="cmd")

    p = sub.add_parser("deals", help="NSE daily bulk and block deals")
    p.add_argument("--type", choices=["all", "bulk", "block"], default="all")
    p.add_argument("--symbol", nargs="*", help="filter to these NSE symbols")
    p.add_argument("--client", help="substring match on client/institution name")
    p.add_argument("--side", choices=["BUY", "SELL", "buy", "sell"])
    p.add_argument("--min-value-cr", type=float, help="minimum deal value in INR Crores")
    p.add_argument("--limit", type=int, default=30)
    p.add_argument("--portfolio", default="trader/portfolio.json")
    p.add_argument("--watchlist", default="trader/watchlist.json")
    p.add_argument("--offline", metavar="PATH")
    p.add_argument("--json", action="store_true")

    p = sub.add_parser("filings", help="SEBI PIT insider trading & SAST Reg 29 RSS disclosures")
    p.add_argument("--type", choices=["all", "pit", "sast"], default="all")
    p.add_argument("--symbol", nargs="*")
    p.add_argument("--company", help="substring match on company or acquirer name")
    p.add_argument("--limit", type=int, default=30)
    p.add_argument("--universe", default="trader/universe.txt")
    p.add_argument("--portfolio", default="trader/portfolio.json")
    p.add_argument("--watchlist", default="trader/watchlist.json")
    p.add_argument("--offline", metavar="DIR")
    p.add_argument("--json", action="store_true")

    p = sub.add_parser("flows", help="NSE FII/DII/Pro/Client derivatives participant open interest")
    p.add_argument("--date", help="YYYY-MM-DD (default: latest published trading day)")
    p.add_argument("--offline", metavar="PATH")
    p.add_argument("--json", action="store_true")

    p = sub.add_parser("new", help="only unseen bulk/block deals and SEBI PIT/SAST disclosures")
    p.add_argument("--symbol", nargs="*")
    p.add_argument("--client", help="substring filter on client/company/acquirer")
    p.add_argument("--min-value-cr", type=float)
    p.add_argument("--state", default="trader/state/insiders.json")
    p.add_argument("--universe", default="trader/universe.txt")
    p.add_argument("--portfolio", default="trader/portfolio.json")
    p.add_argument("--watchlist", default="trader/watchlist.json")
    p.add_argument("--offline", metavar="DIR")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--json", action="store_true")

    a = ap.parse_args(argv)
    if not a.cmd:
        ap.print_help()
        return 1
    try:
        return {"deals": cmd_deals, "filings": cmd_filings, "flows": cmd_flows, "new": cmd_new}[a.cmd](a)
    except InsiderError as exc:
        print("insiders.py: %s" % exc, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
