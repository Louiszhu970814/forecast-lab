"""D164: the sole repeat is an authorized Market Pulse pre-close refresh."""
import copy
import json
from datetime import timedelta

import pytest

import aggregate as A
import comment as C
import market_policy as MP
import market_round as MR
import poll_questions as P
import submit as S
import submit_transport as T
from flab.ids import hash_obj
from flab.jsonl import append_record
from flab.ledger import read_complete
from flab.timeutil import to_iso
from test_aggregate import NOW, answer
from test_market_expansion import group
from test_submit import Crash, environment, rows, set_mode, update_cfg


def policy(e, *, refresh=True):
    path = e["config"] / "cycle_campaign.json"
    p = json.loads(path.read_text())
    p.update(version=MP.CAMPAIGN_VERSION_V2 if refresh else "continuous_v11",
             market_pulse=MP.SETTING_V2 if refresh else MP.SETTING)
    path.write_text(json.dumps(p))
    e["mode"]["live_window"]["campaign_sha256"] = hash_obj(p)
    set_mode(e)


def initial(e, *, close_hours=7, grouped=False, submit=True):
    e["cfg"]["tournaments"]["market_pulse"] = {
        "id": MP.PROJECT_ID, "slug": MP.SETTING["slug"], "submit_whitelisted": True}
    update_cfg(e)
    set_mode(e, mode="live")
    policy(e, refresh=False)  # initial may predate activation
    e["post"]["projects"] = {"tournament": [{"id": MP.PROJECT_ID}]}
    e["post"]["question"]["scheduled_close_time"] = to_iso(NOW + timedelta(hours=close_hours))
    if grouped:
        g = group(e["post"])
        e["transport"].post = g
        q = g["group_of_questions"]["questions"][0]
        g["group_of_questions"]["questions"][1]["my_forecasts"] = [{"id": 123}]
        original = e["transport"].write

        def write(path, payload, *, request_id):
            e["transport"].post = {**g, "question": q}
            try:
                return original(path, payload, request_id=request_id)
            finally:
                e["transport"].post = g

        e["transport"].write = write
        snap = P.snapshots_from_post(g, MP.PROJECT_ID, allow_groups=True)[0]
    else:
        snap = P.snapshot_from_post(e["post"], MP.SETTING["slug"])
    snap = {**snap, "tournament_id": MP.PROJECT_ID, "snapshot_id": "s1", "seen_at": to_iso(NOW)}
    rec = answer(p=.3, snapshot=snap, aid="initial-a", reasoning_summary="Synthetic initial evidence.",
                 finished_at_utc=to_iso(NOW), run_config_version="synthetic", prompt_version="forecast_v2")
    a = A.build_aggregate(snap, [rec], stage="final", now=NOW)
    a.update(submission_eligible=submit, scheduler_campaign_id="synthetic", completion_status="complete_local")
    comment = C.build(snap, a, [rec], [], now=NOW)
    for ledger, row in (("questions", snap), ("forecasts", rec), ("aggregates", a), ("comments", comment)):
        append_record(e["root"] / (ledger + ".jsonl"), row)
    if submit:
        assert e["make"]().run()["statuses"]["forecast_ok"] == 1
        i = next(r for r in rows(e) if r["status"] == "intent")
    else:
        i = {"intent_id": "no_submit"}
    policy(e)
    return snap, a, i


