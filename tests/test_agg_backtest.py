"""Synthetic ledger tests for the preregistered D159 binary backtest."""
from __future__ import annotations

import json
import math
from pathlib import Path

import pytest

import agg_backtest as B
import aggregate
import score
import submit
from flab.jsonl import append_record
from flab.timeutil import parse_iso

T0 = "2026-01-01T00:00:00Z"
T1 = "2026-01-02T00:00:00Z"
T2 = "2026-01-03T00:00:00Z"
T3 = "2026-01-04T00:00:00Z"


def episode(qid, probs=(0.1, 0.2, 0.999), *, outcome=1, tier2=False, aggregation_version="agg_v1"):
    """Freeze a production aggregate and payload; no model output or live data is needed."""
    snap = {"type": "question_snapshot", "snapshot_id": f"s{qid}", "question_id": qid, "post_id": 100 + qid,
            "tournament_id": 123, "question_type": "binary", "options": None, "seen_at": T0}
    attempts = [{"type": "forecast_attempt", "attempt_id": f"{qid}-{player}", "question_id": qid,
                 "post_id": snap["post_id"], "tournament_id": 123, "question_type": "binary",
                 "question_snapshot_id": snap["snapshot_id"], "player": player, "tier": 1, "probability": p,
                 "validation_status": "valid", "finished_at_utc": T0,
                 "run_config_version": "cfg_test", "prompt_version": "forecast_v2"}
                for player, p in zip(score.PLAYERS, probs)]
    if tier2:
        attempts.append({**attempts[0], "attempt_id": f"{qid}-t2", "tier": 2, "prompt_version": "reconcile_v1",
                         "input_attempt_ids":
                         [a["attempt_id"] for a in attempts], "probability": 0.9})
    agg = aggregate.build_aggregate(snap, attempts, stage="final", now=parse_iso(T0),
                                    config=aggregate.config_for_version(aggregation_version))
    if aggregation_version == "agg_v1":
        # Old v1 ledgers predate D163 shadow tracking.
        agg.pop("shadow_aggregates", None)
    intent = {"type": "submission", "intent_id": f"i{qid}", "question_id": qid,
              "question_snapshot_id": snap["snapshot_id"], "aggregate_id": agg["record_id"],
              "snapshot": snap, "forecast_payload": submit.forecast_payload(snap, agg), "status": "intent", "at": T0}
    receipt = {"type": "submission", "intent_id": intent["intent_id"], "status": "forecast_ok", "at": T0}
    event = {"type": "resolution_event", "question_id": qid, "resolution_status": "resolved",
             "observed_at_utc": T1, "canonical_outcome": outcome}
    return {"questions": [snap], "forecasts": attempts, "aggregates": [agg],
            "submissions": [intent, receipt], "resolutions": [event]}


def write_data(root, *episodes):
    for part in episodes:
        for name, rows in part.items():
            for row in rows:
                append_record(root / f"{name}.jsonl", row)


def run(root, **kwargs):
    return B.evaluate_backtest(root, as_of=T1, n_boot=25, **kwargs)


def test_registered_example_and_small_panels():
    assert B.rule_probabilities([0.1, 0.2, 0.999]) == pytest.approx(
        {"R0": 0.7517, "R1": 0.5257, "R2": 0.20, "R3": 0.4330}, abs=1e-4)
    for probs in ([0.999], [0.2, 0.999]):
        rules = B.rule_probabilities(probs)
        assert rules["R2"] == rules["R0"]
    assert B.rule_probabilities([0.001]) == pytest.approx(dict.fromkeys(B.RULES, 0.02), abs=1e-15)
    assert B.rule_probabilities([0.999]) == pytest.approx(dict.fromkeys(B.RULES, 0.98), abs=1e-15)


