"""Configuration, universe mode presets, and portfolio readers for momentum_core."""

import json
import os

from lib.nse_common import REPO_ROOT, normalize_symbol


class MomError(Exception):
    pass


def default_cache_root():
    """Persistent local chart cache (survives macOS /tmp reboots without bloating git)."""
    env_dir = os.environ.get("DAY_TRADER_CACHE_DIR", "").strip()
    if env_dir:
        return os.path.expanduser(env_dir)
    xdg = os.environ.get("XDG_CACHE_HOME", "").strip()
    base = os.path.expanduser(xdg) if xdg else os.path.join(os.path.expanduser("~"), ".cache")
    return os.path.join(base, "day-trader-skill")


MODES = {
    "core150": {
        "label": "Core-150 (150 large/upper-mid NSE stocks)",
        "cache_subdir": "mom10y",
        "default_universe": os.path.join(REPO_ROOT, "docs", "universes", "nse150.txt"),
        "limit": 150,
        "top_n": 15,
        "keep_rank": 25,
        "min_adv_cr": 5.0,
        "max_ann_vol": 0.75,
        "slippage_bps": 10.0,
        "survivorship_haircut_pct": 5.0,
    },
    "nifty500": {
        "label": "Full Nifty 500 (~500 NSE stocks, mid/small-cap liquidity guard)",
        "cache_subdir": "mom10y-500",
        "default_universe": os.path.join(REPO_ROOT, "docs", "universes", "nifty500.txt"),
        "limit": 0,
        "top_n": 20,
        "keep_rank": 35,
        "min_adv_cr": 10.0,
        "max_ann_vol": 0.70,
        "slippage_bps": 15.0,
        "survivorship_haircut_pct": 6.0,
    },
}


def resolve_mode_defaults(mode):
    key = str(mode or "core150").strip().lower()
    if key not in MODES:
        raise MomError("unknown --mode %r (choose: %s)" % (mode, ", ".join(sorted(MODES.keys()))))
    cfg = dict(MODES[key])
    cfg["default_dir"] = os.path.join(default_cache_root(), cfg["cache_subdir"])
    return key, cfg


def pick(val, fallback):
    return fallback if val is None else val


def build_cnc_rebalance_config(capital, user_cfg=None, cash_buffer_pct=1.0, park_liquidbees=True):
    """Paper-locked NSE CNC config compatible with trader-risk/check.py & trader-broker/ticket.py."""
    cap = float(capital)
    cfg = {
        "budget": round(cap, 2),
        "cash_buffer_pct": float(cash_buffer_pct),
        "max_position_pct": 100.0 if park_liquidbees else 15.0,
        "max_order_inr": round(max(250000.0, cap * 1.15), 2) if park_liquidbees else round(max(150000.0, cap * 0.20), 2),
        "min_order_inr": 500.0,
        "max_loss_per_trade_inr": round(max(25000.0, cap * 0.05), 2),
        "max_daily_loss_inr": round(max(100000.0, cap * 0.20), 2),
        "max_trades_per_day": 40,
        "max_orders_per_day": 80,
        "min_reward_risk": 1.0,
        "require_stop": False,
        "no_entries_before": "09:15",
        "no_entries_after": "15:25",
        "flat_by": None,
        "exchange": "NSE",
        "product": "CNC",
        "fractional": False,
        "broker": "kite",
        "paper": True,
        "blocked": [],
        "allow_options": False,
        "allow_margin": False,
        "allow_short": False,
    }
    if isinstance(user_cfg, dict):
        cfg.update(user_cfg)
    return cfg


def read_portfolio_symbols(portfolio_path):
    """Read currently held equity symbols (qty > 0, excluding LIQUIDBEES) from portfolio.json."""
    if not portfolio_path or not os.path.isfile(portfolio_path):
        return []
    try:
        with open(portfolio_path, encoding="utf-8") as fh:
            doc = json.load(fh)
    except (OSError, ValueError):
        return []
    out = []
    for p in (doc.get("positions") or []) if isinstance(doc, dict) else []:
        if not isinstance(p, dict):
            continue
        qty = p.get("qty", p.get("shares", p.get("quantity", 1)))
        try:
            if float(qty) <= 0:
                continue
        except (ValueError, TypeError):
            continue
        sym = normalize_symbol(str(p.get("tradingsymbol") or p.get("ticker") or p.get("symbol") or ""))
        if sym and not sym.startswith("^") and sym != "LIQUIDBEES" and sym not in out:
            out.append(sym)
    return out


def extract_cnc_holdings(portfolio, exchange="NSE"):
    """Return {SYMBOL: int_shares} for CNC/untagged long positions in portfolio.json."""
    out = {}
    if not isinstance(portfolio, dict):
        return out
    exch_u = str(exchange or "NSE").strip().upper()
    for p in portfolio.get("positions", []) or []:
        if not isinstance(p, dict):
            continue
        if str(p.get("exchange") or "NSE").strip().upper() != exch_u:
            continue
        sym = normalize_symbol(str(p.get("tradingsymbol") or p.get("ticker") or p.get("symbol") or ""))
        if not sym:
            continue
        lots = p.get("lots") or []
        if lots:
            sh = sum(float(l.get("shares") or 0.0) for l in lots
                     if str(l.get("product") or p.get("product") or "CNC").strip().upper() == "CNC")
        else:
            pr = str(p.get("product") or "CNC").strip().upper()
            sh = float(p.get("shares", p.get("qty", p.get("quantity", 0.0))) or 0.0) if pr == "CNC" else 0.0
        if sh > 0.5:
            out[sym] = out.get(sym, 0) + int(round(sh))
    return out