def refresh(e, snap, initial_agg, intent, *, p=.55, aid="refresh-a", **kwargs):
    runtime = {**snap, "round": "refresh", "initial_aggregate_id": initial_agg["record_id"],
               "initial_submission_id": intent["intent_id"], **kwargs}
    rec = answer(p=p, snapshot=runtime, aid=aid, reasoning_summary="Synthetic refresh evidence.",
                 finished_at_utc=to_iso(e["clock"]["now"]), run_config_version="synthetic",
                 prompt_version=MR.prompt_version(runtime, "forecast_v2"),
                 **MR.fields(runtime))
    path = e["root"] / "forecasts.jsonl"
    append_record(path, rec)
    records = read_complete(path)
    aggregate = A.build_aggregate(runtime, records, stage="final", now=e["clock"]["now"])
    aggregate.update(submission_eligible=True, scheduler_campaign_id="synthetic",
                     completion_status="complete_local")
    comment = C.build(runtime, aggregate, records, [], now=e["clock"]["now"])
    assert comment["text"].startswith(C.escape("Pre-close update (market_pulse_v2)") + "\n")
    append_record(e["root"] / "aggregates.jsonl", aggregate)
    append_record(e["root"] / "comments.jsonl", comment)
    return aggregate, comment


@pytest.mark.parametrize("grouped", [False, True])
def test_exactly_one_refresh_and_round_provenance(environment, grouped):
    e = environment
    snap, a, i = initial(e, grouped=grouped)
    e["clock"]["now"] = NOW + timedelta(hours=1)
    r, comment = refresh(e, snap, a, i)
    e["make"]().run(verify_accepted=True)
    refresh_rows = [row for row in rows(e) if row.get("round") == "refresh"]
    assert [row["status"] for row in refresh_rows] == [
        "intent", "request_started", "forecast_ok", "request_started", "comment_ok"]
    assert all(row["version"] == "submit_v14" and row["initial_aggregate_id"] == a["record_id"]
               and row["initial_submission_id"] == i["intent_id"] for row in refresh_rows)
    assert refresh_rows[0]["aggregate_id"] == r["record_id"]
    writes = e["transport"].writes
    assert [w[0] for w in writes] == ["forecast", "comment", "forecast", "comment"]
    assert writes[2][1] == [{"question": 7, "probability_yes": .55}]
    assert writes[3][1] == {"on_post": 17, "text": comment["text"], "is_private": True, "included_forecast": True}
    assert e["make"]().run(verify_accepted=True)["events"] == 0
    readbacks = read_complete(e["root"] / "submission_readbacks.jsonl")
    assert len([x for x in readbacks if x.get("round") == "refresh" and x["outcome"] == "found"]) == 2
    # A new candidate with a different aggregate ID cannot create another intent.
    refresh(e, snap, a, i, p=.55, aid="refresh-other")
    e["make"]().run()
    assert rows(e)[-1]["status"] == "rejected_precheck"
    assert "refresh intent already exists" in rows(e)[-1]["reason"]
    assert len(writes) == 4


@pytest.mark.parametrize("effect", ["timeout_after", "crash_after", "bad_receipt", "timeout_before"])
def test_refresh_unknown_and_restart_never_resend_without_evidence(environment, effect):
    e = environment
    snap, a, i = initial(e)
    e["clock"]["now"] = NOW + timedelta(hours=1)
    refresh(e, snap, a, i)
    e["transport"].effects["forecast"] = [effect]
    if effect == "crash_after":
        with pytest.raises(Crash):
            e["make"]().run()
    else:
        e["make"]().run()
    e["transport"].read_effects = ["empty", "empty"]
    e["make"]().run()
    e["make"]().run()
    assert sum(w[0] == "forecast" for w in e["transport"].writes) == 2
    assert rows(e)[-1]["status"] == "unknown"
    e["make"]().run()
    if effect == "timeout_before":
        assert rows(e)[-1]["status"] == "unknown"
        assert len(e["post"]["question"]["my_forecasts"]) == 1
    else:
        assert rows(e)[-1]["status"] == "comment_ok"
        assert len(e["post"]["question"]["my_forecasts"]) == 2
    assert sum(w[0] == "forecast" for w in e["transport"].writes) == 2


