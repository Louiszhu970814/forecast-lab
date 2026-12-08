"""Offline D159 binary backtest and D163 paired evaluation of submitted agg_v2 vs its shadow."""
from __future__ import annotations

import argparse
import json
import math
import os
import select
import sys
import tempfile
from collections import Counter
from contextlib import ExitStack, contextmanager
from pathlib import Path

import aggregate
import score
from flab.ledger import read_complete
from forecast import Lock, PreflightError
from flab.timeutil import utc_now

VERSION = "agg_backtest_v1"
RULES = ("R0", "R1", "R2", "R3")
COMPARISON_TOLERANCE = 1e-12
STAGES = ("tier1", "tier2", "deadline_fallback")
REPORT_DIR = score.DEFAULT_REPORTS_DIR / "backtest"
SCOPE_NOTE = ("Each rule uses the same submitted inputs. For agg_v1 segments R0 was deployed; "
              "for agg_v2 segments R2 was deployed and R0 is the recorded shadow. "
              "D163 keeps escalation decisions on the legacy calculation. "
              "These paired differences do not estimate a season-wide effect.")


def rule_probabilities(probabilities: list[float]) -> dict[str, float]:
    """Evaluate D159 §2.2 on one to three validated, unclipped line probabilities."""
    if not 1 <= len(probabilities) <= 3 or not all(
        aggregate.probability(p) and 0.001 <= p <= 0.999 for p in probabilities
    ):
        raise ValueError("expected one to three binary probabilities in [0.001, 0.999]")

    def clip(p):
        return min(0.98, max(0.02, p))

    deployed_rules = aggregate.binary_rule_probabilities(probabilities)
    return {"R0": deployed_rules["agg_v1"],
            "R1": aggregate.binary_rule_probabilities([clip(p) for p in probabilities])["agg_v1"],
            "R2": deployed_rules["agg_v2"],
            "R3": clip(math.fsum(probabilities) / len(probabilities))}


def _currently_resolved(data_dir):
    """Determine disclosure eligibility from the full ledger, even for historical reports."""
    latest, undatable = {}, set()
    for row in read_complete(data_dir / "resolutions.jsonl"):
        qid = row.get("question_id")
        if row.get("type") != "resolution_event" or type(qid) is not int:
            continue
        observed = score._parse_iso_safe(row.get("observed_at_utc"))
        if observed is None:
            # Fail closed: an event that cannot be ordered might supersede the resolution.
            undatable.add(qid)
            continue
        # The later append wins when observation times are equal.
        if qid not in latest or observed >= latest[qid][0]:
            latest[qid] = (observed, row.get("resolution_status"))
    return {qid for qid, (_, status) in latest.items() if status == "resolved" and qid not in undatable}


def _fingerprint(path):
    """Size and mtime of a ledger, used to refuse publishing if resolutions change mid-run."""
    try:
        stat = path.stat()
    except FileNotFoundError:
        return None
    return stat.st_size, stat.st_mtime_ns


def _ledger_index(path, id_field):
    """Index the whole ledger. None marks an ambiguous ID, including across cutoffs."""
    records = {}
    for row in read_complete(path):
        key = row.get(id_field)
        if isinstance(key, str):
            records[key] = None if key in records else row
    return records