@pytest.mark.parametrize(("fault", "reason"), [
    ("r0", "r0_probability_mismatch"),
    ("payload", "submitted_payload_mismatch"),
    ("missing_payload", "missing_submitted_forecast_payload"),
    ("malformed_aggregate_id", "missing_submitted_aggregate"),
    ("missing_attempt", "missing_input_attempt"),
    ("version", "unsupported_aggregation_version"),
    ("ids", "missing_or_inconsistent_aggregate_input_provenance"),
    ("snapshot", "mismatched_attempt_snapshot"),
    ("invalid_status", "invalid_or_tainted_input_attempt"),
    ("invalid_p", "invalid_binary_probability"),
    ("taint", "tainted_submitted_aggregate"),
    ("agg_flag", "tainted_submitted_aggregate"),
    ("agg_audit", "tainted_submitted_aggregate"),
    ("sub_audit", "tainted_submitted_aggregate"),
    ("receipt_flag", "tainted_submitted_aggregate"),
    ("agg_question", "invalid_or_unready_submitted_aggregate"),
])
def test_exclusion_reasons(tmp_path, fault, reason):
    part = episode(22)
    agg, att, intent = part["aggregates"][0], part["forecasts"][0], part["submissions"][0]
    if fault == "r0":
        agg["probability"] += 1.1e-9
        intent["forecast_payload"] = submit.forecast_payload(intent["snapshot"], agg)
    elif fault == "payload":
        intent["forecast_payload"][0]["probability_yes"] = 0.4
    elif fault == "missing_payload":
        del intent["forecast_payload"]
    elif fault == "malformed_aggregate_id":
        intent["aggregate_id"] = 100
    elif fault == "missing_attempt":
        part["forecasts"].pop(0)
    elif fault == "version":
        agg["aggregation_version"] = "agg_unknown"
    elif fault == "ids":
        agg["inputs"].pop()
    elif fault == "snapshot":
        att["question_snapshot_id"] = "another-snapshot"
    elif fault == "invalid_status":
        att["validation_status"] = "invalid"
    elif fault == "invalid_p":
        att["probability"] = 0.9991
    elif fault == "taint":
        part["audits"] = [{"attempt_id": att["attempt_id"], "audit_flags": ["leak_confirmed"], "audited_at": T1}]
    elif fault == "agg_flag":
        agg["audit_flags"] = ["leak_confirmed"]
    elif fault == "agg_audit":
        part["audits"] = [{"target": {"kind": "aggregate", "id": agg["record_id"]},
                           "audit_flags": ["leak_confirmed"], "audited_at": T1}]
    elif fault == "sub_audit":
        part["audits"] = [{"target": {"kind": "submission", "id": intent["intent_id"]},
                           "effect": "exclude_from_future_use", "audited_at": T1}]
    elif fault == "receipt_flag":
        part["submissions"][1]["audit_flags"] = ["leak_confirmed"]
    elif fault == "agg_question":
        agg["question_snapshot_id"] = "another-snapshot"
    write_data(tmp_path, part)
    board = run(tmp_path)
    assert board["excluded_counts"] == {reason: 1}
    assert board["questions"] == []
    assert board["tainted_input_excluded_count"] == int(fault in ("taint", "agg_flag", "agg_audit",
                                                                     "sub_audit", "receipt_flag"))


def test_d163_deployed_vs_shadow_pair_and_legacy_segment_separation(tmp_path):
    old = episode(1)
    new = episode(2, aggregation_version="agg_v2")
    write_data(tmp_path, old, new)
    board = run(tmp_path)
    assert board["included_count"] == 2 and not board["excluded_counts"]
    assert board["conclusion_discipline"]["tier"] == "pooled_descriptive_only"
    assert len(board["by_config_segment"]) == 2
    row = next(r for r in board["questions"] if r["aggregation_version"] == "agg_v2")
    stored = new["aggregates"][0]
    assert row["probabilities"]["R2"] == stored["probability"] == .2
    assert row["probabilities"]["R0"] == stored["shadow_aggregates"]["agg_v1"]
    pair = board["by_config_segment"][row["config_segment"]]["paired_vs_R0"]["R2"]
    assert "|agg_v2|" in row["config_segment"] and pair["count"] == 1
    delta = math.log(.2) - math.log(stored["shadow_aggregates"]["agg_v1"])
    assert pair["log_score_delta"]["mean"] == pytest.approx(delta)
    assert pair["spot_peer_score_delta"]["mean"] == pytest.approx(100 * delta)


