"""Offline aggregation for PLAN §3.3, §3.4, §4.2 and §5.5 (M2-W1).

Input attempts must be in append order, with their dependency records present. This module never
calls a model, reads project data, submits predictions, or starts tier 2. Later audit flags are
additive: excluding a previously selected answer never selects a later answer from the same tier.
"""

from __future__ import annotations

import math
from datetime import datetime
from pathlib import Path
from statistics import median
from typing import Any, Iterable

from flab.config import PLAYERS, load_agg_config, validate_agg_config
from flab.ids import hash_obj, new_id
from flab.jsonl import append_record
from flab.timeutil import to_iso, utc_now
import numeric as N
import market_round as MR

IMPLEMENTATION_VERSION = "aggregate_pipeline_v2"
BINARY_IMPLEMENTATION_VERSION = "aggregate_pipeline_v3"
BINARY_VERSION = "agg_v2"
LEGACY_VERSION = "agg_v1"
BINARY_CLIP = (0.02, 0.98)
EXCLUDED = frozenset({"leak_confirmed", "model_mismatch", "tool_scope_violation",
                      "missing_dependency", "invalid_dependency"})


def probability(value: Any, *, endpoints: bool = False) -> bool:
    if isinstance(value, bool) or not isinstance(value, (float, int)):
        return False
    return 0 <= value <= 1 if endpoints else 0 < value < 1


def logit(p: float) -> float:
    return math.log(p) - math.log1p(-p)


def binary_log_odds_mean(probabilities: list[float]) -> float:
    """Unclipped agg_v1; shared by D159 replay and D163 live aggregation."""
    z = math.fsum(logit(p) for p in probabilities) / len(probabilities)
    return 1 / (1 + math.exp(-z)) if z >= 0 else math.exp(z) / (1 + math.exp(z))


def _binary_raw_probabilities(probabilities: list[float]) -> dict[str, float]:
    if not 1 <= len(probabilities) <= len(PLAYERS) or not all(probability(p) for p in probabilities):
        raise ValueError("expected one to three valid binary line probabilities")
    baseline = binary_log_odds_mean(probabilities)
    return {LEGACY_VERSION: baseline,
            BINARY_VERSION: median(probabilities) if len(probabilities) == 3 else baseline}


def _clip_binary(p: float) -> float:
    lo, hi = BINARY_CLIP
    return max(lo, min(hi, p))


def binary_rule_probabilities(probabilities: list[float]) -> dict[str, float]:
    """D159 R0/R2 respectively, clipped after aggregation."""
    return {version: _clip_binary(p) for version, p in _binary_raw_probabilities(probabilities).items()}


def config_for_version(version: str) -> dict[str, Any]:
    """Approved immutable algorithm settings for historical comment rebuilds."""
    if version == N.AGG_VERSION:
        version = LEGACY_VERSION
    method = {LEGACY_VERSION: "log_odds_mean", BINARY_VERSION: "median_if_three_else_log_odds_mean"}.get(version)
    if method is None:
        raise ValueError("unsupported aggregation version")
    return {"version": version, "binary": {"method": method, "extremizing_factor": 1.0,
            "clip": list(BINARY_CLIP)}, "multiple_choice": {"method": "geometric_mean", "smoothing_epsilon": 0.02},
            "weights": dict.fromkeys(PLAYERS, 1.0)}


def aggregation_version(snapshot: dict[str, Any], config: dict[str, Any]) -> str:
    if snapshot["question_type"] in N.TYPES:
        return N.AGG_VERSION
    return config["version"] if snapshot["question_type"] == "binary" else LEGACY_VERSION


def has_binary_shadow(record: dict[str, Any]) -> bool:
    shadow = record.get("shadow_aggregates")
    return isinstance(shadow, dict) and probability(shadow.get(LEGACY_VERSION))


