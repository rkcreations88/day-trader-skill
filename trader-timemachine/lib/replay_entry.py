"""Candidate ORB entry evaluation (entry -> exit -> timemachine -> budget -> risk -> paper fill)."""

import json

from lib.replay_util import call_skill, prompt_interactive, read_json_safe


def _bump_filter(metrics, key):
    fo = metrics.setdefault("filtered_out", {})
    fo[key] = fo.get(key, 0) + 1


def _plan_and_size(sym, tick_utc, tick_str, feed, snap, paths, cfg, auditor, metrics,
                   interval, or_minutes, stop_rule, target_rule, min_rr, skip_timemachine,
                   tm_replays, min_volume_x, min_stop_pct, min_net_rr, gate_timemachine, max_trigger_age):
    """Run entry -> exit -> timemachine -> budget; returns (plan, order0, tm_verdict) or status string."""
    entry_argv = ["check", sym, "--setup", "orb", "--or-minutes", str(or_minutes), "--interval", interval,
                  "--offline", snap["intraday_dir"], "--now", tick_str, "--config", paths["config"],
                  "--write", paths["entry"], "--json"]
    if min_volume_x is not None:
        entry_argv.extend(["--min-volume-x", str(min_volume_x)])
    rc_e, out_e, err_e, exc_e, cmd_e = call_skill("entry", entry_argv)
    if exc_e or rc_e not in (0, 1):
        auditor.add_issue("HIGH", "pipeline", tick_str, "trader-entry", "entry.py check crashed for %s" % sym,
                          exc_e or err_e or out_e, symbol=sym, repro_cmd=cmd_e)
        return "error"
    if rc_e != 0:
        return "waiting"
    try:
        edoc = json.loads(out_e)
    except ValueError:
        auditor.add_issue("HIGH", "pipeline", tick_str, "trader-entry", "entry.py returned invalid JSON",
                          out_e[:300], symbol=sym, repro_cmd=cmd_e)
        return "error"
    if edoc.get("status") != "triggered":
        return "waiting"

    trig = edoc.get("trigger") or {}
    age_min = int(edoc.get("minutes_since") or 0)
    if age_min > int(max_trigger_age):
        _bump_filter(metrics, "stale_trigger")
        auditor.log_event(tick_str, "stale_trigger_skipped", skill="trader-entry", symbol=sym,
                          summary="Skipped stale ORB trigger from %s (%d min ago)" % (
                              trig.get("close_time") or trig.get("time") or "?", age_min))
        return "stale"

    metrics["orb_triggers"] += 1
    if int(trig.get("volume") or 0) == 0:
        auditor.add_issue("WARN", "data_quality", tick_str, "trader-entry",
                          "Zero-volume ORB trigger bar on %s" % sym,
                          "Trigger bar at %s had volume 0 in Yahoo data." % tick_str, symbol=sym, repro_cmd=cmd_e)

    tm_path = None
    if stop_rule.startswith("atr") or (not skip_timemachine and interval == "5m"):
        tm_path = feed.materialize_tm5m(sym, tick_utc, snap["tm_dir"])
        if tm_path:
            tm_viol = feed.verify_no_lookahead([(tm_path, "5m")], tick_utc)
            if tm_viol:
                auditor.add_issue("CRITICAL", "lookahead", tick_str, "replay",
                                  "Look-ahead violation in 60d 5m pool", "; ".join(tm_viol), symbol=sym)

    exit_argv = ["plan", "--from", paths["entry"], "--stop", stop_rule, "--target", target_rule,
                 "--config", paths["config"], "--now", tick_str, "--write", paths["plan"], "--json"]
    if min_volume_x is not None:
        exit_argv.extend(["--min-volume-x", str(min_volume_x)])
    if stop_rule.startswith("atr") and tm_path:
        exit_argv.extend(["--offline", tm_path])
    rc_x, out_x, err_x, exc_x, cmd_x = call_skill("exit", exit_argv)
    if exc_x or rc_x != 0:
        auditor.add_issue("HIGH", "pipeline", tick_str, "trader-exit",
                          "exit.py plan failed for triggered entry %s" % sym, exc_x or err_x or out_x,
                          symbol=sym, repro_cmd=cmd_x)
        return "error"
    plan = read_json_safe(paths["plan"], {}) or {}
    if min_stop_pct is not None and plan.get("entry") and plan.get("stop"):
        stop_pct = (float(plan["entry"]) - float(plan["stop"])) / float(plan["entry"]) * 100.0
        if stop_pct < float(min_stop_pct):
            _bump_filter(metrics, "narrow_stop")
            auditor.log_event(tick_str, "filtered_out", skill="trader-exit", symbol=sym,
                              summary="Stop width %.2f%% < min_stop_pct %.2f%%" % (stop_pct, float(min_stop_pct)))
            return "filtered"

    tm_verdict = "skipped"
    if not skip_timemachine:
        if interval != "5m":
            tm_verdict = "skipped (1m plan; timemachine uses 5m)"
            auditor.log_event(tick_str, "timemachine_skip", skill="trader-timemachine", symbol=sym, summary=tm_verdict)
        else:
            rc_t, out_t, err_t, exc_t, cmd_t = call_skill("timemachine", [
                "run", "--plan", paths["plan"], "--config", paths["config"],
                "--until", str(cfg.get("flat_by") or "15:15"), "--replays", str(tm_replays), "--seed", "19",
                "--offline", snap["tm_dir"], "--now", tick_str, "--write", paths["timemachine"], "--json"])
            if exc_t:
                auditor.add_issue("HIGH", "pipeline", tick_str, "trader-timemachine",
                                  "timemachine.py crashed on %s" % sym, exc_t, symbol=sym, repro_cmd=cmd_t)
            elif rc_t != 0:
                auditor.add_issue("WARN", "data_quality", tick_str, "trader-timemachine",
                                  "timemachine.py refused %s" % sym, (err_t or out_t).strip()[:300],
                                  symbol=sym, repro_cmd=cmd_t)
                if gate_timemachine:
                    _bump_filter(metrics, "timemachine_unavailable")
                    return "filtered"
            else:
                tdoc = read_json_safe(paths["timemachine"], {}) or {}
                tm_verdict = tdoc.get("verdict") or "ok"
                avg_r = (tdoc.get("mc") or {}).get("avg_R")
                if gate_timemachine and (avg_r is None or float(avg_r) <= 0.0):
                    _bump_filter(metrics, "timemachine_negative")
                    auditor.log_event(tick_str, "filtered_out", skill="trader-timemachine", symbol=sym,
                                      summary="Time Machine avg_R=%s <= 0" % avg_r)
                    return "filtered"

    rc_b, out_b, err_b, exc_b, cmd_b = call_skill("budget", [
        "--plan", paths["plan"], "--config", paths["config"], "--prices", paths["prices"],
        "--portfolio", paths["portfolio"], "--now", tick_str, "--write", paths["orders"], "--json"])
    if exc_b or rc_b != 0:
        auditor.add_issue("HIGH", "pipeline", tick_str, "trader-budget", "size.py failed to size %s" % sym,
                          exc_b or err_b or out_b, symbol=sym, repro_cmd=cmd_b)
        return "error"
    orders_list = (read_json_safe(paths["orders"], {}) or {}).get("orders") or []
    if not orders_list:
        auditor.add_issue("WARN", "charges", tick_str, "trader-budget", "size.py produced 0 orders for %s" % sym,
                          "Plan entry=%.2f stop=%.2f target=%.2f yielded empty orders." % (
                              plan.get("entry", 0), plan.get("stop", 0), plan.get("target", 0)),
                          symbol=sym, repro_cmd=cmd_b)
        return "unsized"

    order0 = orders_list[0]
    try:
        sizing_json = (json.loads(out_b) or {}).get("sizing") or {}
    except ValueError:
        sizing_json = {}
    gross_rr = sizing_json.get("reward_risk")
    net_rr = sizing_json.get("net_reward_risk")
    if net_rr is None:
        net_rr = (order0.get("plan") or {}).get("net_reward_risk")
    rt_ch = float((order0.get("charges") or {}).get("total") or 0.0)
    if gross_rr is not None and net_rr is not None and gross_rr >= min_rr and net_rr < min_rr:
        auditor.add_issue("WARN", "charges", tick_str, "trader-budget",
                          "Indian charges pushed net R:R below min_reward_risk on %s" % sym,
                          "gross R:R=%.2f >= %.2f, but net R:R after charges=%.2f (round-trip charges %.2f INR)." % (
                              gross_rr, min_rr, net_rr, rt_ch), symbol=sym, repro_cmd=cmd_b)
    if min_net_rr is not None and net_rr is not None and float(net_rr) < float(min_net_rr):
        _bump_filter(metrics, "low_net_rr")
        auditor.log_event(tick_str, "filtered_out", skill="trader-budget", symbol=sym,
                          summary="net R:R %.2f < min_net_rr %.2f" % (float(net_rr), float(min_net_rr)))
        return "filtered"
    return plan, order0, tm_verdict


