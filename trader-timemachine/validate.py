#!/usr/bin/env python3
"""Phase 3: Multi-Year NSE 5m Data Downloader, CSV Normalizer & Walk-Forward
Go-Live Gate Validator (Python 3.8+ stdlib). CLI entry point and public facade."""

import argparse
import importlib.util
import json
import os
import re
import sys
import time
import urllib.request

SKILL_DIR = os.path.dirname(os.path.abspath(__file__))
if SKILL_DIR not in sys.path:
    sys.path.insert(0, SKILL_DIR)

from lib.nse_common import fmt_inr as _fmt_inr, to_ist  # noqa: E402
from lib.val_csv import (  # noqa: E402
    ValError, import_csv_source, infer_file_date_order as _infer_file_date_order,
    parse_ist_datetime, read_any_csv_bars, resample_to_5m, write_normalized_csv,
)
from lib.val_download import (  # noqa: E402
    bind_facade as _bind_dl, download_kite_5m, download_upstox_5m, merge_yahoo_archive,
    resolve_kite_token,
)
from lib.val_walkforward import (  # noqa: E402
    bind_facade as _bind_wf, evaluate_promotion_gates, format_walkforward_md,
    run_walkforward_combined, run_walkforward_sleeve_a, run_walkforward_sleeve_b,
)

_MODS = {}
_urlopen = urllib.request.urlopen
_sleep = time.sleep