@pytest.mark.parametrize(("fault", "reason"), [
    ("missing", "missing_or_invalid_agg_v1_shadow"),
    ("invalid", "missing_or_invalid_agg_v1_shadow"),
    ("shadow", "agg_v1_shadow_mismatch"),
    ("r2", "r2_probability_mismatch"),
])
def test_d163_rejects_inconsistent_pairs(tmp_path, fault, reason):
    part = episode(1, aggregation_version="agg_v2")
    agg = part["aggregates"][0]
    if fault == "missing":
        del agg["shadow_aggregates"]
    elif fault == "invalid":
        agg["shadow_aggregates"]["agg_v1"] = True
    elif fault == "shadow":
        agg["shadow_aggregates"]["agg_v1"] = .6
    else:
        agg["probability"] = .5
        intent = part["submissions"][0]
        intent["forecast_payload"] = submit.forecast_payload(intent["snapshot"], agg)
    write_data(tmp_path, part)
    assert run(tmp_path)["excluded_counts"] == {reason: 1}


def test_only_winning_intent_and_its_inputs(tmp_path):
    old, latest = episode(12, [0.7]), episode(12, [0.1, 0.8])
    # Multiple real submissions in trial mode can have the same question and snapshot.
    old["forecasts"][0]["attempt_id"] = "original-attempt"
    old["aggregates"][0]["inputs"][0]["attempt_id"] = "original-attempt"
    old["aggregates"][0]["input_attempt_ids"] = ["original-attempt"]
    latest["forecasts"][0].pop("question_type")  # Legacy rows bind the binary type through their snapshot.
    latest["submissions"][0]["intent_id"] = latest["submissions"][1]["intent_id"] = "new-intent"
    latest["submissions"][1].update(status="comment_ok", at=T1, aggregate_id="not-the-intent-aggregate")
    latest["aggregates"][0].pop("input_attempt_ids")  # The alternative frozen representation is sufficient.
    stray = {**latest["forecasts"][0], "attempt_id": "unselected", "probability": 0.99}
    latest["forecasts"].append(stray)
    latest["aggregates"].append({**latest["aggregates"][0], "record_id": "unsubmitted", "probability": 0.8})
    latest["submissions"].append({**old["submissions"][1], "at": T2})
    write_data(tmp_path, old, latest)
    board = run(tmp_path)
    assert board["excluded_counts"] == {}
    row, = board["questions"]
    scored, = score.evaluate_scoreboard(tmp_path, as_of=T1, n_boot=1)["questions"]
    for key in ("submitted_aggregate_id", "config_segment", "event_cluster_id"):
        assert row[key] == scored[key]
    assert row["outcome"] == scored["canonical_outcome"]
    assert row["input_count"] == 2
    assert row["probabilities"]["R3"] == pytest.approx(0.45)


def test_cutoffs_and_latest_resolution(tmp_path):
    part = episode(1)
    event = part["resolutions"][0]
    part["resolutions"] += [
        {**event, "resolution_status": "annulled", "observed_at_utc": T2},
        {**event, "canonical_outcome": 0},  # Equal observation time: last append wins at T1.
        {**event, "resolution_status": "ambiguous", "observed_at_utc": T3},
    ]
    missing, invalid, nonbinary, dry = (episode(q) for q in range(2, 6))
    missing["resolutions"] = []
    invalid["resolutions"][0]["canonical_outcome"] = True
    nonbinary["questions"][0]["question_type"] = "discrete"
    dry["submissions"][1]["status"] = "dry_run"
    write_data(tmp_path, part, missing, invalid, nonbinary, dry)
    board = run(tmp_path, analysis_at=T3)
    assert board["excluded_counts"] == {"no_resolution_event": 1, "invalid_binary_outcome": 1,
                                        "non_binary": 1, "not_resolved_in_latest_state": 1}
    assert board["questions"] == []
    for cutoff, reason in ((T2, "annulled"), (T3, "ambiguous")):
        board = B.evaluate_backtest(tmp_path, as_of=cutoff)
        assert board["excluded_counts"][reason] == 1
        assert board["included_count"] == 0
    # Once resolved again, disclosure is allowed; the outcome still comes from T1.
    append_record(tmp_path / "resolutions.jsonl", {**event, "observed_at_utc": T3})
    row, = run(tmp_path)["questions"]
    assert (row["question_id"], row["outcome"]) == (1, 0)
    with pytest.raises(ValueError, match="earlier"):
        run(tmp_path, analysis_at=T0)