def test_v1_cannot_refresh_and_v2_respects_preclose_boundary(environment):
    e = environment
    snap, a, i = initial(e)
    refresh(e, snap, a, i)
    policy(e, refresh=False)
    e["make"]().run()
    assert "refresh contract unavailable" in rows(e)[-1]["reason"]
    policy(e)
    e["clock"]["now"] = NOW + timedelta(hours=1, seconds=-1)
    e["make"]().run()
    assert "pre-close refresh window" in rows(e)[-1]["reason"]
    assert len(e["transport"].writes) == 2
    e["clock"]["now"] += timedelta(seconds=1)
    e["make"]().run()
    assert rows(e)[-1]["status"] == "comment_ok"


@pytest.mark.parametrize("case", ["missing_local", "wrong_aggregate", "missing_remote", "additional_remote",
                                  "close_changed", "not_open"])
def test_precheck_requires_initial_forecast_and_current_child(environment, case):
    e = environment
    snap, a, i = initial(e, submit=case != "missing_local")
    e["clock"]["now"] = NOW + timedelta(hours=1)
    if case == "wrong_aggregate":
        a = {**a, "record_id": "other-aggregate"}
    if case == "missing_remote":
        e["post"]["question"]["my_forecasts"] = []
    if case == "additional_remote":
        e["post"]["question"]["my_forecasts"].append({"id": 123})
    if case == "close_changed":
        e["post"]["question"]["scheduled_close_time"] = to_iso(NOW + timedelta(hours=8))
    if case == "not_open":
        e["post"]["question"]["status"] = "closed"
    r, _ = refresh(e, snap, a, i)
    e["make"]().run()
    rejected = [x for x in rows(e) if x.get("aggregate_id") == r["record_id"]]
    assert len(rejected) == 1 and rejected[0]["status"] == "rejected_precheck"
    assert len(e["transport"].writes) == (0 if case == "missing_local" else 2)
    if case in ("close_changed", "not_open"):
        assert rejected[0]["permanent"] is True
        # A frozen stale refresh offer is not repeatedly queried by unrelated cycles.
        assert e["make"]().run()["events"] == 0


def test_refresh_abandoned_intent_still_reserves_one_update(environment):
    e = environment
    snap, a, i = initial(e)
    e["clock"]["now"] = NOW + timedelta(hours=1)
    r, c = refresh(e, snap, a, i)
    sub = e["make"]()
    candidate = sub._candidate(r, c, {"s1": snap})
    sub._precheck(candidate)
    sub._event(candidate, "intent")
    sub._event(candidate, "abandoned", reason="synthetic unsent")
    other, _ = refresh(e, snap, a, i, aid="new-a")
    e["make"]().run()
    assert rows(e)[-1]["aggregate_id"] == other["record_id"]
    assert "refresh intent already exists" in rows(e)[-1]["reason"]
    assert len(e["transport"].writes) == 2


@pytest.mark.parametrize("mutation", ["valid", "wrong_author", "withdrawn", "other_forecast", "old", "payload"])
def test_refresh_remote_modern_history_uses_original_request_identity(environment, mutation, monkeypatch):
    e = environment
    # Simulate an initial numeric-ID receipt paired with the modern tuple-history GET.
    def baseline(post):
        if isinstance(post["question"]["my_forecasts"], dict):
            return sorted({T.forecast_identity(r) for r in S.existing_predictions(post)})
        return []

    e["transport"].forecast_readback_baseline = baseline
    snap, a, i = initial(e)
    e["clock"]["now"] = NOW + timedelta(hours=1)
    monkeypatch.setattr(T, "utc_now", lambda: e["clock"]["now"])
    first = {"question_id": 7, "author_id": 42, "start_time": (NOW + timedelta(seconds=1)).timestamp(),
             "forecast_values": [.7, .3]}
    latest, history = copy.deepcopy(first), [copy.deepcopy(first)]
    if mutation == "wrong_author":
        latest["author_id"] = 9
    if mutation == "withdrawn":
        latest = None
    if mutation == "other_forecast":
        history.append({**first, "start_time": (NOW + timedelta(seconds=2)).timestamp()})
    if mutation == "old":
        latest["start_time"] = (NOW - timedelta(seconds=1)).timestamp()
    if mutation == "payload":
        latest["forecast_values"] = [.6, .4]
    e["post"]["question"]["my_forecasts"] = {"history": history, "latest": latest}
    r, c = refresh(e, snap, a, i)
    sub = e["make"]()
    candidate = sub._candidate(r, c, {"s1": snap})
    if mutation == "valid":
        assert sub._precheck(candidate) is False
    else:
        with pytest.raises(S.PrecheckError, match="platform initial forecast unavailable"):
            sub._precheck(candidate)