def _evaluate_question(question, aggregates, attempts):
    qid = question["question_id"]
    sid = question["snapshot_id"]
    agg_id = question["submitted_aggregate_id"]
    if not isinstance(agg_id, str):
        # score.py cannot bind a non-string reference to a submitted aggregate.
        return None, "missing_submitted_aggregate"
    agg = aggregates.get(agg_id)
    if agg_id in aggregates and agg is None:
        return None, "duplicate_record_id"
    ids = score._extract_aggregate_input_ids(agg) if agg else None
    if ids and any(aid in attempts and attempts[aid] is None for aid in ids):
        return None, "duplicate_record_id"

    # evaluate_scoreboard includes resolved rows even when final scoring failed. It sets
    # scores.final_aggregate only after validating provenance and scoring the frozen payload.
    # Only a final_aggregate error matters here; comparator series may legitimately be absent.
    errors = question["scoring_errors"]
    outcome = question["canonical_outcome"]
    if question["scores"]["final_aggregate"] is None or "final_aggregate" in errors:
        # Error details can contain identifiers and ledger values. Publish the reason code only.
        reason = errors.get("final_aggregate", "unscored_final_aggregate").partition(":")[0]
        if reason == "ValueError" and (type(outcome) is not int or outcome not in (0, 1)):
            reason = "invalid_binary_outcome"
        return None, reason
    if agg is None:
        return None, "missing_submitted_aggregate"
    if (agg.get("type", "aggregate") != "aggregate" or agg.get("question_id") != qid
            or agg.get("question_snapshot_id") != sid):
        return None, "invalid_or_unready_submitted_aggregate"
    version = agg.get("aggregation_version")
    if version not in ("agg_v1", "agg_v2"):
        return None, "unsupported_aggregation_version"
    if not ids or len(ids) > 3:
        return None, "missing_or_inconsistent_aggregate_input_provenance"
    players, tiers, probs = set(), [], []
    for aid in ids:
        row = attempts.get(aid)
        if row is None:
            return None, "missing_input_attempt"
        if row.get("question_id") != qid or row.get("question_snapshot_id") != sid:
            return None, "mismatched_attempt_snapshot"
        player, tier = row.get("player"), row.get("tier")
        if player not in score.PLAYERS or player in players or type(tier) is not int or tier not in (1, 2):
            return None, "invalid_input_line"
        if row.get("validation_status") != "valid":
            return None, "invalid_input_attempt"
        # forecast.run_attempt stores the validated outcome.probability here. aggregate.combine
        # reads this exact field; aggregate.inputs records only attempt_id, player and tier.
        p = row.get("probability")
        if (row.get("question_type", "binary") != "binary" or not aggregate.probability(p)
                or not 0.001 <= p <= 0.999 or row.get("option_probabilities") is not None):
            return None, "invalid_binary_probability"
        probs.append(p)
        players.add(player)
        tiers.append(tier)

    values = rule_probabilities(probs)
    if version == "agg_v1":
        if abs(values["R0"] - agg["probability"]) > 1e-9 + COMPARISON_TOLERANCE:
            return None, "r0_probability_mismatch"
    else:
        if abs(values["R2"] - agg["probability"]) > 1e-9 + COMPARISON_TOLERANCE:
            return None, "r2_probability_mismatch"
        shadow = agg.get("shadow_aggregates")
        if not isinstance(shadow, dict) or not aggregate.probability(shadow.get("agg_v1")) \
                or not 0.02 <= shadow["agg_v1"] <= 0.98:
            return None, "missing_or_invalid_agg_v1_shadow"
        if abs(values["R0"] - shadow["agg_v1"]) > 1e-9 + COMPARISON_TOLERANCE:
            return None, "agg_v1_shadow_mismatch"
        # Score the actual submitted probability (already bound to the frozen payload by score.py)
        # and the recorded shadow, not a newly simulated pair.
        values["R2"], values["R0"] = agg["probability"], shadow["agg_v1"]
    stage = "tier2" if 2 in tiers else "tier1"
    if agg.get("fallback_version") == aggregate.FALLBACK_VERSION:
        stage = "deadline_fallback"
    scores = {rule: score.score_binary(p, outcome) for rule, p in values.items()}
    return {"question_id": qid, "submitted_aggregate_id": agg_id, "config_segment": question["config_segment"],
            "aggregation_version": version,
            "event_cluster_id": question["event_cluster_id"], "outcome": outcome,
            "input_count": len(probs), "stage": stage,
            "probabilities": values, "log_scores": {k: v["log_score"] for k, v in scores.items()},
            "brier_scores": {k: v["brier_score"] for k, v in scores.items()}}, None


def _mean(values):
    return math.fsum(values) / len(values) if values else None


