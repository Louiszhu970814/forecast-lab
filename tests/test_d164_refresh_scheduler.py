"""Synthetic D164 timing, scheduler, queue and publication regressions."""
import copy
from datetime import timedelta

import pytest

import continuous as Q
import cycle as C
import discovery as D
import forecast as F
import market_policy as MP
import mp_refresh as MPR
import scheduler as S
from flab.jsonl import append_record
from flab.ledger import read_complete
from flab.timeutil import to_iso
from test_forecast import NOW
from test_scheduler import environment, campaign
from test_cycle import snapshot

PLAYERS = ("claude", "gemini", "gpt")


def policy():
    return {**campaign(1), "version": "continuous_v12",
            "venues": ["main", "minibench", "market_pulse"], "market_pulse": copy.deepcopy(MP.SETTING_V2),
            "discovery": copy.deepcopy(D.SETTING), "questions": []}


def mp_snap(hours=6, **extra):
    return snapshot(100, tournament_id=33131, ground="market_pulse", priority="market_pulse",
                    scheduled_close_time=to_iso(NOW + timedelta(hours=hours)), **extra)


def initial(root):
    append_record(root / "submissions.jsonl", {"status": "intent", "intent_id": "initial-intent",
                  "aggregate_id": "initial-agg", "question_id": 100, "tournament_id": 33131,
                  "mode": "live", "bot_id": 311763})
    append_record(root / "submissions.jsonl", {"status": "forecast_ok", "intent_id": "initial-intent",
                  "question_id": 100, "tournament_id": 33131})


def queue(root, snapshots, clock):
    def poll():
        from poll_questions import record_snapshots, latest_snapshots
        record_snapshots(snapshots, log=root / "questions.jsonl", now=to_iso(clock[0]))
        saved = latest_snapshots(root / "questions.jsonl")
        return {s["question_id"]: {**saved[s["question_id"]], "status": s["status"],
                "ground": s["ground"], "priority": s["priority"]} for s in snapshots if s["status"] == "open"}
    return Q.Queue(root, policy(), poll, now=lambda: clock[0])


def test_refresh_boundary_and_revised_close(tmp_path):
    initial(tmp_path)
    clock = [NOW]
    snaps = [mp_snap(hours=6.001)]
    q = queue(tmp_path, snaps, clock)
    assert not q(force=True)
    snaps[0]["scheduled_close_time"] = to_iso(NOW + timedelta(hours=6))
    first = q(force=True)[100]
    assert first["round"] == "refresh" and first["initial_aggregate_id"] == "initial-agg"
    assert first["initial_submission_id"] == "initial-intent"
    snaps[0]["scheduled_close_time"] = to_iso(NOW + timedelta(hours=7))
    assert not q(force=True)
    clock[0] += timedelta(hours=1)
    latest = q(force=True)[100]
    assert latest["snapshot_id"] != first["snapshot_id"]


def test_refresh_too_late_skips_and_revised_close_reevaluates(tmp_path):
    initial(tmp_path)
    snaps = [mp_snap(hours=.51)]
    q = queue(tmp_path, snaps, [NOW])
    assert not q(force=True)
    rows = read_complete(tmp_path / MPR.LOG)
    assert [r["type"] for r in rows] == [MPR.SKIPPED]
    assert "insufficient" in rows[0]["reason"]
    assert not q(force=True)
    assert read_complete(tmp_path / MPR.LOG) == rows
    snaps[0]["scheduled_close_time"] = to_iso(NOW + timedelta(hours=2))
    assert q(force=True)[100]["round"] == "refresh"