def test_retrospective_audits_and_delivered_subagents(tmp_path):
    a, b = episode(1, tier2=True), episode(2)
    # The tier 2 input inherits a late audit against its unused tier 1 parent.
    a["audit_impacts"] = [{"target": {"kind": "attempt", "id": a["forecasts"][0]["attempt_id"]},
                           "effect": "exclude_from_future_use", "audited_at": T0, "recorded_at_utc": T2}]
    b["subagents"] = [{"subagent_id": "child", "parent_attempt_id": b["forecasts"][0]["attempt_id"],
                       "result_delivered": True, "model_check": "mismatch", "finished_at_utc": T2}]
    write_data(tmp_path, a, b)
    assert run(tmp_path)["included_count"] == 2
    board = run(tmp_path, analysis_at=T2)
    assert board["excluded_counts"] == {"tainted_submitted_aggregate": 2}
    assert board["tainted_input_excluded_count"] == 2


def test_rule_metrics_paired_draws_groups_and_discipline(tmp_path):
    a, b, c = episode(1), episode(2, [0.2, 0.8], tier2=True, outcome=0), episode(3, [0.999])
    a["questions"][0]["event_cluster_id"] = b["questions"][0]["event_cluster_id"] = "shared"
    write_data(tmp_path, a, b, c)
    board = B.evaluate_backtest(tmp_path, as_of=T1)
    assert board == B.evaluate_backtest(tmp_path, as_of=T1)
    assert board["bootstrap_iterations"] == 1000
    assert board["conclusion_discipline"] == score.conclusion_discipline(3)
    assert board["conclusion_discipline"]["tier"] == "descriptive_only"
    assert set(board["rules"]) == set(B.RULES)
    rows = board["questions"]
    assert [r["stage"] for r in rows] == ["tier1", "tier2", "tier1"]
    assert board["any_probability_difference_over_0.005"] == 2
    for rule in B.RULES:
        p = [r["probabilities"][rule] for r in rows]
        expected = [math.log(p[0]), math.log(1 - p[1]), math.log(p[2])]
        summary = board["rules"][rule]
        assert summary["count"] == 3
        assert summary["log_score"]["mean"] == pytest.approx(sum(expected) / 3)
        assert summary["brier_score"]["mean"] == pytest.approx(((1 - p[0])**2 + p[1]**2 + (1 - p[2])**2) / 3)
        if rule == "R0":
            continue
        diff = [x - r["log_scores"]["R0"] for x, r in zip(expected, rows)]
        pair = board["paired_vs_R0"][rule]
        assert pair["count"] == 3
        assert pair["log_score_delta"]["mean"] == pytest.approx(sum(diff) / 3)
        assert pair["spot_peer_score_delta"]["mean"] == pytest.approx(100 * sum(diff) / 3)
        assert pair["probability_difference_over_0.005"] == (2 if rule == "R3" else 1)
        q_draws, c_draws = score._build_synchronized_draws(3, ["shared", "shared", 103],
                                                          n_boot=1000, seed_prefix=B.VERSION)
        for level, draws, units in (("question", q_draws, 3), ("cluster", c_draws, 2)):
            ci = score._ci_from_synchronized_draws(dict(enumerate(diff)), draws, distinct_units=units)
            assert pair["log_score_delta"][f"ci95_{level}"] == pytest.approx(ci)
            assert pair["spot_peer_score_delta"][f"ci95_{level}"] == pytest.approx([x * 100 for x in ci])
        for d, r in zip(diff, rows):
            group = board["by_input_count"][str(r["input_count"])]
            assert group["count"] == 1
            assert group["mean_log_score_delta"][rule] == pytest.approx(d)
        assert board["by_stage"]["tier1"]["mean_log_score_delta"][rule] == pytest.approx((diff[0] + diff[2]) / 2)
        assert board["by_stage"]["tier2"]["mean_log_score_delta"][rule] == pytest.approx(diff[1])


