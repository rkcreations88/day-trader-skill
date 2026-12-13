"""Bundle fetcher and data-quality analyzer for replay.py."""

import datetime
import json
import os
import re
import time

from lib.nse_common import CLOSE_TIME, OPEN_TIME, fetch_yahoo_chart as _fetch_yf, normalize_symbol, to_ist, utc_of
from lib.replay_util import (
    PAUSE, PULSE_SYMBOLS, SESSION_SLOTS_5M, ReplayError,
    find_offline_file, fmt_utc, is_trading_day, parse_now, parse_v8_bars,
    read_json_maybe_gz, safe_fname, write_json,
)

_FACADE = None


def bind_facade(d):
    global _FACADE
    _FACADE = d


def fetch_yahoo_chart(sym, rng, interval):
    uopen = _FACADE.get("_urlopen") if isinstance(_FACADE, dict) else None
    slp = _FACADE.get("_sleep") if isinstance(_FACADE, dict) else None
    return _fetch_yf(sym, rng, interval, ReplayError, pause=PAUSE, urlopen_fn=uopen, sleep_fn=slp)


def load_symbols_from_args(args):
    syms = []
    if getattr(args, "symbols", None):
        syms.extend(normalize_symbol(tok) for tok in re.split(r"[,\s]+", args.symbols) if tok.strip())
    elif getattr(args, "watchlist", None):
        if not os.path.exists(args.watchlist):
            raise ReplayError("no watchlist at %s" % args.watchlist)
        with open(args.watchlist, encoding="utf-8") as fh:
            doc = json.load(fh)
        for item in (doc.get("hits", []) if isinstance(doc, dict) else doc):
            s = item.get("symbol") if isinstance(item, dict) else str(item)
            if s:
                syms.append(normalize_symbol(s))
    elif getattr(args, "universe", None):
        if not os.path.exists(args.universe):
            raise ReplayError("no universe file at %s" % args.universe)
        with open(args.universe, encoding="utf-8") as fh:
            for ln in fh:
                ln = ln.strip()
                if ln and not ln.startswith("#"):
                    syms.append(normalize_symbol(ln.split("|")[0]))
    out = []
    for s in syms:
        if s and not s.startswith("^") and s not in out:
            out.append(s)
    if getattr(args, "limit", None):
        out = out[:args.limit]
    if not out:
        raise ReplayError("provide --symbols RELIANCE,TCS,... or --watchlist PATH or --universe PATH")
    return out


def session_dates_from_5m(parsed, cutoff_date=None):
    by_day = {}
    for b in parsed["bars"]:
        ist = to_ist(utc_of(b["t"]))
        d = ist.date()
        if (cutoff_date is not None and d > cutoff_date) or not is_trading_day(d):
            continue
        if OPEN_TIME <= ist.time() < CLOSE_TIME:
            by_day.setdefault(d, set()).add(ist.time())
    return by_day


def analyze_symbol_quality(parsed_5m, parsed_daily, replay_days):
    by_day = session_dates_from_5m(parsed_5m)
    first_replay = datetime.date.fromisoformat(replay_days[0]) if replay_days else None
    prior_full = sum(1 for d, slots in by_day.items()
                     if first_replay and d < first_replay and len(slots) >= SESSION_SLOTS_5M - 6)
    day_gaps = {}
    for iso in replay_days:
        got = len(by_day.get(datetime.date.fromisoformat(iso), set()))
        if SESSION_SLOTS_5M - got > 0:
            day_gaps[iso] = {"present": got, "missing": SESSION_SLOTS_5M - got}
    return {
        "prior_full_5m_sessions": prior_full,
        "daily_bars": len(parsed_daily["bars"]) if parsed_daily else 0,
        "null_5m_bars": parsed_5m.get("null_bars", 0),
        "replay_day_gaps": day_gaps,
    }


