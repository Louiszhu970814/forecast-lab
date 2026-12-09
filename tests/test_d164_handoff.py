"""Synthetic D164 policy/registration and handoff accounting checks."""
import copy
import json
from datetime import timedelta
from pathlib import Path

import pytest

import budget as B
import budget_handoff as H
import continuous as C
import d164_handoff as E
import discovery as D
import live_window as W
import market_policy as MP
from flab.config import load_quota_policy, load_run_config
from flab.ids import hash_obj
from flab.jsonl import append_record
from flab.ledger import read_complete
from flab.timeutil import parse_iso, to_iso
from test_budget_handoff import finished

CONFIG = Path(__file__).resolve().parents[1] / "config"
NOW = parse_iso("2026-12-09T00:00:00Z")


def fixture_project(tmp_path):
    root, config = tmp_path / "data", tmp_path / "config"
    root.mkdir(); config.mkdir()
    for name in ("run_config_v2.json", "quota_policy.json", "d164_market_pulse_candidate.json"):
        (config / name).write_bytes((CONFIG / name).read_bytes())
    source = {"version": "continuous_v11", "campaign_id": "synthetic-source", "venues": ["main", "minibench", "market_pulse"],
              "budget_window_start": to_iso(NOW-timedelta(days=1)), "budget_window_end": to_iso(NOW+timedelta(days=6)),
              "weekly_attempt_caps": {"claude": 200, "gemini": 200, "gpt": 200}, "expected_new_questions": 10,
              "repair_reserve": 2, "urgent_slack_s": 120, "run_config_sha256": hash_obj(load_run_config(config)),
              "quota_policy_sha256": hash_obj(load_quota_policy(config)), "discovery": D.SETTING, "market_pulse": MP.SETTING,
              "renewed_from": "synthetic-previous", "renewal_authorization": W.RENEWAL_AUTHORIZATION}
    mode = {"mode": "live", "approved_bot_id": 311763, "live_window": {"version": W.VERSION, "campaign_id": source["campaign_id"],
            "campaign_sha256": hash_obj(source), "start": source["budget_window_start"], "end": source["budget_window_end"]}}
    (config / "cycle_campaign.json").write_text(json.dumps(source))
    (config / "submit_mode.json").write_text(json.dumps(mode))
    C.register(root, source, now=lambda: NOW)
    return root, config, source


def test_config_version_matrix():
    base = {"venues": ["market_pulse"], "discovery": copy.deepcopy(D.SETTING)}
    for version, setting in (("continuous_v11", MP.SETTING), ("continuous_v12", MP.SETTING_V2)):
        p = {**base, "version": version, "market_pulse": setting}
        D.validate(p); MP.validate(p)
        assert MP.refresh_enabled(p) == (version == "continuous_v12")
        for bad in ({**p, "version": "continuous_v10"}, {**p, "market_pulse": {**setting, "updates": 2}},
                    {**p, "venues": []}):
            with pytest.raises(ValueError): MP.validate(bad)
    with pytest.raises(ValueError): MP.validate({**base, "version": "continuous_v11", "market_pulse": MP.SETTING_V2})
    with pytest.raises(ValueError): MP.validate({**base, "version": "continuous_v12", "market_pulse": MP.SETTING})
    with pytest.raises(ValueError): MP.validate({**base, "version": "continuous_v12", "market_pulse": {**MP.SETTING_V2, "updates": True}})
    with pytest.raises(ValueError): D.validate({**base, "version": "continuous_v12", "discovery": None})
    assert json.loads((CONFIG / "d164_market_pulse_candidate.json").read_text()) == E.CANDIDATE


