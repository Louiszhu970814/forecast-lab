"""D164 heartbeat wakes for submitted Market Pulse work only."""
from datetime import timedelta

import discovery as D
import market_policy as MP
import mp_refresh as R
from flab.jsonl import append_record
from flab.ledger import read_complete
from flab.timeutil import to_iso
from test_forecast import NOW


def setup(root, version, setting, *, ground="market_pulse", pid=33131):
    policy = {"version": version, "campaign_id": version, "discovery": D.SETTING,
              "venues": ["main", "minibench", "market_pulse"], "market_pulse": setting}
    snap = {"type": "question_snapshot", "question_id": 7, "post_id": 17, "snapshot_id": "s", "status": "open",
            "open_time": to_iso(NOW-timedelta(days=1)),
            "scheduled_close_time": to_iso(NOW+timedelta(hours=6, seconds=60))}
    D.record(root, policy, [(ground, {"tournament_id": pid, "timing": [snap]})], now=NOW)
    append_record(root / "questions.jsonl", snap)
    for status in ("intent", "forecast_ok", "comment_ok"):
        append_record(root / "submissions.jsonl", {"question_id": 7, "intent_id": "first", "aggregate_id": "first-aggregate",
            "tournament_id": pid, "status": status, "mode": "live", "bot_id": 311763})
    return policy, snap


def test_six_hour_boundary_and_restart_does_not_repeat_finished(tmp_path):
    p, snap = setup(tmp_path, "continuous_v12", MP.SETTING_V2)
    assert not D.needs_cycle(tmp_path, p, NOW+timedelta(seconds=59))
    assert D.needs_cycle(tmp_path, p, NOW+timedelta(seconds=60))
    append_record(tmp_path / R.LOG, {"type": R.STARTED, "question_id": 7, "question_snapshot_id": "s"})
    assert D.needs_cycle(tmp_path, p, NOW+timedelta(seconds=61))
    assert D.refresh_actionable(tmp_path, [], read_complete(tmp_path / "submissions.jsonl"), NOW+timedelta(days=1))
    append_record(tmp_path / R.LOG, {"type": R.FINISHED, "question_id": 7, "question_snapshot_id": "s"})
    assert not D.needs_cycle(tmp_path, p, NOW+timedelta(seconds=62))


def test_heartbeat_recomputes_from_latest_close_and_skips_same_snapshot(tmp_path):
    p, snap = setup(tmp_path, "continuous_v12", MP.SETTING_V2)
    # The latest direct fetch differs from the persisted scan metadata.
    append_record(tmp_path / "questions.jsonl", {**snap, "snapshot_id": "s2", "scheduled_close_time": to_iso(NOW+timedelta(hours=7))})
    assert not D.needs_cycle(tmp_path, p, NOW+timedelta(seconds=60))
    append_record(tmp_path / "questions.jsonl", {**snap, "snapshot_id": "s3", "scheduled_close_time": to_iso(NOW+timedelta(hours=5))})
    assert D.needs_cycle(tmp_path, p, NOW+timedelta(seconds=61))
    append_record(tmp_path / R.LOG, {"type": R.SKIPPED, "question_id": 7, "question_snapshot_id": "s3"})
    assert not D.needs_cycle(tmp_path, p, NOW+timedelta(seconds=62))
    append_record(tmp_path / "questions.jsonl", {**snap, "snapshot_id": "s4", "scheduled_close_time": to_iso(NOW+timedelta(hours=4))})
    assert D.needs_cycle(tmp_path, p, NOW+timedelta(seconds=63))


def test_v1_does_not_wake_submitted_market_pulse(tmp_path):
    p, _ = setup(tmp_path, "continuous_v11", MP.SETTING)
    assert not D.needs_cycle(tmp_path, p, NOW+timedelta(seconds=60))


def test_v12_main_and_minibench_completed_remain_frozen(tmp_path):
    for ground, pid in (("main", 33121), ("minibench", 33135)):
        root = tmp_path / ground
        root.mkdir()
        p, _ = setup(root, "continuous_v12", MP.SETTING_V2, ground=ground, pid=pid)
        assert not D.needs_cycle(root, p, NOW+timedelta(seconds=60))


def test_published_offer_without_intent_wakes_after_crash(tmp_path):
    p, snap = setup(tmp_path, "continuous_v12", MP.SETTING_V2)
    append_record(tmp_path / R.LOG, {"type": R.FINISHED, "question_id": 7, "question_snapshot_id": "s",
                                    "reason": "offer_published", "aggregate_id": "refresh-offer"})
    assert D.needs_cycle(tmp_path, p, NOW+timedelta(seconds=60))
    append_record(tmp_path / "submissions.jsonl", {"question_id": 7, "aggregate_id": "refresh-offer",
        "status": "rejected_precheck", "round": "refresh", "permanent": False})
    assert D.needs_cycle(tmp_path, p, NOW+timedelta(seconds=61))
    append_record(tmp_path / "submissions.jsonl", {"question_id": 7, "aggregate_id": "refresh-offer",
        "status": "rejected_precheck", "round": "refresh", "permanent": True})
    assert not D.needs_cycle(tmp_path, p, NOW+timedelta(seconds=62))
