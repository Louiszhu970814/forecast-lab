"""Append-only one-shot Market Pulse refresh lifecycle (D164)."""
from datetime import timedelta

from flab.jsonl import append_record
from market_policy import PROJECT_ID, SETTING_V2
from flab.timeutil import parse_iso, to_iso

LOG = "market_pulse_refresh.jsonl"
STARTED = "market_pulse_refresh_started"
FINISHED = "market_pulse_refresh_finished"
SKIPPED = "market_pulse_refresh_skipped"


def initial_links(rows, qid):
    """The original offer and intent, not the local source final."""
    intents = [r for r in rows if r.get("status") == "intent"
               and r.get("question_id") == qid and r.get("tournament_id") == PROJECT_ID
               and r.get("mode") == "live" and r.get("bot_id") == 311763]
    if any(r.get("round") == "refresh" for r in intents):
        return None
    successful = [r for r in intents if any(s.get("status") == "forecast_ok"
                  and s.get("intent_id") == r.get("intent_id") for s in rows)]
    if len(successful) != 1:
        return None
    first = successful[0]
    if not first.get("aggregate_id") or not first.get("intent_id"):
        return None
    return {"round": "refresh", "initial_aggregate_id": first["aggregate_id"],
            "initial_submission_id": first["intent_id"]}


def state(rows, qid):
    return next((r for r in reversed(rows) if r.get("question_id") == qid), {})


def in_window(snap, now):
    close = snap.get("scheduled_close_time")
    return bool(close and snap.get("status") == "open"
                and parse_iso(close) - timedelta(seconds=SETTING_V2["refresh_before_close_s"]) <= now < parse_iso(close))


def can_poll(submissions, events, qid):
    return state(events, qid).get("type") != FINISHED and initial_links(submissions, qid) is not None


def record(root, snap, kind, now, *, reason=None, **extra):
    row = {"type": kind, "version": "market_pulse_v2", "question_id": snap["question_id"],
           "question_snapshot_id": snap["snapshot_id"], "round": "refresh",
           "initial_aggregate_id": snap["initial_aggregate_id"],
           "initial_submission_id": snap["initial_submission_id"], "at": to_iso(now),
           **extra}
    if reason is not None:
        row["reason"] = reason
    append_record(root / LOG, row)
    return row