def migration_audit_blocked(record: dict[str, Any], aggregates: list[dict[str, Any]],
                            events: Iterable[dict[str, Any]]) -> bool:
    """Reject exclusions on the legacy source or its former offer, not salvageable attempt flags.

    Aggregate-target audits are intentionally absent from the normal attempt projection.
    A migration must therefore not launder a direct exclusion on the old final/offer.
    """
    source_id = record.get("supersedes_aggregation_id")
    if source_id is None:
        if record.get("aggregation_version") != LEGACY_VERSION:
            return False
        source_id = record.get("record_id")
    lineage = [a for a in aggregates if a.get("record_id") == source_id or (
        a.get("aggregation_version") == LEGACY_VERSION and a.get("submission_eligible") is True
        and a.get("question_id") == record.get("question_id")
        and a.get("question_snapshot_id") == record.get("question_snapshot_id")
        and (a.get("source_aggregate_id") == source_id or a.get("input_attempt_ids") == record.get("input_attempt_ids")))]
    if not any(a.get("record_id") == source_id for a in lineage):
        return True  # Incomplete migration provenance.
    for old in lineage:
        # D149 legitimately retains non-leak flags from held-back input attempts.
        direct_exclusions = {"leak_confirmed"} if old.get("fallback") == "salvaged_inputs" else EXCLUDED
        if set(old.get("audit_flags") or ()) & direct_exclusions:
            return True
    ids = {a["record_id"] for a in lineage}
    return any(isinstance(event.get("target"), dict) and event["target"].get("kind") == "aggregate"
               and event["target"].get("id") in ids and set(event.get("audit_flags") or ()) & EXCLUDED
               for event in events)


def _aggregation_provenance(snapshot: dict[str, Any], config: dict[str, Any]) -> dict[str, Any]:
    version = aggregation_version(snapshot, config)
    return {"aggregation_version": version,
            "implementation_version": BINARY_IMPLEMENTATION_VERSION if version == BINARY_VERSION else IMPLEMENTATION_VERSION,
            "aggregation_config_sha256": hash_obj(config)}


def _check_config(config: dict[str, Any]) -> None:
    # Only the approved algorithm is implemented. A different rule needs its own version.
    try:
        validate_agg_config(config)
        expected = config_for_version(config["version"])
        if all(config.get(k) == v for k, v in expected.items()):
            return
    except ValueError:
        pass
    raise ValueError("unsupported aggregation settings: implement and version changes first")


def _options(snapshot: dict[str, Any]) -> list[str]:
    qtype = snapshot.get("question_type")
    if qtype in N.TYPES:
        N.scaling(snapshot)
        return []
    if qtype == "binary":
        return []
    opts = snapshot.get("options")
    if qtype != "multiple_choice" or not isinstance(opts, list) or len(opts) < 2 \
            or not all(isinstance(o, str) and o for o in opts) or len(set(opts)) != len(opts):
        raise ValueError("expected binary or multiple_choice with distinct nonempty option labels")
    return opts


def input_error(rec: dict[str, Any], snapshot: dict[str, Any]) -> str | None:
    """Defence against incompatible snapshots and malformed records despite a stored valid label."""
    if not MR.matches(rec, snapshot):
        return "mismatched_round"
    for key in ("question_id", "post_id", "tournament_id", "question_type"):
        if key not in rec or rec[key] != snapshot.get(key):
            return f"mismatched_{key}"
    if not snapshot.get("snapshot_id") or rec.get("question_snapshot_id") != snapshot["snapshot_id"]:
        return "mismatched_snapshot"
    if rec.get("tier") == 2 and not rec.get("input_attempt_ids"):
        return "missing_tier2_inputs"
    opts = _options(snapshot)
    if snapshot["question_type"] in N.TYPES:
        try:
            cdf = N.validate_cdf(rec.get("continuous_cdf"), snapshot)
            if rec.get("probability") is not None or rec.get("option_probabilities") is not None:
                return "invalid_numeric_probability_fields"
            if rec.get("cdf_version") != N.CDF_VERSION or rec.get("cdf_sha256") != hash_obj(cdf):
                return "invalid_cdf_provenance"
            if rec.get("type") == "forecast_attempt":
                if N.to_cdf(rec.get("percentiles"), snapshot) != cdf:
                    return "inconsistent_numeric_cdf"
        except ValueError:
            return "invalid_continuous_cdf"
        return None
    if not opts:
        return None if probability(rec.get("probability")) and rec.get("option_probabilities") is None else "invalid_probability"
    ops = rec.get("option_probabilities")
    if rec.get("probability") is not None or not isinstance(ops, dict) or set(ops) != set(opts) \
            or not all(probability(v) for v in ops.values()) or abs(math.fsum(ops.values()) - 1) > 1e-9:
        return "invalid_option_probabilities"
    raw = rec.get("option_probabilities_raw")
    if raw is not None:
        if not isinstance(raw, dict) or set(raw) != set(opts) or not all(probability(v) for v in raw.values()) \
                or abs(math.fsum(raw.values()) - 1) > 0.01:
            return "invalid_raw_option_probabilities"
        total = math.fsum(raw.values())
        if any(abs(raw[o] / total - ops[o]) > 1e-9 for o in opts):
            return "inconsistent_raw_option_probabilities"
    return None