def _deltas(rows, rule):
    return [r["log_scores"][rule] - r["log_scores"]["R0"] for r in rows]


def _group(rows):
    return {"count": len(rows), "mean_log_score_delta": {k: _mean(_deltas(rows, k)) for k in RULES[1:]}}


def _summarize(rows, n_boot):
    clusters = [row["event_cluster_id"] for row in rows]
    q_draws, c_draws = score._build_synchronized_draws(len(rows), clusters, n_boot=n_boot, seed_prefix=VERSION)
    cluster_count = len(set(clusters))

    def metric(values):
        indexed = dict(enumerate(values))
        return {"mean": _mean(values),
                "ci95_question": score._ci_from_synchronized_draws(indexed, q_draws, distinct_units=len(rows)),
                "ci95_cluster": score._ci_from_synchronized_draws(indexed, c_draws, distinct_units=cluster_count)}

    difference_threshold = 0.005 + COMPARISON_TOLERANCE
    summaries, paired = {}, {}
    for rule in RULES:
        summaries[rule] = {"count": len(rows), "log_score": metric([r["log_scores"][rule] for r in rows]),
                           "brier_score": metric([r["brier_scores"][rule] for r in rows])}
        if rule != "R0":
            deltas = _deltas(rows, rule)
            paired[rule] = {"count": len(rows), "log_score_delta": metric(deltas),
                            "spot_peer_score_delta": metric([100 * d for d in deltas]),
                            "probability_difference_over_0.005": sum(
                                abs(r["probabilities"][rule] - r["probabilities"]["R0"]) > difference_threshold
                                for r in rows)}
    any_difference = sum(max(p.values()) - min(p.values()) > difference_threshold
                         for p in (r["probabilities"] for r in rows))
    return {"included_count": len(rows), "conclusion_discipline": score.conclusion_discipline(len(rows)),
            "rules": summaries, "paired_vs_R0": paired, "any_probability_difference_over_0.005": any_difference,
            "by_input_count": {str(n): _group([r for r in rows if r["input_count"] == n]) for n in (1, 2, 3)},
            "by_stage": {s: _group([r for r in rows if r["stage"] == s]) for s in STAGES}}


def evaluate_backtest(data_dir: Path = score.DEFAULT_DATA_DIR, *, as_of=None, analysis_at=None,
                      n_boot: int = score.BOOTSTRAP_ITERATIONS) -> dict:
    if type(n_boot) is not int or n_boot < 1:
        raise ValueError("n_boot must be an integer >= 1")
    cutoff = score._coerce_now(as_of)
    analysis = cutoff if analysis_at is None else score._coerce_now(analysis_at)
    if analysis < cutoff:
        raise ValueError("analysis_at cannot be earlier than as_of")
    data_dir = Path(data_dir)
    try:
        scoreboard = score.evaluate_scoreboard(data_dir, as_of=cutoff, analysis_at=analysis, n_boot=1)
        aggregates = _ledger_index(data_dir / "aggregates.jsonl", "record_id")
        attempts = _ledger_index(data_dir / "forecasts.jsonl", "attempt_id")
        resolved = _currently_resolved(data_dir)
    except Exception as exc:
        # This boundary reads mixed ledgers. Reader and scorer exceptions can quote an open
        # question, so expose only the exception class and suppress the original traceback.
        raise ValueError(f"Unable to evaluate backtest ledgers ({type(exc).__name__})") from None

    # These counts cover questions absent from scoreboard.questions. For the remaining
    # questions count one reason each. The scorer's submission rejection counts can overlap
    # (e.g. missing_submitted_snapshot), so report them separately from this total.
    excluded = Counter({key: n for key, n in scoreboard["excluded_counts"].items() if n})
    # Same rule as score.py: missing config provenance is unsegmentable and never pooled (PLAN §4.3).
    unsegmentable_ids = set((scoreboard.get("overall") or {}).get("unsegmentable_question_ids") or ())
    rows, unsegmentable, tainted = [], [], 0
    grouped = {}
    for question in scoreboard["questions"]:
        if question["question_id"] not in resolved:
            excluded["not_resolved_in_latest_state"] += 1
            continue
        if question["question_type"] != "binary":
            excluded["non_binary"] += 1
            continue
        # Count taint independently of the primary exclusion reason (e.g. duplicate_record_id).
        tainted += question["scoring_errors"].get("final_aggregate") == "tainted_submitted_aggregate"
        row, reason = _evaluate_question(question, aggregates, attempts)
        if reason:
            excluded[reason] += 1
        else:
            rows.append(row)
            if "unknown" in str(row["config_segment"]).split("|") or row["question_id"] in unsegmentable_ids:
                unsegmentable.append(row)
            else:
                grouped.setdefault(row["config_segment"], []).append(row)

    segments = {key: _summarize(group, n_boot) for key, group in sorted(grouped.items())}
    if len(segments) == 1 and not unsegmentable:
        overall = next(iter(segments.values()))
    elif not segments and not unsegmentable:
        overall = _summarize([], n_boot)
    else:
        # Metrics exist only inside a known config segment; never pool across segments.
        overall = {"conclusion_discipline": {"tier": "pooled_descriptive_only"}}
    return {"version": VERSION, "as_of_utc": scoreboard["as_of_utc"],
            "analysis_cutoff_utc": scoreboard["analysis_cutoff_utc"], "bootstrap_iterations": n_boot,
            "included_count": len(rows), "excluded_counts": dict(excluded),
            "score_rejected_submission_counts": scoreboard["rejected_submission_counts"],
            "tainted_input_excluded_count": tainted, "unsegmentable_count": len(unsegmentable),
            "scope": SCOPE_NOTE, **overall, "by_config_segment": segments, "questions": rows}


