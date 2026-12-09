"""Bounded cross-question scheduler for fixed M2 and continuous M3 campaigns.

One scheduler instance, at most one CLI per line; no submission or launchd installation.
Fixed campaigns remain local-only; cycle.py owns continuous registration and publication.
A missing approval/cap never becomes a waiver.
"""
from __future__ import annotations

import argparse
import copy
import importlib
import json
import time
from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED
from dataclasses import dataclass
from datetime import datetime, timedelta
from contextlib import nullcontext
from pathlib import Path
from typing import Any, Callable

import aggregate as A
import audit_ledger as L
import baseline
import budget as B
import comment as C
import escalate as E
import forecast as F
import agy_routing as AR
import numeric as N
import market_policy as MP
import mp_refresh as MPR
import reconcile as R
from flab.config import PLAYERS, load_players_enabled, load_quota_policy, load_run_config, load_submit_mode
from flab.ids import hash_obj, new_id
from flab.jsonl import append_record
from flab.ledger import transaction, read_complete
from flab.timeutil import parse_iso, to_iso, utc_now
from flab import fail_soft as FS

VERSION = "scheduler_v9"
QUOTA_WAITS = {"quota_5h_wait", "quota_weekly_wait"}
IDLE_LOOKAHEAD_S = 780  # next 600-second tick + bounded submission tail + startup allowance
TEMPORARY_BUDGET_REASONS = {
    "weekly_attempt_capacity_reserved_or_exhausted", "argon_personal_or_tier1_reserve",
    "untrusted_argon_snapshot_or_reset", "quota_layout_unknown",
    "unresolved_or_running_attempt", "tier1_token_baseline_unmeasured",
    "tier2_token_breaker", "weekly_tier2_token_breaker", "weekly_tier2_argon_breaker",
    "quota_5h_wait",
}
SNAPSHOT_WAIT_REASONS = QUOTA_WAITS | {"argon_personal_or_tier1_reserve"}
BREAKER_WAIT_REASONS = {"tier2_token_breaker", "weekly_tier2_token_breaker",
                        "weekly_tier2_argon_breaker"}


def idle_delay(now, deadlines, handoff_deadline=None):
    """Pure timing rule, also used by the coverage simulator; never busy-wait."""
    upcoming = [d for d in deadlines if d is not None and d > now]
    if not upcoming or min(upcoming) > now + timedelta(seconds=IDLE_LOOKAHEAD_S):
        return None
    if handoff_deadline is not None and now >= handoff_deadline:
        return None
    targets = [now + timedelta(seconds=60), min(upcoming)]
    if handoff_deadline is not None:
        targets.append(handoff_deadline)
    return max(0.0, (min(targets) - now).total_seconds())


TERMINAL = {"selected", "already_selected", "prior_answer_excluded", "output_excluded", "attempts_exhausted",
            "schema_failed", "semantic_failed", "parse_failed", "invalid_output", "not_candidate", "not_admitted", "budget_skipped"}


def register(root: Path, campaign: dict, *, now=None) -> dict:
    """Freeze question selection, windows and numerical caps; never load or show model answers."""
    if campaign.get("version") != "m2_campaign_v1" or not isinstance(campaign.get("campaign_id"), str):
        raise ValueError("invalid campaign identity")
    questions = campaign.get("questions")
    if not isinstance(questions, list) or not questions:
        raise ValueError("campaign needs questions")
    ids = []
    for q in questions:
        if type(q.get("question_id")) is not int or q["question_id"] <= 0 \
                or q.get("ground") not in ("bot_testing_area", "metaculus_cup", "main_site_questions") \
                or q.get("priority") not in ("main", "minibench"):
            raise ValueError("invalid test question or queue priority")
        ids.append(q["question_id"])
    if len(set(ids)) != len(ids):
        raise ValueError("duplicate campaign question")
    if parse_iso(campaign["budget_window_start"]) >= parse_iso(campaign["budget_window_end"]):
        raise ValueError("invalid campaign budget window")
    for p in PLAYERS:
        if type(campaign.get("weekly_attempt_caps", {}).get(p)) is not int or campaign["weekly_attempt_caps"][p] <= 0:
            raise ValueError("explicit positive weekly caps are required, including prior attempts and acceptance")
    for field in ("expected_new_questions", "repair_reserve", "urgent_slack_s"):
        if type(campaign.get(field)) is not int or campaign[field] < 0:
            raise ValueError(f"explicit nonnegative {field} required")
    if campaign.get("run_config_sha256") != hash_obj(load_run_config()) \
            or campaign.get("quota_policy_sha256") != hash_obj(load_quota_policy()):
        raise ValueError("campaign must pin the current run config and quota policy")
    record = {"type": "campaign_registered", "campaign": copy.deepcopy(campaign), "sha256": hash_obj(campaign),
              "registered_at": to_iso(now or utc_now())}
    with transaction(root):
        rows = [r for r in read_complete(root / "campaigns.jsonl")
                if r.get("campaign", {}).get("campaign_id") == campaign["campaign_id"]]
        if rows:
            if any(r.get("sha256") != record["sha256"] for r in rows):
                raise ValueError("registered campaign cannot be changed after seeing outputs")
            return rows[0]
        if any(r.get("question_id") in ids for r in read_complete(root / "forecasts.jsonl")):
            raise ValueError("new campaign selection must precede forecasts of its questions")
        append_record(root / "campaigns.jsonl", record)
    return record


@dataclass(frozen=True)
class Job:
    player: str
    tier: int
    question_id: int
    snapshot: dict
    priority: str
    deadline: datetime
    estimate_s: float
    urgent_override: bool = False


def order_jobs(jobs: list[Job], *, now: datetime, urgent_slack_s: int) -> list[Job]:
    def key(job):
        rank = (6 + job.tier if job.snapshot.get("round") == "refresh" else
                4 + job.tier if job.priority == "market_pulse" else (job.tier - 1) * 2 + (job.priority == "minibench"))
        return rank, job.deadline, job.question_id, job.player
    ordered = sorted(jobs, key=key)
    main = [j for j in jobs if j.tier == 1 and j.priority == "main"]
    urgent = [j for j in jobs if j.tier == 1 and j.priority == "minibench"
              and (j.deadline - now).total_seconds() <= j.estimate_s + urgent_slack_s
              and all((m.deadline - now).total_seconds() > 2 * m.estimate_s + urgent_slack_s for m in main)]
    if main and urgent:
        from dataclasses import replace
        ids = {(j.player, j.question_id, j.tier) for j in urgent}
        ordered = [replace(j, urgent_override=True) for j in sorted(urgent, key=key)] + [
            j for j in ordered if (j.player, j.question_id, j.tier) not in ids]
    return ordered