def _audit_attempt_id(event: dict[str, Any]) -> str | None:
    """Legacy raw attempt audits and graph projections are supported; child audits need the graph."""
    target = event.get("target")
    if target is None:
        return event.get("attempt_id")
    if not isinstance(target, dict) or target.get("kind") != "attempt":
        raise ValueError("non-attempt audit targets require ImpactGraph.attempt_audit_view")
    aid = target.get("id")
    if event.get("attempt_id") is not None and event["attempt_id"] != aid:
        raise ValueError("conflicting audit target and attempt_id")
    return aid


def effective_flags(attempts: list[dict[str, Any]], audit_events: Iterable[dict[str, Any]] = ()) -> dict[str, set[str]]:
    """Additive flags over prev_attempt_id and input_attempt_ids, including later audit events.

    This is the in-memory dependency calculation only; appending retrospective impact records for
    previously produced aggregates/submissions belongs to the M2 audit ledger task.
    """
    by_id: dict[str, dict[str, Any]] = {}
    flags: dict[str, set[str]] = {}
    for r in attempts:
        aid = r.get("attempt_id")
        if not isinstance(aid, str) or not aid or aid in by_id:
            raise ValueError("attempt IDs must be present and unique")
        by_id[aid] = r
        flags[aid] = set(r.get("audit_flags") or [])
        if r.get("model_check") == "mismatch" or r.get("inherited_model_mismatch"):
            flags[aid].add("model_mismatch")
        if r.get("tool_violations") or r.get("error_type") == "tool_scope_violation":
            flags[aid].add("tool_scope_violation")
    for event in audit_events:
        aid = _audit_attempt_id(event)
        if aid not in by_id:
            raise ValueError(f"audit event references an unknown attempt: {aid!r}")
        for field in ("question_id", "question_snapshot_id"):
            if event.get(field) is not None and event[field] != by_id[aid].get(field):
                raise ValueError(f"audit {field} differs from its attempt")
        flags[aid].update(event.get("audit_flags") or [])
    done, visiting = set(), set()

    def visit(aid: str) -> set[str]:
        if aid in visiting:
            raise ValueError("cycle in attempt dependencies")
        if aid in done:
            return flags[aid]
        visiting.add(aid)
        rec = by_id[aid]
        inputs = rec.get("input_attempt_ids") or []
        if not isinstance(inputs, list) or not all(isinstance(a, str) for a in inputs):
            raise ValueError("input_attempt_ids must be a list of strings")
        parents = [*inputs, *([rec["prev_attempt_id"]] if rec.get("prev_attempt_id") else [])]
        for parent_id in parents:
            parent = by_id.get(parent_id)
            if parent is None:
                flags[aid].add("missing_dependency")
                continue
            if (parent.get("question_id") != rec.get("question_id")
                    or parent.get("question_snapshot_id") != rec.get("question_snapshot_id")
                    or MR.identity(parent) != MR.identity(rec)):
                flags[aid].add("invalid_dependency")
            if parent_id in inputs and parent.get("validation_status") != "valid":
                flags[aid].add("invalid_dependency")
            flags[aid].update(visit(parent_id))
        visiting.remove(aid)
        done.add(aid)
        return flags[aid]

    for aid in by_id:
        visit(aid)
    return flags