@pytest.mark.parametrize("reopened", [False, True])
def test_open_question_is_never_disclosed(tmp_path, monkeypatch, capsys, reopened):
    qid = 8794560123
    sentinel = "SENTINEL-OPEN-TITLE"
    p = 0.654321987
    opened = episode(qid, [p])
    opened["questions"][0]["title"] = sentinel
    event = opened["resolutions"][0]
    if reopened:
        # Later observation wins over out-of-order appends; ties use append order.
        opened["resolutions"].extend([{**event, "observed_at_utc": T2},
                                      {**event, "observed_at_utc": T2, "resolution_status": "unresolved"},
                                      dict(event)])
    else:
        event.update(resolution_status="unresolved", canonical_outcome=None)
    data = tmp_path / "data"
    write_data(data, opened, episode(19))
    monkeypatch.setattr(B, "REPORT_DIR", tmp_path / "reports" / "backtest")
    args = ["--data-dir", str(data), "--as-of", T1, "--report"]
    assert B.main(args) == 0
    output = capsys.readouterr()
    board = json.loads(output.out)
    markdown = Path(board["report_path"]).read_text()
    reason = "not_resolved_in_latest_state" if reopened else "unresolved"
    assert board["excluded_counts"] == {reason: 1}
    assert [r["question_id"] for r in board["questions"]] == [19]

    # Exercise the failure path with a scorer exception that contains all protected fields.
    def ledger_error(*args, **kwargs):
        raise ValueError(f"{qid} {sentinel} {p}")

    monkeypatch.setattr(score, "evaluate_scoreboard", ledger_error)
    with pytest.raises(ValueError) as error:
        B.main(args)
    failed_output = capsys.readouterr()
    for content in (output.out, output.err, markdown, str(error.value), failed_output.out, failed_output.err):
        for token in (str(qid), sentinel, str(p)):
            assert token not in content


def test_empty_ledgers_and_report_collision(tmp_path, monkeypatch, capsys):
    data, dest = tmp_path / "missing-data", tmp_path / "reports" / "backtest"
    monkeypatch.setattr(B, "REPORT_DIR", dest)
    monkeypatch.setattr(B, "utc_now", lambda: parse_iso(T1))
    args = ["--data-dir", str(data), "--as-of", T1, "--n-boot", "4"]
    assert B.main(args) == 0
    board = json.loads(capsys.readouterr().out)
    assert board["included_count"] == 0
    assert board["paired_vs_R0"]["R1"]["log_score_delta"] == dict.fromkeys(("mean", "ci95_question", "ci95_cluster"))
    assert not data.exists() and not dest.exists()
    assert B.main([*args, "--report"]) == 0
    report = Path(json.loads(capsys.readouterr().out)["report_path"])
    assert report.parent == dest and report.name.startswith("agg_backtest_")
    report.write_text("existing report\n")
    with pytest.raises(FileExistsError):
        B.main([*args, "--report"])
    assert report.read_text() == "existing report\n"
    assert not data.exists()


def test_scorer_failure_on_malformed_historical_row_is_private(tmp_path, capsys):
    qid, title, p = 8794560123, "SENTINEL-REOPENED", 0.654321987
    part = episode(qid, [p])
    part["questions"][0]["title"] = title
    part["submissions"][0]["aggregate_id"] = [qid, title, p]
    event, = part["resolutions"]
    part["resolutions"].append({**event, "observed_at_utc": T2, "resolution_status": "unresolved"})
    write_data(tmp_path, part)
    with pytest.raises(ValueError, match="Unable to evaluate backtest ledgers") as error:
        B.main(["--data-dir", str(tmp_path), "--as-of", T1])
    output = capsys.readouterr()
    assert output.out == output.err == ""
    for token in (str(qid), title, str(p)):
        assert token not in str(error.value)


@pytest.mark.parametrize(("ledger", "field", "reason"), [
    ("questions", "t0", "missing_submitted_snapshot"),
    ("forecasts", "started_at_utc", "missing_input_attempt"),
    ("aggregates", "at", "missing_submitted_aggregate"),
    ("submissions", "created_at_utc", "missing_submitted_aggregate"),
])
def test_analysis_cutoff_does_not_admit_future_forecast_evidence(tmp_path, ledger, field, reason):
    part = episode(6)
    part[ledger][0][field] = T2
    part["submissions"][1].update(question_id=6, question_snapshot_id="s6")
    write_data(tmp_path, part)
    assert run(tmp_path, analysis_at=T3)["excluded_counts"] == {reason: 1}
    assert B.evaluate_backtest(tmp_path, as_of=T2)["included_count"] == 1