class Scheduler:
    def __init__(self, root: Path, campaign: dict, *,
                 snapshots: Callable[[], dict[int, dict]] | None = None,
                 adapter_loader: Callable[[str], Any] = lambda p: importlib.import_module(f"adapters.{p}"),
                 preflight: Callable[[str, int, Any], F.Preflight] | None = None,
                 context_extra: Callable[[str], dict] | None = None,
                 now: Callable[[], datetime] = utc_now,
                 acceptance_log: Path = baseline.ACCEPTANCE_LOG,
                 continuous: bool = False, execution_deadline: datetime | None = None,
                 on_finalized: Callable[[list[int]], None] | None = None,
                 handoff_deadline: datetime | None = None, sleep=None):
        if snapshots is None:
            from m2_campaign import SafeSnapshots
            from metaculus import MetaculusClient
            from flab.envfile import get_secret
            from flab.workdir import PROJECT_ROOT
            snapshots = SafeSnapshots(MetaculusClient(get_secret("METACULUS_TOKEN", PROJECT_ROOT / ".env")), root, campaign)
        self.continuous, self.execution_deadline = continuous, execution_deadline
        self.on_finalized = on_finalized
        self.handoff_deadline, self.sleep = handoff_deadline, sleep or time.sleep
        self.handoff = False
        self.snapshot_ids = {}
        self.root, self.campaign, self.provider, self.now = root, campaign, snapshots, now
        self.cfg, self.policy = load_run_config(), load_quota_policy()
        self.loader, self.pf, self.extra = adapter_loader, preflight, context_extra or (lambda _: {})
        self.run_id = new_id("scheduler")
        self.budget = B.Budget(root, campaign, self.policy, self.run_id, now, acceptance_log)
        self.jobs_log = root / "scheduler_jobs.jsonl"
        self._wait_snapshot_checked = False
        self._refresh_active = set()

    def _recover(self, player):
        ctx = F.Context(player=player, adapter=None, cfg=self.cfg, run_id=self.run_id,
            preflight=F.Preflight(player), now=self.now, forecasts_log=self.root / "forecasts.jsonl",
            audits_log=self.root / "audits.jsonl", raw_root=self.root / "raw",
            line_status_log=self.root / "line_status.jsonl", quota_log=self.root / "quota.jsonl",
            **self.extra(player))
        F.recover_interrupted(ctx)

    def _reevaluate_waits(self, rows):
        """New-policy waits can expire or be superseded by a valid fresh observation."""
        waits = [r for r in rows if r.get("version") == VERSION and
                 r.get("outcome") in QUOTA_WAITS | {"budget_wait"}]
        released = {r["wait_id"] for r in rows if r.get("type") == "scheduler_wait_reevaluated"}
        pending = [r for r in waits if r["record_id"] not in released]
        def budget_reason(row):
            return row.get("budget_reason") or str(row.get("reason") or "").removeprefix(
                "budget_skipped: ").removeprefix("budget admission denied: ")

        def snapshot_wait(row):
            return row.get("outcome") in QUOTA_WAITS or budget_reason(row) in SNAPSHOT_WAIT_REASONS

        if (AR.active(self.cfg, self.now()) or any(r["player"] == "gemini" and snapshot_wait(r) for r in pending)) and not self._wait_snapshot_checked:
            self._wait_snapshot_checked = True
            try:
                observed = self.extra("gemini").get("quota_snapshot", F.quota.snapshot)(timeout_s=F.QUOTA_QUERY_S)
                _, observed, _ = AR.select(self.cfg, self.root, self.now(), observed, self.policy)
                with transaction(self.root):
                    append_record(self.root / "quota.jsonl", {"type": "quota_snapshot", "when": "reevaluate",
                        "player": "gemini", **F.quota.record_snapshot(observed)})
            except (OSError, ValueError, RuntimeError):
                pass
        snapshots = read_complete(self.root / "quota.jsonl")
        for row in pending:
            retry = row.get("quota_retry_at_utc") or row.get("reevaluate_after")
            reason, snapshot_id = None, None
            cause = budget_reason(row)
            if cause == "weekly_attempt_capacity_reserved_or_exhausted":
                retry = row.get("budget_window_end") or self.campaign["budget_window_end"]
            elif cause in BREAKER_WAIT_REASONS:
                stops = [r for r in read_complete(self.budget.log)
                         if r.get("type") == "budget_upgrade_stop" and r.get("player") == row["player"]
                         and r.get("reason") == cause]
                retry = stops[-1]["until"] if stops else retry
            elif cause == "tier1_token_baseline_unmeasured":
                retry = None
                waited_at = parse_iso(row["finished_at"])
                window_start = parse_iso(self.campaign["budget_window_start"])
                window_end = parse_iso(self.campaign["budget_window_end"])
                observed_at = self.now()
                if any(r.get("player") == row["player"] and r.get("tier") == 1
                       and r.get("attempt_kind") != "format_repair" and r.get("model_check") != "mismatch"
                       # Release only on a new completed measurement in this window.
                       and r.get("finished_at_utc")
                       and window_start <= (finished := parse_iso(r["finished_at_utc"])) < window_end
                       and waited_at < finished <= observed_at
                       and (B.tokens(r) or 0) > 0 for r in read_complete(self.root / "forecasts.jsonl")):
                    reason = "token_baseline_measured"
            if retry and self.now() >= parse_iso(retry):
                reason = "wait_expired"
            if row["player"] == "gemini" and snapshot_wait(row):
                if AR.supersedes_quota_wait(self.cfg, self.root, self.now(), row):
                    reason = "agy_quota_group_changed"
                for snap in reversed(snapshots):
                    if not snap.get("taken_at"):
                        continue
                    if parse_iso(snap["taken_at"]) <= parse_iso(row["finished_at"]):
                        continue
                    if AR.active(self.cfg, self.now()) and snap.get("quota_group", "gemini") != AR.metadata(self.cfg, self.root, self.now())["quota_group"]:
                        continue
                    if not F.quota.forecast_snapshot_fresh(snap, self.policy, self.now()):
                        continue
                    if F.quota.credits_available(snap, self.policy, self.now()):
                        reason, snapshot_id = "ai_credits_fallback_available", snap.get("snapshot_id")
                        break
                    estimate, _ = F.argon_estimate(self.root / "quota.jsonl", self.policy,
                        self.root / "forecasts.jsonl", tier=row["tier"], current=snap)
                    protected_quota = 0
                    if row["tier"] == 2:
                        first_estimate, _ = F.argon_estimate(self.root / "quota.jsonl", self.policy,
                            self.root / "forecasts.jsonl", tier=1, current=snap)
                        protected = (self._protected("gemini") + self.campaign["expected_new_questions"]
                                     + self.campaign["repair_reserve"])
                        protected_quota = min(protected * first_estimate, FS.TIER1_QUOTA_RESERVE_CAP)
                    buckets = F.quota.argon_buckets(snap)
                    estimate_5h, _ = F.argon_estimate(self.root / "quota.jsonl", self.policy,
                        self.root / "forecasts.jsonl", tier=row["tier"], current=snap, period="five_hour")
                    short, _ = F.quota.five_hour_gate(snap, estimate_5h)
                    if buckets.weekly.remaining_fraction - estimate - protected_quota >= 1 - self.policy["players"]["gemini"]["weekly_cap"] and not short:
                        reason, snapshot_id = "new_valid_snapshot", snap.get("snapshot_id")
                        break
            if reason:
                with transaction(self.root):
                    append_record(self.jobs_log, {"type": "scheduler_wait_reevaluated", "version": VERSION,
                        "wait_id": row["record_id"], "player": row["player"], "question_id": row["question_id"],
                        "reason": reason, "snapshot_id": snapshot_id, "at": to_iso(self.now())})
                released.add(row["record_id"])
        return released

    def state(self):
        with transaction(self.root):
            attempts = read_complete(self.root / "forecasts.jsonl")
            aggregates = read_complete(self.root / "aggregates.jsonl")
            events = read_complete(self.root / "audits.jsonl")
            graph = L.ImpactGraph([*attempts, *aggregates])
            L.append_impacts(self.root / "audit_impacts.jsonl", graph, events, now=self.now())
            return attempts, aggregates, events, graph.attempt_audit_view(events)

    def _terminal(self, qid, player, tier, attempts, rows):
        if self.continuous:
            sid = self.snapshot_ids.get(qid)
            attempts = [r for r in attempts if r.get("question_snapshot_id") == sid and r.get("round") != "refresh"]
            rows = [r for r in rows if r.get("question_snapshot_id") == sid and r.get("round") != "refresh"]
        if any(r["question_id"] == qid and r["player"] == player and r["tier"] == tier
               and F.adoptable(r) for r in attempts):
            return True
        latest = next((r for r in reversed(rows) if r.get("type") == "scheduler_job_finished"
                       and (r["question_id"], r["player"], r["tier"]) == (qid, player, tier)), {})
        return latest.get("outcome") in TERMINAL

    def jobs(self, snapshots: dict[int, dict], *, paused: set[str], active: set[str]) -> list[Job]:
        self.snapshot_ids = {qid: s["snapshot_id"] for qid, s in snapshots.items()}
        self._refresh_ids = {qid for qid, s in snapshots.items() if s.get("round") == "refresh"}
        attempts, aggregates, events, view = self.state()
        with transaction(self.root):
            rows = read_complete(self.jobs_log)
        released = self._reevaluate_waits(rows)
        waiting = {r["player"] for r in rows if r.get("outcome") in QUOTA_WAITS
                   and r.get("record_id") not in released
                   and r.get("quota_retry_at_utc") and self.now() < parse_iso(r["quota_retry_at_utc"])}
        budget_waits = {(r["question_id"], r["player"], r["tier"]) for r in rows
                        if r.get("outcome") == "budget_wait" and r.get("record_id") not in released}
        if self.continuous:
            waiting.update(r["player"] for r in attempts if r.get("quota_retry_at_utc")
                           and self.now() < parse_iso(r["quota_retry_at_utc"])
                           and not AR.supersedes_quota_wait(self.cfg, self.root, self.now(), r))
            waiting.update(p for p in PLAYERS if F.line_stopped(self.root / "line_status.jsonl", p,
                                                              self.root / "forecasts.jsonl", now=self.now(), cfg=self.cfg))
        enabled = load_players_enabled()
        sealed = {a["question_id"] for a in aggregates if (self.continuous or a.get("scheduler_campaign_id") == self.campaign["campaign_id"])
                  and a.get("completion_status") == "complete_local" and a.get("round") != "refresh"
                  and (not self.continuous or a.get("question_snapshot_id") == self.snapshot_ids.get(a["question_id"]))}
        first, second = [], []
        unfinished_first = False
        high_first = False
        for entry in self.campaign["questions"]:
            qid, snap = entry["question_id"], snapshots.get(entry["question_id"])
            if qid in sealed or snap is None or snap.get("round") == "refresh" or F.eligible(snap, self.cfg, self.now()):
                continue
            deadline = F.decision_deadline(snap, self.cfg)
            if deadline is None:
                continue
            tier1_done = all(not enabled[p] or
                             (self.continuous and (p in paused or p in waiting)) or
                             (qid, p, 1) in budget_waits or
                             self._terminal(qid, p, 1, attempts, rows) for p in PLAYERS)
            unfinished_first |= not tier1_done
            high_first |= not tier1_done and entry["priority"] != "market_pulse"
            candidate = E.evaluate(snap, attempts, audit_events=view, now=self.now()) if tier1_done else None
            for p in PLAYERS:
                if not enabled[p] or p in paused or p in active or p in waiting:
                    continue
                tier = 1 if not self._terminal(qid, p, 1, attempts, rows) else 2
                if (qid, p, tier) in budget_waits:
                    continue
                if tier == 2 and (not candidate or not candidate["escalation"]["candidate"]
                                  or self._terminal(qid, p, 2, attempts, rows)):
                    continue
                estimate = B.duration_estimate(attempts, p, tier, self.cfg)
                job = Job(p, tier, qid, snap, entry["priority"], deadline, estimate)
                (first if tier == 1 else second).append(job)
        # Running first-layer work still has precedence; continuous paused lines do not block upgrades.
        # All main/MiniBench tiers precede Market Pulse; market tier1 cannot
        # starve an already eligible high-priority tier2 job.
        high = [j for j in (first if high_first else first + second) if j.priority != 'market_pulse']
        if high:
            candidates = high
        elif high_first:
            candidates = []
        else:
            candidates = first if unfinished_first else second
        if not candidates and not unfinished_first and not active and self.campaign.get("version") == MP.CAMPAIGN_VERSION_V2 and MP.refresh_enabled(self.campaign):
            candidates = self._refresh_jobs(snapshots, attempts, rows, view, enabled, paused | waiting)
        return order_jobs(candidates, now=self.now(), urgent_slack_s=self.campaign["urgent_slack_s"])

    @staticmethod
    def _refresh_fields(snap):
        return {k: snap[k] for k in ("round", "initial_aggregate_id", "initial_submission_id")}

    def _refresh_done(self, snap, player, tier, rows):
        return any(r.get("question_id") == snap["question_id"] and
                   r.get("question_snapshot_id") == snap["snapshot_id"] and
                   all(r.get(k) == v for k, v in self._refresh_fields(snap).items()) and r.get("player") == player and r.get("tier") == tier and
                   r.get("type") in ("market_pulse_job_dispatched", "scheduler_job_finished")
                   for r in rows)

    def _refresh_note(self, snap, player, tier, outcome, *, reason=None, dispatch=False):
        row = {"type": "market_pulse_job_dispatched" if dispatch else "scheduler_job_finished",
               "version": VERSION, "run_id": self.run_id, "campaign_id": self.campaign["campaign_id"],
               "question_id": snap["question_id"], "question_snapshot_id": snap["snapshot_id"],
               "player": player, "tier": tier, "outcome": outcome, "reason": reason,
               "finished_at": to_iso(self.now()), "record_id": new_id("job"), **self._refresh_fields(snap)}
        append_record(self.jobs_log, row)
        return row

    def _refresh_jobs(self, snapshots, attempts, rows, view, enabled, unavailable):
        """Only called after all ordinary candidate work and in-flight work drain."""
        with transaction(self.root):
            rounds = read_complete(self.root / MPR.LOG)
            jobs = []
            # Complete an admitted question before starting another refresh.
            items = sorted((s for s in snapshots.values() if s.get("round") == "refresh"),
                           key=lambda s: (MPR.state(rounds, s["question_id"]).get("type") != MPR.STARTED,
                                          F.decision_deadline(s, self.cfg), s["question_id"]))
            for snap in items:
                qid = snap["question_id"]
                prior = MPR.state(rounds, qid)
                if prior.get("type") == MPR.FINISHED or (prior.get("type") == MPR.SKIPPED
                        and prior["question_snapshot_id"] == snap["snapshot_id"]):
                    continue
                if any(a.get("question_id") == qid and a.get("question_snapshot_id") == snap["snapshot_id"]
                       and a.get("round") == "refresh" and a.get("completion_status") == "complete_local"
                       for a in read_complete(self.root / "aggregates.jsonl")):
                    continue
                if prior.get("type") == MPR.STARTED and prior["question_snapshot_id"] != snap["snapshot_id"]:
                    continue
                deadline = F.decision_deadline(snap, self.cfg)
                estimates = {p: B.duration_estimate(attempts, p, 1, self.cfg) for p in PLAYERS}
                if prior.get("type") != MPR.STARTED:
                    if deadline is None or not MPR.in_window(snap, self.now()) or (deadline - self.now()).total_seconds() <= max(estimates.values()):
                        MPR.record(self.root, snap, MPR.SKIPPED, self.now(), reason="insufficient_research_time")
                        continue
                    if all(not enabled[p] or p in unavailable for p in PLAYERS):
                        MPR.record(self.root, snap, MPR.SKIPPED, self.now(), reason="no_available_lines")
                        continue
                tier = 1 if any(not self._refresh_done(snap, p, 1, rows) for p in PLAYERS) else 2
                if tier == 2 and not E.evaluate(snap, attempts, audit_events=view, now=self.now())["escalation"]["candidate"]:
                    continue
                for p in PLAYERS:
                    if self._refresh_done(snap, p, tier, rows):
                        continue
                    estimate = estimates[p] if tier == 1 else B.duration_estimate(attempts, p, 2, self.cfg)
                    reason = ("line_unavailable" if not enabled[p] or p in unavailable else
                              "insufficient_research_time" if deadline is None or (deadline - self.now()).total_seconds() <= estimate else None)
                    if reason:
                        rows.append(self._refresh_note(snap, p, tier, "not_admitted", reason=reason))
                    else:
                        jobs.append(Job(p, tier, qid, snap, "market_pulse", deadline, estimate))
                if jobs:
                    return jobs
            return jobs

    def _finalize_refresh(self, snap, attempts, aggregates, events, view, jobs, expired):
        qid = snap["question_id"]
        prior = MPR.state(read_complete(self.root / MPR.LOG), qid)
        if prior.get("type") != MPR.STARTED or prior.get("question_snapshot_id") != snap["snapshot_id"]:
            return False
        if any(key[0] == qid for key in self._refresh_active):
            return False
        existing = next((a for a in reversed(aggregates) if a.get("question_id") == qid and
                         a.get("question_snapshot_id") == snap["snapshot_id"] and a.get("round") == "refresh"
                         and a.get("completion_status") == "complete_local" and not a.get("submission_eligible")), None)
        if existing is not None:
            if existing["status"] != "ready":
                MPR.record(self.root, snap, MPR.FINISHED, self.now(), reason="no_clean_inputs")
                return False
            ready = self._comment(snap, existing, attempts, aggregates, events)
            if not ready and any(r.get("type") == "comment_failed" and r.get("aggregate_id") == existing["record_id"]
                                 for r in read_complete(self.root / "comments.jsonl")) and not any(
                    r.get("type") == "comment" and r.get("aggregate_id") == existing["record_id"]
                    for r in read_complete(self.root / "comments.jsonl")):
                MPR.record(self.root, snap, MPR.FINISHED, self.now(), reason="comment_or_audit_rejected")
            return ready
        if not expired:
            if not all(self._refresh_done(snap, p, 1, jobs) for p in PLAYERS):
                return False
            candidate = E.evaluate(snap, attempts, audit_events=view, now=self.now())
            if candidate["escalation"]["candidate"] and not all(self._refresh_done(snap, p, 2, jobs) for p in PLAYERS):
                return False
        # Strict selection only: D149 salvage is never used for a refresh.
        final = A.build_aggregate(snap, attempts, stage="final", audit_events=view, now=self.now())
        final.update(completion_status="complete_local", scheduler_campaign_id=self.campaign["campaign_id"],
                     scheduler_version=VERSION, completion_reason="decision_deadline" if expired else "available_lines_accounted_for",
                     submission_eligible=False, **self._refresh_fields(snap))
        append_record(self.root / "aggregates.jsonl", final)
        aggregates.append(final)
        if final["status"] != "ready":
            MPR.record(self.root, snap, MPR.FINISHED, self.now(), reason="no_clean_inputs")
            return False
        ready = self._comment(snap, final, attempts, aggregates, events)
        if not ready:
            MPR.record(self.root, snap, MPR.FINISHED, self.now(), reason="comment_or_audit_rejected")
        return ready

    def _protected(self, player, priority="main"):
        attempts, _, _, _ = self.state()
        rows = read_complete(self.jobs_log)
        return sum(not self._terminal(q["question_id"], player, 1, attempts, rows) for q in self.campaign["questions"]
                   if (priority == "market_pulse" or q["priority"] != "market_pulse")
                   and q["question_id"] not in getattr(self, "_refresh_ids", set()))

    def execute(self, job: Job) -> dict:
        self._recover(job.player)
        try:
            adapter = self.loader(job.player)
            pf = self.pf(job.player, job.tier, adapter) if self.pf else F.preflight(job.player, cfg=self.cfg, tier=job.tier, adapter=adapter, continuous=self.continuous)
        except Exception as exc:
            pf = F.Preflight(job.player, tier=job.tier, problems=["preflight error: " + type(exc).__name__])
        result = {"type": "scheduler_job_finished", "run_id": self.run_id, "version": VERSION,
                  "campaign_id": self.campaign["campaign_id"], "question_id": job.question_id,
                  "question_snapshot_id": job.snapshot["snapshot_id"], "player": job.player, "tier": job.tier,
                  "urgent_override": job.urgent_override, "estimated_completion_s": job.estimate_s,
                  "started_at": to_iso(self.now())}
        refresh = job.snapshot.get("round") == "refresh"
        if refresh:
            result.update(self._refresh_fields(job.snapshot))
        if not pf.ok:
            result.update(outcome="preflight_blocked", preflight=pf.summary())
        else:
            shared = {"scheduler_run_id": self.run_id}
            def admit(request):
                return self.budget.reserve(request, pending_tier1=self._protected(job.player, job.priority),
                    expected_new=self.campaign["expected_new_questions"], repair_reserve=self.campaign["repair_reserve"],
                    low_priority_protected=(2*self.campaign['expected_new_questions']+self.campaign['repair_reserve']
                        +2*sum(q['priority']!='market_pulse' for q in self.campaign['questions'])
                        if job.priority=='market_pulse' else 0))
            refresh_rechecked = False
            def recheck():
                nonlocal refresh_rechecked
                if self.execution_deadline is not None and self.now() >= self.execution_deadline:
                    raise F.QuestionDone("cycle time limit")
                if hash_obj(load_run_config()) != self.campaign["run_config_sha256"] or hash_obj(load_quota_policy()) != self.campaign["quota_policy_sha256"]:
                    raise F.LineStop("campaign configuration changed during execution")
                if refresh and (job.deadline - self.now()).total_seconds() <= job.estimate_s:
                    raise F.QuestionDone("insufficient time for refresh research")
                if refresh and not refresh_rechecked and getattr(self.provider, "refresh_after_job", False):
                    latest = self.provider(force=True).get(job.question_id)
                    refresh_rechecked = True
                else:
                    latest = self.provider().get(job.question_id)
                if latest is None or hash_obj(latest) != hash_obj(job.snapshot):
                    raise F.QuestionDone("question snapshot revised; no stale-input call")
                if reason := F.eligible(latest, self.cfg, self.now()):
                    raise F.QuestionDone(reason)
                if not load_players_enabled().get(job.player):
                    raise F.LineStop("line disabled")
            def before(kind, attempt_id):
                recheck()
                decision = admit({"player": job.player, "tier": 1, "question_id": job.question_id,
                                  "attempt_kind": kind, "attempt_id": attempt_id})
                if not decision["allowed"]:
                    if decision.get("reason") == "quota_5h_wait":
                        raise F.LineStop("quota_5h_wait", quota_retry_at_utc=decision["quota_retry_at_utc"])
                    raise F.QuestionDone("budget_skipped: " + decision["reason"])
                shared["admission_decision_id"] = decision["decision_id"]
            ctx = F.Context(player=job.player, adapter=adapter, cfg=self.cfg, run_id=self.run_id, preflight=pf,
                tier=job.tier, now=self.now, forecasts_log=self.root / "forecasts.jsonl", audits_log=self.root / "audits.jsonl",
                line_status_log=self.root / "line_status.jsonl", quota_log=self.root / "quota.jsonl", raw_root=self.root / "raw",
                reconciliation=shared, before_attempt=before, recheck_inputs=recheck,
                admission_outcome=self.budget.outcome, continuous=self.continuous, **self.extra(job.player))
            try:
                if job.tier == 2:
                    output = R.run(ctx, job.snapshot, admit=admit, estimated_completion_s=job.estimate_s)
                    # A denied upgrade is a recorded decision for this campaign, not a reason to
                    # consume repeated prompt permutations while waiting for more budget.
                    if output.get("outcome") == "stopped_waiting" and output.get("reason") != "cycle time limit":
                        output = {**output, "outcome": "not_admitted"}
                else:
                    with F.Lock(self.root / f"forecast.{job.player}.lock"):
                        if stop := F.line_stopped(ctx.line_status_log, job.player, ctx.forecasts_log, now=self.now(), cfg=self.cfg):
                            raise F.LineStop(stop["reason"])
                        for r in read_complete(ctx.forecasts_log):
                            if r.get("player") == job.player and r.get("quota_retry_at_utc") and self.now() < parse_iso(r["quota_retry_at_utc"]) and not AR.supersedes_quota_wait(self.cfg, self.root, self.now(), r):
                                raise F.LineStop("quota_exhausted: fixed backoff active")
                        if reason := F.eligible(job.snapshot, self.cfg, self.now()):
                            raise F.QuestionDone(reason)
                        output = F.forecast_question(ctx, job.snapshot)
                result.update(output)
                if job.tier == 1 and output.get("outcome") == "stopped_waiting" and output.get("reason") in (
                    "budget_skipped: weekly_attempt_capacity_reserved_or_exhausted",
                    "budget_skipped: argon_personal_or_tier1_reserve"):
                    result["outcome"] = "budget_skipped"
                if output.get("outcome") in ("timeout", "cli_error", "tool_denied", "incomplete"):
                    past = F.history(ctx.forecasts_log, job.player, job.question_id, job.tier)
                    if not refresh and any(r.get("attempt_kind") == "rerun" and (not self.continuous or
                           r.get("question_snapshot_id") == job.snapshot["snapshot_id"]) for r in past):
                        result.update(outcome="attempts_exhausted", last_error=output["outcome"])
            except F.QuestionDone as exc:
                result.update(outcome="stopped_waiting", reason=str(exc))
            except F.LineStop as exc:
                result.update(outcome=exc.outcome,
                              reason=str(exc), notify_louis=exc.notify, quota_retry_at_utc=exc.quota_retry_at_utc)
                if exc.quota_group:
                    result["quota_group"] = exc.quota_group
                if exc.notify:
                    with transaction(self.root):
                        append_record(ctx.line_status_log, {"type": "line_stop", "player": job.player,
                            "run_id": self.run_id, "at": to_iso(self.now()), "reason": str(exc),
                            **({"quota_group": exc.quota_group} if exc.quota_group else {})})
        if job.player == "gemini" and AR.active(self.cfg, self.now()):
            meta = AR.metadata(self.cfg, self.root, self.now())
            started_rows = read_complete(F.starts_log(self.root / "forecasts.jsonl"))
            actual = next((r for r in reversed(started_rows) if r.get("run_id") == self.run_id
                           and r.get("question_id") == job.question_id and r.get("tier") == job.tier
                           and r.get("started_at_utc", "") >= result["started_at"]), None)
            if actual:
                meta = {k: actual[k] for k in meta if k in actual}
            if result.get("quota_group"):
                meta["quota_group"] = result["quota_group"]
            result.update(meta)
        # Reconciliation returns its own typed record; keep the scheduler event identity so
        # terminal denials without a forecast are visible on restart as well as in this run.
        result.update(type="scheduler_job_finished", version=VERSION, run_id=self.run_id,
                      campaign_id=self.campaign["campaign_id"], player=job.player, tier=job.tier,
                      question_id=job.question_id, question_snapshot_id=job.snapshot["snapshot_id"])
        reason = str(result.get("reason") or "")
        decisions = result.get("admissions") or []
        budget_reason = (decisions[-1].get("reason") if decisions else None) or reason.removeprefix(
            "budget_skipped: ").removeprefix("budget admission denied: ")
        if not refresh and result.get("outcome") in ("not_admitted", "budget_skipped", "stopped_waiting") \
                and budget_reason in TEMPORARY_BUDGET_REASONS:
            retry = to_iso(self.now() + timedelta(seconds=FS.TEMPORARY_RECHECK_S))
            if budget_reason == "weekly_attempt_capacity_reserved_or_exhausted":
                retry = self.campaign["budget_window_end"]
            elif budget_reason in BREAKER_WAIT_REASONS:
                stops = [r for r in read_complete(self.budget.log)
                         if r.get("type") == "budget_upgrade_stop" and r.get("player") == job.player
                         and r.get("reason") == budget_reason]
                if stops:
                    retry = stops[-1]["until"]
            result.update(outcome="budget_wait", budget_reason=budget_reason, reevaluate_after=retry,
                          budget_window_end=self.campaign["budget_window_end"])
        if refresh:
            result.update(self._refresh_fields(job.snapshot))
        result["record_id"] = new_id("job")
        result["finished_at"] = to_iso(self.now())
        with transaction(self.root):
            append_record(self.jobs_log, result)
        return result

    def finalize(self, snapshots, *, force=()):
        newly_ready = []
        self.snapshot_ids = {qid: s["snapshot_id"] for qid, s in snapshots.items()}
        with transaction(self.root):
            attempts, aggregates, events, view = self.state()
            jobs = read_complete(self.jobs_log)
            enabled = load_players_enabled()
            for entry in self.campaign["questions"]:
                qid = entry["question_id"]
                snap = snapshots.get(qid)
                if snap is not None and snap.get("round") == "refresh":
                    deadline = F.decision_deadline(snap, self.cfg)
                    if self._finalize_refresh(snap, attempts, aggregates, events, view, jobs,
                                              deadline is None or self.now() >= deadline):
                        newly_ready.append(qid)
                    continue
                # Finalization must observe the same dynamic numeric gate as job
                # admission, including older snapshots without scaling metadata.
                # An expired but otherwise supported snapshot may still finalize.
                if snap is not None and snap.get("question_type") in N.TYPES and \
                        F.eligible(snap, self.cfg, self.now()) in ("unsupported_type", "unsupported_scaling"):
                    continue
                existing = next((a for a in reversed(aggregates) if (self.continuous or a.get("scheduler_campaign_id") == self.campaign["campaign_id"])
                                 and a["question_id"] == qid and a.get("completion_status") == "complete_local"
                                 and a.get("round") != "refresh"
                                 and not a.get("submission_eligible")
                                 and (not self.continuous or a.get("question_snapshot_id") == self.snapshot_ids.get(qid))), None)
                scoped = {**snap, "forecast_scope": "snapshot"} if (self.continuous and snap is not None) else snap
                salvaged_stale = (
                    self.continuous and scoped is not None and existing is not None
                    and existing.get("fallback") == "salvaged_inputs"
                    and (bool(A.select_inputs(scoped, attempts, stage="final", audit_events=view)[0])
                         or [r["attempt_id"] for r in A.salvage_inputs(scoped, attempts, audit_events=view)]
                            != existing.get("input_attempt_ids"))
                )
                if existing is not None and not salvaged_stale and (
                        existing.get("status") == "ready" or not self.continuous
                        or snap is None or not A.has_complete_answer(scoped, attempts, audit_events=view)):
                    # Crash after aggregate append must not permanently lose its comment.
                    if scoped is not None:
                        if self._comment(scoped, existing, attempts, aggregates, events):
                            newly_ready.append(qid)
                    continue
                if snap is None:
                    continue
                deadline = F.decision_deadline(snap, self.cfg)
                expired = qid in force or (deadline is not None and self.now() >= deadline)
                # D149: once one complete model answer exists, a line that cannot answer soon
                # (long quota/budget wait, blocked) no longer holds the result back.
                have = A.has_complete_answer(scoped, attempts, audit_events=view) if self.continuous else bool(
                    A.select_inputs(scoped, attempts, stage="final", audit_events=view)[0])
                absent = {(p, t) for p in PLAYERS for t in (1, 2)
                          if have and self._unavailable(qid, p, t, attempts, jobs, deadline)}
                for p in PLAYERS:
                    if (p, 1) in absent and not self._terminal(qid, p, 1, attempts, jobs):
                        absent.add((p, 2))
                def done(p, t):
                    return not enabled[p] or self._terminal(qid, p, t, attempts, jobs) or (p, t) in absent
                first_done = all(done(p, 1) for p in PLAYERS)
                candidate = E.evaluate(scoped, attempts, audit_events=view, now=self.now())
                second_done = not candidate["escalation"]["candidate"] or all(done(p, 2) for p in PLAYERS)
                if not expired and not salvaged_stale and not (first_done and second_done):
                    continue
                skipped = sorted({p for p, t in absent if not self._terminal(qid, p, t, attempts, jobs)})
                final = A.build_aggregate(scoped, attempts, stage="final", audit_events=view, now=self.now())
                if self.continuous and final["status"] != "ready":
                    # D149: require >=1 complete model answer (with explanation); otherwise seal no_valid_inputs.
                    final = A.apply_fallback(final, scoped, attempts, audit_events=view)
                final.update(completion_status="complete_local", scheduler_campaign_id=self.campaign["campaign_id"],
                             scheduler_version=VERSION, completion_reason="decision_deadline" if expired else
                             "available_lines_accounted_for" if skipped else "all_lines_accounted_for",
                             submission_eligible=False, **({"lines_not_waited_for": skipped} if skipped else {}))
                append_record(self.root / "aggregates.jsonl", final)
                aggregates.append(final)
                if self._comment(scoped, final, attempts, aggregates, events):
                    newly_ready.append(qid)
            L.append_impacts(self.root / "audit_impacts.jsonl", L.ImpactGraph([*attempts, *aggregates]), events, now=self.now())
        if self.continuous and newly_ready and self.on_finalized is not None:
            self.on_finalized(newly_ready)
        return newly_ready

    def _unavailable(self, qid, player, tier, attempts, rows, deadline):
        """True when this line is waiting and cannot answer within the hold or before the deadline."""
        try:
            return self._unavailable_checked(qid, player, tier, attempts, rows, deadline)
        except (KeyError, TypeError, ValueError):
            return False  # unreadable wait data does not skip the line; normal waiting applies

    def _line_stop(self, player, now):
        cache = getattr(self, "_stop_cache", None)
        if cache is None or cache[0] != now:
            cache = self._stop_cache = (now, {})
        if player not in cache[1]:
            try:
                cache[1][player] = F.line_stopped(self.root / "line_status.jsonl", player, self.root / "forecasts.jsonl", now=now, cfg=self.cfg)
            except (KeyError, TypeError, ValueError):
                cache[1][player] = None  # unreadable history is not a wait; other wait evidence still applies
        return cache[1][player]

    def _preflight_ok(self, player, tier, now):
        cache = getattr(self, "_pf_cache", None)
        if cache is None or cache[0] != now:
            cache = self._pf_cache = (now, {})
        if (player, tier) not in cache[1]:
            try:
                adapter = self.loader(player)
                pf = self.pf(player, tier, adapter) if self.pf else F.preflight(
                    player, cfg=self.cfg, tier=tier, adapter=adapter, continuous=self.continuous)
                cache[1][(player, tier)] = bool(pf.ok)
            except Exception:
                # D149: an exception in loader/preflight does not confirm a hand-set switch
                # block, so do not skip a line on that basis alone when PERSISTENT_STOPS is False.
                cache[1][(player, tier)] = not FS.PERSISTENT_STOPS
        return cache[1][(player, tier)]

    def _unavailable_checked(self, qid, player, tier, attempts, rows, deadline):
        now = self.now()
        sid = self.snapshot_ids.get(qid)
        released = {r["wait_id"] for r in rows if r.get("type") == "scheduler_wait_reevaluated"}
        until = []
        if stop := self._line_stop(player, now):
            value = stop.get("until")
            if str(stop.get("reason", "")).startswith("quota"):
                value = AR.quota_wait_until(self.cfg, self.root, now, stop, value)
            until.append(value)
        resumed = F.latest_resume(self.root / "line_status.jsonl", player)
        player_attempts = [r for r in attempts if r.get("player") == player]
        last_att = player_attempts[-1] if player_attempts else {}
        last_att_at = parse_iso(last_att["finished_at_utc"]) if last_att.get("finished_at_utc") else None
        player_jobs = [r for r in rows if r.get("type") == "scheduler_job_finished" and r.get("player") == player]
        last_job = player_jobs[-1] if player_jobs else {}
        last_job_at = parse_iso(last_job["finished_at"]) if last_job.get("finished_at") else None
        latest = next((r for r in reversed(rows) if r.get("type") == "scheduler_job_finished"
                       and (r.get("question_id"), r.get("player"), r.get("tier")) == (qid, player, tier)
                       and (not self.continuous or r.get("question_snapshot_id") == sid)), {})
        if last_att.get("quota_retry_at_utc") and not AR.supersedes_quota_wait(self.cfg, self.root, now, last_att) and (resumed is None or last_att_at is None or last_att_at > resumed) \
                and not (last_job.get("outcome") not in QUOTA_WAITS and last_job_at is not None
                         and last_att_at is not None and last_job_at > last_att_at):
            until.append(AR.quota_wait_until(self.cfg, self.root, now, last_att, last_att["quota_retry_at_utc"]))
        superseded_by_attempt = (
            bool(last_att) and not last_att.get("quota_retry_at_utc")
            and ((last_job_at is not None and last_att_at is not None and last_att_at > last_job_at)
                 or (last_job_at is None and last_att.get("question_id") == qid
                     and (not self.continuous or last_att.get("question_snapshot_id") == sid)))
        )
        if last_job.get("outcome") in QUOTA_WAITS and last_job.get("record_id") not in released and not AR.supersedes_quota_wait(self.cfg, self.root, now, last_job) \
                and (resumed is None or last_job_at is None or last_job_at > resumed) and not superseded_by_attempt:
            until.append(AR.quota_wait_until(self.cfg, self.root, now, last_job, last_job.get("quota_retry_at_utc")))
        if latest.get("outcome") == "budget_wait" and latest.get("record_id") not in released:
            value = latest.get("reevaluate_after")
            cause = latest.get("budget_reason") or str(latest.get("reason", "")).removeprefix("budget admission denied: ").removeprefix("budget_skipped: ")
            if cause in SNAPSHOT_WAIT_REASONS:
                value = AR.quota_wait_until(self.cfg, self.root, now, latest, value)
            until.append(value)
        run_latest = next((r for r in reversed(rows) if r.get("type") == "scheduler_job_finished"
                           and r.get("run_id") == self.run_id and (r.get("player"), r.get("tier")) == (player, tier)
                           and (not self.continuous or r.get("question_snapshot_id") == self.snapshot_ids.get(r.get("question_id")))), {})
        if (latest.get("outcome") == "preflight_blocked" or run_latest.get("outcome") == "preflight_blocked") \
                and not self._preflight_ok(player, tier, now):
            return True
        for value in until:
            if value is None:
                continue
            at = parse_iso(value)
            if at > now and ((at - now).total_seconds() > FS.STRAGGLER_HOLD_S or (deadline is not None and at >= deadline)):
                return True
        return False

    def _comment(self, snap, final, attempts, aggregates, events):
        if final["status"] != "ready":
            return
        existing = [r for r in read_complete(self.root / "comments.jsonl") if r.get("aggregate_id") == final["record_id"]]
        if any(r["type"] == "comment" for r in existing):
            return
        try:
            comment = C.build(snap, final, [*attempts, *aggregates], events, now=self.now())
        except C.CommentError as exc:
            if any(r.get("error") == str(exc) for r in existing):
                return
            comment = {"type": "comment_failed", "aggregate_id": final["record_id"], "question_id": final["question_id"],
                       "error": str(exc), "at": to_iso(self.now())}
        append_record(self.root / "comments.jsonl", comment)
        return comment["type"] == "comment"

    def _pending_deadlines(self, snapshots):
        with transaction(self.root):
            sealed = {(a.get("question_snapshot_id"), a.get("round") == "refresh") for a in read_complete(self.root / "aggregates.jsonl")
                      if (self.continuous or a.get("scheduler_campaign_id") == self.campaign["campaign_id"])
                      and a.get("completion_status") == "complete_local"}
        return [F.decision_deadline(s, self.cfg) for s in snapshots.values()
                if (s["snapshot_id"], s.get("round") == "refresh") not in sealed]

    def _wait_timeout(self, snapshots):
        if not self.continuous:
            return None
        deadlines = self._pending_deadlines(snapshots)
        if AR.fallback_active(self.cfg, self.root, self.now()):
            deadlines.append(parse_iso(AR.RESTORE))
        return min([60.0, *(max(0.0, (d - self.now()).total_seconds()) for d in deadlines if d is not None)])

    def run(self, *, max_jobs=180, lock_held=False, paused_players=()) -> dict:
        if not self.continuous and load_submit_mode().get("mode") != "local":
            raise F.PreflightError("M2 scheduler only runs in local mode")
        if type(max_jobs) is not int or max_jobs <= 0:
            raise ValueError("max_jobs must be a positive integer")
        with nullcontext() if lock_held else F.Lock(self.root / "scheduler.lock"):
            if not self.continuous:
                register(self.root, self.campaign, now=self.now())
            self.budget.recover()
            for player in PLAYERS:
                self._recover(player)
            paused, active, results = set(paused_players), {}, []
            started = to_iso(self.now())
            with ThreadPoolExecutor(max_workers=3) as pool:
                while True:
                    if self.continuous and not active and self.handoff_deadline is not None and self.now() >= self.handoff_deadline:
                        self.handoff = True
                        break
                    # A provider-specific quota pause expires when D157 changes provider.
                    # Keep budget/token/unknown/safety pauses intact.
                    for player in tuple(paused):
                        outcome = next((r for r in reversed(results) if r.get("player") == player), {})
                        cause = str(outcome.get("reason") or "")
                        if (outcome.get("outcome") in QUOTA_WAITS or cause.startswith("quota_exhausted")) and AR.supersedes_quota_wait(self.cfg, self.root, self.now(), outcome):
                            paused.discard(player)
                    snapshots = self.provider()
                    if self.continuous:
                        self.finalize(snapshots)
                    if (self.execution_deadline is None or self.now() < self.execution_deadline) and len(results) + len(active) < max_jobs:
                        jobs = self.jobs(snapshots, paused=paused, active={j.player for j in active.values()})
                        if jobs and jobs[0].snapshot.get("round") == "refresh" and getattr(self.provider, "refresh_after_job", False):
                            fresh = self.provider(force=True)
                            if fresh != snapshots:
                                # New high-priority work or a revised close time takes precedence.
                                continue
                        for job in jobs:
                            if job.player in {j.player for j in active.values()} or len(results) + len(active) >= max_jobs:
                                continue
                            if self.execution_deadline is not None and self.now() >= self.execution_deadline:
                                break
                            if job.snapshot.get("round") == "refresh":
                                with transaction(self.root):
                                    prior = MPR.state(read_complete(self.root / MPR.LOG), job.question_id)
                                    if prior.get("type") == MPR.FINISHED or (prior.get("type") == MPR.STARTED
                                            and prior["question_snapshot_id"] != job.snapshot["snapshot_id"]):
                                        continue
                                    if prior.get("type") != MPR.STARTED:
                                        MPR.record(self.root, job.snapshot, MPR.STARTED, self.now())
                                    self._refresh_note(job.snapshot, job.player, job.tier, "dispatched", dispatch=True)
                                self._refresh_active.add((job.question_id, job.player, job.tier))
                            active[pool.submit(self.execute, job)] = job
                    if not active:
                        if self.continuous:
                            if self.campaign.get("version") == MP.CAMPAIGN_VERSION_V2 and any(s.get("round") == "refresh" for s in snapshots.values()):
                                self.finalize(snapshots)
                            deadlines = self._pending_deadlines(snapshots)
                            if self.handoff_deadline is not None and self.now() >= self.handoff_deadline:
                                self.handoff = True
                                break
                            delay = idle_delay(self.now(), deadlines, self.handoff_deadline)
                            if delay is not None and AR.fallback_active(self.cfg, self.root, self.now()):
                                delay = min(delay, max(0.0, (parse_iso(AR.RESTORE) - self.now()).total_seconds()))
                            if delay is not None:
                                self.sleep(delay)
                                continue
                        break
                    completed, _ = wait(active, timeout=self._wait_timeout(snapshots), return_when=FIRST_COMPLETED)
                    for future in completed:
                        job = active.pop(future)
                        self._refresh_active.discard((job.question_id, job.player, job.tier))
                        try:
                            result = future.result()
                        except Exception as exc:
                            if not self.continuous:
                                raise
                            result = {"type": "scheduler_job_finished", "version": VERSION, "run_id": self.run_id,
                                "campaign_id": self.campaign["campaign_id"], "player": job.player, "tier": job.tier,
                                "question_id": job.question_id, "question_snapshot_id": job.snapshot["snapshot_id"],
                                "outcome": "line_error", "reason": type(exc).__name__, "finished_at": to_iso(self.now())}
                            if job.snapshot.get("round") == "refresh":
                                result.update(self._refresh_fields(job.snapshot))
                            with transaction(self.root):
                                append_record(self.jobs_log, result)
                        results.append(result)
                        if job.snapshot.get("round") != "refresh" and result.get("outcome") not in TERMINAL:
                            paused.add(job.player)
                        # A production provider refreshes the live exclusion index after each item.
                        from m2_campaign import SafeSnapshots
                        if isinstance(self.provider, SafeSnapshots) or getattr(self.provider, "refresh_after_job", False):
                            self.provider(force=True)
                        else:
                            self.provider()
                    self.finalize(self.provider())
            if not self.handoff:
                self.finalize(self.provider())
            summary = {"type": "scheduler_run", "run_id": self.run_id, "version": VERSION, "mode": load_submit_mode()["mode"] if self.continuous else "local",
                       "continuous": self.continuous, "handoff": self.handoff,
                       "campaign_id": self.campaign["campaign_id"], "started_at": started, "finished_at": to_iso(self.now()),
                       "jobs_completed": len(results), "paused_players": sorted(paused), "max_jobs": max_jobs}
            append_record(self.root / "scheduler_runs.jsonl", summary)
            return summary


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--campaign", type=Path, required=True, help="pre-registered bounded M2 selection and caps")
    parser.add_argument("--max-jobs", type=int, default=180)
    args = parser.parse_args(argv)
    campaign = json.loads(args.campaign.read_text())
    from m2_campaign import SafeSnapshots
    from metaculus import MetaculusClient
    from flab.envfile import get_secret
    from flab.workdir import PROJECT_ROOT
    provider = SafeSnapshots(MetaculusClient(get_secret("METACULUS_TOKEN", PROJECT_ROOT / ".env")), F.DATA, campaign)
    result = Scheduler(F.DATA, campaign, snapshots=provider).run(max_jobs=args.max_jobs)
    print(json.dumps(result, ensure_ascii=False))  # Never print predictions or question text.
    return 0 if not result["paused_players"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