def select_inputs(snapshot: dict[str, Any], attempts: list[dict[str, Any]], *, stage: str,
                  audit_events: Iterable[dict[str, Any]] = ()) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """First valid per player/tier; final uses eligible tier 2, otherwise eligible tier 1.

    A first valid answer later rejected for contamination or a revised snapshot does not free up
    its slot for another answer. Continuous queues explicitly set forecast_scope=snapshot after
    a revision decision. The caller must still pass the full history for dependency/audit propagation.
    """
    if stage not in ("tier1", "final"):
        raise ValueError("stage must be tier1 or final")
    MR.fields(snapshot)
    _options(snapshot)
    flags = effective_flags(attempts, audit_events)
    first: dict[tuple[str, int], dict[str, Any]] = {}
    for rec in attempts:
        if (rec.get("type") != "forecast_attempt" or rec.get("question_id") != snapshot["question_id"]
                or not MR.matches(rec, snapshot)):
            continue
        if ((snapshot.get("forecast_scope") == "snapshot" or MR.is_refresh(snapshot))
                and rec.get("question_snapshot_id") != snapshot["snapshot_id"]):
            continue
        if rec.get("player") not in PLAYERS or type(rec.get("tier")) is not int or rec["tier"] not in (1, 2):
            raise ValueError("unknown player or tier in question history")
        if rec.get("validation_status") == "valid":
            key = (rec["player"], rec["tier"])
            prev_first = first.get(key)
            if prev_first is None:
                first[key] = rec
            elif (snapshot.get("forecast_scope") == "snapshot"
                  and not _has_complete_explanation(prev_first)
                  and not ("leak_confirmed" in flags[prev_first["attempt_id"]])
                  and _has_complete_explanation(rec)
                  and not (flags[rec["attempt_id"]] & EXCLUDED)
                  and not input_error(rec, snapshot)):
                first[key] = rec
    selected, exclusions = [], []
    for player in PLAYERS:
        for tier in ((2, 1) if stage == "final" else (1,)):
            rec = first.get((player, tier))
            if rec is None:
                continue
            causes = sorted(flags[rec["attempt_id"]] & EXCLUDED)
            if error := input_error(rec, snapshot):
                causes.append(error)
            if (snapshot.get("forecast_scope") == "snapshot" or MR.is_refresh(snapshot)) and not _has_complete_explanation(rec):
                causes.append("missing_explanation")
            if causes:
                exclusions.append({"player": player, "tier": tier, "attempt_id": rec["attempt_id"], "reasons": causes})
                continue
            selected.append({**rec, "effective_audit_flags": sorted(flags[rec["attempt_id"]])})
            break
    return selected, exclusions


def combine(snapshot: dict[str, Any], selected: list[dict[str, Any]], config: dict[str, Any]) -> dict[str, Any]:
    """Versioned numerical aggregation; selection/audit happens before this function."""
    _check_config(config)
    opts = _options(snapshot)
    if not selected:
        if snapshot["question_type"] in N.TYPES:
            return {"probability": None, "option_probabilities": None, "continuous_cdf": None,
                    "cdf_version": N.CDF_VERSION, "cdf_sha256": None, "before_clipping_or_smoothing": None}
        if snapshot["question_type"] == "binary":
            return {"probability": None, "option_probabilities": None, "before_clipping_or_smoothing": None,
                    "shadow_aggregates": {LEGACY_VERSION: None}}
        return {"probability": None, "option_probabilities": None, "before_clipping_or_smoothing": None}
    players = [r.get("player") for r in selected]
    if len(set(players)) != len(players) or any(p not in PLAYERS for p in players):
        raise ValueError("aggregation requires at most one answer per known player")
    for rec in selected:
        if error := input_error(rec, snapshot):
            raise ValueError(error)
    if snapshot["question_type"] in N.TYPES:
        mean = [math.fsum(row["continuous_cdf"][i] for row in selected) / len(selected)
                for i in range(N.scaling(snapshot).n + 1)]
        cdf = N.project_cdf(mean, snapshot)
        return {"probability": None, "option_probabilities": None, "continuous_cdf": cdf,
                "cdf_version": N.CDF_VERSION, "cdf_sha256": hash_obj(cdf),
                "before_clipping_or_smoothing": mean}
    if not opts:
        probabilities = [r["probability"] for r in selected]
        raw = _binary_raw_probabilities(probabilities)
        return {"probability": _clip_binary(raw[config["version"]]), "option_probabilities": None,
                "before_clipping_or_smoothing": raw[config["version"]],
                "shadow_aggregates": {LEGACY_VERSION: _clip_binary(raw[LEGACY_VERSION])}}
    logs = {o: math.fsum(math.log(r["option_probabilities"][o]) for r in selected) / len(selected) for o in opts}
    pivot = max(logs.values())
    weights = {o: math.exp(logs[o] - pivot) for o in opts}
    total = math.fsum(weights.values())
    raw = {o: weights[o] / total for o in opts}
    epsilon = config["multiple_choice"]["smoothing_epsilon"]
    return {"probability": None, "option_probabilities": {o: (1 - epsilon) * raw[o] + epsilon / len(opts) for o in opts},
            "before_clipping_or_smoothing": raw}