def evaluate_and_enter_candidate(sym, tick_utc, tick_str, feed, snap, paths, cfg, auditor, metrics,
                                 interval, or_minutes, stop_rule, target_rule, min_rr,
                                 skip_timemachine, tm_replays, min_volume_x=None, min_stop_pct=None,
                                 min_net_rr=None, gate_timemachine=False, max_trigger_age=0,
                                 mode="auto", input_fn=None, say_fn=None):
    """Run full entry pipeline for one candidate; returns active_trade dict or status string."""
    say = say_fn or (lambda _m: None)
    staged = _plan_and_size(
        sym, tick_utc, tick_str, feed, snap, paths, cfg, auditor, metrics,
        interval, or_minutes, stop_rule, target_rule, min_rr, skip_timemachine,
        tm_replays, min_volume_x, min_stop_pct, min_net_rr, gate_timemachine, max_trigger_age)
    if not isinstance(staged, tuple):
        return staged
    plan, order0, tm_verdict = staged

    rc_r, out_r, err_r, exc_r, cmd_r = call_skill("risk", [
        "--orders", paths["orders"], "--config", paths["config"], "--portfolio", paths["portfolio"],
        "--prices", paths["prices"], "--state", paths["broker"], "--now", tick_str, "--out", paths["risk"], "--json"])
    if exc_r or rc_r not in (0, 1):
        auditor.add_issue("HIGH", "pipeline", tick_str, "trader-risk", "check.py crashed for %s" % sym,
                          exc_r or err_r or out_r, symbol=sym, repro_cmd=cmd_r)
        return "error"
    rdoc = read_json_safe(paths["risk"], {}) or {}
    verdicts = rdoc.get("results") or rdoc.get("orders") or []
    v0 = verdicts[0] if verdicts else {}
    if rc_r != 0 or v0.get("verdict") != "PASS":
        metrics["risk_blocked"] += 1
        reason_str = "; ".join(str(x) for x in (v0.get("reasons") or v0.get("blocks") or [out_r.strip()[:200]]))
        auditor.log_event(tick_str, "risk_block", skill="trader-risk", symbol=sym, summary=reason_str)
        if "stale" in reason_str.lower() or "older than" in reason_str.lower():
            auditor.add_issue("HIGH", "lookahead", tick_str, "trader-risk",
                              "Stale price quote blocked risk check on %s" % sym, reason_str, symbol=sym, repro_cmd=cmd_r)
        say("  [%s IST] %s ORB @ %.2f BLOCKED by risk: %s" % (tick_str[11:], sym, plan.get("entry", 0), reason_str))
        return "blocked"
    metrics["risk_passed"] += 1

    rc_s, out_s, err_s, exc_s, cmd_s = call_skill("broker", [
        "show", "--index", "1", "--orders", paths["orders"], "--config", paths["config"],
        "--risk", paths["risk"], "--state", paths["broker"], "--portfolio", paths["portfolio"],
        "--now", tick_str, "--json"])
    if exc_s or rc_s != 0:
        auditor.add_issue("HIGH", "pipeline", tick_str, "trader-broker",
                          "ticket.py show rejected a risk-PASS order on %s" % sym,
                          exc_s or err_s or out_s, symbol=sym, repro_cmd=cmd_s)
        return "error"

    qty = int(round(float(order0.get("quantity") or 0)))
    cur_bar = feed.bar_at(sym, tick_utc, interval=interval)
    entry_px = float(cur_bar["c"]) if cur_bar else float(plan.get("entry"))
    stop_px, target_px = float(plan.get("stop")), float(plan.get("target"))
    say("  [%s IST] TRIGGER %s BUY %d @ %.2f | stop %.2f | target %.2f | TM: %s" % (
        tick_str[11:], sym, qty, entry_px, stop_px, target_px, tm_verdict))

    if mode == "interactive":
        ans = prompt_interactive("    [y] paper approve | [n] decline | [c] switch to auto | [q] quit > ", input_fn=input_fn)
        if ans == "q":
            return "quit"
        if ans == "c":
            return "auto"
        if ans not in ("y", "yes"):
            call_skill("broker", ["decline", "--index", "1", "--reply", "no (interactive sim)",
                                  "--orders", paths["orders"], "--config", paths["config"],
                                  "--risk", paths["risk"], "--state", paths["broker"], "--now", tick_str])
            auditor.log_event(tick_str, "declined", skill="trader-broker", symbol=sym, summary="User declined in interactive mode")
            return "declined"

    rc_ap, out_ap, err_ap, exc_ap, cmd_ap = call_skill("broker", [
        "approve", "--index", "1", "--reply", "yes", "--orders", paths["orders"], "--config", paths["config"],
        "--risk", paths["risk"], "--state", paths["broker"], "--portfolio", paths["portfolio"], "--now", tick_str])
    if exc_ap or rc_ap != 0:
        auditor.add_issue("HIGH", "pipeline", tick_str, "trader-broker", "ticket.py approve failed on %s" % sym,
                          exc_ap or err_ap or out_ap, symbol=sym, repro_cmd=cmd_ap)
        return "error"

    rc_res, out_res, err_res, exc_res, cmd_res = call_skill("broker", [
        "result", "--index", "1", "--status", "placed", "--broker-id", "SIM-%s-%s" % (tick_str[:10].replace("-", ""), sym),
        "--filled-qty", str(qty), "--filled-price", "%.2f" % entry_px, "--note", "replay-sim paper entry",
        "--orders", paths["orders"], "--config", paths["config"], "--risk", paths["risk"],
        "--state", paths["broker"], "--portfolio", paths["portfolio"], "--now", tick_str])
    if exc_res or rc_res != 0:
        auditor.add_issue("HIGH", "pipeline", tick_str, "trader-broker",
                          "ticket.py result failed to record paper fill on %s" % sym,
                          exc_res or err_res or out_res, symbol=sym, repro_cmd=cmd_res)
        return "error"

    rc_al, out_al, err_al, exc_al, cmd_al = call_skill("alerts", [
        "add", "--from-plan", "--plan", paths["plan"], "--config", paths["config"],
        "--rules", paths["alerts"], "--state", paths["alerts_state"]])
    if exc_al or rc_al != 0:
        auditor.add_issue("HIGH", "pipeline", tick_str, "trader-alerts",
                          "alerts.py add --from-plan failed on %s" % sym,
                          exc_al or err_al or out_al, symbol=sym, repro_cmd=cmd_al)

    metrics["trades_entered"] += 1
    auditor.log_event(tick_str, "entry_filled", skill="trader-broker", symbol=sym,
                      summary="Paper BUY %d %s @ %.2f (stop %.2f, target %.2f)" % (qty, sym, entry_px, stop_px, target_px))
    return {"symbol": sym, "date": tick_str[:10], "entered_at": tick_str, "entry_price": entry_px,
            "qty": qty, "stop": stop_px, "initial_stop": stop_px, "at_breakeven": False,
            "target": target_px, "tm_verdict": tm_verdict}