def test_only_successful_initial_and_one_refresh_after_revision(tmp_path):
    snaps = [mp_snap()]
    q = queue(tmp_path, snaps, [NOW])
    assert q(force=True)[100].get("round") is None
    append_record(tmp_path / "submissions.jsonl", {"status": "intent", "intent_id": "initial-intent",
                  "aggregate_id": "initial-agg", "question_id": 100, "tournament_id": 33131,
                  "mode": "live", "bot_id": 311763})
    assert not q(force=True)
    append_record(tmp_path / "submissions.jsonl", {"status": "forecast_ok", "intent_id": "initial-intent"})
    first = q(force=True)[100]
    MPR.record(tmp_path, first, MPR.STARTED, NOW)
    snaps[0]["scheduled_close_time"] = to_iso(NOW + timedelta(hours=5))
    assert not q(force=True)
    assert not queue(tmp_path, snaps, [NOW])(force=True)
    assert read_complete(tmp_path / MPR.LOG)[-1]["type"] == MPR.FINISHED


def make_scheduler(environment, tmp_path, monkeypatch, *, hours=6, cap=100, fail=False):
    scheduler, _, tracker, _ = environment(count=1, continuous=True, sleep=lambda _: None)
    initial(tmp_path)
    snaps = [mp_snap(hours=hours)]
    q = queue(tmp_path, snaps, [NOW])
    q.campaign["weekly_attempt_caps"] = dict.fromkeys(PLAYERS, cap)
    Q.register(tmp_path, {k: v for k, v in q.campaign.items() if k != "questions"}, now=lambda: NOW)
    scheduler.campaign = scheduler.budget.campaign = q.campaign
    scheduler.provider = q
    scheduler.cfg = F.load_run_config()
    # No real external operations: use the existing fake adapter fixture.
    if fail:
        class Failed:
            def run(self, req, **kw):
                from adapters.base import AdapterResult
                tracker["calls"].append(("fake", req.profile, req.schema["properties"]["question_id"]["const"]))
                return AdapterResult(argv=["fake"], run=None, cli_version="fake", completed=False,
                    final_text=None, error_type="timeout", model_check="unverified")
            def apply_quota_model_check(self, result, check):
                pass
        scheduler.loader = lambda _: Failed()
    scheduler.on_finalized = lambda _: C.publish(tmp_path, scheduler, q(), q)
    return scheduler, q, tracker


def test_refresh_round_runs_all_tier1_and_tier2_and_seals_once(environment, tmp_path, monkeypatch):
    scheduler, q, tracker = make_scheduler(environment, tmp_path, monkeypatch)
    result = scheduler.run()
    # The fake fixture predicts .2/.8/.5 so the unchanged trigger escalates.
    assert result["jobs_completed"] == 6, [(r.get("player"),r.get("outcome"),r.get("reason")) for r in read_complete(tmp_path / "scheduler_jobs.jsonl")]
    assert [c[1] for c in tracker["calls"]] == ["tier1"] * 3 + ["tier2"] * 3
    attempts = read_complete(tmp_path / "forecasts.jsonl")
    assert len(attempts) == 6 and all(a["round"] == "refresh" for a in attempts)
    final = next(a for a in read_complete(tmp_path / "aggregates.jsonl") if a.get("submission_eligible"))
    assert final["round"] == "refresh" and final["initial_submission_id"] == "initial-intent"
    assert final.get("fallback") != "salvaged_inputs"
    assert all(a in {r["attempt_id"] for r in attempts} for a in final["input_attempt_ids"])
    comments = read_complete(tmp_path / "comments.jsonl")
    assert comments[-1]["text"].startswith(r"Pre\-close update")
    assert not q(force=True)
    scheduler2 = S.Scheduler(tmp_path, q.campaign, snapshots=q, continuous=True, now=lambda: NOW,
                            preflight=scheduler.pf, adapter_loader=scheduler.loader, context_extra=scheduler.extra,
                            acceptance_log=scheduler.budget.acceptance_log)
    assert scheduler2.run()["jobs_completed"] == 0
    assert len(tracker["calls"]) == 6
    assert [r["type"] for r in read_complete(tmp_path / MPR.LOG)] == [MPR.STARTED, MPR.FINISHED]


