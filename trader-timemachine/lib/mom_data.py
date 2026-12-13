"""Yahoo 10-year daily chart fetching, adjclose parsing, and incremental split-aware merging."""

import gzip
import json
import os
import re
import shutil
import sys

from lib.mom_config import MomError, read_portfolio_symbols, resolve_mode_defaults
from lib.nse_common import fetch_yahoo_chart, normalize_symbol, to_ist, utc_of

PAUSE = 0.20
_FACADE = None


def bind_facade(mod):
    global _FACADE
    _FACADE = mod


def _hooks():
    if isinstance(_FACADE, dict):
        return _FACADE.get("_urlopen"), _FACADE.get("_sleep")
    return None, None


def fetch_yahoo_daily(sym, rng="10y"):
    uopen, slp = _hooks()
    return fetch_yahoo_chart(sym, rng, "1d", MomError, pause=PAUSE, urlopen_fn=uopen, sleep_fn=slp)


def parse_yahoo_daily(doc, fallback_sym=""):
    """Parse Yahoo v8 daily chart -> (symbol, {date_iso: {o, c, raw_c, v}}) using adjclose factor."""
    res = ((doc.get("chart") or {}).get("result") or []) if isinstance(doc, dict) else []
    if not res:
        return normalize_symbol(fallback_sym), {}
    r0 = res[0] or {}
    sym = normalize_symbol((r0.get("meta") or {}).get("symbol") or fallback_sym)
    stamps = r0.get("timestamp") or []
    ind = r0.get("indicators") or {}
    q = (ind.get("quote") or [{}])[0] or {}
    adj_arr = ((ind.get("adjclose") or [{}])[0] or {}).get("adjclose") or []
    o_a, c_a, v_a = q.get("open") or [], q.get("close") or [], q.get("volume") or []

    out = {}
    for i, ts in enumerate(stamps):
        if ts is None or i >= len(c_a) or c_a[i] is None:
            continue
        raw_c = float(c_a[i])
        if raw_c <= 0:
            continue
        adj_c = float(adj_arr[i]) if (i < len(adj_arr) and adj_arr[i] is not None and float(adj_arr[i]) > 0) else raw_c
        factor = adj_c / raw_c
        raw_o = float(o_a[i]) if (i < len(o_a) and o_a[i] is not None and float(o_a[i]) > 0) else raw_c
        vol = int(v_a[i]) if (i < len(v_a) and v_a[i] is not None) else 0
        out[to_ist(utc_of(ts)).date().isoformat()] = {"o": raw_o * factor, "c": adj_c, "raw_c": raw_c, "v": max(0, vol)}
    return sym, out


def load_daily_dir(folder):
    """Load all daily .json(.gz) files -> (stocks_dict, bench_dict) where bench is ^NSEI."""
    if not os.path.isdir(folder):
        raise MomError("folder not found: %s" % folder)
    stocks, bench = {}, {}
    for name in sorted(os.listdir(folder)):
        if not name.endswith((".json", ".json.gz")) or name == "manifest.json":
            continue
        p = os.path.join(folder, name)
        if not os.path.isfile(p):
            continue
        opener = gzip.open if name.endswith(".gz") else open
        try:
            with opener(p, "rt", encoding="utf-8") as fh:
                doc = json.load(fh)
        except (OSError, ValueError):
            continue
        sym, series = parse_yahoo_daily(doc, fallback_sym=name.split(".")[0])
        if not series:
            continue
        if sym == "^NSEI" or name.startswith("IDX_NSEI"):
            bench = series
        elif not sym.startswith("^"):
            stocks[sym] = series
    if not stocks:
        raise MomError("no stock daily files found in %s" % folder)
    return stocks, bench


def merge_yahoo_daily_docs(existing_doc, fresh_doc, adj_tol=0.005):
    """Incrementally merge a recent Yahoo daily chart into a cached 10y chart.
    Returns (merged_doc, needs_full_refresh); triggers full refresh on split/dividend adjclose drift."""
    def _extract(doc):
        res = ((doc.get("chart") or {}).get("result") or []) if isinstance(doc, dict) else []
        if not res:
            return None, {}
        r0 = res[0] or {}
        stamps = r0.get("timestamp") or []
        ind = r0.get("indicators") or {}
        q = (ind.get("quote") or [{}])[0] or {}
        adj_a = ((ind.get("adjclose") or [{}])[0] or {}).get("adjclose") or []
        o_a, h_a, l_a, c_a, v_a = (q.get(k) or [] for k in ("open", "high", "low", "close", "volume"))
        by_day = {}
        for i, ts in enumerate(stamps):
            if ts is None or i >= len(c_a) or c_a[i] is None:
                continue
            by_day[to_ist(utc_of(ts)).date().isoformat()] = (
                int(ts),
                o_a[i] if i < len(o_a) else None, h_a[i] if i < len(h_a) else None,
                l_a[i] if i < len(l_a) else None, c_a[i],
                v_a[i] if i < len(v_a) else None, adj_a[i] if i < len(adj_a) else None,
            )
        return r0.get("meta") or {}, by_day

    old_meta, old_days = _extract(existing_doc)
    new_meta, new_days = _extract(fresh_doc)
    if not old_days or not new_days:
        return None, True
    for d in sorted(set(old_days) & set(new_days)):
        oa, na = old_days[d][6], new_days[d][6]
        if oa is not None and na is not None and float(oa) > 0 and float(na) > 0:
            if abs(float(na) - float(oa)) / float(oa) > float(adj_tol):
                return None, True

    merged_days = dict(old_days)
    merged_days.update(new_days)
    ordered = [merged_days[d] for d in sorted(merged_days.keys())]
    meta = dict(old_meta)
    meta.update(new_meta)
    return {
        "chart": {
            "result": [{
                "meta": meta,
                "timestamp": [row[0] for row in ordered],
                "indicators": {
                    "quote": [{
                        "open": [row[1] for row in ordered], "high": [row[2] for row in ordered],
                        "low": [row[3] for row in ordered], "close": [row[4] for row in ordered],
                        "volume": [row[5] for row in ordered],
                    }],
                    "adjclose": [{"adjclose": [row[6] for row in ordered]}],
                },
            }],
            "error": None,
        }
    }, False