def test_handoff_preserves_root_caps_usage_and_auto_renewal(tmp_path):
    root, config, old = fixture_project(tmp_path)
    start, end = map(parse_iso, (old["budget_window_start"], old["budget_window_end"]))
    finished(root, "old", start + timedelta(minutes=1)); finished(root, "legacy", NOW - timedelta(minutes=1), start=False)
    for status in ("started", "finished"):
        append_record(root / "acceptance.jsonl", {"type": f"acceptance_call_{status}", "attempt_id": "probe",
            "run_id": "p", "player": "claude", "started_at": to_iso(start + timedelta(minutes=5))})
    for aid, started in (("human-used", True), ("human-released", False)):
        row = {"at": to_iso(start + timedelta(minutes=5)), "player": "claude", "attempt_id": aid}
        append_record(root / "advisory_usage.jsonl", {**row, "type": "advisory_admitted"})
        append_record(root / "advisory_usage.jsonl", {**row, "type": "advisory_finished", "started": started})
    prefix = (root / "continuous_campaigns.jsonl").read_bytes()
    saved = {n: (root / n).read_bytes() for n in ("forecast_attempt_starts.jsonl", "forecasts.jsonl", "acceptance.jsonl", "advisory_usage.jsonl")}
    before = E.handoff(tmp_path, hash_obj(old), now=lambda: NOW)
    assert (root / "continuous_campaigns.jsonl").read_bytes() == prefix
    assert before["weekly_attempts_used"] == {"claude": 4, "gemini": 0, "gpt": 0}
    assert before["campaign"]["budget_window_end"] == old["budget_window_end"]
    assert before["campaign"]["weekly_attempt_caps"] == old["weekly_attempt_caps"]
    applied = E.handoff(tmp_path, hash_obj(old), now=lambda: NOW, apply=True)
    new = W.campaign_from(config)
    assert new == before["campaign"] and applied["campaign_sha256"] == hash_obj(new)
    assert before["weekly_attempts_used"] == applied["weekly_attempts_used"]
    assert H.accounting_start(root, new) == start
    assert MP.refresh_enabled(new)
    with pytest.raises(ValueError, match="superseded"): H.accounting_start(root, old)
    assert (root / "continuous_campaigns.jsonl").read_bytes().startswith(prefix)
    assert all((root / n).read_bytes() == data for n, data in saved.items())
    budget = B.Budget(root, new, load_quota_policy(config), "d164", now=lambda: NOW,
                      acceptance_log=root / "acceptance.jsonl")
    decision = budget.reserve({"player": "claude", "tier": 1, "question_id": 999, "attempt_id": "fresh"},
                             pending_tier1=0, expected_new=0, repair_reserve=0, low_priority_protected=22)
    assert decision["weekly_attempts_used"] == 4 and decision["protected_attempts"] == 22
    assert W.require_active(json.loads((config / "submit_mode.json").read_text()), new, config, NOW) == applied["live_window_sha256"]
    W.renew(config, end, schedule_log=root / "live_schedule.jsonl")
    renewed = W.campaign_from(config)
    C.register(root, renewed, now=lambda: end)
    assert MP.refresh_enabled(renewed) and renewed["market_pulse"] == MP.SETTING_V2
    assert renewed["budget_window_end"] == to_iso(end + timedelta(days=7))
    assert renewed["weekly_attempt_caps"] == old["weekly_attempt_caps"] and "budget_handoff" not in renewed
    assert H.accounting_start(root, renewed) == end


@pytest.mark.parametrize("field", ["caps", "expected", "reserve", "slack", "venues", "discovery", "quota", "run",
    "end", "start", "source", "root", "authorization", "refresh", "fork", "rollover", "renewal", "extra", "after-cutoff"])
def test_handoff_rejects_unapproved_change_or_second_successor(tmp_path, field):
    root, config, source = fixture_project(tmp_path)
    candidate = E.successor(source, read_complete(root / "continuous_campaigns.jsonl"), NOW, E.CANDIDATE)
    if field == "caps": candidate["weekly_attempt_caps"]["claude"] -= 1
    elif field == "expected": candidate["expected_new_questions"] += 1
    elif field == "reserve": candidate["repair_reserve"] += 1
    elif field == "slack": candidate["urgent_slack_s"] += 1
    elif field == "venues": candidate["venues"] = ["market_pulse"]
    elif field == "discovery": candidate["discovery"]["interval_s"] += 1
    elif field == "quota": candidate["quota_policy_sha256"] = "f" * 64
    elif field == "run": candidate["run_config_sha256"] = "f" * 64
    elif field == "end": candidate["budget_window_end"] = to_iso(NOW + timedelta(hours=1))
    elif field == "start": candidate["budget_window_start"] = source["budget_window_start"]
    elif field == "source": candidate["budget_handoff"]["source_sha256"] = "f" * 64
    elif field == "root": candidate["budget_handoff"]["accounting_start"] = to_iso(NOW)
    elif field == "authorization": candidate["budget_handoff"]["authorization"] = "PLAN D155"
    elif field == "refresh": candidate["market_pulse"]["refresh_before_close_s"] = 3600
    elif field == "fork":
        C.register(root, candidate, now=lambda: NOW)
        candidate["campaign_id"] += "-fork"
    elif field == "rollover": candidate["rollover"] = {"version": C.ROLLOVER_VERSION, "windows": 2}
    elif field == "renewal": candidate["renewal_authorization"] = "changed"
    elif field == "after-cutoff": candidate["budget_window_start"] = to_iso(E.APPLY_BEFORE)
    else: candidate["new_policy"] = "not authorized"
    before = (root / "continuous_campaigns.jsonl").read_bytes()
    with pytest.raises(ValueError): H.ancestors(candidate, read_complete(root / "continuous_campaigns.jsonl"))
    assert (root / "continuous_campaigns.jsonl").read_bytes() == before


