"""Local, metadata-only D164 handoff preparation and explicitly authorized host apply."""
from __future__ import annotations

import argparse
import copy
import json
from contextlib import ExitStack
from pathlib import Path

import budget_handoff as H
import continuous as C
import forecast as F
import live_window as W
import market_policy as MP
from flab.config import load_quota_policy, load_submit_mode, PLAYERS
from flab.external_usage import usage as external_usage
from flab.ids import hash_obj
from flab.jsonl import append_record
from flab.ledger import read_complete, transaction
from flab.timeutil import parse_iso, to_iso, utc_now

APPLY_BEFORE = parse_iso(MP.DEPLOY_BEFORE)
LOCKS = ("cycle", "scheduler", "submit", "forecast.claude", "forecast.gemini", "forecast.gpt")
CANDIDATE = {"version": MP.CAMPAIGN_VERSION_V2, "market_pulse": MP.SETTING_V2}
MANIFEST = "d164_handoff.jsonl"


def successor(source, rows, now, setting):
    """Build and independently validate the exact bounded successor."""
    if setting != CANDIDATE:
        raise ValueError("D164 configuration differs from candidate")
    if now >= APPLY_BEFORE:
        raise ValueError("D164 must be applied before the preregistered deadline")
    registered = H.registered(source["campaign_id"], rows)
    if registered != source:
        raise ValueError("source differs from its immutable registration")
    if H.superseded(source["campaign_id"], rows):
        raise ValueError("source already superseded; inspect manifest before any recovery")
    chain = H.ancestors(source, rows) if "budget_handoff" in source else []
    policy = copy.deepcopy(source)
    policy.update(copy.deepcopy(setting), campaign_id="d164_market_pulse_" + now.strftime("%Y%m%dT%H%M%SZ"),
                  budget_window_start=to_iso(now))
    policy["budget_handoff"] = {"version": H.MARKET_REFRESH_HANDOFF_VERSION,
        "source_campaign_id": source["campaign_id"], "source_sha256": hash_obj(source),
        "accounting_start": (chain[-1] if chain else source)["budget_window_start"], "authorization": "PLAN D164"}
    H.ancestors(policy, rows)
    return policy


def idle_metadata(root, observed=None):
    """Require no unresolved work; never return forecast, comment, or model text."""
    starts = read_complete(root / "forecast_attempt_starts.jsonl")
    done = {r["attempt_id"] for r in read_complete(root / "forecasts.jsonl")}
    external_admitted, external_finished = external_usage(root)
    budget = read_complete(root / "budget_events.jsonl")
    reserved = {r["attempt_id"] for r in budget if r["type"] == "budget_reserved"}
    outcomes = {r["attempt_id"] for r in budget if r["type"] == "budget_outcome"}
    submissions = read_complete(root / "submissions.jsonl")
    opened = {r["intent_id"] for r in submissions if r.get("status") == "intent"}
    closed = {r["intent_id"] for r in submissions if r.get("status") in
              ("comment_ok", "comment_failed", "forecast_failed", "abandoned")}
    # A non-Market-Pulse write whose outcome stayed unknown after its question closed
    # cannot start further work; it only keeps read-only reconciliation. Report it
    # instead of blocking (e.g. 47077, closed 2026-12-05). In-flight states still block.
    from poll_questions import latest_snapshots
    snaps = latest_snapshots(root / "questions.jsonl")
    last = {}
    for r in submissions:
        if r.get("intent_id"):
            last[r["intent_id"]] = r
    observed = observed or utc_now()
    closed_unknown = sorted(i for i in opened - closed if last[i].get("status") == "unknown"
                            and last[i].get("tournament_id") != MP.PROJECT_ID
                            and (snaps.get(last[i].get("question_id")) or {}).get("scheduled_close_time")
                            and parse_iso(snaps[last[i]["question_id"]]["scheduled_close_time"]) <= observed)
    closed |= set(closed_unknown)
    acceptance = read_complete(root / "acceptance.jsonl")
    completed_runs = {r.get("run_id") for r in acceptance if r.get("type") in ("acceptance_result", "autoload_result")}
    acc_started = {r["attempt_id"] for r in acceptance if r.get("type") == "acceptance_call_started"
                   and r.get("run_id") not in completed_runs}
    acc_finished = {r["attempt_id"] for r in acceptance if r.get("type") == "acceptance_call_finished"}
    result = {"pending_forecasts": len({r["attempt_id"] for r in starts} - done),
              "pending_external": len(set(external_admitted) - set(external_finished)),
              "pending_budget_reservations": len(reserved - (outcomes | done | set(external_finished))),
              "pending_submissions": len(opened - closed),
              "pending_acceptance_calls": len(acc_started - acc_finished)}
    if any(result.values()):
        raise ValueError("unresolved work; recover with existing pipeline before D164 apply: " + json.dumps(result))
    return {**result, "closed_question_unknown_intents": closed_unknown}


