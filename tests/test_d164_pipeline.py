"""D164 synthetic round isolation and pre-change prompt golden checks."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

import aggregate as A
import comment as C
import forecast as F
import reconcile as R
import pytest
from flab.config import load_run_config
from test_forecast import SNAP, NOW, _good
from test_numeric import snapshot as numeric_snapshot, record as numeric_record
from test_reconcile import initial, audit_for


def synthetic(kind):
    if kind in ("numeric", "discrete"):
        snap = numeric_snapshot(kind, n=20, open_lower_bound=True, open_upper_bound=True)
        rec = numeric_record(snap, audit_event_id="aud_claude_1")
        basis = {"percentiles": rec["percentiles"]}
    elif kind == "multiple_choice":
        snap = {**SNAP, "question_type": kind, "options": ["A", "B"]}
        rec = initial(probability=None, question_type=kind, option_probabilities={"A": .3, "B": .7})
        basis = {"option_probabilities": rec["option_probabilities"]}
    else:
        snap = SNAP.copy()
        rec = initial()
        basis = {"probability": rec["probability"]}
    return snap, rec, basis


def prompts_for(snap, rec, basis):
    bundle = R.prepare(snap, [rec], [audit_for(rec)], player="claude",
                       cfg=load_run_config(), now=NOW, shuffle=lambda seq: None)
    return {
        "forecast": F.forecast_prompt(snap, NOW.date().isoformat()),
        "reconcile": bundle["prompt"],
        "repair_tier1": F.repair_prompt(snap, "synthetic raw output", basis),
        "repair_tier2": F.repair_prompt(snap, "synthetic raw output", basis, tier=2),
    }


# The golden digests were captured from the untouched D163 templates and renderers
# before D164 source modifications, with the random data-block delimiters fixed.
@pytest.mark.parametrize("project", [33121, 44000, 33108, 32977])
@pytest.mark.parametrize("kind", ["binary", "multiple_choice", "numeric", "discrete"])
def test_non_mp_prompt_bytes_match_d163(monkeypatch, kind, project):
    monkeypatch.setattr(F, "new_id", lambda prefix: f"{prefix}_fixed")
    monkeypatch.setattr(R, "new_id", lambda prefix: f"{prefix}_fixed")
    snap, rec, basis = synthetic(kind)
    snap["tournament_id"] = rec["tournament_id"] = project
    snap["project_ids"] = [project, 33131]  # Overlapping membership must not select the MP prompt.
    golden = json.loads((Path(__file__).parent / "fixtures" / "d164_prompt_goldens.json").read_text())
    assert {k: hashlib.sha256(v.encode("utf-8")).hexdigest()
            for k, v in prompts_for(snap, rec, basis).items()} == golden[kind]


LINKS = {"round": "refresh", "initial_aggregate_id": "agg_initial", "initial_submission_id": "intent_initial"}


def market(kind="binary"):
    snap, rec, basis = synthetic(kind)
    snap["tournament_id"] = rec["tournament_id"] = 33131
    snap["forecast_scope"] = "snapshot"
    return snap, rec, basis


@pytest.mark.parametrize("kind", ["binary", "multiple_choice", "numeric", "discrete"])
def test_market_pulse_adds_only_new_prompt_module_and_retains_repair_bytes(monkeypatch, kind):
    monkeypatch.setattr(F, "new_id", lambda prefix: f"{prefix}_fixed")
    monkeypatch.setattr(R, "new_id", lambda prefix: f"{prefix}_fixed")
    snap, rec, basis = market(kind)
    baseline = prompts_for({**snap, "tournament_id": 33121}, {**rec, "tournament_id": 33121}, basis)
    actual = prompts_for(snap, rec, basis)
    refresh = prompts_for({**snap, **LINKS}, {**rec, **LINKS}, basis)
    addon = (F.PROMPTS / "market_pulse_prompt_v1.md").read_text() + "\n"
    for k in ("forecast", "reconcile"):
        assert actual[k] == refresh[k] == addon + baseline[k]
    for k in ("repair_tier1", "repair_tier2"):
        assert actual[k] == refresh[k] == baseline[k]
    bundle = R.prepare(snap, [rec], [audit_for(rec)], player="claude",
                       cfg=load_run_config(), now=NOW)
    assert bundle["prompt_version"].endswith(":market_pulse_prompt_v1")


def refreshed(rec, **kw):
    aid = "refresh_" + rec["attempt_id"]
    return {**rec, **LINKS, "attempt_id": aid, "record_id": "fc_" + aid,
            "audit_event_id": "aud_" + aid, **kw}


def test_aggregate_comment_and_reconciliation_are_round_isolated():
    snap, rec, _ = market()
    rec.update(reasoning_summary="INITIAL_ONLY", probability=.15)
    other_initial = {**rec, "attempt_id": "gpt", "record_id": "fc_gpt", "player": "gpt",
                     "audit_event_id": "aud_gpt", "probability": .05}
    r = refreshed(rec, probability=.85, reasoning_summary="REFRESH_ONLY")
    rows = [rec, other_initial, r]
    audits = [audit_for(x) for x in rows]
    rsnap = {**snap, **LINKS}
    cfg = load_run_config()
    initial_agg = A.build_aggregate(snap, rows, stage="final")
    refresh_agg = A.build_aggregate(rsnap, rows, stage="final")
    assert initial_agg["input_attempt_ids"] == [rec["attempt_id"], other_initial["attempt_id"]]
    assert refresh_agg["input_attempt_ids"] == [r["attempt_id"]]
    assert refresh_agg["probability"] == .85
    assert refresh_agg["missing_players"] == ["gemini", "gpt"]
    assert all(refresh_agg[k] == v for k, v in LINKS.items())
    bundle = R.prepare(rsnap, rows, audits, player="claude", cfg=cfg, now=NOW)
    assert bundle["input_attempt_ids"] == [r["attempt_id"]]
    assert "INITIAL_ONLY" not in bundle["prompt"] and "REFRESH_ONLY" in bundle["prompt"]
    assert not any(v in bundle["prompt"] for v in LINKS.values() if v != "refresh")
    assert bundle["prompt_version"] == "reconcile_v1:market_pulse_prompt_v1"
    assert all(bundle[k] == v for k, v in LINKS.items())
    with pytest.raises(ValueError):
        R.revalidate(bundle, snap, rows, audits, cfg)
    comment = C.build(rsnap, refresh_agg, [*rows, initial_agg, refresh_agg], audits)
    assert comment["text"].splitlines()[0] == C.escape("Pre-close update (market_pulse_v2)")
    assert "INITIAL" not in comment["text"] and "REFRESH" in comment["text"]
    assert all(comment[k] == v for k, v in LINKS.items())
    with pytest.raises(C.CommentError, match="round mismatch"):
        C.build(snap, refresh_agg, [*rows, refresh_agg], audits)


def test_cross_round_edges_never_select_and_refresh_no_salvage():
    import audit_ledger as L
    snap, rec, _ = market()
    rsnap = {**snap, **LINKS}
    refresh_failed = refreshed(rec, audit_flags=["model_mismatch"])
    rows = [rec, refresh_failed]
    assert A.select_inputs(rsnap, rows, stage="final")[0] == []
    assert A.select_inputs(snap, rows, stage="final")[0][0]["attempt_id"] == rec["attempt_id"]
    assert not A.salvage_inputs(rsnap, rows)
    final = A.build_aggregate(rsnap, rows, stage="final")
    assert A.apply_fallback(final, rsnap, rows) == final
    assert final["status"] == "no_valid_inputs"
    corrupt = {**refresh_failed, "prev_attempt_id": rec["attempt_id"], "audit_flags": []}
    assert not A.select_inputs(rsnap, [rec, corrupt], stage="final")[0]
    with pytest.raises(L.LedgerError, match="incompatible forecast round"):
        L.ImpactGraph([rec, corrupt])


def test_refresh_attempt_is_new_then_restart_does_not_research(tmp_path):
    from flab.jsonl import append_record, read_records
    from test_forecast import FakeAdapter
    snap, rec, _ = market()
    forecasts = tmp_path / "forecasts.jsonl"
    append_record(forecasts, rec)
    append_record(tmp_path / "audits.jsonl", audit_for(rec))
    adapter = FakeAdapter([{"structured": _good(probability=.85)}])
    ctx = _context(tmp_path, adapter)
    rsnap = {**snap, **LINKS}
    result = F.forecast_question(ctx, rsnap)
    assert result["outcome"] == "selected" and len(adapter.requests) == 1
    attempts = read_records(forecasts)
    latest = attempts[-1]
    starts = read_records(F.starts_log(forecasts))
    assert latest["prev_attempt_id"] is None and latest["attempt_kind"] == "initial"
    assert latest["prompt_version"] == starts[-1]["prompt_version"] == "forecast_v2:market_pulse_prompt_v1"
    assert latest["prompt_sha256"] == starts[-1]["prompt_sha256"] == hashlib.sha256(
        adapter.requests[0].prompt.encode()).hexdigest()
    assert all(latest[k] == starts[-1][k] == v for k, v in LINKS.items())
    no_adapter = FakeAdapter([])
    ctx = _context(tmp_path, no_adapter)
    assert F.forecast_question(ctx, rsnap)["selected_attempt_id"] == latest["attempt_id"]
    assert F.forecast_question(ctx, snap)["selected_attempt_id"] == rec["attempt_id"]
    assert not no_adapter.requests


def _context(root, adapter, tier=1):
    work = root / "work"
    work.mkdir(exist_ok=True)
    return F.Context(player="claude", adapter=adapter, cfg=load_run_config(), run_id=f"test_{tier}",
                     tier=tier, preflight=F.Preflight("claude", tier=tier), now=lambda: NOW, continuous=True,
                     forecasts_log=root / "forecasts.jsonl", audits_log=root / "audits.jsonl",
                     quota_log=root / "quota.jsonl", line_status_log=root / "line_status.jsonl",
                     raw_root=root / "raw", make_dir=lambda: work, remove_dir=lambda _: None)


def test_refresh_failed_base_not_retried_and_initial_still_available(tmp_path):
    from flab.jsonl import append_record, read_records
    from test_forecast import FakeAdapter
    snap, rec, _ = market()
    forecasts = tmp_path / "forecasts.jsonl"
    append_record(forecasts, rec)
    adapter = FakeAdapter([{"completed": False, "error_type": "timeout"}])
    rsnap = {**snap, **LINKS}
    result = F.forecast_question(_context(tmp_path, adapter), rsnap)
    assert result["selected_attempt_id"] is None and len(adapter.requests) == 1
    assert len(read_records(forecasts)) == 2
    no_adapter = FakeAdapter([])
    ctx = _context(tmp_path, no_adapter)
    assert F.forecast_question(ctx, rsnap)["outcome"] == "attempts_exhausted"
    assert F.forecast_question(ctx, {**rsnap, "snapshot_id": "new_snapshot"})["outcome"] == "attempts_exhausted"
    assert F.forecast_question(ctx, snap)["selected_attempt_id"] == rec["attempt_id"]
    assert not no_adapter.requests


def test_refresh_tier2_uses_fresh_round_bundle_not_initial(tmp_path):
    from flab.jsonl import append_record, read_records
    from test_forecast import FakeAdapter
    from test_reconcile import admit
    snap, rec, _ = market()
    rec["escalation_flags"] = ["evidence_conflict"]
    rec["reasoning_summary"] = "INITIAL_ONLY"
    append_record(tmp_path / "forecasts.jsonl", rec)
    append_record(tmp_path / "audits.jsonl", audit_for(rec))
    old_ctx = _context(tmp_path, FakeAdapter([{"structured": _good(change_reason="Old") }]), tier=2)
    assert R.run(old_ctx, snap, admit=admit)["outcome"] == "selected"
    rsnap = {**snap, **LINKS}
    r = refreshed(rec, reasoning_summary="REFRESH_ONLY")
    append_record(tmp_path / "forecasts.jsonl", r)
    append_record(tmp_path / "audits.jsonl", audit_for(r))
    adapter = FakeAdapter([{"structured": _good(change_reason="New", probability=.75)}])
    ctx = _context(tmp_path, adapter, tier=2)
    result = R.run(ctx, rsnap, admit=admit)
    assert result["outcome"] == "selected" and len(adapter.requests) == 1
    bundles = read_records(tmp_path / "reconciliation_inputs.jsonl")
    assert len(bundles) == 2 and bundles[-1]["input_attempt_ids"] == [r["attempt_id"]]
    assert "INITIAL_ONLY" not in adapter.requests[0].prompt and "REFRESH_ONLY" in adapter.requests[0].prompt
    attempts = read_records(tmp_path / "forecasts.jsonl")
    latest = attempts[-1]
    assert latest["prompt_version"] == "reconcile_v1:market_pulse_prompt_v1"
    assert latest["comparison_attempt_id"] == r["attempt_id"] and latest["prev_attempt_id"] is None
    assert all(latest[k] == v for k, v in LINKS.items())


def test_refresh_repair_retains_same_round_without_second_base(tmp_path):
    from flab.jsonl import append_record, read_records
    from test_forecast import FakeAdapter
    snap, rec, _ = market()
    forecasts = tmp_path / "forecasts.jsonl"
    append_record(forecasts, rec)
    good = _good(probability=.8)
    broken = {k: v for k, v in good.items() if k != "key_factors"}
    adapter = FakeAdapter([{"structured": broken}, {"structured": good}])
    result = F.forecast_question(_context(tmp_path, adapter), {**snap, **LINKS})
    attempts = read_records(forecasts)
    assert result["outcome"] == "selected" and len(adapter.requests) == 2
    base, repair = attempts[-2:]
    assert repair["prev_attempt_id"] == base["attempt_id"]
    assert repair["prompt_version"] == "repair_v1"
    assert "Market Pulse research" not in adapter.requests[-1].prompt
    assert all(repair[k] == base[k] == v for k, v in LINKS.items())


def test_refresh_tier2_time_gate_never_launches_model_when_inadequate(tmp_path):
    from datetime import timedelta
    from flab.jsonl import append_record, read_records
    from flab.timeutil import to_iso
    from test_forecast import FakeAdapter
    from test_reconcile import admit
    snap, rec, _ = market()
    snap["scheduled_close_time"] = to_iso(NOW + timedelta(minutes=40))
    r = refreshed(rec, escalation_flags=["evidence_conflict"])
    append_record(tmp_path / "forecasts.jsonl", r)
    append_record(tmp_path / "audits.jsonl", audit_for(r))
    adapter = FakeAdapter([])
    summary = R.run(_context(tmp_path, adapter, tier=2), {**snap, **LINKS}, admit=admit)
    assert not adapter.requests
    assert summary["outcome"] == "stopped_waiting"
    assert "insufficient time" in summary["reason"]
    assert len(read_records(tmp_path / "forecasts.jsonl")) == 1


def test_refresh_unresolved_start_blocks_repeat(tmp_path):
    from flab.jsonl import append_record
    from flab.timeutil import to_iso
    from test_forecast import FakeAdapter
    snap, rec, _ = market()
    forecasts = tmp_path / "forecasts.jsonl"
    append_record(forecasts, rec)
    append_record(F.starts_log(forecasts), {
        "type": "forecast_attempt_started", "player": "claude", "question_id": snap["question_id"],
        "question_snapshot_id": snap["snapshot_id"], "tier": 1, "attempt_id": "orphan_refresh",
        "started_at_utc": to_iso(NOW), "attempt_kind": "initial", **LINKS})
    adapter = FakeAdapter([])
    result = F.forecast_question(_context(tmp_path, adapter), {**snap, **LINKS})
    assert not adapter.requests and result["outcome"] == "interrupted_attempt_unresolved"
    assert result["unresolved_attempt_ids"] == ["orphan_refresh"]