@pytest.mark.parametrize("cap,fail", [(1, False), (100, True)])
def test_refresh_no_clean_or_cap_denial_keeps_initial_and_no_salvage(environment, tmp_path, monkeypatch, cap, fail):
    scheduler, q, tracker = make_scheduler(environment, tmp_path, monkeypatch, cap=cap, fail=fail)
    before = (tmp_path / "submissions.jsonl").read_bytes()
    scheduler.run()
    assert (tmp_path / "submissions.jsonl").read_bytes() == before
    assert not any(a.get("submission_eligible") or a.get("fallback") == "salvaged_inputs"
                   for a in read_complete(tmp_path / "aggregates.jsonl"))
    assert read_complete(tmp_path / MPR.LOG)[-1]["reason"] == "no_clean_inputs"
    assert len(tracker["calls"]) == (3 if fail else 0)
    assert scheduler.run()["jobs_completed"] == 0


def test_refresh_tier2_time_gate_preserves_clean_tier1(environment, tmp_path, monkeypatch):
    scheduler, q, tracker = make_scheduler(environment, tmp_path, monkeypatch, hours=1.25)
    original = S.B.duration_estimate
    monkeypatch.setattr(S.B, "duration_estimate", lambda attempts, p, tier, cfg:
                        original(attempts, p, tier, cfg) if tier == 1 else 5000)
    scheduler.run()
    assert [c[1] for c in tracker["calls"]] == ["tier1"] * 3
    jobs = read_complete(tmp_path / "scheduler_jobs.jsonl")
    assert len([r for r in jobs if r.get("tier") == 2 and r.get("reason") == "insufficient_research_time"]) == 3
    offer = next(a for a in read_complete(tmp_path / "aggregates.jsonl") if a.get("submission_eligible"))
    assert len(offer["input_attempt_ids"]) == 3


def test_crash_after_dispatch_does_not_repeat_line(environment, tmp_path, monkeypatch):
    scheduler, q, tracker = make_scheduler(environment, tmp_path, monkeypatch)
    snap = q(force=True)[100]
    MPR.record(tmp_path, snap, MPR.STARTED, NOW)
    with S.transaction(tmp_path):
        scheduler._refresh_note(snap, "gpt", 1, "dispatched", dispatch=True)
    scheduler.run()
    assert ("gpt", "tier1", 100) not in tracker["calls"]
    assert len([r for r in read_complete(tmp_path / MPR.LOG) if r["type"] == MPR.STARTED]) == 1


def test_refresh_rank_after_initial_and_both_high_tiers():
    entries = [("market_pulse", 1, True), ("market_pulse", 2, True), ("market_pulse", 2, False),
               ("main", 2, False), ("minibench", 2, False), ("market_pulse", 1, False),
               ("main", 1, False), ("minibench", 1, False)]
    jobs = [S.Job("gpt", tier, qid, {"round": "refresh"} if refresh else {}, priority,
                  NOW + timedelta(hours=3), 100) for qid, (priority, tier, refresh) in enumerate(entries)]
    ordered = S.order_jobs(jobs, now=NOW, urgent_slack_s=120)
    assert [j.question_id for j in ordered] == [6, 7, 3, 4, 5, 2, 0, 1]