@pytest.mark.parametrize(("fault", "reason"), [
    ("tier2_parents", "missing_tier2_parent_provenance"),
    ("receipt_payload", "submitted_payload_mismatch"),
    ("tainted_receipt_payload", "tainted_submitted_aggregate"),
])
def test_final_exclusions_match_scoreboard(tmp_path, fault, reason):
    part = episode(31, tier2=True)
    if fault == "tier2_parents":
        del part["forecasts"][-1]["input_attempt_ids"]
    else:
        receipt = part["submissions"][1]
        receipt["forecast_payload"] = [{"question": 31, "probability_yes": 0.42}]
        if fault == "tainted_receipt_payload":
            receipt["audit_flags"] = ["leak_confirmed"]
    write_data(tmp_path, part)
    scored, = score.evaluate_scoreboard(tmp_path, as_of=T1, n_boot=1)["questions"]
    assert scored["scores"]["final_aggregate"] is None
    assert scored["scoring_errors"]["final_aggregate"].partition(":")[0] == reason
    board = run(tmp_path)
    assert board["questions"] == []
    assert board["excluded_counts"] == {reason: 1}
    assert board["score_rejected_submission_counts"] == {reason: 1}
    assert board["tainted_input_excluded_count"] == int(fault == "tainted_receipt_payload")


@pytest.mark.parametrize(("ledger", "changes", "scored"), [
    ("forecasts", {"probability": 0.002}, True),
    ("forecasts", {"question_id": 777}, False),
    ("aggregates", {"created_at_utc": T3}, True),
])
def test_duplicate_ids_are_ambiguous_across_the_whole_ledger(tmp_path, ledger, changes, scored):
    part = episode(31, [0.001, 0.049])
    part[ledger].append({**part[ledger][0], **changes})
    write_data(tmp_path, part)
    row, = score.evaluate_scoreboard(tmp_path, as_of=T1, n_boot=1)["questions"]
    assert (row["scores"]["final_aggregate"] is not None) == scored
    board = run(tmp_path)
    assert board["questions"] == []
    assert board["excluded_counts"] == {"duplicate_record_id": 1}


def test_production_deadline_fallback_respects_scoreboard_exclusion(tmp_path):
    part = episode(9, [0.62])
    snap, = part["questions"]
    att, = part["forecasts"]
    att.update(audit_flags=["model_mismatch"], reasoning_summary="Synthetic explanation.")
    final = aggregate.build_aggregate(snap, [att], stage="final", now=parse_iso(T0))
    assert final["status"] == "no_valid_inputs"
    fallback = aggregate.apply_fallback(final, snap, [att])
    assert fallback["status"] == "ready" and fallback["fallback_version"] == aggregate.FALLBACK_VERSION
    part["aggregates"] = [fallback]
    part["submissions"][0].update(aggregate_id=fallback["record_id"],
                                  forecast_payload=submit.forecast_payload(snap, fallback))
    write_data(tmp_path, part)
    row, = score.evaluate_scoreboard(tmp_path, as_of=T1, n_boot=1)["questions"]
    assert row["scoring_errors"]["final_aggregate"] == "tainted_submitted_aggregate"
    board = run(tmp_path)
    assert board["excluded_counts"] == {"tainted_submitted_aggregate": 1}
    assert board["by_stage"]["deadline_fallback"]["count"] == 0


def test_distinct_config_segments_never_pool_metrics_or_claims(tmp_path):
    for qid in range(30):
        first = qid < 15
        part = episode(qid, [0.25] if first else [0.1, 0.2, 0.999])
        for att in part["forecasts"]:
            att["run_config_version"] = "cfg_a" if first else "cfg_b"
        write_data(tmp_path, part)
    board = run(tmp_path)
    assert board["included_count"] == 30
    assert board["conclusion_discipline"]["tier"] == "pooled_descriptive_only"
    markdown = B.render_markdown(board)
    assert "pooled_descriptive_only" in markdown and "preliminary_with_ci" not in markdown
    segments = board["by_config_segment"]
    assert {key.split("|")[0] for key in segments} == {"cfg_a", "cfg_b"}
    for key, segment in segments.items():
        first = key.split("|")[0] == "cfg_a"
        assert key in markdown
        assert segment["included_count"] == 15
        assert segment["conclusion_discipline"] == score.conclusion_discipline(15)
        assert segment["rules"]["R2"]["log_score"]["mean"] == pytest.approx(math.log(0.25 if first else 0.2))
        assert segment["any_probability_difference_over_0.005"] == (0 if first else 15)
        assert segment["by_input_count"]["1" if first else "3"]["count"] == 15
        assert segment["by_stage"]["tier1"]["count"] == 15
        assert segment["paired_vs_R0"]["R3"]["count"] == 15
    assert set(board).isdisjoint({"rules", "paired_vs_R0", "by_stage", "by_input_count",
                                  "any_probability_difference_over_0.005"})


