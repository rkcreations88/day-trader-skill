"""Open position management (alerts check, intrabar oracle, breakeven ratchet, and paper flatten)."""

import datetime
import json
import os

from lib.replay_util import (
    STEP_SECONDS, bar_exit_check, call_skill, prompt_interactive, read_json_safe, write_json,
)


def execute_paper_flatten(sym, trade, reason, exit_px, tick_str, paths, auditor,
                          mode, input_fn=None, say_fn=None):
    """Run ticket.py flatten -> check.py -> approve -> result to exit an open paper position."""
    say = say_fn or (lambda _m: None)
    say("  [%s IST] EXIT (%s) %s SELL %d @ %.2f (entered %.2f)" % (
        tick_str[11:], reason, sym, trade["qty"], exit_px, trade["entry_price"]))

    if mode == "interactive":
        ans = prompt_interactive("    [y] confirm paper flatten | [c] switch to auto | [q] quit > ", input_fn=input_fn)
        if ans == "q":
            return "quit"
        if ans == "c":
            return "auto"

    rc_f, out_f, err_f, exc_f, cmd_f = call_skill("broker", [
        "flatten", "--symbol", sym, "--qty", str(trade["qty"]), "--orders", paths["orders"],
        "--portfolio", paths["portfolio"], "--plan", paths["plan"], "--config", paths["config"], "--now", tick_str])
    if exc_f or rc_f != 0:
        auditor.add_issue("HIGH", "pipeline", tick_str, "trader-broker", "ticket.py flatten failed for %s" % sym,
                          exc_f or err_f or out_f, symbol=sym, repro_cmd=cmd_f)
        return None

    rc_r, out_r, err_r, exc_r, cmd_r = call_skill("risk", [
        "--orders", paths["orders"], "--config", paths["config"], "--portfolio", paths["portfolio"],
        "--prices", paths["prices"], "--state", paths["broker"], "--now", tick_str, "--out", paths["risk"], "--json"])
    if exc_r or rc_r != 0:
        auditor.add_issue("CRITICAL", "pipeline", tick_str, "trader-risk",
                          "Risk check blocked a protective flatten order on %s" % sym,
                          exc_r or err_r or out_r, symbol=sym, repro_cmd=cmd_r)
        return None

    rc_ap, out_ap, err_ap, exc_ap, cmd_ap = call_skill("broker", [
        "approve", "--index", "1", "--reply", "yes", "--orders", paths["orders"], "--config", paths["config"],
        "--risk", paths["risk"], "--state", paths["broker"], "--portfolio", paths["portfolio"], "--now", tick_str])
    if exc_ap or rc_ap != 0:
        auditor.add_issue("CRITICAL", "pipeline", tick_str, "trader-broker",
                          "ticket.py approve failed on flatten for %s" % sym, exc_ap or err_ap or out_ap,
                          symbol=sym, repro_cmd=cmd_ap)
        return None

    pf_before = read_json_safe(paths["portfolio"], {}) or {}
    cash_before, charges_before = float(pf_before.get("cash", 0.0)), float(pf_before.get("charges_paid", 0.0))
    rc_res, out_res, err_res, exc_res, cmd_res = call_skill("broker", [
        "result", "--index", "1", "--status", "placed",
        "--broker-id", "SIM-FLAT-%s-%s" % (tick_str[:10].replace("-", ""), sym),
        "--filled-qty", str(trade["qty"]), "--filled-price", "%.2f" % exit_px,
        "--note", "replay-sim paper exit (%s)" % reason,
        "--orders", paths["orders"], "--config", paths["config"], "--risk", paths["risk"],
        "--state", paths["broker"], "--portfolio", paths["portfolio"], "--now", tick_str])
    if exc_res or rc_res != 0:
        auditor.add_issue("CRITICAL", "pipeline", tick_str, "trader-broker",
                          "ticket.py result failed on flatten for %s" % sym, exc_res or err_res or out_res,
                          symbol=sym, repro_cmd=cmd_res)
        return None

    pf_after = read_json_safe(paths["portfolio"], {}) or {}
    exit_charges = round(float(pf_after.get("charges_paid", charges_before)) - charges_before, 2)
    gross_pnl = round((exit_px - trade["entry_price"]) * trade["qty"], 2)
    risk_per_sh = max(0.01, trade["entry_price"] - trade.get("initial_stop", trade["stop"]))
    rec = dict(trade, exited_at=tick_str, exit_price=round(exit_px, 2), exit_reason=reason,
               gross_pnl_inr=gross_pnl, exit_charges_inr=exit_charges,
               gross_r=round((exit_px - trade["entry_price"]) / risk_per_sh, 2),
               cash_after_inr=round(float(pf_after.get("cash", cash_before)), 2))
    auditor.log_event(tick_str, "exit_filled", skill="trader-broker", symbol=sym,
                      summary="Paper SELL %d %s @ %.2f (%s, gross %.2f INR)" % (trade["qty"], sym, exit_px, reason, gross_pnl))
    return rec