def weekly_usage(root, start, end):
    """Budget.reserve's unique model/external/acceptance call accounting, without reserving."""
    starts = read_complete(root / "forecast_attempt_starts.jsonl")
    forecasts = read_complete(root / "forecasts.jsonl")
    acceptance = read_complete(root / "acceptance.jsonl")
    admitted, finished = external_usage(root)
    result = {}
    for player in PLAYERS:
        ids = {r["attempt_id"] for r in starts if r.get("player") == player
               and start <= parse_iso(r["started_at_utc"]) < end}
        ids.update(r["attempt_id"] for r in forecasts if r.get("player") == player
                   and start <= parse_iso(r.get("started_at_utc") or r["finished_at_utc"]) < end)
        ids.update(aid for aid, r in admitted.items() if r["player"] == player
                   and start <= parse_iso(r["at"]) < end and finished.get(aid, {}).get("started") is not False)
        calls = [r for r in acceptance if r.get("type") == "acceptance_call_started" and r.get("player") == player]
        runs = {r["run_id"] for r in calls}
        count = len({r["attempt_id"] for r in calls if start <= parse_iso(r["started_at"]) < end})
        count += sum(r.get("model_call_count", 3) for r in acceptance
                     if r.get("type") == "acceptance_result" and r.get("player") == player
                     and r.get("run_id") not in runs and start <= parse_iso(r["finished_at"]) < end)
        result[player] = len(ids) + count
    return result


def handoff(project, expected_source_sha256, *, apply=False, now=utc_now):
    """Under all worker locks, verify candidate or explicitly register and bind it.

    The host must already have stopped the old heartbeat before apply. A manifest
    with both exact configurations is appended before registration; once registered,
    rollback to the superseded campaign is forbidden, including on write failure.
    """
    config, root = project / "config", project / "data"
    if not root.is_dir():
        raise ValueError("existing project ledger directory required")
    with ExitStack() as locks:
        for name in LOCKS:
            locks.enter_context(F.Lock(root / (name + ".lock")))
        locks.enter_context(F.Lock(config / ".live_window.lock"))
        locks.enter_context(transaction(root))
        if (config / ".live_window_pending.json").exists():
            raise ValueError("pending live renewal; recover before handoff")
        observed = now()
        source = W.campaign_from(config)
        mode = load_submit_mode(config)
        W.require_active(mode, source, config, observed)
        if hash_obj(source) != expected_source_sha256:
            raise ValueError("source hash differs from reviewed handoff input")
        if mode["approved_bot_id"] != 311763:
            raise ValueError("D164 approved bot identity differs")
        setting = json.loads((config / "d164_market_pulse_candidate.json").read_text())
        idle = idle_metadata(root, observed)
        rows = read_complete(root / "continuous_campaigns.jsonl")
        candidate = successor(source, rows, observed, setting)
        window = {"version": W.VERSION, "campaign_id": candidate["campaign_id"],
                  "campaign_sha256": hash_obj(candidate), "start": candidate["budget_window_start"],
                  "end": candidate["budget_window_end"]}
        new_mode = {**mode, "live_window": window}
        W.require_active(new_mode, candidate, config, observed)
        accounting_start = H.accounting_start(root, source)
        end = parse_iso(source["budget_window_end"])
        before_usage = weekly_usage(root, accounting_start, end)
        for p in PLAYERS:
            cap = candidate["weekly_attempt_caps"][p]
            limit = load_quota_policy(config)["players"][p].get("weekly_attempts_cap")
            if type(cap) is not int or cap <= 0 or (limit is not None and cap > limit):
                raise ValueError("invalid campaign cap")
        if hash_obj(source) != hash_obj(W.campaign_from(config)) or mode != load_submit_mode(config):
            raise ValueError("configuration changed while planning handoff")
        result = {"type": "d164_handoff_prepared", "version": H.MARKET_REFRESH_HANDOFF_VERSION,
                  "at": to_iso(observed), "authorization": "PLAN D164", "idle": idle,
                  "source_campaign": source, "source_submit_mode": mode,
                  "campaign": candidate, "submit_mode": new_mode,
                  "weekly_attempts_used": before_usage,
                  "campaign_sha256": hash_obj(candidate), "live_window_sha256": hash_obj(window)}
        if not apply:
            return result
        # Append recovery metadata before the irreversible successor registration.
        append_record(root / MANIFEST, result)
        C.register(root, candidate, now=lambda: observed)
        W._write(config / "cycle_campaign.json", candidate)
        W._write(config / "submit_mode.json", new_mode)
        if W.campaign_from(config) != candidate or load_submit_mode(config) != new_mode:
            raise ValueError("handoff configuration readback differs; preserve registered successor")
        W.require_active(new_mode, candidate, config, observed)
        if H.accounting_start(root, candidate) != accounting_start or weekly_usage(root, accounting_start, end) != before_usage:
            raise ValueError("root accounting start differs")
        applied = {"type": "d164_handoff_applied", "version": H.MARKET_REFRESH_HANDOFF_VERSION,
                   "at": to_iso(observed), "campaign_id": candidate["campaign_id"],
                   "weekly_attempts_used": before_usage,
                   "campaign_sha256": hash_obj(candidate), "live_window_sha256": hash_obj(window)}
        append_record(root / MANIFEST, applied)
        return applied


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--expected-source-sha256", required=True)
    parser.add_argument("--apply", action="store_true", help="host only, after offline dry run and stopping the heartbeat")
    args = parser.parse_args(argv)
    project = Path(__file__).resolve().parents[1]
    result = handoff(project, args.expected_source_sha256, apply=args.apply)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