def test_unregistered_refresh_cannot_admit_or_bypass_window(tmp_path):
    root, config, old = fixture_project(tmp_path)
    candidate = E.successor(old, read_complete(root / "continuous_campaigns.jsonl"), NOW, E.CANDIDATE)
    with pytest.raises(ValueError, match="registered"): H.accounting_start(root, candidate)
    with pytest.raises(ValueError, match="differs from approval"):
        W.bounds(json.loads((config / "submit_mode.json").read_text()), candidate, config)
    with pytest.raises(ValueError, match="reviewed handoff input"): E.handoff(tmp_path, "0" * 64, now=lambda: NOW)
    with pytest.raises(ValueError, match="preregistered deadline"):
        E.successor(old, read_complete(root / "continuous_campaigns.jsonl"), E.APPLY_BEFORE, E.CANDIDATE)


def test_pending_submission_blocks_host_apply(tmp_path):
    root, config, old = fixture_project(tmp_path)
    append_record(root / "submissions.jsonl", {"intent_id": "pending", "status": "intent", "question_id": 999})
    with pytest.raises(ValueError, match="pending_submissions"):
        E.handoff(tmp_path, hash_obj(old), now=lambda: NOW, apply=True)
    assert W.campaign_from(config) == old and not (root / E.MANIFEST).exists()


@pytest.mark.parametrize("close_offset_h,tournament,blocks", [
    (-1, 33121, False),   # closed non-MP question: read-only reconciliation, reported
    (1, 33121, True),     # still open: the write may yet matter
    (-1, 33131, True),    # Market Pulse is never waived
])
def test_unknown_intent_only_waived_after_non_mp_question_closed(tmp_path, close_offset_h, tournament, blocks):
    root, config, old = fixture_project(tmp_path)
    close = to_iso(NOW + timedelta(hours=close_offset_h))
    append_record(root / "questions.jsonl", {"type": "question_snapshot", "question_id": 47077,
                                             "snapshot_id": "qs_unknown", "scheduled_close_time": close})
    for status in ("intent", "request_started", "unknown"):
        append_record(root / "submissions.jsonl", {"intent_id": "unknown_write", "status": status,
                                                   "question_id": 47077, "tournament_id": tournament})
    if blocks:
        with pytest.raises(ValueError, match="pending_submissions"):
            E.handoff(tmp_path, hash_obj(old), now=lambda: NOW)
    else:
        result = E.handoff(tmp_path, hash_obj(old), now=lambda: NOW)
        assert result["idle"]["pending_submissions"] == 0
        assert result["idle"]["closed_question_unknown_intents"] == ["unknown_write"]


def test_prior_handoff_chain_still_preserves_original_root(tmp_path):
    from test_market_expansion import successor
    original, _, source = successor(tmp_path)
    at = parse_iso(source["budget_window_start"])
    C.register(tmp_path, source, now=lambda: at)
    rows = read_complete(tmp_path / "continuous_campaigns.jsonl")
    candidate = E.successor(source, rows, at + timedelta(seconds=1), E.CANDIDATE)
    C.register(tmp_path, candidate, now=lambda: at + timedelta(seconds=1))
    assert len(H.ancestors(candidate, read_complete(tmp_path / "continuous_campaigns.jsonl"))) == 4
    assert H.accounting_start(tmp_path, candidate) == parse_iso(original["budget_window_start"])


def test_partial_config_write_leaves_frozen_successor_and_recovery_manifest(tmp_path, monkeypatch):
    root, config, old = fixture_project(tmp_path)
    write = W._write
    def fail(path, obj):
        if path.name == "submit_mode.json":
            raise OSError("synthetic config write failure")
        return write(path, obj)
    monkeypatch.setattr(W, "_write", fail)
    with pytest.raises(OSError): E.handoff(tmp_path, hash_obj(old), now=lambda: NOW, apply=True)
    manifest = read_complete(root / E.MANIFEST)
    assert len(manifest) == 1 and manifest[0]["type"] == "d164_handoff_prepared"
    new = W.campaign_from(config)
    assert H.registered(new["campaign_id"], read_complete(root / "continuous_campaigns.jsonl")) == new == manifest[0]["campaign"]
    with pytest.raises(ValueError, match="superseded"): H.accounting_start(root, old)
    with pytest.raises(ValueError, match="differs from approval"):
        W.bounds(json.loads((config / "submit_mode.json").read_text()), new, config)