@pytest.mark.parametrize(("offset", "exceeds"), [(-2e-12, False), (0, False), (0.5e-12, False), (2e-12, True)])
def test_probability_difference_threshold(tmp_path, offset, exceeds):
    # The first panel has R3 - R0 = 0.005; the second has max - min = R3 - R2 = 0.005.
    write_data(tmp_path, episode(1, [0.001, 0.049 + 2 * offset]),
               episode(2, [0.3, 0.310, 0.335 + 3 * offset]))
    board = run(tmp_path)
    assert board["paired_vs_R0"]["R3"]["probability_difference_over_0.005"] == int(exceeds)
    assert board["any_probability_difference_over_0.005"] == 1 + int(exceeds)


@pytest.mark.parametrize(("offset", "exceeds"), [(-2e-12, False), (0, False), (0.5e-12, False), (2e-12, True)])
def test_r0_mismatch_threshold(tmp_path, offset, exceeds):
    part = episode(1, [0.25])
    agg, = part["aggregates"]
    agg["probability"] = 0.25 + 1e-9 + offset
    intent = part["submissions"][0]
    intent["forecast_payload"] = submit.forecast_payload(intent["snapshot"], agg)
    write_data(tmp_path, part)
    board = run(tmp_path)
    assert board["included_count"] == int(not exceeds)
    assert board["excluded_counts"] == ({"r0_probability_mismatch": 1} if exceeds else {})


def _strip_versions(part):
    for att in part["forecasts"]:
        att.pop("run_config_version", None)
        att.pop("prompt_version", None)
    return part


def test_missing_config_provenance_is_unsegmentable_and_never_concluded(tmp_path):
    write_data(tmp_path, *(_strip_versions(episode(qid)) for qid in range(30)))
    board = run(tmp_path)
    assert board["included_count"] == 30 and board["unsegmentable_count"] == 30
    assert board["by_config_segment"] == {}
    assert board["conclusion_discipline"]["tier"] == "pooled_descriptive_only"
    assert set(board).isdisjoint({"rules", "paired_vs_R0"})
    assert "preliminary_with_ci" not in B.render_markdown(board)


def test_known_and_unsegmentable_questions_are_not_pooled(tmp_path):
    write_data(tmp_path, episode(1), _strip_versions(episode(2)))
    board = run(tmp_path)
    assert board["included_count"] == 2 and board["unsegmentable_count"] == 1
    segment, = board["by_config_segment"].values()
    assert segment["included_count"] == 1
    assert board["conclusion_discipline"]["tier"] == "pooled_descriptive_only"
    assert set(board).isdisjoint({"rules", "paired_vs_R0"})


def test_undatable_later_resolution_event_fails_closed(tmp_path):
    part = episode(7)
    part["resolutions"].append({"type": "resolution_event", "question_id": 7, "resolution_status": "unresolved",
                                "api_status": "open", "observed_at_utc": None})
    write_data(tmp_path, part)
    board = run(tmp_path)
    assert board["questions"] == []
    assert board["excluded_counts"] == {"not_resolved_in_latest_state": 1}


def test_resolution_change_during_run_publishes_nothing(tmp_path, monkeypatch, capsys):
    data = tmp_path / "data"
    write_data(data, episode(9))
    original = B.evaluate_backtest

    def reopen_mid_run(*args, **kwargs):
        board = original(*args, **kwargs)
        append_record(data / "resolutions.jsonl", {"type": "resolution_event", "question_id": 9,
                                                   "resolution_status": "unresolved", "observed_at_utc": T2})
        return board

    monkeypatch.setattr(B, "evaluate_backtest", reopen_mid_run)
    monkeypatch.setattr(B, "REPORT_DIR", tmp_path / "reports" / "backtest")
    with pytest.raises(SystemExit, match="changed during the backtest"):
        B.main(["--data-dir", str(data), "--as-of", T1, "--report"])
    assert capsys.readouterr().out == ""
    assert not (tmp_path / "reports").exists()