def test_non_mp_schedule_golden_with_refresh_candidate(environment, tmp_path, monkeypatch):
    scheduler, _, tracker, _ = environment(count=3, continuous=True)
    ordinary = {i: {**snapshot(i), "snapshot_id": str(i), "tournament_id": tournament, "ground": ground,
                    "priority": priority} for i, tournament, ground, priority in
                [(101, 33121, "main", "main"), (102, 33122, "minibench", "minibench"),
                 (103, 111, "bot_testing_area", "main")]}
    scheduler.campaign = {**policy(), "version": "continuous_v11", "market_pulse": MP.SETTING,
                          "questions": [{"question_id": i, "priority": snap["priority"]} for i, snap in ordinary.items()]}
    expected = [(j.question_id, j.player, j.tier, j.urgent_override, j.estimate_s)
                for j in scheduler.jobs(ordinary, paused=set(), active=set())]
    assert len(expected) == 9
    refresh = {**mp_snap(), **{"snapshot_id": "mp", "round": "refresh", "initial_submission_id": "i", "initial_aggregate_id": "a"}}
    scheduler.campaign.update(version="continuous_v12", market_pulse=MP.SETTING_V2)
    scheduler.campaign["questions"].append({"question_id": 100, "priority": "market_pulse"})
    actual = [(j.question_id, j.player, j.tier, j.urgent_override, j.estimate_s)
              for j in scheduler.jobs({**ordinary, 100: refresh}, paused=set(), active=set())]
    assert actual == expected
    assert not read_complete(tmp_path / MPR.LOG)


def test_forced_refetch_precedes_start_and_can_move_candidate_out_of_window(environment, tmp_path, monkeypatch):
    scheduler, q, tracker = make_scheduler(environment, tmp_path, monkeypatch)
    original = q.poller
    calls = []
    def revised():
        current = original()
        calls.append(1)
        if len(calls) >= 2:
            snap = {**current[100], "scheduled_close_time": to_iso(NOW + timedelta(hours=8)),
                    "snapshot_id": "revised-before-start"}
            current[100] = snap
        return current
    q.poller = revised
    scheduler.run()
    assert len(calls) >= 2
    assert not tracker["calls"]
    assert not any(r["type"] == MPR.STARTED for r in read_complete(tmp_path / MPR.LOG))


def test_non_mp_execution_budget_and_aggregation_golden(environment, tmp_path):
    """D139 vs D164 policy, same non-MP jobs and actual fake research/admission."""
    all_results = []
    for version, setting in (("continuous_v11", MP.SETTING), ("continuous_v12", MP.SETTING_V2)):
        root = tmp_path / version
        root.mkdir()
        scheduler, _, tracker, _ = environment(count=2, continuous=True)
        tracker["calls"].clear()
        snaps = {100: {**snapshot(100), "snapshot_id": "main", "tournament_id": 33121, "ground": "main", "priority": "main"},
                 101: {**snapshot(101), "snapshot_id": "mini", "tournament_id": 33122, "ground": "minibench", "priority": "minibench"}}
        runtime = {**policy(), "version": version, "market_pulse": setting,
                   "questions": [{"question_id": qid, "ground": snap["ground"], "priority": snap["priority"]}
                                 for qid, snap in snaps.items()]}
        Q.register(root, {k: v for k, v in runtime.items() if k != "questions"}, now=lambda: NOW)
        scheduler.root, scheduler.jobs_log = root, root / "scheduler_jobs.jsonl"
        scheduler.budget.root, scheduler.budget.acceptance_log = root, root / "acceptance.jsonl"
        scheduler.campaign = scheduler.budget.campaign = runtime
        scheduler.provider = lambda: copy.deepcopy(snaps)
        scheduler.run()
        calls = sorted(tracker["calls"])
        # The expected order/count was fixed by the existing scheduler contract.
        assert len(calls) == 12 and sum(c[1] == "tier1" for c in calls) == 6
        budget = sorted((r["player"], r["tier"], r["question_id"], r["weekly_attempts_used"], r["protected_attempts"])
                        for r in read_complete(root / "budget_events.jsonl") if r["type"] == "budget_reserved")
        finals = sorted((r["question_id"], r["probability"], r["aggregation_version"], r["status"], r["completion_reason"])
                        for r in read_complete(root / "aggregates.jsonl") if r.get("completion_status") == "complete_local")
        tier1 = sorted((r["question_id"], r["escalation"]["candidate"]) for r in read_complete(root / "aggregates.jsonl")
                       if r.get("stage") == "tier1")
        all_results.append((calls, budget, finals, tier1))
    assert all_results[0] == all_results[1]