def build_aggregate(snapshot: dict[str, Any], attempts: list[dict[str, Any]], *, stage: str = "tier1",
                    config: dict[str, Any] | None = None, audit_events: Iterable[dict[str, Any]] = (),
                    now: datetime | None = None) -> dict[str, Any]:
    config = load_agg_config() if config is None else config
    events = list(audit_events)
    selected, excluded = select_inputs(snapshot, attempts, stage=stage, audit_events=events)
    values = combine(snapshot, selected, config)
    by_id = {r["attempt_id"]: r for r in attempts}
    lineage = {r["attempt_id"] for r in [*selected, *excluded]}
    pending = list(lineage)
    while pending:
        r = by_id.get(pending.pop(), {})
        parents = [*(r.get("input_attempt_ids") or []), *([r["prev_attempt_id"]] if r.get("prev_attempt_id") else [])]
        for aid in parents:
            if aid not in lineage:
                lineage.add(aid)
                pending.append(aid)
    relevant_events = [e for e in events if _audit_attempt_id(e) in lineage]
    return {"type": "aggregate", "record_id": new_id("agg"), "created_at_utc": to_iso(now or utc_now()),
            "mode": "local", "stage": stage, **MR.fields(snapshot), **_aggregation_provenance(snapshot, config),
            "question_id": snapshot["question_id"], "post_id": snapshot.get("post_id"),
            "tournament_id": snapshot.get("tournament_id"), "question_snapshot_id": snapshot.get("snapshot_id"),
            "question_type": snapshot["question_type"], "options": _options(snapshot) or None,
            "status": "ready" if selected else "no_valid_inputs", **values,
            "input_attempt_ids": [r["attempt_id"] for r in selected],
            "inputs": [{"player": r["player"], "tier": r["tier"], "attempt_id": r["attempt_id"]} for r in selected],
            "missing_players": [p for p in PLAYERS if p not in {r["player"] for r in selected}],
            "excluded_inputs": excluded,
            "audit_flags": sorted({f for r in selected for f in r["effective_audit_flags"]}),
            "audit_event_ids": sorted({eid for e in relevant_events for eid in
                                       (e.get("source_audit_event_ids") or ([e["audit_event_id"]] if e.get("audit_event_id") else []))}),
            "audit_source_records": [dict(zip(("kind", "id"), ref)) for ref in sorted({(r["kind"], r["id"])
                                     for e in relevant_events for r in e.get("source_record_refs", [])})]}


FALLBACK_VERSION = "deadline_fallback_v1"


def _has_complete_explanation(rec: dict[str, Any]) -> bool:
    import comment as C
    if not C.plain(rec.get("reasoning_summary")):
        return False
    if rec.get("tier") == 2 and not C.plain(rec.get("change_reason")):
        return False
    return True


SALVAGEABLE_EXCLUSIONS = EXCLUDED - {"leak_confirmed"}