def test_taint_is_counted_even_when_duplicate_id_is_the_primary_reason(tmp_path):
    part = episode(11)
    att = part["forecasts"][0]
    part["forecasts"].append(dict(att))
    part["audits"] = [{"attempt_id": att["attempt_id"], "audit_flags": ["leak_confirmed"], "audited_at": T1}]
    write_data(tmp_path, part)
    board = run(tmp_path)
    assert board["excluded_counts"] == {"duplicate_record_id": 1}
    assert board["tainted_input_excluded_count"] == 1


def test_cli_refuses_to_run_while_resolution_writer_holds_its_lock(tmp_path, monkeypatch, capsys):
    import forecast
    data = tmp_path / "data"
    write_data(data, episode(12))
    monkeypatch.setattr(B, "REPORT_DIR", tmp_path / "reports" / "backtest")
    with forecast.Lock(data / "resolve.lock"):
        with pytest.raises(SystemExit, match="resolve.lock is held"):
            B.main(["--data-dir", str(data), "--as-of", T1, "--report"])
    assert capsys.readouterr().out == ""
    assert not (tmp_path / "reports").exists()


def test_resolution_writer_is_locked_out_until_output_is_flushed(tmp_path, monkeypatch, capsys):
    import forecast
    data = tmp_path / "data"
    write_data(data, episode(13))
    monkeypatch.setattr(B, "REPORT_DIR", tmp_path / "reports" / "backtest")
    blocked = []
    original_write = score.write_report_exclusive
    original_dumps = B.json.dumps

    def writer_blocked():
        try:
            with forecast.Lock(data / "resolve.lock"):
                return False
        except forecast.PreflightError:
            return True

    def write_and_probe(*args, **kwargs):
        blocked.append(writer_blocked())
        return original_write(*args, **kwargs)

    def dumps_and_probe(*args, **kwargs):
        blocked.append(writer_blocked())
        return original_dumps(*args, **kwargs)

    monkeypatch.setattr(score, "write_report_exclusive", write_and_probe)
    monkeypatch.setattr(B.json, "dumps", dumps_and_probe)
    assert B.main(["--data-dir", str(data), "--as-of", T1, "--report"]) == 0
    assert len(blocked) >= 2 and all(blocked)
    assert not writer_blocked()
    capsys.readouterr()


def test_data_directory_appearing_mid_run_publishes_nothing(tmp_path, monkeypatch, capsys):
    data = tmp_path / "late-data"
    original = B.evaluate_backtest

    def appear_then_evaluate(*args, **kwargs):
        write_data(data, episode(14))
        return original(*args, **kwargs)

    monkeypatch.setattr(B, "evaluate_backtest", appear_then_evaluate)
    monkeypatch.setattr(B, "REPORT_DIR", tmp_path / "reports" / "backtest")
    # Either guard may fire first (the resolutions fingerprint or the directory check); both publish nothing.
    with pytest.raises(SystemExit, match="nothing was published"):
        B.main(["--data-dir", str(data), "--as-of", T1, "--report"])
    assert capsys.readouterr().out == ""
    assert not (tmp_path / "reports").exists()


def test_stdout_is_written_unbuffered_to_the_descriptor(monkeypatch):
    import os

    read_end, write_end = os.pipe()

    class FdOnly:
        def fileno(self):
            return write_end

        def flush(self):
            pass

        def write(self, text):  # must not be used when a descriptor exists
            raise AssertionError("buffered write used")

    monkeypatch.setattr(B.sys, "stdout", FdOnly())
    B._publish_stdout("\u00fcn\u00efcode payload\n")
    os.close(write_end)
    with os.fdopen(read_end, "rb") as stream:
        assert stream.read().decode("utf-8") == "\u00fcn\u00efcode payload\n"


def test_missing_data_directory_is_never_read_even_if_ledgers_come_and_go(tmp_path, monkeypatch, capsys):
    import shutil

    data = tmp_path / "transient-data"
    original = B.evaluate_backtest

    def appear_read_and_vanish(*args, **kwargs):
        write_data(data, episode(15))
        board = original(*args, **kwargs)
        shutil.rmtree(data)
        return board

    monkeypatch.setattr(B, "evaluate_backtest", appear_read_and_vanish)
    monkeypatch.setattr(B, "REPORT_DIR", tmp_path / "reports" / "backtest")
    assert B.main(["--data-dir", str(data), "--as-of", T1]) == 0
    board = json.loads(capsys.readouterr().out)
    assert board["included_count"] == 0 and board["questions"] == []