def test_score_and_resolve_follow_refresh_even_after_late_initial_comment(environment):
    import score as SC
    import resolve as R

    e = environment
    snap, a, i = initial(e)
    e["clock"]["now"] = NOW + timedelta(hours=1)
    revised = {**snap, "snapshot_id": "s2", "seen_at": to_iso(e["clock"]["now"])}
    append_record(e["root"] / "questions.jsonl", revised)
    r, _ = refresh(e, revised, a, i)
    e["make"]().run()
    intent = next(row for row in rows(e) if row["status"] == "intent" and MR.is_refresh(row))
    assert intent["snapshot"] == revised
    # Late receipt of initial comment is not a later forecast.
    e["clock"]["now"] += timedelta(minutes=2)
    e["make"]()._event(i, "comment_ok", operation="comment", request_id="synthetic-late-comment")
    cutoff = NOW + timedelta(days=40)
    append_record(e["root"] / "resolutions.jsonl", {
        "type": "resolution_event", "resolution_event_id": "r1", "question_id": 7,
        "snapshot_id": "s2", "resolution_status": "resolved", "canonical_outcome": 1,
        "observed_at_utc": to_iso(cutoff), "official_score_data": {"spot_peer_score": 1.5}})
    selected = R.candidate_questions(e["root"], now_dt=cutoff)
    assert selected == [revised]
    question = SC.evaluate_scoreboard(e["root"], as_of=cutoff, n_boot=5)["questions"][0]
    assert question["submitted_aggregate_id"] == r["record_id"]
    assert question["scores"]["final_aggregate"] == SC.score_binary(.55, 1)
    assert question["scores"]["player_tier1:claude"] == SC.score_binary(.55, 1)
    assert MR.prompt_version(revised, "forecast_v2") in question["config_segment"]


def test_post_close_health_diagnostic_does_not_mix_refresh_and_initial(environment):
    import mp_refresh as MPR
    import post_close_audit as PCA

    e = environment
    snap, a, i = initial(e)
    e["clock"]["now"] = NOW + timedelta(hours=1)
    r, _ = refresh(e, snap, a, i)
    e["make"]().run()
    append_record(e["root"] / "question_queue.jsonl", {
        "type": "queue_state", "question_id": 7, "action": "already_submitted"})
    e["post"]["question"]["status"] = "closed"
    runtime = {**snap, **MR.fields(r)}
    MPR.record(e["root"], runtime, MPR.STARTED, e["clock"]["now"])
    kwargs = {"data_dir": e["root"], "fetch_post": lambda _: copy.deepcopy(e["post"]),
              "now": NOW + timedelta(hours=8)}
    blocked = PCA.review_eligible(7, **kwargs)
    assert blocked["masked"] and "market_pulse_refresh_in_progress" in blocked["reasons"]["gate2_lifecycle_converged"]
    MPR.record(e["root"], runtime, MPR.FINISHED, e["clock"]["now"])
    report = PCA.review_eligible(7, **kwargs)
    assert report["review_eligible"], report
    d = report["diagnostics"]
    assert d["aggregate"]["round"] == "refresh"
    assert d["players"]["claude"]["tier1"]["attempt_id"] == "refresh-a"
    assert d["submission_summary"]["intent_count"] == 2
    assert d["submission_summary"]["intents"][1]["round"] == "refresh"