def build_bundle(symbols, out_dir, days=5, with_1m=False, pause=PAUSE, offline_dir=None, now_utc=None):
    """Fetch (or assemble from offline_dir) a self-contained historical replay bundle."""
    os.makedirs(out_dir, exist_ok=True)
    now_utc = now_utc or parse_now(None)
    cutoff_date = to_ist(now_utc).date()
    slp = (_FACADE.get("_sleep") if isinstance(_FACADE, dict) else None) or time.sleep
    all_5m, all_daily, has_1m_syms, errors = {}, {}, [], {}

    for idx, sym in enumerate(symbols):
        ns = normalize_symbol(sym)
        if offline_dir:
            p5 = find_offline_file(offline_dir, [
                os.path.join("5m", "%s.json.gz" % ns), os.path.join("5m", "%s.json" % ns),
                "%s-60d5m.json.gz" % ns, "%s-60d5m.json" % ns, "%s.json.gz" % ns, "%s.json" % ns])
            if not p5:
                errors[ns] = "no offline 5m chart found in %s" % offline_dir
                continue
            doc5 = read_json_maybe_gz(p5)
            pd = find_offline_file(offline_dir, [
                os.path.join("daily", "%s.json.gz" % ns), os.path.join("daily", "%s.json" % ns),
                "%s-daily.json.gz" % ns, "%s-daily.json" % ns])
            doc_d = read_json_maybe_gz(pd) if pd else None
            p1 = find_offline_file(offline_dir, [
                os.path.join("1m", "%s.json.gz" % ns), os.path.join("1m", "%s.json" % ns),
                "%s-1m.json.gz" % ns, "%s-1m.json" % ns]) if with_1m else None
            doc1 = read_json_maybe_gz(p1) if p1 else None
        else:
            if idx and pause:
                slp(pause)
            try:
                doc5 = fetch_yahoo_chart(ns, "60d", "5m")
            except ReplayError as exc:
                errors[ns] = str(exc); continue
            doc_d = doc1 = None
            if pause:
                slp(pause)
            try:
                doc_d = fetch_yahoo_chart(ns, "3mo", "1d")
            except ReplayError as exc:
                errors[ns + ":daily"] = str(exc)
            if with_1m:
                if pause:
                    slp(pause)
                try:
                    doc1 = fetch_yahoo_chart(ns, "5d", "1m")
                except ReplayError as exc:
                    errors[ns + ":1m"] = str(exc)

        write_json(os.path.join(out_dir, "5m", "%s.json.gz" % ns), doc5, compress=True)
        all_5m[ns] = parse_v8_bars(doc5)
        if doc_d is not None:
            write_json(os.path.join(out_dir, "daily", "%s.json.gz" % ns), doc_d, compress=True)
            all_daily[ns] = parse_v8_bars(doc_d)
        if doc1 is not None:
            write_json(os.path.join(out_dir, "1m", "%s.json.gz" % ns), doc1, compress=True)
            has_1m_syms.append(ns)

    pulse_loaded = []
    for psym in PULSE_SYMBOLS:
        fn, doc_p = safe_fname(psym), None
        if offline_dir:
            pp = find_offline_file(offline_dir, [
                os.path.join("pulse", "%s.json.gz" % fn), os.path.join("pulse", "%s.json" % fn),
                "%s.json.gz" % fn, "%s.json" % fn])
            if pp:
                doc_p = read_json_maybe_gz(pp)
        else:
            if pause:
                slp(pause)
            try:
                doc_p = fetch_yahoo_chart(psym, "60d", "5m")
            except ReplayError as exc:
                errors[psym] = str(exc)
        if doc_p is not None:
            write_json(os.path.join(out_dir, "pulse", "%s.json.gz" % fn), doc_p, compress=True)
            pulse_loaded.append(psym)

    if not all_5m:
        raise ReplayError("no 5m charts fetched for any symbol (%s)" % (errors or "empty"))

    date_counts = {}
    for parsed in all_5m.values():
        for d, slots in session_dates_from_5m(parsed, cutoff_date=cutoff_date).items():
            if len(slots) >= 4:
                date_counts[d] = date_counts.get(d, 0) + 1
    replay_days = [d.isoformat() for d in sorted(date_counts)[-max(1, int(days)):]]
    manifest = {
        "schema": "day-trader-replay-bundle/v1", "created_at": fmt_utc(now_utc),
        "symbols": sorted(all_5m), "pulse_symbols": pulse_loaded,
        "has_1m": sorted(has_1m_syms), "has_daily": sorted(all_daily),
        "days_requested": int(days), "sessions": replay_days,
        "quality": {ns: analyze_symbol_quality(p, all_daily.get(ns), replay_days) for ns, p in all_5m.items()},
        "errors": errors,
    }
    write_json(os.path.join(out_dir, "manifest.json"), manifest)
    return manifest