def _metric_tables(segment):
    def number(x):
        return "—" if x is None else f"{x:.6f}"

    def interval(ci):
        return "—" if ci is None else f"[{number(ci[0])}, {number(ci[1])}]"

    lines = ["| Rule | Metric | Questions | Mean | Question 95% CI | Cluster 95% CI |",
             "|---|---|---:|---:|---|---|"]
    for key, metrics in segment["rules"].items():
        for name in ("log_score", "brier_score"):
            m = metrics[name]
            lines.append(f"| {key} | {name} | {metrics['count']} | {number(m['mean'])} | "
                         f"{interval(m['ci95_question'])} | {interval(m['ci95_cluster'])} |")
    lines.extend(["", "### Paired differences from R0", "",
                  "| Rule | Metric | Pairs | Mean difference | Question 95% CI | Cluster 95% CI | P differs > 0.005 |",
                  "|---|---|---:|---:|---|---|---:|"])
    for key, pair in segment["paired_vs_R0"].items():
        for name in ("log_score_delta", "spot_peer_score_delta"):
            m = pair[name]
            lines.append(f"| {key} | {name} | {pair['count']} | {number(m['mean'])} | "
                         f"{interval(m['ci95_question'])} | {interval(m['ci95_cluster'])} | "
                         f"{pair['probability_difference_over_0.005']} |")
    lines.extend(["", f"Questions with any two rules differing by more than 0.005 in probability: "
                  f"{segment['any_probability_difference_over_0.005']}.", "", "### Mean log score differences from R0",
                  "", "| Group | Questions | R1 | R2 | R3 |", "|---|---:|---:|---:|---:|"])
    for group_key in ("by_input_count", "by_stage"):
        for key, group in segment[group_key].items():
            cells = " | ".join(number(group["mean_log_score_delta"][k]) for k in RULES[1:])
            lines.append(f"| {key} | {group['count']} | {cells} |")
    return lines