def manage_open_trade(active_trade, tick_utc, tick_ist, tick_str, feed, snap, paths, auditor,
                      metrics, interval, flat_by_t, breakeven_at, cur_mode, input_fn, say_fn):
    """Evaluate alerts, intrabar oracle, flat_by, and causal breakeven ratchet.
    Returns (new_active_trade, new_cur_mode, aborted)."""
    sym = active_trade["symbol"]
    bar = feed.bar_at(sym, tick_utc, interval=interval)
    sub1 = (feed.sub_1m_bars(sym, tick_utc - datetime.timedelta(seconds=STEP_SECONDS[interval]), tick_utc)
            if interval == "5m" else [])

    rings = []
    if os.path.isfile(paths["alerts"]):
        rc_a, out_a, err_a, exc_a, cmd_a = call_skill("alerts", [
            "check", "--rules", paths["alerts"], "--state", paths["alerts_state"],
            "--prices-out", paths["prices"], "--offline", snap["alerts_dir"], "--now", tick_str, "--json"])
        if exc_a or rc_a not in (0, 1):
            auditor.add_issue("HIGH", "pipeline", tick_str, "trader-alerts", "alerts.py check failed",
                              exc_a or err_a or out_a, symbol=sym, repro_cmd=cmd_a)
        else:
            try:
                rings = (json.loads(out_a) if out_a.strip() else {}).get("rings") or []
            except ValueError:
                auditor.add_issue("HIGH", "pipeline", tick_str, "trader-alerts",
                                  "alerts.py check invalid JSON", out_a[:300], symbol=sym, repro_cmd=cmd_a)

    ring_ids = [r.get("id", "") for r in rings]
    stop_id, tgt_id, flat_id = "%s-plan-stop" % sym.lower(), "%s-plan-target" % sym.lower(), "%s-flat-by" % sym.lower()
    ib_outcome, ib_px, ib_note = bar_exit_check(bar, active_trade["stop"], active_trade["target"], sub_1m=sub1)

    if ib_outcome == "stop" and stop_id not in ring_ids:
        auditor.add_issue(
            "HIGH", "execution", tick_str, "trader-alerts", "Intrabar stop breach missed by close-only alerts.py",
            "%s wicked to low %.2f (<= stop %.2f), bar close %.2f; alerts.py only checks close. %s" % (
                sym, bar["l"] if bar else 0.0, active_trade["stop"], (bar["c"] if bar else 0.0), ib_note), symbol=sym)
    if ib_outcome == "stop" and bar and bar["o"] < active_trade["stop"]:
        auditor.add_issue(
            "HIGH", "execution", tick_str, "trader-exit", "Gap open below stop price (SL-limit non-fill / slippage risk)",
            "%s opened at %.2f below stop %.2f (gap %.2f INR/share)." % (
                sym, bar["o"], active_trade["stop"], active_trade["stop"] - bar["o"]), symbol=sym)
    if bar and bar["l"] <= active_trade["stop"] and bar["h"] >= active_trade["target"] and not sub1:
        auditor.add_issue(
            "WARN", "execution", tick_str, "trader-timemachine", "Ambiguous bar touched both stop and target on %s" % sym,
            "Bar [%s] low=%.2f <= stop=%.2f AND high=%.2f >= target=%.2f; resolved stop-first." % (
                tick_str, bar["l"], active_trade["stop"], bar["h"], active_trade["target"]), symbol=sym)

    exit_reason = exit_px = None
    if ib_outcome in ("stop", "target"):
        exit_reason = "breakeven" if (ib_outcome == "stop" and active_trade.get("at_breakeven")) else ib_outcome
        exit_px = ib_px
    elif stop_id in ring_ids:
        exit_reason = "breakeven" if active_trade.get("at_breakeven") else "stop"
        exit_px = bar["c"] if bar else active_trade["stop"]
    elif tgt_id in ring_ids:
        exit_reason, exit_px = "target", (bar["c"] if bar else active_trade["target"])
    elif tick_ist.time() >= flat_by_t:
        if flat_id not in ring_ids and tick_ist.time() == flat_by_t:
            auditor.add_issue("HIGH", "execution", tick_str, "trader-alerts",
                              "flat_by alert did not ring at %s IST" % flat_by_t.strftime("%H:%M"),
                              "Open MIS position in %s at %s IST but %s did not ring." % (sym, tick_str, flat_id), symbol=sym)
        exit_reason, exit_px = "flat_by", (bar["c"] if bar else active_trade["entry_price"])

    if exit_reason:
        closed = execute_paper_flatten(sym, active_trade, exit_reason, exit_px, tick_str, paths, auditor,
                                       cur_mode, input_fn=input_fn, say_fn=say_fn)
        if closed == "quit":
            return active_trade, cur_mode, True
        if closed == "auto":
            cur_mode = "auto"
            closed = execute_paper_flatten(sym, active_trade, exit_reason, exit_px, tick_str, paths, auditor,
                                           "auto", input_fn=input_fn, say_fn=say_fn)
        if isinstance(closed, dict):
            metrics["trades_exited"] += 1
            metrics["exits_by_reason"][exit_reason] = metrics["exits_by_reason"].get(exit_reason, 0) + 1
            metrics["trades"].append(closed)
            return None, cur_mode, False
        return active_trade, cur_mode, False

    if breakeven_at is not None and bar and not active_trade.get("at_breakeven"):
        init_risk = max(0.01, active_trade["entry_price"] - active_trade["initial_stop"])
        if bar["h"] >= active_trade["entry_price"] + float(breakeven_at) * init_risk:
            active_trade["stop"] = active_trade["entry_price"]
            active_trade["at_breakeven"] = True
            adoc = read_json_safe(paths["alerts"], None)
            if isinstance(adoc, dict) and isinstance(adoc.get("rules"), list):
                changed = False
                for r in adoc["rules"]:
                    if r.get("id") == stop_id:
                        r["price"] = float(active_trade["entry_price"])
                        r["note"] = "plan stop: breakeven ratchet"
                        changed = True
                if changed:
                    write_json(paths["alerts"], adoc)
            auditor.log_event(tick_str, "stop_ratchet", skill="replay", symbol=sym,
                              summary="Raised stop to breakeven %.2f after reaching +%.2fR" % (
                                  active_trade["entry_price"], float(breakeven_at)))
    return active_trade, cur_mode, False