def salvage_inputs(snapshot: dict[str, Any], attempts: list[dict[str, Any]], *,
                   audit_events: Iterable[dict[str, Any]] = ()) -> list[dict[str, Any]]:
    """D149: complete model answers for this snapshot that were held back by a non-leak check.

    Same per-player rule as select_inputs (tier 2 preferred), requiring a valid
    schema forecast, non-empty explanation, and a non-leak exclusion reason from at least one
    model (never inventing a prior when zero models answered, and never adopting an answer
    with a confirmed platform leak).
    """
    if MR.is_refresh(snapshot):
        MR.fields(snapshot)
        return []
    _options(snapshot)
    try:
        flags = effective_flags(attempts, audit_events)
    except ValueError:
        return []  # fail closed on malformed dependency or audit records; never mask leak_confirmed
    first: dict[tuple[str, int], dict[str, Any]] = {}
    for rec in attempts:
        if (rec.get("type") != "forecast_attempt" or rec.get("question_id") != snapshot["question_id"]
                or not MR.matches(rec, snapshot)):
            continue
        if ((snapshot.get("forecast_scope") == "snapshot" or MR.is_refresh(snapshot))
                and rec.get("question_snapshot_id") != snapshot["snapshot_id"]):
            continue
        player, tier = rec.get("player"), rec.get("tier")
        if player not in PLAYERS or tier not in (1, 2):
            continue
        eff = sorted(flags.get(rec.get("attempt_id")) or ())
        if "leak_confirmed" in eff or "leak_confirmed" in (rec.get("audit_flags") or ()) \
                or "leak_confirmed" in (rec.get("own_audit_flags") or ()):
            continue
        if (rec.get("validation_status") == "valid" and not input_error(rec, snapshot)
                and _has_complete_explanation(rec) and (set(eff) & SALVAGEABLE_EXCLUSIONS)):
            first.setdefault((player, tier), {**rec, "effective_audit_flags": eff})
    salvaged = []
    for player in PLAYERS:
        for tier in (2, 1):
            rec = first.get((player, tier))
            if rec is not None:
                salvaged.append(rec)
                break
    return salvaged


def has_complete_answer(snapshot: dict[str, Any], attempts: list[dict[str, Any]], *,
                        audit_events: Iterable[dict[str, Any]] = ()) -> bool:
    """True when >=1 model has a complete answer (clean via select_inputs or held back via salvage_inputs)."""
    try:
        selected, _ = select_inputs(snapshot, attempts, stage="final", audit_events=audit_events)
    except ValueError:
        return False
    return bool(selected) or bool(salvage_inputs(snapshot, attempts, audit_events=audit_events))


def fallback_values(snapshot: dict[str, Any], attempts: list[dict[str, Any]], *,
                    audit_events: Iterable[dict[str, Any]] = (),
                    config: dict[str, Any] | None = None) -> tuple[str, list[dict[str, Any]], dict[str, Any]]:
    """(kind, inputs, values) for the deadline fallback; requires >=1 complete model answer."""
    config = load_agg_config() if config is None else config
    salvaged = salvage_inputs(snapshot, attempts, audit_events=audit_events)
    if salvaged:
        return "salvaged_inputs", salvaged, combine(snapshot, salvaged, config)
    return "no_valid_inputs", [], {}


def apply_fallback(record: dict[str, Any], snapshot: dict[str, Any], attempts: list[dict[str, Any]], *,
                   audit_events: Iterable[dict[str, Any]] = (), config: dict[str, Any] | None = None) -> dict[str, Any]:
    """D149: turn a final into ready only when >=1 model has a complete answer (with explanation)."""
    if record.get("status") == "ready" and record.get("fallback_version") is None:
        return record
    config = load_agg_config() if config is None else config
    kind, inputs, values = fallback_values(snapshot, attempts, audit_events=audit_events, config=config)
    if not inputs:
        if record.get("status") != "ready":
            return record
        empty = combine(snapshot, [], config)
        return {**record, **empty, **_aggregation_provenance(snapshot, config), "status": "no_valid_inputs", "input_attempt_ids": [],
                "inputs": [], "missing_players": list(PLAYERS), "audit_flags": []}
    return {**record, **values, **_aggregation_provenance(snapshot, config), "status": "ready", "fallback_version": FALLBACK_VERSION, "fallback": kind,
            "input_attempt_ids": [r["attempt_id"] for r in inputs],
            "inputs": [{"player": r["player"], "tier": r["tier"], "attempt_id": r["attempt_id"]} for r in inputs],
            "missing_players": [p for p in PLAYERS if p not in {r["player"] for r in inputs}],
            "audit_flags": sorted({f for r in inputs for f in r["effective_audit_flags"]})}


def append_local_aggregate(path: Path, record: dict[str, Any]) -> None:
    """Explicit destination, append only; no automatic pipeline activation or submission."""
    if record.get("type") != "aggregate" or record.get("mode") != "local":
        raise ValueError("only local aggregate records may be appended by this module")
    append_record(path, record)