def render_markdown(board):
    lines = [f"# Binary aggregation backtest ({VERSION})", "",
             f"As of {board['as_of_utc']}. Retrospective audit cutoff {board['analysis_cutoff_utc']}.",
             f"Included questions: {board['included_count']}. Conclusion: {board['conclusion_discipline']['tier']}.",
             f"Synchronized bootstrap draws: {board['bootstrap_iterations']}.",
             f"Unsegmentable questions (missing config provenance; no metrics): {board['unsegmentable_count']}.",
             "", board["scope"], ""]
    for key, segment in board["by_config_segment"].items():
        lines.extend([f"## Config segment `{key}`", "",
                      f"Included questions: {segment['included_count']}. "
                      f"Conclusion: {segment['conclusion_discipline']['tier']}.", ""])
        lines.extend(_metric_tables(segment))
        lines.append("")
    lines.extend(["", "## Excluded questions", "",
                  f"Questions excluded for tainted inputs: {board['tainted_input_excluded_count']}.", "",
                  "| Reason | Questions |", "|---|---:|"])
    for k, n in sorted(board["excluded_counts"].items()):
        lines.append(f"| {k} | {n} |")
    return "\n".join(lines) + "\n"


@contextmanager
def _resolution_writer_excluded(data_dir, existed):
    """Hold resolve.py's lock so no resolution event can be appended until output is published."""
    if not existed:
        # No ledgers means nothing can be disclosed; do not create the data directory for a lock.
        # main() refuses to publish if the directory appears during the run.
        yield
        return
    lock = Lock(Path(data_dir) / "resolve.lock")
    try:
        lock.__enter__()
    except PreflightError:
        raise SystemExit("resolve.lock is held (resolve.py is running); rerun the backtest after it finishes") from None
    try:
        yield
    finally:
        lock.__exit__(None, None, None)


def _publish_stdout(text):
    """Write all output while the lock is held, leaving nothing buffered to be flushed after unlock."""
    try:
        fd = sys.stdout.fileno()
    except (AttributeError, OSError, ValueError):
        # In-process capture (e.g. tests) has no file descriptor.
        sys.stdout.write(text)
        sys.stdout.flush()
        return
    sys.stdout.flush()
    view = memoryview(text.encode("utf-8"))
    while view:
        try:
            view = view[os.write(fd, view):]
        except BlockingIOError:
            select.select([], [fd], [])


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, default=score.DEFAULT_DATA_DIR)
    parser.add_argument("--as-of")
    parser.add_argument("--analysis-at")
    parser.add_argument("--report", action="store_true")
    parser.add_argument("--n-boot", type=int, default=score.BOOTSTRAP_ITERATIONS)
    args = parser.parse_args(argv)
    data_dir = Path(args.data_dir)
    existed = data_dir.is_dir()
    resolutions_path = data_dir / "resolutions.jsonl"
    # resolve.py is the only resolution writer and holds resolve.lock while appending. Holding it from
    # the first read until stdout is written means no reopen event can land between check and publish.
    with ExitStack() as stack:
        stack.enter_context(_resolution_writer_excluded(data_dir, existed))
        # Without a data directory at start there is no lock to hold, so never read that path at all:
        # evaluate an empty private directory and disclose nothing, even if ledgers appear mid-run.
        source = data_dir if existed else Path(stack.enter_context(tempfile.TemporaryDirectory()))
        before = _fingerprint(resolutions_path)
        board = evaluate_backtest(source, as_of=args.as_of, analysis_at=args.analysis_at, n_boot=args.n_boot)
        markdown = render_markdown(board) if args.report else None
        if _fingerprint(resolutions_path) != before:
            # Defence in depth against writers that bypass the lock; publish nothing.
            raise SystemExit("resolutions.jsonl changed during the backtest; nothing was published, rerun it")
        if not existed and data_dir.exists():
            # Ledgers appeared while no lock was held; publish nothing.
            raise SystemExit("data directory appeared during the backtest; nothing was published, rerun it")
        if args.report:
            stamp = utc_now().strftime("%Y%m%dT%H%M%S%fZ")
            dest = REPORT_DIR / f"agg_backtest_{stamp}.md"
            board["report_path"] = str(score.write_report_exclusive(dest, board, markdown, data_dir=args.data_dir))
        _publish_stdout(json.dumps(board, indent=2, ensure_ascii=False, allow_nan=False) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