def _load_sibling(name):
    if name in _MODS:
        return _MODS[name]
    path = os.path.join(SKILL_DIR, name + ".py")
    if not os.path.isfile(path):
        raise ValError("missing module %s" % path)
    spec = importlib.util.spec_from_file_location("val_" + name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    _MODS[name] = mod
    return mod


_bind_dl(globals())
_bind_wf(globals())


def cmd_import_csv(a):
    res = import_csv_source(a.in_path, a.out, symbol_filter=a.symbol_filter,
                            shift_minutes=a.shift_minutes, date_order=a.date_order)
    if a.json:
        print(json.dumps(res, indent=2))
    else:
        print("Imported %d file(s) -> %s (%d 5m bars across %d NSE sessions: %s .. %s%s)" % (
            res["files_read"], res["out"], res["bars_5m"], res["sessions"],
            res["date_range"][0], res["date_range"][1],
            ", resampled from sub-5m" if res["resampled_from_sub5m"] else ""))
    return 0


def cmd_download_kite(a):
    res = download_kite_5m(a.symbol, a.from_date, a.to_date, a.out,
                           exchange=a.exchange, token=a.token, pause=a.pause)
    print(json.dumps(res, indent=2) if a.json else "Kite downloaded %s (%d chunks) -> %s (%d 5m bars, %d sessions: %s .. %s)" % (
        res["symbol"], res["chunks"], res["out"], res["bars_5m"], res["sessions"],
        res["date_range"][0], res["date_range"][1]))
    return 0


def cmd_download_upstox(a):
    res = download_upstox_5m(a.instrument_key, a.from_date, a.to_date, a.out, pause=a.pause)
    print(json.dumps(res, indent=2) if a.json else "Upstox v3 downloaded %s (%d chunks) -> %s (%d 5m bars, %d sessions: %s .. %s)" % (
        res["instrument_key"], res["chunks"], res["out"], res["bars_5m"], res["sessions"],
        res["date_range"][0], res["date_range"][1]))
    return 0


def cmd_merge_yahoo(a):
    syms = [s.strip() for s in re.split(r"[,\s]+", a.symbols) if s.strip()]
    if not syms:
        raise ValError("provide --symbols BANKBEES,NIFTYBEES")
    rep = merge_yahoo_archive(syms, a.out, offline_dir=a.offline, pause=a.pause)
    if a.json:
        print(json.dumps(rep, indent=2))
    else:
        for r in rep:
            print("%-10s -> %s (+%d new bars, total %d bars / %d sessions: %s)" % (
                r["symbol"], r["path"], r["added"], r["bars_after"], r["sessions"],
                " .. ".join(r["date_range"]) if r["date_range"] else "none"))
    return 0


def cmd_walkforward(a):
    im = _load_sibling("index_momentum")
    sip = _load_sibling("stocks_in_play")
    flat_t = "15:25" if a.instrument == "futures" else "15:15"
    if a.sleeve == "a":
        if a.csv:
            sym, sess = im.load_csv_sessions(a.csv, symbol_hint=a.symbol or os.path.basename(a.csv).split(".")[0])
        elif a.data:
            sym, sess = im.load_yahoo_sessions(a.data)
            sym = im.normalize_symbol(a.symbol) if a.symbol else sym
        else:
            raise ValError("--sleeve a needs --csv FILE or --data FILE")
        doc = run_walkforward_sleeve_a(
            sess, symbol=sym, capital=a.capital, lookback=a.lookback, train_frac=a.train_frac,
            split_date=a.split_date, folds=a.folds, min_oos_sessions=a.min_oos_sessions,
            min_oos_trades=a.min_oos_trades, vm=a.vm, checkpoint_min=a.checkpoint_min,
            instrument=a.instrument, max_leverage=a.max_leverage, slippage_bps=a.slippage_bps, flat_by=flat_t)
    elif a.sleeve == "b":
        if not a.dir:
            raise ValError("--sleeve b needs --dir FOLDER")
        doc = run_walkforward_sleeve_b(
            sip.load_universe_dir(a.dir), capital=a.capital, lookback=a.lookback, train_frac=a.train_frac,
            split_date=a.split_date, folds=a.folds, min_oos_sessions=a.min_oos_sessions,
            min_oos_trades=a.min_oos_trades, min_rvol=a.min_rvol, stop_atr_frac=a.stop_atr_frac,
            entry_mode="close", max_leverage=a.max_leverage, slippage_bps=a.b_slippage_bps)
    else:
        if not (a.a_csv or a.a_data) or not a.b_dir:
            raise ValError("--sleeve combined needs (--a-csv or --a-data) and --b-dir")
        sym_a, sess_a = (im.load_csv_sessions(a.a_csv, symbol_hint=a.symbol or "BANKBEES")
                         if a.a_csv else im.load_yahoo_sessions(a.a_data))
        doc = run_walkforward_combined(
            sess_a, sym_a, sip.load_universe_dir(a.b_dir), capital=a.capital, lookback=a.lookback,
            train_frac=a.train_frac, split_date=a.split_date, weight_a=a.weight_a, weight_b=a.weight_b,
            min_oos_sessions=a.min_oos_sessions,
            a_kwargs=dict(vm=a.vm, checkpoint_min=a.checkpoint_min, instrument=a.instrument,
                          max_leverage=a.max_leverage, slippage_bps=a.slippage_bps, flat_by=flat_t),
            b_kwargs=dict(min_rvol=a.min_rvol, stop_atr_frac=a.stop_atr_frac, entry_mode="close",
                          max_leverage=a.max_leverage, slippage_bps=a.b_slippage_bps))

    md = format_walkforward_md(doc)
    if a.out:
        os.makedirs(a.out, exist_ok=True)
        with open(os.path.join(a.out, "walkforward.json"), "w", encoding="utf-8") as fh:
            json.dump(doc, fh, indent=2); fh.write("\n")
        with open(os.path.join(a.out, "walkforward.md"), "w", encoding="utf-8") as fh:
            fh.write(md)
    print(json.dumps(doc, indent=2) if a.json else md)
    return 0 if doc["gates"]["verdict"] == "PROMOTE" else 1


def build_parser():
    ap = argparse.ArgumentParser(description="Phase 3: Multi-Year NSE Data Downloader & Walk-Forward Validator.")
    sub = ap.add_subparsers(dest="cmd")

    p = sub.add_parser("import-csv", help="normalize/resample any Kaggle/GitHub/broker CSV(s) into 5m NSE .csv.gz")
    p.add_argument("--in", dest="in_path", required=True); p.add_argument("--out", required=True)
    p.add_argument("--symbol-filter"); p.add_argument("--shift-minutes", type=int, default=0)
    p.add_argument("--date-order", choices=["auto", "dmy", "mdy"], default="auto"); p.add_argument("--json", action="store_true")

    p = sub.add_parser("download-kite", help="download multi-year 5m bars via Zerodha Kite Historical API v3")
    p.add_argument("--symbol", required=True); p.add_argument("--exchange", default="NSE"); p.add_argument("--token")
    p.add_argument("--from", dest="from_date", required=True); p.add_argument("--to", dest="to_date", required=True)
    p.add_argument("--pause", type=float, default=0.4); p.add_argument("--out", required=True); p.add_argument("--json", action="store_true")

    p = sub.add_parser("download-upstox", help="download multi-year 5m bars via FREE Upstox v3 Historical API")
    p.add_argument("--instrument-key", required=True); p.add_argument("--from", dest="from_date", required=True)
    p.add_argument("--to", dest="to_date", required=True); p.add_argument("--pause", type=float, default=0.35)
    p.add_argument("--out", required=True); p.add_argument("--json", action="store_true")

    p = sub.add_parser("merge-yahoo", help="incrementally merge 60d Yahoo .NS fetches into local .csv.gz archives")
    p.add_argument("--symbols", required=True); p.add_argument("--out", required=True)
    p.add_argument("--offline"); p.add_argument("--pause", type=float, default=0.4); p.add_argument("--json", action="store_true")

    p = sub.add_parser("walkforward", help="run strict IS/OOS + rolling walk-forward validation & Go-Live gates")
    p.add_argument("--sleeve", choices=["a", "b", "combined"], required=True)
    p.add_argument("--csv"); p.add_argument("--data"); p.add_argument("--dir")
    p.add_argument("--a-csv"); p.add_argument("--a-data"); p.add_argument("--b-dir"); p.add_argument("--symbol")
    p.add_argument("--capital", type=float, default=1000000.0); p.add_argument("--lookback", type=int, default=14)
    p.add_argument("--train-frac", type=float, default=0.65); p.add_argument("--split-date")
    p.add_argument("--folds", type=int, default=3); p.add_argument("--min-oos-sessions", type=int, default=60)
    p.add_argument("--min-oos-trades", type=int, default=40)
    p.add_argument("--instrument", choices=["mis", "futures"], default="futures")
    p.add_argument("--max-leverage", type=float, default=3.0); p.add_argument("--vm", type=float, default=1.0)
    p.add_argument("--checkpoint-min", type=int, default=15); p.add_argument("--slippage-bps", type=float, default=3.0)
    p.add_argument("--min-rvol", type=float, default=1.5); p.add_argument("--stop-atr-frac", type=float, default=0.20)
    p.add_argument("--b-slippage-bps", type=float, default=5.0); p.add_argument("--weight-a", type=float, default=0.65)
    p.add_argument("--weight-b", type=float, default=0.35); p.add_argument("--out"); p.add_argument("--json", action="store_true")
    return ap


def main(argv=None):
    ap = build_parser()
    a = ap.parse_args(argv)
    if not a.cmd:
        ap.print_help()
        return 2
    try:
        return {"import-csv": cmd_import_csv, "download-kite": cmd_download_kite,
                "download-upstox": cmd_download_upstox, "merge-yahoo": cmd_merge_yahoo,
                "walkforward": cmd_walkforward}[a.cmd](a)
    except Exception as exc:
        handled = (ValError,) + tuple(getattr(mod, attr) for mod in _MODS.values()
                                      for attr in ("IMError", "SIPError") if hasattr(mod, attr))
        if not isinstance(exc, handled):
            raise
        print("error: %s" % exc, file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