def read_symbol_list(symbols_str, universe_path, limit, default_limit=150, default_universe=None):
    syms = []
    univ_p = universe_path or (default_universe if (not symbols_str and default_universe and os.path.isfile(default_universe)) else None)
    if symbols_str:
        for t in re.split(r"[,\s]+", symbols_str):
            if t.strip():
                syms.append(normalize_symbol(t))
    elif univ_p:
        if not os.path.isfile(univ_p):
            raise MomError("universe file not found: %s" % univ_p)
        with open(univ_p, encoding="utf-8") as fh:
            for ln in fh:
                ln = ln.strip()
                if ln and not ln.startswith("#"):
                    syms.append(normalize_symbol(ln.split("|")[0]))
    out = []
    for s in syms:
        if s and not s.startswith("^") and s not in out:
            out.append(s)
    lim = default_limit if limit is None else limit
    if lim and lim > 0:
        out = out[:lim]
    if not out:
        raise MomError("provide --symbols or --universe")
    return out


def fetch_universe_charts(mode="core150", symbols=None, universe=None, limit=None, rng="10y",
                          pause=PAUSE, resume=False, update=False, update_range="1mo",
                          portfolio=None, seed_dir=None, out=None, quiet=False):
    mode_key, mcfg = resolve_mode_defaults(mode)
    out_dir = out or mcfg["default_dir"]
    os.makedirs(out_dir, exist_ok=True)
    syms = read_symbol_list(symbols, universe, limit, mcfg["limit"], mcfg.get("default_universe"))
    held_extra = []
    for hsym in read_portfolio_symbols(portfolio):
        if hsym not in syms:
            syms.append(hsym)
            held_extra.append(hsym)
    all_targets = ["^NSEI"] + syms
    _, slp = _hooks()
    ok, seeded, updated, split_refreshed, failed, net_calls = 0, 0, 0, 0, {}, 0
    for i, sym in enumerate(all_targets):
        fname = "%s.json.gz" % sym.replace("^", "IDX_")
        out_p = os.path.join(out_dir, fname)
        if not update and resume and os.path.isfile(out_p):
            ok += 1
            continue
        if not os.path.isfile(out_p) and seed_dir:
            seed_p = os.path.join(seed_dir, fname)
            if os.path.isfile(seed_p):
                shutil.copy2(seed_p, out_p)
                seeded += 1
                if not update:
                    ok += 1
                    continue
        if net_calls and pause and slp:
            slp(pause)
        net_calls += 1
        try:
            if update and os.path.isfile(out_p):
                with gzip.open(out_p, "rt", encoding="utf-8") as fh:
                    existing_doc = json.load(fh)
                fresh_doc = fetch_yahoo_daily(sym, rng=update_range or "1mo")
                merged_doc, needs_full = merge_yahoo_daily_docs(existing_doc, fresh_doc)
                if needs_full:
                    if pause and slp:
                        slp(pause)
                    net_calls += 1
                    merged_doc = fetch_yahoo_daily(sym, rng=rng)
                    split_refreshed += 1
                else:
                    updated += 1
                with gzip.open(out_p, "wt", encoding="utf-8") as fh:
                    json.dump(merged_doc, fh, separators=(",", ":"))
                ok += 1
            else:
                doc = fetch_yahoo_daily(sym, rng=rng)
                with gzip.open(out_p, "wt", encoding="utf-8") as fh:
                    json.dump(doc, fh, separators=(",", ":"))
                ok += 1
        except (MomError, OSError, ValueError) as exc:
            failed[sym] = str(exc)
        if not quiet and (i + 1) % 50 == 0:
            print("  [%s] progress %d/%d (%d ok, %d seeded, %d updated, %d failed)..." % (
                mode_key, i + 1, len(all_targets), ok, seeded, updated, len(failed)), file=sys.stderr)
    return {
        "mode": mode_key, "out": out_dir, "range": rng, "requested": len(all_targets),
        "held_preserved": held_extra, "saved": ok, "seeded": seeded,
        "updated": updated, "split_refreshed": split_refreshed,
        "fetched": max(0, ok - seeded - updated - split_refreshed), "failed": failed,
    }
