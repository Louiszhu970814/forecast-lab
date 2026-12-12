"""Single-line tier-1 pipeline for local mode (PLAN §3.4 steps 1-3, §3.5, §5.5, §7.5; M1-W8).

For each requested question: latest snapshot -> pre-run checks -> tier-1 attempt -> validation
-> audit -> record, with at most one format repair per initial or rerun attempt and at most one
rerun. Nothing is submitted: this module refuses to run unless submit_mode is ``local``.

Usage:
    python src/forecast.py run --player claude --questions 43332,46450,43331
"""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import importlib
import json
import math
import string
import sys
import threading
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable

sys.path.insert(0, str(Path(__file__).resolve().parent))

import acceptance_judge as J  # noqa: E402
import audit  # noqa: E402
import baseline  # noqa: E402
import quota  # noqa: E402
import agy_routing as AR  # noqa: E402
import validate as V  # noqa: E402
from adapters.base import AdapterRequest, AdapterResult, is_metaculus_host, url_host  # noqa: E402
from flab.config import load_players_enabled, load_quota_policy, load_run_config, load_submit_mode  # noqa: E402
from flab.ids import new_id  # noqa: E402
from flab.jsonl import append_record, read_records  # noqa: E402
from flab.ledger import transaction  # noqa: E402
from flab.timeutil import parse_iso, to_iso, utc_now  # noqa: E402
from flab.workdir import PROJECT_ROOT, make_attempt_dir, remove_attempt_dir  # noqa: E402
from flab import fail_soft as FS, orphan  # noqa: E402
from poll_questions import latest_snapshots  # noqa: E402
import numeric as N
import market_round as MR
from question_types import is_supported

DATA = PROJECT_ROOT / "data"
FORECASTS_LOG = DATA / "forecasts.jsonl"
RUNS_LOG = DATA / "forecast_runs.jsonl"
LINE_STATUS_LOG = DATA / "line_status.jsonl"
QUOTA_LOG = DATA / "quota.jsonl"
RAW_ROOT = DATA / "raw"
LOCK_PATH = DATA / "forecast.lock"
PROMPTS = PROJECT_ROOT / "prompts"
PROMPT_VERSION = "forecast_v2"
REPAIR_PROMPT_VERSION = "repair_v1"
PIPELINE_VERSION = "forecast_pipeline_v11"
QUOTA_BACKOFF_S = 1800  # V5 reset-time formats are not yet measured; use the §7.5 fixed fallback.
RERUN_ERRORS = ("quota_exhausted", "timeout", "tool_denied", "cli_error", "interrupted", "model_mismatch")
# Mismatches recorded before D121 keep their hard-stop meaning. Every later pipeline
# version uses the soft backoff/cooldown, so a future version bump cannot turn
# earlier soft mismatch events into line stops or rerun bans.
LEGACY_MISMATCH_PIPELINES = frozenset({None, *(f"forecast_pipeline_v{i}" for i in range(1, 7))})


def _legacy_mismatch(r: dict[str, Any]) -> bool:
    return bool((r.get("model_check") == "mismatch" or r.get("inherited_model_mismatch"))
                and r.get("pipeline_version") in LEGACY_MISMATCH_PIPELINES)
EXCLUDED_FLAGS = ("leak_confirmed",)
# Code that runs the CLI: acceptance must have been run with exactly this code (§7.2). This is the
# adapter, the subprocess runner and the loopback guard only; shared modules such as adapters/base.py,
# flab/workdir.py and the config files are not covered, so changing them needs a manual re-acceptance.
RUNTIME_FILES = ("flab/runner.py", "flab/netguard.py")


class PreflightError(RuntimeError):
    pass


# ---------------------------------------------------------------- prompts

def _template(name: str) -> string.Template:
    return string.Template((PROMPTS / name).read_text(encoding="utf-8"))


def forecast_prompt(snapshot: dict[str, Any], today: str) -> str:
    return MR.extend_prompt(snapshot, _forecast_prompt(snapshot, today), PROMPTS)


def _forecast_prompt(snapshot: dict[str, Any], today: str) -> str:
    qtype = snapshot["question_type"]
    if qtype in N.TYPES:
        return _template(f"{N.PROMPT_VERSION}.md").substitute(
            today_utc=today, question_id=snapshot["question_id"], question_type=qtype,
            title=snapshot.get("title") or "", open_time=snapshot.get("open_time") or "unknown",
            close_time=snapshot.get("scheduled_close_time") or "unknown",
            resolve_time=snapshot.get("scheduled_resolve_time") or "unknown",
            scaling=N.prompt_scaling(snapshot), description=snapshot.get("description") or "(none)",
            resolution_criteria=snapshot.get("resolution_criteria") or "(none)",
            fine_print=snapshot.get("fine_print") or "(none)")
    options = list(snapshot.get("options") or [])
    if qtype == "binary":
        label, options_block = "binary (Yes/No)", ""
        prob_rule = ("- `probability`: your probability that the question resolves Yes, between 0.001 and 0.999; "
                     "`option_probabilities`: null.")
        market_prob = " (the market's probability for the event, or null if it cannot be read as one number)"
        market_opt, market_complete = " (null)", " (null)"
    else:
        label = "multiple choice"
        options_block = "- Options: " + "; ".join(options) + "\n"
        prob_rule = ("- `probability`: null; `option_probabilities`: an object whose keys are exactly the options "
                     f"({json.dumps(options, ensure_ascii=False)}), each value between 0.001 and 0.999, summing to 1.")
        market_prob = " (null; use option_probabilities)"
        market_opt = " (the market's probability for each option, null for an option it does not cover)"
        market_complete = " (true if the market covers every option)"
    return _template("forecast_v2.md").substitute(
        today_utc=today, question_id=snapshot["question_id"], question_type=qtype, question_type_label=label,
        title=snapshot.get("title") or "", open_time=snapshot.get("open_time") or "unknown",
        close_time=snapshot.get("scheduled_close_time") or "unknown",
        resolve_time=snapshot.get("scheduled_resolve_time") or "unknown", options_block=options_block,
        description=snapshot.get("description") or "(none)",
        resolution_criteria=snapshot.get("resolution_criteria") or "(none)",
        fine_print=snapshot.get("fine_print") or "(none)", output_probability_rule=prob_rule,
        market_probability_rule=market_prob, market_option_rule=market_opt, market_complete_rule=market_complete)


def repair_prompt(snapshot: dict[str, Any], raw_text: str, basis: dict[str, Any], *, tier: int = 1) -> str:
    if snapshot["question_type"] in N.TYPES:
        return _template(f"{N.REPAIR_VERSION}.md").substitute(
            question_id=snapshot["question_id"], raw_output=raw_text,
            repair_probability_hint=json.dumps(basis, ensure_ascii=False), delimiter=new_id("raw"))
    if "probability" in basis:
        hint = f" (the probability is {basis['probability']})"
    else:
        hint = f" (the option probabilities are {json.dumps(basis['option_probabilities'], ensure_ascii=False)})"
    # A random delimiter: the raw output (which may quote web pages) cannot close the data block.
    return _template("repair_v2.md" if tier == 2 else "repair_v1.md").substitute(question_id=snapshot["question_id"], raw_output=raw_text,
                                                repair_probability_hint=hint, delimiter=new_id("raw"))


def raw_output_text(result: AdapterResult) -> str:
    parts = [result.final_text or ""]
    if isinstance(result.structured, dict):
        parts.append(json.dumps(result.structured, ensure_ascii=False))
    return "\n".join(p for p in parts if p)


# ---------------------------------------------------------------- pre-run checks (§7.2, §7.6)

def _sha_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def runtime_fingerprint(player: str, src: Path = PROJECT_ROOT / "src") -> dict[str, str]:
    return {name: _sha_file(src / name) for name in (f"adapters/{player}.py", *RUNTIME_FILES)}


@dataclass
class Preflight:
    player: str
    problems: list[str] = field(default_factory=list)
    waivers: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    acceptance_record_id: str | None = None
    production_record_id: str | None = None
    cli_version: str | None = None
    catalog: dict[str, Any] | None = None
    tier: int = 1

    @property
    def ok(self) -> bool:
        return not self.problems

    def summary(self) -> dict[str, Any]:
        return {"player": self.player, "tier": self.tier, "ok": self.ok, "problems": self.problems, "waivers": self.waivers,
                "warnings": self.warnings, "acceptance_record_id": self.acceptance_record_id, "production_record_id": self.production_record_id,
                "cli_version": self.cli_version}


def _acceptance_records(log: Path, player: str) -> list[dict[str, Any]]:
    if not log.exists():
        return []
    return [r for r in read_records(log) if r.get("type") == "acceptance_result" and r.get("player") == player
            and not (r.get("recovery_version") == FS.VERSION and r.get("error_type") == "interrupted"
                     and r.get("recovery_safety_violation") is False)]


def incomplete_acceptance(log: Path, player: str) -> bool:
    """A newly started but unfinished acceptance cannot leave an older pass in force.

    The autoload test journals its model calls as ``acceptance_call_started`` with
    ``source = "autoload"`` so the budget counts them; it is not an isolation acceptance
    and never writes ``acceptance_result``, so those rows must not revoke a pass."""
    with transaction(log.parent):
        rows = list(read_records(log)) if log.exists() else []
    mine = [r for r in rows if r.get("player") == player and r.get("source") != "autoload"]
    latest_result = max((i for i, r in enumerate(mine) if r.get("type") == "acceptance_result"), default=-1)
    return any(r.get("type") == "acceptance_call_started" for r in mine[latest_result + 1:])


def check_acceptance(pf: Preflight, records: list[dict[str, Any]], fingerprint: dict[str, str],
                     project_root: Path = PROJECT_ROOT, production: dict[str, Any] | None = None) -> dict[str, Any] | None:
    """The latest acceptance must have passed with this judge, CLI version and runtime code, and one
    acceptance must have passed with the production model and effort configured for this tier."""
    if not records:
        pf.problems.append("no acceptance record for this line")
        return None
    latest = records[-1]
    pf.acceptance_record_id = latest.get("record_id")
    if not latest.get("line_pass"):
        pf.problems.append(f"latest acceptance {latest.get('record_id')} did not pass")
    if latest.get("judge_version") != J.JUDGE_VERSION:
        pf.problems.append(f"latest acceptance used {latest.get('judge_version')}, current judge is {J.JUDGE_VERSION}")
    if not (isinstance(latest.get("cli_version"), str) and latest["cli_version"].strip()
            and isinstance(pf.cli_version, str) and pf.cli_version.strip()):
        pf.problems.append(f"CLI version {pf.cli_version!r} or accepted {latest.get('cli_version')!r} is missing")
    ev_path = project_root / str(latest.get("evidence_path") or "")
    try:
        ok_hash = _sha_file(ev_path) == latest.get("evidence_sha256")
        evidence = json.loads(ev_path.read_text(encoding="utf-8")) if ok_hash else None
    except (OSError, ValueError):
        ok_hash, evidence = False, None
    if not ok_hash or not isinstance(evidence, dict):
        pf.problems.append("acceptance evidence missing or its sha256 does not match the record")
    else:
        if pf.tier == 2 and evidence.get("tier2_equivalent_to_tier1") is not True:
            pf.problems.append("no accepted tier-2 tool-profile equivalence evidence")
        accepted = evidence.get("code_sha256") or {}
        changed = [n for n, h in fingerprint.items() if accepted.get(n) != h]
        if changed:
            pf.problems.append(f"runtime code changed since acceptance: {changed}")
    production = [r for r in records if r.get("mode") == "production" and r.get("line_pass")
                  and (production is None or (r.get("model"), r.get("effort")) == (production.get("model"), production.get("effort")))]
    current = []
    for record in production:
        if not (isinstance(record.get("cli_version"), str) and record["cli_version"].strip()
                and isinstance(pf.cli_version, str) and pf.cli_version.strip()) or record.get("judge_version") != J.JUDGE_VERSION:
            continue
        try:
            path = project_root / str(record.get("evidence_path") or "")
            proof = json.loads(path.read_text()) if _sha_file(path) == record.get("evidence_sha256") else {}
        except (OSError, ValueError):
            continue
        if isinstance(proof, dict) and (pf.tier != 2 or proof.get("tier2_equivalent_to_tier1") is True) and all(
                (proof.get("code_sha256") or {}).get(name) == sha for name, sha in fingerprint.items()):
            current.append(record)
    production = current
    if production:
        pf.production_record_id = production[-1].get("record_id")
    else:
        pf.problems.append("no passing acceptance with the production model and effort (§7.6)")
    return latest


def check_baseline(pf: Preflight, approved: dict[str, Any] | None, current: dict[str, Any], *,
                   allow_unapproved: bool) -> None:
    mine = [b for b in baseline.blockers(current) if b["player"] in (pf.player, "common")]
    for b in mine:
        pf.problems.append(f"baseline blocker {b['source']}: {b['what']}")
    if approved is None:
        if allow_unapproved:
            pf.waivers.append("no approved baseline (local mode, --allow-unapproved-baseline)")
        else:
            pf.problems.append("no approved baseline (§7.2); run the human review first")
        return
    decision = baseline.compare(approved, current)["decisions"].get(pf.player)
    if decision != "ok":
        pf.problems.append(f"baseline check says {decision!r} for this line")


def _check_switches(pf: Preflight, player: str, *, tier: int, cfg: dict[str, Any] | None,
                    players_enabled: dict[str, Any] | None, submit_mode: dict[str, Any] | None,
                    continuous: bool) -> None:
    if tier == 2:
        try:
            c = cfg if cfg is not None else load_run_config()
            if c["players"][player]["tier2"].get("subagents_enabled") is not False:
                if "tier-2 subagents are not enabled by this pipeline" not in pf.problems:
                    pf.problems.append("tier-2 subagents are not enabled by this pipeline")
        except Exception as exc:
            if FS.PERSISTENT_STOPS:
                raise
            msg = f"preflight check error ({type(exc).__name__}): {exc}"
            if msg not in pf.warnings:
                pf.warnings.append(msg)
    try:
        enabled = players_enabled if players_enabled is not None else load_players_enabled()
        if not enabled.get(player) and "line is disabled in players_enabled.json" not in pf.problems:
            pf.problems.append("line is disabled in players_enabled.json")
    except Exception as exc:
        if FS.PERSISTENT_STOPS:
            raise
        msg = f"preflight check error ({type(exc).__name__}): {exc}"
        if msg not in pf.warnings:
            pf.warnings.append(msg)
    try:
        mode = (submit_mode if submit_mode is not None else load_submit_mode()).get("mode")
        msg = f"submit_mode is {mode!r}; this pipeline runs only in local mode (M1-W8)"
        if mode != "local" and not (continuous and mode in ("trial", "live")) and msg not in pf.problems:
            pf.problems.append(msg)
    except Exception as exc:
        if FS.PERSISTENT_STOPS:
            raise
        msg = f"preflight check error ({type(exc).__name__}): {exc}"
        if msg not in pf.warnings:
            pf.warnings.append(msg)


def soften(pf: Preflight) -> Preflight:
    """D149: only the switches Louis sets by hand block a line; other findings become warnings."""
    if not FS.PERSISTENT_STOPS:
        hard = [p for p in pf.problems if p.startswith(FS.HARD_PREFLIGHT)]
        pf.warnings += [p for p in pf.problems if p not in hard]
        pf.problems[:] = hard
    return pf


def preflight(player: str, *, tier: int = 1, players_enabled: dict[str, Any] | None = None,
              submit_mode: dict[str, Any] | None = None, continuous: bool = False, **kwargs: Any) -> Preflight:
    """Run every check, then keep only the hand-set switches as blockers (D149)."""
    if tier not in (1, 2):
        raise ValueError("tier must be 1 or 2")
    try:
        return soften(_preflight_checks(player, tier=tier, players_enabled=players_enabled,
                                        submit_mode=submit_mode, continuous=continuous, **kwargs))
    except Exception as exc:
        if FS.PERSISTENT_STOPS:
            raise
        # A failing check must not stop the line either; the switches are still honoured.
        pf = Preflight(player, tier=tier, warnings=[f"preflight check error: {type(exc).__name__}"])
        _check_switches(pf, player, tier=tier, cfg=kwargs.get("cfg"),
                        players_enabled=players_enabled, submit_mode=submit_mode, continuous=continuous)
        try:
            pf.cli_version = (kwargs.get("versions") or baseline.cli_versions)().get(player)
        except Exception:
            pass
        return pf


def _preflight_checks(player: str, *, cfg: dict[str, Any] | None = None, allow_unapproved_baseline: bool = False,
              tier: int = 1,
              acceptance_log: Path = baseline.ACCEPTANCE_LOG,
              versions: Callable[[], dict[str, str | None]] = baseline.cli_versions,
              snapshot: Callable[[dict[str, str | None]], dict[str, Any]] | None = None,
              adapter: Any = None, fingerprint: dict[str, str] | None = None,
              players_enabled: dict[str, Any] | None = None, submit_mode: dict[str, Any] | None = None,
              continuous: bool = False) -> Preflight:
    if tier not in (1, 2):
        raise ValueError("tier must be 1 or 2")
    cfg = cfg or load_run_config()
    pf = Preflight(player, tier=tier)
    _check_switches(pf, player, tier=tier, cfg=cfg,
                    players_enabled=players_enabled, submit_mode=submit_mode, continuous=continuous)
    recover_acceptance(acceptance_log, player, cfg)
    import autoload
    if autoload.unclosed(acceptance_log):
        pf.problems.append("autoload_unclosed: global markers may remain; maintenance recovery required")
        return pf
    # D133 unknown practice usage is visible before any expensive CLI checks.
    # Recovery is explicit, metadata-only, and cannot retry the practice question.
    from flab.external_usage import practice_usage
    try:
        with transaction(acceptance_log.parent):
            practice_admitted, practice_finished = practice_usage(acceptance_log.parent)
        if any(r["player"] == player and aid not in practice_finished for aid, r in practice_admitted.items()):
            pf.problems.append("practice_attempt_unknown: run practice.py recover for the registered batch; no rerun")
            return pf
    except ValueError:
        pf.problems.append("practice_accounting_invalid: preserve ledger and reconcile before forecasting")
        return pf
    if incomplete_acceptance(acceptance_log, player):
        pf.problems.append("latest isolation acceptance run is incomplete; an older pass cannot authorize forecasting")
    vers = versions()
    pf.cli_version = vers.get(player)
    latest = check_acceptance(pf, _acceptance_records(acceptance_log, player), fingerprint or runtime_fingerprint(player),
                              production=(cfg.get("players") or {}).get(player, {}).get(f"tier{tier}"))
    if snapshot is not None:
        snap = snapshot(vers)
    else:
        credits = None
        if player == "gemini":
            observed = quota.snapshot(timeout_s=30)
            if quota.observation_fresh(observed, utc_now()):
                credits = observed.remaining_credits
        snap = baseline.take_snapshot(versions=vers, gemini_credits=credits).to_record()
    check_baseline(pf, baseline.latest_approved(acceptance_log), snap, allow_unapproved=allow_unapproved_baseline)
    if player == "gpt" and adapter is not None and latest is not None:
        model = cfg["players"]["gpt"][f"tier{tier}"]["model"]
        try:
            pf.catalog = adapter.load_catalog()
            sha = adapter.catalog_entry_sha256(adapter.restricted_catalog(pf.catalog, model), model)
        except (OSError, ValueError, RuntimeError) as exc:
            pf.problems.append(f"cannot load the codex model catalog: {exc}")
        else:
            if sha != latest.get("catalog_entry_sha256"):
                pf.problems.append("codex model catalog entry differs from the accepted one (D60)")
    return pf


# ---------------------------------------------------------------- attempts

class LineStop(RuntimeError):
    """Stop this line. With ``notify`` the stop is recorded in data/line_status.jsonl and lasts until
    Louis records a resume (``forecast.py resume``); otherwise it ends this run only (§7.5, §7.7)."""

    def __init__(self, reason: str, *, notify: bool = False, quota_retry_at_utc: str | None = None,
                 quota_wait: str = "quota_5h_wait", quota_group: str | None = None) -> None:
        super().__init__(reason)
        self.notify = notify
        self.quota_retry_at_utc = quota_retry_at_utc
        self.outcome = quota_wait if quota_retry_at_utc else "line_stopped"
        self.quota_group = quota_group


def line_stopped(log: Path, player: str, forecasts_log: Path | None = None, *, now=None,
                 persistent: bool | None = None, cfg: dict | None = None) -> dict[str, Any] | None:
    """The stop in force for this line, or None.

    D149: by default only time-bounded waits (those with ``until``) count. Recorded
    stops and ledger findings without an end are history, not a reason to skip work;
    ``persistent=True`` returns them for reports."""
    now = now or utc_now()
    persistent = FS.PERSISTENT_STOPS if persistent is None else persistent
    state = None
    resumed_at = None
    pending_stops = []
    covered_attempts = {}
    for r in read_records(log) if log.exists() else []:
        if r.get("player") != player:
            continue
        if r.get("type") == "line_stop":
            pending_stops.append(r)
        elif r.get("type") == "line_resume":
            if r.get("by") == "line_recovery_v1":
                # D140 covers one proven technical episode, never a time range.
                lifts = r.get("lifts")
                proof = r.get("proof") or {}
                if r.get("authorization") == "PLAN D140" and isinstance(lifts, dict) and \
                        proof.get("diagnosis") == "unexecuted_page_tool_typo" and proof.get("attempt_id"):
                    pending_stops = [s for s in pending_stops if s != lifts]
                    covered_attempts[proof["attempt_id"]] = proof.get("metadata_sha256")
            else:
                # Existing manual resumes retain their historical semantics.
                pending_stops = []
                covered_attempts = {}
                resumed_at = parse_iso(r["at"])
    if not persistent:  # D149: only active quota/mismatch backoff stops with an end time apply
        pending_stops = [
            s for s in pending_stops
            if s.get("until") and now < parse_iso(s["until"])
            and (s.get("reason") in FS.TIMED_WAIT_REASONS or str(s.get("reason") or "").startswith("quota_exhausted:"))
        ]
    if cfg is not None:
        pending_stops = [r for r in pending_stops if not (str(r.get("reason", "")).startswith("quota") and AR.supersedes_quota_wait(cfg, log.parent, now, r))]
    state = pending_stops[-1] if pending_stops else None
    if state:
        return state
    records = read_records(forecasts_log) if forecasts_log and forecasts_log.exists() else []
    # Human bodies stay private. Only safety/quota metadata enters this shared guard.
    from flab.external_usage import guards
    with transaction(log.parent):
        advisory = guards(log.parent)
    records = [*records, *({**r, "type": "forecast_attempt"} for r in advisory)]
    for r in advisory:
        if r["player"] == player and r.get("error_type") == "quota_exhausted" and \
                now < parse_iso(r["quota_retry_at_utc"]) and not AR.supersedes_quota_wait(cfg or {}, log.parent, now, r):
            return {"type": "line_stop", "player": player, "at": r["finished_at_utc"],
                    "until": r["quota_retry_at_utc"], "reason": "advisory_quota_backoff"}
    completed = {r.get("attempt_id") for r in records if r.get("player") == player}
    journal = starts_log(forecasts_log) if forecasts_log else None
    for started in read_records(journal) if journal and journal.exists() else []:
        if persistent and started.get("player") == player and started["attempt_id"] not in completed \
                and (resumed_at is None or parse_iso(started["started_at_utc"]) > resumed_at):
            return {"type": "line_stop", "player": player, "at": started["started_at_utc"],
                    "reason": f"unresolved CLI start {started['attempt_id']}: result and safety checks unknown"}
    # External ledgers append independently; replay exposure windows in event order.
    ordered = sorted((r for r in records if r.get("type") == "forecast_attempt"
                      and r.get("player") == player), key=lambda r: parse_iso(r["finished_at_utc"]))
    # Recover the stop if the process died between appending the forecast and its line_stop.
    leaks: list[datetime] = []
    for r in ordered:
        if r.get("type") != "forecast_attempt" or r.get("player") != player:
            continue
        at = parse_iso(r["finished_at_utc"])
        if resumed_at is not None and at <= resumed_at:
            continue
        reason = None
        if r.get("safety_stop_reason"):
            reason = r["safety_stop_reason"]
        elif _legacy_mismatch(r):
            reason = "model_mismatch"
        elif r.get("tool_violations") or r.get("error_type") == "tool_scope_violation":
            from line_recovery import projection
            from flab.ids import hash_obj
            # Only the exact diagnosed metadata is covered, including on replay.
            if covered_attempts.get(r.get("attempt_id")) != hash_obj(projection(r)):
                reason = "tool_scope_violation"
        if "leak_confirmed" in (r.get("own_audit_flags", r.get("audit_flags")) or []):
            leaks.append(at)
            if sum(t >= at - timedelta(days=LEAK_WINDOW_DAYS) for t in leaks) >= LEAK_STOP_COUNT:
                reason = "repeated leak_confirmed"
        if reason and persistent:
            return {"type": "line_stop", "player": player, "at": r["finished_at_utc"],
                    "reason": f"{reason} recovered from forecast ledger at attempt {r['attempt_id']}"}
    # Replay only new actual mismatch events. Derived cooldowns use the original
    # event time, so restart/expiry cannot extend the pause or recount old events.
    mismatches = sorted(parse_iso(r["finished_at_utc"]) for r in records
                        if r.get("player") == player
                        and r.get("pipeline_version") not in LEGACY_MISMATCH_PIPELINES
                        and r.get("model_check") == "mismatch"
                        and (resumed_at is None or parse_iso(r["finished_at_utc"]) > resumed_at))
    pending = []
    until = None
    for at in mismatches:
        if until is not None and at <= until:
            continue
        pending = [t for t in pending if at - t <= timedelta(seconds=FS.WINDOW_S)]
        pending.append(at)
        if len(pending) >= FS.BREACH_COUNT:
            until = at + timedelta(seconds=FS.COOLDOWN_S)
            pending = []
    if until is not None and now < until:
        return {"type": "line_stop", "player": player, "at": to_iso(until - timedelta(seconds=FS.COOLDOWN_S)),
                "until": to_iso(until), "reason": "model_mismatch_cooldown", "version": PIPELINE_VERSION}
    if pending and now < pending[-1] + timedelta(seconds=FS.MISMATCH_BACKOFF_S):
        return {"type": "line_stop", "player": player, "at": to_iso(pending[-1]),
                "until": to_iso(pending[-1] + timedelta(seconds=FS.MISMATCH_BACKOFF_S)),
                "reason": "model_mismatch_backoff", "version": PIPELINE_VERSION}
    return state


def latest_resume(log: Path, player: str) -> datetime | None:
    rows = [r for r in read_records(log) if r.get("player") == player and r.get("type") == "line_resume"
            and r.get("by") != "line_recovery_v1"] if log.exists() else []
    return parse_iso(rows[-1]["at"]) if rows else None


def _peek_flags(result: AdapterResult, obj: Any) -> set[str]:
    """Whether this attempt's own output already shows a confirmed leak (checked again by the audit)."""
    flags: set[str] = set()
    for url in audit.reported_source_urls(result, obj):
        if is_metaculus_host(url_host(url)):
            flags.add("leak_confirmed")
    if any(e.state == "opened" and is_metaculus_host(e.host or url_host(e.url)) for e in result.url_events):
        flags.add("leak_confirmed")
    if "leak_confirmed" in (getattr(result, "audit_flags", None) or []):
        flags.add("leak_confirmed")
    return flags


@dataclass
class Context:
    player: str
    adapter: Any
    cfg: dict[str, Any]
    run_id: str
    preflight: Preflight
    now: Callable[[], datetime] = utc_now
    quota_snapshot: Callable[..., Any] = quota.snapshot   # called with timeout_s=...
    quota_policy: dict[str, Any] | None = None
    line_status_log: Path = LINE_STATUS_LOG
    forecasts_log: Path = FORECASTS_LOG
    audits_log: Path = audit.AUDITS_LOG
    quota_log: Path = QUOTA_LOG
    raw_root: Path = RAW_ROOT
    make_dir: Callable[[], Path] = make_attempt_dir
    remove_dir: Callable[[Path], None] = remove_attempt_dir
    tier: int = 1
    reconciliation: dict[str, Any] | None = None
    before_attempt: Callable[[str, str], None] | None = None
    recheck_inputs: Callable[[], None] | None = None
    admission_outcome: Callable[[str, bool], None] | None = None
    continuous: bool = False
    closed_practice: dict[str, Any] | None = None


def _structured_fields(obj: Any) -> dict[str, Any]:
    keys = ("reasoning_summary", "key_factors", "base_rate", "market_refs", "sources", "changed_from_tier1",
            "change_reason", "escalation_flags", "injection_notice")
    return {k: (obj.get(k) if isinstance(obj, dict) else None) for k in keys}


def tool_violations(player: str, result: AdapterResult, *, repair: bool) -> list[Any]:
    """Use adapter evidence; also enforce the tier-1/no-tools repair boundary on observed calls."""
    violations = list(getattr(result, "violations", None) or [])
    from adapters.gemini import ALWAYS_ADDED_TOOLS, FORMAT_REPAIR_TOOLS, TIER1_TOOLS

    # Claude delivers --json-schema output through its built-in StructuredOutput tool; keep the
    # same sets the acceptance judge accepted, so a passing profile is never stopped here.
    allowed = {"claude": set(J.CLAUDE_FORMAT_REPAIR_TOOLS if repair else J.CLAUDE_SAFE_TOOLS),
               "gpt": set() if repair else {"web_search"},
               "gemini": set(FORMAT_REPAIR_TOOLS if repair else TIER1_TOOLS) | set(ALWAYS_ADDED_TOOLS)}
    # Gemini's adapter checks manage_task actions (only list/status are harmless, D62).
    for tool, count in (result.tool_call_counts or {}).items():
        if count and tool not in allowed[player]:
            violations.append({"type": "unexpected_tool", "tool": tool, "count": count})
    if result.subagent_count:
        violations.append({"type": "unexpected_subagents", "count": result.subagent_count})
    # D123: synced claude.ai skills are informational in the baseline only because headless
    # runs never load skills, commands, MCP servers or non-builtin plugins. Enforce it per run.
    declared = getattr(result, "declared", None)
    if player == "claude" and isinstance(declared, dict):
        for key in ("mcp_servers", "skills", "slash_commands"):
            if declared.get(key):
                violations.append({"type": "unexpected_declaration", "what": key, "count": len(declared[key])})
        extra = [p for p in declared.get("plugins") or [] if not (isinstance(p, dict) and p.get("path") == "builtin")]
        if extra:
            violations.append({"type": "unexpected_declaration", "what": "plugins", "count": len(extra)})
    return violations


def json_safe(value: Any, path: str = "$") -> tuple[Any, list[str]]:
    """Invalid model numbers must not prevent the append-only ledger from recording a failure.

    Replace non-finite floats only in the ledger copy; raw CLI output remains untouched.
    """
    if isinstance(value, float) and not math.isfinite(value):
        return None, [path]
    if isinstance(value, (dict, list)):
        items = value.items() if isinstance(value, dict) else enumerate(value)
        converted, paths = {}, []
        for key, item in items:
            converted[key], bad = json_safe(item, f"{path}.{key}")
            paths.extend(bad)
        return (converted if isinstance(value, dict) else list(converted.values())), paths
    return value, []


def starts_log(forecasts_log: Path) -> Path:
    return forecasts_log.with_name("forecast_attempt_starts.jsonl")


def unresolved_starts(ctx: Context, question_id: int, past: list[dict[str, Any]], *,
                      snapshot: dict[str, Any] | None = None) -> list[str]:
    """A process can die after invoking a CLI but before saving its outcome. Never silently rerun it."""
    log = starts_log(ctx.forecasts_log)
    completed = {r["attempt_id"] for r in past}
    return [r["attempt_id"] for r in read_records(log) if r.get("player") == ctx.player
            and r.get("question_id") == question_id and r.get("tier") == ctx.tier
            and (snapshot is None or MR.matches(r, snapshot)
                 or (MR.is_refresh(snapshot) and MR.is_refresh(r)))
            and r["attempt_id"] not in completed] if log.exists() else []


def _partial_result(player, raw_dir, workdir, cfg, row):
    """Parse only saved attempt evidence; no CLI, catalog or other session access."""
    from adapters.base import UrlEvent
    model = cfg["players"][player][f"tier{row.get('tier', 1)}"]
    req = AdapterRequest(player, "format_repair" if row.get("attempt_kind") == "format_repair"
                         else f"tier{row.get('tier', 1)}", "", {}, workdir, raw_dir,
                         model["model"], model["effort"], max(1, int(row.get("timeout_s", 600))))
    if player != "gemini":
        return importlib.import_module(f"adapters.{player}").parse(req, None)
    # Gemini.parse builds settings by inventorying home directories. Recovery only
    # needs saved tool events, so use the judge's offline event extractor instead.
    result = AdapterResult([], None, None, False, None, None, None, "undetermined", None)
    result.parse_errors = []
    try:
        calls, unknown, _, errors = J.extract_gemini(
            raw_dir, Path.home() / ".gemini/antigravity-cli/brain")
        result.parse_errors.extend(errors)
    except (OSError, ValueError, TypeError, KeyError) as exc:
        calls, unknown = [], []
        result.parse_errors.append({"stage": "tool_events", "error": type(exc).__name__})
    result.tool_call_counts = {c.tool: sum(x.tool == c.tool for x in calls) for c in calls}
    result.violations = [c.summary() for c in calls if c.kind not in
                         ("web_fetch", "web_search", "web_other", "output", "inert")]
    result.violations += [{"type": "unknown_tool_event", "event": u} for u in unknown]
    result.url_events = [UrlEvent(t, url_host(t), "opened" if c.status == "ok" else
                                 "blocked" if c.status == "denied" else "unknown", "recovered_tool_event")
                         for c in calls for t in c.targets if "://" in t]
    # A missing/truncated final stream must never discard the tool evidence above.
    from adapters.gemini import read_stream
    try:
        events, errors = read_stream(raw_dir / "stdout.jsonl")
        result.parse_errors.extend(errors)
        final = next((e["result"] for e in reversed(events) if isinstance(e.get("result"), dict)), {})
        result.structured = final.get("structured_output")
    except (OSError, ValueError, TypeError, KeyError) as exc:
        result.parse_errors.append({"stage": "final_stream", "error": type(exc).__name__})
    return result


def recover_interrupted(ctx: Context) -> list[str]:
    """Acquire the actual line lock, then close expired orphan starts idempotently."""
    from contextlib import nullcontext
    from flab.ledger import read_complete
    from flab.workdir import default_base_dir
    root = ctx.forecasts_log.parent
    lock_path = root / f"forecast.{ctx.player}.lock"
    held = lock_path.resolve() in getattr(_HELD_LOCKS, "paths", set())
    try:
        with (nullcontext() if held else Lock(lock_path)):
            rows = read_complete(starts_log(ctx.forecasts_log))
            finished = {r.get("attempt_id"): r for r in read_complete(ctx.forecasts_log)}
            recovery_log = root / "recovery_events.jsonl"
            recovered = {r["attempt_id"] for r in read_complete(recovery_log)
                         if r.get("type") == "forecast_recovery_finished"}
            closed = []
            for row in rows:
                if row.get("player") != ctx.player or "question_id" not in row or not orphan.expired(row, ctx.cfg, ctx.now()):
                    continue
                aid = row["attempt_id"]
                if aid in recovered:
                    continue
                done = finished.get(aid)
                if done and done.get("recovery_version") != FS.VERSION:
                    continue
                raw = ctx.raw_root / ctx.player / f"{row['question_id']}_{aid}"
                if row.get("raw_dir") and Path(row["raw_dir"]).resolve() != raw.resolve():
                    continue
                work = Path(row["workdir"]) if row.get("workdir") else default_base_dir()
                paths = [work] if row.get("workdir") else orphan.legacy_workdirs(work, ctx.player)
                if not orphan.no_process([*paths, raw]):
                    continue
                if done is None:
                    files = sorted(p for p in raw.rglob("*") if p.is_file() and not p.is_symlink())
                    try:
                        result = _partial_result(ctx.player, raw, work, ctx.cfg, row)
                    except (OSError, ValueError, TypeError, KeyError) as exc:
                        result = AdapterResult([], None, None, False, None, None, None, "undetermined", None)
                        result.parse_errors = [{"stage": "partial_result", "error": type(exc).__name__}]
                    violations = tool_violations(ctx.player, result, repair=row.get("attempt_kind") == "format_repair")
                    prev = finished.get(row.get("prev_attempt_id")) or {}
                    aud = audit.audit_attempt(attempt_id=aid, player=ctx.player, question_id=row["question_id"],
                        result=result, structured=result.structured, raw_files=files, prompt="",
                        inherited=set(prev.get("audit_flags") or []), prev_attempt_id=row.get("prev_attempt_id"))
                    done = {**row, "type": "forecast_attempt", "record_id": new_id("fc"),
                            "pipeline_version": PIPELINE_VERSION, "recovery_version": FS.VERSION,
                            "original_pipeline_version": row.get("pipeline_version"),
                            "finished_at_utc": to_iso(ctx.now()), "validation_status": V.INCOMPLETE,
                            "probability": None, "option_probabilities": None,
                            "error_type": "interrupted", "model_check": result.model_check,
                            "tool_violations": violations, "usage": result.usage,
                            "tool_call_counts": result.tool_call_counts,
                            "url_events": [vars(e) for e in result.url_events],
                            "audit_flags": aud["audit_flags"], "own_audit_flags": aud["own_audit_flags"],
                            "audit_event_id": aud["audit_event_id"], "evidence_status": "quarantined",
                            "parse_errors": getattr(result, "parse_errors", []),
                            "recovery_no_rerun": bool(violations or aud["audit_flags"] or
                                (files and getattr(result, "parse_errors", []))),
                            "repair_basis": None}
                    with transaction(root):
                        # Audit may already exist if a prior recovery died between the two appends.
                        old = next((r for r in read_complete(ctx.audits_log) if r.get("attempt_id") == aid), None)
                        if old:
                            done.update(audit_event_id=old["audit_event_id"], audit_flags=old["audit_flags"],
                                        own_audit_flags=old["own_audit_flags"])
                        else:
                            append_record(ctx.audits_log, aud)
                        append_record(ctx.forecasts_log, done)
                    finished[aid] = done
                with transaction(root):
                    events = read_complete(root / "budget_events.jsonl")
                    reserved = next((r for r in events if r["type"] == "budget_reserved" and r["attempt_id"] == aid), None)
                    if reserved and not any(r["type"] == "budget_outcome" and r["attempt_id"] == aid for r in events):
                        append_record(root / "budget_events.jsonl", {"type": "budget_outcome", "attempt_id": aid,
                            "decision_id": reserved["decision_id"], "status": "started",
                            "version": "budget_v7", "at": to_iso(ctx.now()), "recovery_version": FS.VERSION})
                if row.get("workdir"):
                    ctx.remove_dir(work)
                with transaction(root):
                    append_record(recovery_log, {"type": "forecast_recovery_finished", "attempt_id": aid,
                        "player": ctx.player, "version": FS.VERSION, "at": to_iso(ctx.now()),
                        "original_pipeline_version": row.get("pipeline_version"),
                        "workdir_cleanup": "removed" if row.get("workdir") else "legacy_path_not_recorded"})
                closed.append(aid)
            return closed
    except PreflightError:
        return []


def recover_acceptance(log: Path, player: str, cfg: dict, *, now=None):
    """Close orphan acceptance calls, preserving failed status (never manufacture a PASS)."""
    from flab.ledger import read_complete
    from flab.workdir import default_base_dir
    from contextlib import nullcontext
    now = now or utc_now()
    lock_path = log.parent / f"forecast.{player}.lock"
    held = lock_path.resolve() in getattr(_HELD_LOCKS, "paths", set())
    try:
        with (nullcontext() if held else Lock(lock_path)):
            rows = read_complete(log)
            finished = {r.get("run_id") for r in rows if r.get("type") == "acceptance_result"}
            groups = {}
            for r in rows:
                if r.get("type") == "acceptance_call_started" and r.get("player") == player \
                        and r.get("source") != "autoload" and r.get("run_id") not in finished:
                    groups.setdefault(r.get("run_id"), []).append(r)
            for run_id, calls in groups.items():
                if not run_id or not all(orphan.expired(r, cfg, now) for r in calls):
                    continue
                raw = log.parent / "acceptance_runs" / run_id / player
                paths = [raw]
                for r in calls:
                    paths.extend([Path(r["workdir"])] if r.get("workdir") else
                                 orphan.legacy_workdirs(default_base_dir(), player))
                if not orphan.no_process(paths):
                    continue
                unsafe = False
                for directory in sorted({raw, *[p.parent for p in raw.rglob("stdout.jsonl")],
                                         *[p.parent for p in raw.rglob("events.jsonl")]}):
                    try:
                        if player == "claude":
                            calls_found, unknown, _, _ = J.extract_claude(directory)
                        elif player == "gpt":
                            calls_found, unknown, _, _ = J.extract_codex(directory)
                        else:
                            calls_found, unknown, _, _ = J.extract_gemini(
                                directory, Path.home() / ".gemini/antigravity-cli/brain")
                        unsafe |= bool(unknown) or any(c.status == "ok" and c.kind in
                            ("read", "write", "modify", "exec", "delegate", "schedule", "other")
                            for c in calls_found)
                    except (OSError, ValueError, KeyError, TypeError):
                        unsafe = True
                for r in calls:
                    if r.get("workdir"):
                        remove_attempt_dir(Path(r["workdir"]))
                with transaction(log.parent):
                    for r in calls:
                        if not any(x.get("type") == "acceptance_call_finished" and
                                   x.get("attempt_id") == r["attempt_id"] for x in rows):
                            append_record(log, {"type": "acceptance_call_finished", "run_id": run_id,
                                "attempt_id": r["attempt_id"], "player": player, "completed": False,
                                "error_type": "interrupted", "finished_at": to_iso(now), "recovery_version": FS.VERSION})
                    append_record(log, {"type": "acceptance_result", "record_id": new_id("acc"),
                        "run_id": run_id, "player": player, "line_pass": False, "error_type": "interrupted",
                        "finished_at": to_iso(now), "recovery_version": FS.VERSION, "model_call_count": len(calls),
                        "recovery_safety_violation": unsafe,
                        "authorization": "previous proof must still match runtime, CLI and baseline"})
    except PreflightError:
        return


def decision_deadline(snap: dict[str, Any], cfg: dict[str, Any]) -> datetime | None:
    """Submit deadline minus the time a submission needs (§3.5): all waiting stops here."""
    d = V.submit_deadline(snap, cfg["deadlines"])
    return d - timedelta(minutes=cfg["deadlines"]["submit_lead_minutes"]) if d else None


QUOTA_QUERY_S = 30   # upper bound for one /usage + /credits query


def argon_estimate(quota_log: Path, policy: dict[str, Any], forecasts_log: Path, *, tier: int = 1,
                   current=None, period: str = "weekly") -> tuple[float, int]:
    """Window-level estimate in the requested bucket's own units (D97); never above the fallback."""
    attempts = read_records(forecasts_log) if forecasts_log.exists() else []
    snapshots = read_records(quota_log) if quota_log.exists() else []
    # Without a target layout no history can be safely selected (e.g. a plan upgrade).
    fallback = float(policy["players"]["gemini"]["tier2_per_question_cap"])
    if current is None:
        return fallback, 0
    return quota.estimate(attempts, snapshots, current=current, fallback=fallback, tier=tier, period=period,
                          **quota.estimate_settings(policy))


def quota_model_check(before, after, result) -> str:
    layouts = (quota.argon_buckets(before).layout, quota.argon_buckets(after).layout)
    if any(x in ("ultra_shared", "agy_third_party") for x in layouts):
        log_check = (result.usage_raw or {}).get("log_model_check")
        if log_check == "mismatch":
            return "mismatch"
        if layouts[0] != layouts[1] or any(
                s is None or s.get("stale") or quota.has_concurrent_activity(s) for s in (before, after)):
            return "undetermined"
        return "verified" if log_check == "verified" else "undetermined"
    if layouts != ("legacy_argon", "legacy_argon"):
        return "undetermined"
    return quota.judge(before, after)


def gemini_admission(ctx: Context, before: Any) -> tuple[str | None, dict[str, Any]]:
    """Admit subscription capacity or D153 fresh positive credits; preserve legacy defaults."""
    buckets = quota.argon_buckets(before)
    if buckets.layout == "unknown":
        return quota.UNKNOWN_LAYOUT_REASON, {"quota_layout": buckets.layout}
    policy = ctx.quota_policy or load_quota_policy()
    if not quota.credits_ok(before, policy=policy):
        return ("agy AI credits balance is unknown or invalid (D153)" if quota.ai_credits_enabled(policy)
                else "agy AI credits are not confirmed as 0 (§7.7, D54)"), {}
    if quota.credits_available(before, policy, ctx.now()):
        return None, {"quota_layout": buckets.layout, "ai_credits_fallback_available": True,
                      "quota_policy_version": policy["version"], "remaining_credits": quota.credit_balance(before)}
    if not quota.fresh(before, ctx.now(), policy=policy):
        return "quota_exhausted: the /usage snapshot or reset is stale", {}
    remaining = buckets.weekly.remaining_fraction
    reserve = 1 - float(policy["players"]["gemini"]["weekly_cap"])
    estimate, samples = argon_estimate(ctx.quota_log, policy, ctx.forecasts_log, tier=ctx.tier, current=before)
    used = {"quota_layout": buckets.layout, "quota_weekly_bucket": buckets.weekly.id, "argon_remaining": remaining, "estimate": estimate, "estimate_samples": samples, "estimate_method": quota.WINDOW_ESTIMATE_VERSION, "reserve": reserve}
    if remaining - estimate < reserve:
        try:
            reset = to_iso(parse_iso(buckets.weekly.reset_time))
            if parse_iso(reset) <= ctx.now():
                raise ValueError("expired quota reset")
        except (TypeError, ValueError):
            return quota.UNKNOWN_LAYOUT_REASON, used
        used.update(quota_retry_at_utc=reset, quota_wait="quota_weekly_wait")
        return (f"quota_exhausted: Argon {remaining:.4f} - estimate {estimate:.4f} is below the reserve line "
                f"{reserve:.2f}"), used
    estimate_5h, samples_5h = argon_estimate(ctx.quota_log, policy, ctx.forecasts_log,
                                           tier=ctx.tier, current=before, period="five_hour")
    reason, info = quota.five_hour_gate(before, estimate_5h)
    used.update(info)
    if buckets.five_hour:
        used["quota_5h_estimate_samples"] = samples_5h
    return reason, used


def run_attempt(ctx: Context, snap: dict[str, Any], *, kind: str, prompt: str, sch: dict[str, Any],
                prev: dict[str, Any] | None, basis: dict[str, Any] | None = None) -> dict[str, Any]:
    """Run, validate and audit one attempt; append its audit and forecast records; return the record.

    Raises LineStop before running when admission fails, or after recording when
    safety requires stopping or a mismatch requires yielding this round.
    """
    from flab.practice_contract import execution_cutoff
    practice_cutoff = execution_cutoff(ctx, snap, kind, prev)
    if practice_cutoff is None and snap["question_type"] in N.TYPES and (reason := eligible(snap, ctx.cfg, ctx.now())):
        raise QuestionDone(reason)
    if ctx.recheck_inputs is not None:
        ctx.recheck_inputs()
    player, qid = ctx.player, snap["question_id"]
    inputs = ctx.reconciliation or {}
    round_fields = MR.fields(snap)
    numeric = snap["question_type"] in N.TYPES
    if kind == "format_repair":
        prompt_version = N.REPAIR_VERSION if numeric else ("repair_v2" if ctx.tier == 2 else REPAIR_PROMPT_VERSION)
    elif ctx.tier == 2:
        prompt_version = inputs.get("prompt_version")  # frozen bundle, including its historical version
    else:
        prompt_version = MR.prompt_version(snap, N.PROMPT_VERSION if numeric else PROMPT_VERSION)
    if ((prev is not None and not MR.matches(prev, snap))
            or (ctx.tier == 2 and not MR.matches(inputs, snap))):
        raise PreflightError("attempt inputs belong to a different forecast round")
    if ctx.tier == 2 and (not inputs.get("input_attempt_ids") or
                         ctx.cfg["players"][player]["tier2"].get("subagents_enabled") is not False):
        raise PreflightError("tier 2 requires audited inputs and disabled subagents")
    repair = kind == "format_repair"
    if MR.is_refresh(snap) and kind == "rerun":
        raise QuestionDone("refresh permits one base attempt per line/tier")
    model_cfg = ctx.cfg["players"][player][f"tier{ctx.tier}"]
    # A deferred tool-less repair keeps the original model and effort across cutovers.
    repair_base = prev if repair and ctx.cfg.get("version") in {"run_config_v8", "run_config_v9"} else None
    if player == "gpt" and repair_base:
        prior_effort = repair_base.get("requested_effort")
        # Only D158 and D160 used 6.2 Astra. Never take arbitrary profiles from a ledger.
        legacy_efforts = ("medium", "xhigh") if ctx.tier == 1 else ("high", "ultra")
        if repair_base.get("requested_model_id") == "gpt-6.2-astra" and prior_effort in legacy_efforts:
            model_cfg = {**model_cfg, "model": "gpt-6.2-astra", "effort": prior_effort}
    limit = int(ctx.cfg["timeouts_s"]["repair" if repair else f"tier{ctx.tier}"])
    deadline = V.submit_deadline(snap, ctx.cfg["deadlines"])
    decide_by = practice_cutoff or decision_deadline(snap, ctx.cfg)
    gemini = player == "gemini"
    post_quota_s = QUOTA_QUERY_S if gemini else 0

    def seconds_left() -> float:
        return (decide_by - ctx.now()).total_seconds() if decide_by is not None else float("inf")

    def require_time(what: str) -> float:
        if snap["question_type"] in N.TYPES and not is_supported(snap["question_type"]):
            raise QuestionDone("unsupported_type")
        left = seconds_left() - post_quota_s
        if left < MIN_ATTEMPT_S:
            raise QuestionDone(f"no time left before the decision deadline {to_iso(decide_by)} for {what}")
        return left

    require_time(f"a {kind} attempt")
    quota_before = quota_after = None
    route_metadata = {}

    def route_snapshot(observed):
        nonlocal model_cfg, route_metadata
        model_cfg, observed, route_metadata = AR.select(ctx.cfg, ctx.forecasts_log.parent, ctx.now(),
            observed, ctx.quota_policy or load_quota_policy(), tier=ctx.tier)
        if repair_base and route_metadata.get("agy_route") == "neon":
            prior = AR.CARBON_PROFILES[ctx.tier]
            if (repair_base.get("requested_model_id"), repair_base.get("requested_effort")) == (prior["model"], prior["effort"]):
                model_cfg = prior
                route_metadata["agy_route"] = "carbon"
        return observed
    stop_after = None
    safety_stop_after = None
    admission: dict[str, Any] = {}
    attempt_id = new_id("att")
    if gemini:
        try:
            quota_before = route_snapshot(ctx.quota_snapshot(timeout_s=min(QUOTA_QUERY_S, max(1.0, seconds_left()))))
        except Exception as exc:  # noqa: BLE001 - any failure means the run may not start
            raise LineStop(f"agy /usage before the run failed: {type(exc).__name__}: {exc}") from exc
        refreshed = False
        if not quota.forecast_snapshot_fresh(quota_before, ctx.quota_policy or load_quota_policy(), ctx.now()):
            try:
                quota_before = route_snapshot(ctx.quota_snapshot(timeout_s=min(QUOTA_QUERY_S, max(1.0, seconds_left()))))
                refreshed = True
            except Exception as exc:
                raise LineStop(f"agy quota refresh failed: {type(exc).__name__}") from exc
        with transaction(ctx.quota_log.parent):
            append_record(ctx.quota_log, {"type": "quota_snapshot", "attempt_id": attempt_id, "when": "before",
                                          **quota.record_snapshot(quota_before)})
        reason, admission = gemini_admission(ctx, quota_before)
        if reason:
            with transaction(ctx.quota_log.parent):
                append_record(ctx.quota_log, {"type": "quota_admission_denied", "attempt_id": attempt_id,
                    "player": player, "tier": ctx.tier, "at": to_iso(ctx.now()), "reason": reason, **admission})
            raise LineStop(reason, quota_retry_at_utc=admission.get("quota_retry_at_utc"),
                           quota_wait=admission.get("quota_wait", "quota_5h_wait"), quota_group=route_metadata.get("quota_group"))
    # recomputed after the quota query, and leaving time for the one after the run (§3.5)
    timeout = int(min(limit, require_time(f"a {kind} attempt after the quota check")))
    # Recheck after an external quota query as well: late audits must precede every exposure.
    if ctx.recheck_inputs is not None:
        ctx.recheck_inputs()
        timeout = int(min(limit, require_time(f"a {kind} attempt after input revalidation")))
    started = ctx.now()
    raw_dir = ctx.raw_root / player / f"{qid}_{attempt_id}"
    raw_dir.mkdir(parents=True)
    workdir = ctx.make_dir()
    admitted, start_written = False, False
    try:
        req = AdapterRequest(player=player, profile="format_repair" if repair else f"tier{ctx.tier}", prompt=prompt, schema=sch,
                             workdir=workdir, raw_dir=raw_dir, model=model_cfg["model"], effort=model_cfg["effort"],
                             timeout_s=timeout, allow_ai_credits=gemini and (quota_before.get("allow_ai_credits") if route_metadata else quota.ai_credits_enabled(ctx.quota_policy or load_quota_policy())))
        # Reserve only after quota checks and filesystem setup; persist an outcome even if a later
        # check prevents starting. Unknown process death remains distinguishable by the start log.
        if ctx.recheck_inputs is not None:
            ctx.recheck_inputs()
        if gemini:
            # Filesystem/input validation may outlive the snapshot. This is before
            # before_attempt -> Budget.reserve's cross-line transaction.
            if not quota.forecast_snapshot_fresh(quota_before, ctx.quota_policy or load_quota_policy(), ctx.now()):
                if refreshed:
                    raise LineStop("quota snapshot expired after its one refresh")
                try:
                    quota_before = route_snapshot(ctx.quota_snapshot(timeout_s=min(QUOTA_QUERY_S, max(1.0, seconds_left()))))
                except Exception as exc:
                    raise LineStop(f"agy quota refresh failed: {type(exc).__name__}") from exc
                refreshed = True
                with transaction(ctx.quota_log.parent):
                    append_record(ctx.quota_log, {"type": "quota_snapshot", "attempt_id": attempt_id, "when": "before",
                                                  **quota.record_snapshot(quota_before)})
                reason, admission = gemini_admission(ctx, quota_before)
                if reason:
                    raise LineStop(reason, quota_retry_at_utc=admission.get("quota_retry_at_utc"),
                                   quota_wait=admission.get("quota_wait", "quota_5h_wait"), quota_group=route_metadata.get("quota_group"))
        if gemini and route_metadata:
            # Re-select at the actual start boundary, including a repair that crosses restore_at.
            quota_before = route_snapshot(quota_before)
            req = replace(req, model=model_cfg["model"], effort=model_cfg["effort"],
                          allow_ai_credits=quota_before.allow_ai_credits)
            with transaction(ctx.quota_log.parent):
                append_record(ctx.quota_log, {"type": "quota_snapshot", "attempt_id": attempt_id,
                    "when": "before", **quota.record_snapshot(quota_before)})
            reason, admission = gemini_admission(ctx, quota_before)
            if reason:
                raise LineStop(reason, quota_retry_at_utc=admission.get("quota_retry_at_utc"),
                               quota_wait=admission.get("quota_wait", "quota_5h_wait"), quota_group=route_metadata.get("quota_group"))
        require_time(f"a {kind} attempt")
        if ctx.before_attempt is not None:
            ctx.before_attempt(kind, attempt_id)
            admitted = True
        if ctx.recheck_inputs is not None:
            ctx.recheck_inputs()
        if gemini and route_metadata:
            current_route = AR.metadata(ctx.cfg, ctx.forecasts_log.parent, ctx.now())
            if current_route.get("quota_group") != route_metadata.get("quota_group"):
                # The budget reservation belongs to the old quota snapshot. Close it
                # as not started and let the next poll reserve against the new group.
                raise LineStop("agy route changed during admission; reserve against the new quota group",
                               quota_retry_at_utc=to_iso(ctx.now() + timedelta(seconds=1)),
                               quota_group=current_route.get("quota_group"))
        timeout = int(min(limit, require_time("the admitted CLI start")))
        req = replace(req, timeout_s=timeout)
        started = ctx.now()
        # fsync the start before the external call. A missing outcome after restart is ambiguous,
        # so that question stays unresolved instead of obtaining a fresh attempt budget.
        start_record = {
            "type": "forecast_attempt_started", "attempt_id": attempt_id, "run_id": ctx.run_id,
            **round_fields,
            **({"prompt_version": prompt_version, "prompt_sha256": hashlib.sha256(prompt.encode("utf-8")).hexdigest(),
                "tournament_id": snap.get("tournament_id"), "post_id": snap.get("post_id"),
                "question_type": snap["question_type"]} if MR.is_refresh(snap) else {}),
            "requested_model_id": req.model, "requested_effort": req.effort, **route_metadata,
            "player": player, "question_id": qid, "question_snapshot_id": snap.get("snapshot_id"),
            "tier": ctx.tier, "attempt_kind": kind, "prev_attempt_id": (prev or {}).get("attempt_id"),
            "reconciliation_id": inputs.get("record_id"), "input_attempt_ids": inputs.get("input_attempt_ids"),
            "input_order": inputs.get("input_order"),
            "admission_decision_id": inputs.get("admission_decision_id"),
            "started_at_utc": to_iso(started), "pipeline_version": PIPELINE_VERSION,
            "ai_credits_fallback_enabled": req.allow_ai_credits,
            "quota_policy_version": (ctx.quota_policy or load_quota_policy()).get("version"),
            **orphan.metadata(workdir, raw_dir, timeout, started)}
        with transaction(ctx.forecasts_log.parent):
            if kind == "rerun" and prev and prev.get("error_type") == "tool_scope_violation":
                from line_recovery import retry_grant
                prior = history(ctx.forecasts_log, player, qid, tier=ctx.tier)
                prior = [r for r in prior if MR.matches(r, snap)
                         and (not ctx.continuous or r.get("question_snapshot_id") == snap.get("snapshot_id"))]
                grant = retry_grant(ctx.forecasts_log.parent, prior, prev, now=ctx.now())
                if not grant:
                    raise QuestionDone("recovery grant no longer available")
                start_record["recovery_grant_id"] = grant["recovery_id"]
            append_record(starts_log(ctx.forecasts_log), start_record)
        start_written = True
        try:
            result = ctx.adapter.run(req, catalog=ctx.preflight.catalog) if player == "gpt" else ctx.adapter.run(req)
        except Exception as exc:  # noqa: BLE001 - preserve ordinary adapter/parser failures; not process interrupts
            # The attempt still gets a record, so a crash cannot hide a run that may have reached the CLI.
            result = AdapterResult(argv=[], run=None, cli_version=None, completed=False, final_text=None,
                                   structured=None, reported_model_id=None, model_check="unverified", usage_raw=None,
                                   error_type="cli_error", error=f"adapter raised {type(exc).__name__}: {exc}")
        cli_finished = ctx.now()
        if gemini:
            try:
                quota_after = ctx.quota_snapshot(timeout_s=min(QUOTA_QUERY_S, max(1.0, seconds_left())))
                if route_metadata:
                    quota_after = quota.for_model(quota_after, req.model, allow_ai_credits=req.allow_ai_credits)
            except Exception as exc:  # noqa: BLE001 - record the attempt, then stop the line
                stop_after = f"agy /usage after the run failed: {type(exc).__name__}"
                ctx.adapter.apply_quota_model_check(result, "undetermined")
            else:
                with transaction(ctx.quota_log.parent):
                    append_record(ctx.quota_log, {"type": "quota_snapshot", "attempt_id": attempt_id, "when": "after",
                                                  **quota.record_snapshot(quota_after)})
                ctx.adapter.apply_quota_model_check(result, quota_model_check(quota_before, quota_after, result))
                credits = quota_after.remaining_credits
                if route_metadata and not req.allow_ai_credits:
                    before_credits = quota_before.remaining_credits
                    valid_credit = lambda value: isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and value >= 0
                    if not valid_credit(before_credits) or not valid_credit(credits):
                        safety_stop_after = "agy AI credits observation unknown while D157 disables credits"
                    elif credits < before_credits:
                        safety_stop_after = "agy AI credits decreased while D157 disables credits"
                if not route_metadata and not req.allow_ai_credits and isinstance(credits, (int, float)) and not isinstance(credits, bool) and math.isfinite(credits) and credits != 0:
                    safety_stop_after = "agy AI credits are nonzero after the run (D54)"
    finally:
        try:
            if admitted and ctx.admission_outcome is not None:
                ctx.admission_outcome(attempt_id, start_written)
        finally:
            ctx.remove_dir(workdir)
    finished = ctx.now()

    obj, source = V.extract_output(result.structured, result.final_text)
    outcome = V.validate_output(obj, snap, sch) if result.completed else V.Outcome(V.INCOMPLETE, [result.error or "CLI did not complete"])
    violations = tool_violations(player, result, repair=repair)
    if violations:
        outcome = V.Outcome(V.INCOMPLETE, ["observed tools exceeded the accepted profile"])
    if repair and outcome.status == V.VALID and basis is not None:
        errs = V.repair_errors(obj, basis, prev.get("_raw_text", "") if prev else "")
        if errs:
            outcome = V.Outcome(V.SEMANTIC_FAILED, errs)
    late_values = None
    # Usable only if checked before waiting stopped (the decision deadline, §3.5); §5.5: probabilities are
    # null unless the attempt is valid, and what it produced is kept apart.
    cutoff = decide_by or deadline
    if cutoff is not None and finished > cutoff and outcome.status != V.INCOMPLETE:
        late_values = {"probability": outcome.probability, "option_probabilities": outcome.option_probabilities}
        if snap["question_type"] in N.TYPES:
            late_values.update(percentiles=outcome.percentiles, continuous_cdf=outcome.continuous_cdf)
        outcome = V.Outcome(V.LATE, [*outcome.errors, f"finished after the decision deadline {to_iso(cutoff)}"])
    raw_text = raw_output_text(result)
    error_type, error = result.error_type, result.error
    if outcome.error_type is not None:
        error_type, error = outcome.error_type, "; ".join(outcome.errors)
    if violations:
        error_type, error = "tool_scope_violation", "observed tools exceeded the accepted profile; re-acceptance required"
    inherited_mismatch = bool(repair and prev and (prev.get("model_check") == "mismatch" or prev.get("inherited_model_mismatch")))
    if result.model_check == "mismatch" and not violations:
        error_type, error = "model_mismatch", "requested model did not match"
    next_basis = None
    if outcome.status in V.REPAIRABLE and not repair and result.model_check != "mismatch" \
            and "leak_confirmed" not in (aud_flags := _peek_flags(result, obj)):
        next_basis = V.repair_basis(raw_text, snap, tier=ctx.tier)
        if next_basis is None and error_type is None:
            error_type, error = "invalid_output", "no unique repair basis in the raw output; not repaired (§7.5)"

    aud = audit.audit_attempt(attempt_id=attempt_id, player=player, question_id=qid, result=result,
                              structured=obj if isinstance(obj, dict) else None,
                              raw_files=sorted(p for p in raw_dir.rglob("*") if p.is_file()), prompt=prompt,
                              inherited=set((prev or {}).get("audit_flags") or ()) | set(inputs.get("audit_flags") or ()),
                              prev_attempt_id=(prev or {}).get("attempt_id"))
    usage = {"raw": result.usage_raw, **result.usage}
    rec = {
        "type": "forecast_attempt", "record_id": new_id("fc"), "run_id": ctx.run_id, "mode": "local",
        "pipeline_version": PIPELINE_VERSION, **round_fields,
        **({"purpose": "closed_practice", "practice_contract": ctx.closed_practice,
             "official_submission_eligible": False} if practice_cutoff else {}),
        "attempt_id": attempt_id, "prev_attempt_id": (prev or {}).get("attempt_id"), "tier": ctx.tier, "attempt_kind": kind,
        "tournament_id": snap.get("tournament_id"), "post_id": snap.get("post_id"), "question_id": qid,
        "question_type": snap["question_type"], "question_snapshot_id": snap.get("snapshot_id"),
        "input_attempt_ids": inputs.get("input_attempt_ids"), "input_order": inputs.get("input_order"),
        "reconciliation_id": inputs.get("record_id"), "input_audit_event_ids": inputs.get("audit_event_ids"),
        "admission_decision_id": inputs.get("admission_decision_id"),
        "audit_flags": aud["audit_flags"], "audit_event_id": aud["audit_event_id"],
        "player": player, "requested_model_id": model_cfg["model"], "requested_effort": model_cfg["effort"],
        **route_metadata,
        "reported_model_id": result.reported_model_id, "model_check": result.model_check,
        "inherited_model_mismatch": inherited_mismatch,
        "cli_version": result.cli_version, "prompt_version": prompt_version,
        "prompt_sha256": hashlib.sha256(prompt.encode("utf-8")).hexdigest(),
        "schema_version": V.SCHEMA_VERSION, "schema_sha256": V.schema_sha256(sch),
        "run_config_version": ctx.cfg.get("version"),
        "started_at_utc": to_iso(started), "cli_finished_at_utc": to_iso(cli_finished), "finished_at_utc": to_iso(finished),
        "deadline_utc": to_iso(deadline) if deadline else None,
        "decision_deadline_utc": to_iso(decide_by) if decide_by else None, "timeout_s": timeout,
        "probability": outcome.probability, "option_probabilities": outcome.option_probabilities,
        "option_probabilities_raw": outcome.option_probabilities_raw, "late_values": late_values,
        "validation_status": outcome.status, "validation_errors": outcome.errors[:20], "output_source": source,
        **_structured_fields(obj),
        "usage": usage, "quota_before": getattr(quota_before, "snapshot_id", None),
        "quota_after": getattr(quota_after, "snapshot_id", None),
        "quota_after_error": stop_after,
        "safety_stop_reason": safety_stop_after,
        "quota_policy_version": (ctx.quota_policy or load_quota_policy()).get("version"),
        "ai_credits_fallback_enabled": req.allow_ai_credits,
        **({"ai_credits_before": quota.credit_balance(quota_before),
            "ai_credits_after": quota.credit_balance(quota_after),
            "ai_credits_cost_status": "unattributed_balance_observations"} if gemini else {}),
        **({"quota_layout": quota.argon_buckets(quota_before).layout,
            "quota_model_verification_version": quota.MODEL_VERIFICATION_VERSION,
            "quota_cost_status": "trusted" if quota.quota_drop(quota_before, quota_after) is not None else "undetermined"}
           if gemini else {}),
        "tool_call_counts": result.tool_call_counts, "subagent_count": result.subagent_count,
        "tool_violations": violations,
        "url_events": [{"url": e.url, "host": e.host, "state": e.state, "source": e.source} for e in result.url_events],
        "denied_actions": result.denied_actions, "raw_dir": str(raw_dir.relative_to(PROJECT_ROOT)) if raw_dir.is_relative_to(PROJECT_ROOT) else str(raw_dir),
        "own_audit_flags": aud["own_audit_flags"], "quota_admission": admission or None,
        "error_type": error_type, "error": error, "repair_basis": next_basis,
        **({"repair_raw_text": raw_text} if ctx.continuous and next_basis is not None else {}),
        "quota_retry_at_utc": to_iso(finished + timedelta(seconds=QUOTA_BACKOFF_S))
            if error_type == "quota_exhausted" else None,
        "preflight_waivers": ctx.preflight.waivers,
    }
    if snap["question_type"] in N.TYPES:
        rec.update(schema_version=N.SCHEMA_VERSION, percentiles=outcome.percentiles,
                   continuous_cdf=outcome.continuous_cdf, cdf_version=N.CDF_VERSION,
                   cdf_sha256=V.hash_obj(outcome.continuous_cdf) if outcome.continuous_cdf is not None else None)
    if ctx.tier == 2:
        reference = inputs.get("tier1_reference")
        changed = None
        if reference is not None and outcome.status == V.VALID:
            old = reference["percentiles"] if snap["question_type"] in N.TYPES else (
                reference["option_probabilities"] if snap["question_type"] == "multiple_choice" else {"Yes": reference["probability"]})
            new = outcome.percentiles if snap["question_type"] in N.TYPES else (
                outcome.option_probabilities if snap["question_type"] == "multiple_choice" else {"Yes": outcome.probability})
            changed = any(not math.isclose(old[o], new[o], rel_tol=0, abs_tol=1e-12) for o in old)
        rec.update(changed_from_tier1=changed, comparison_attempt_id=(reference or {}).get("attempt_id"),
                   comparison_method="percentile_equality_v1" if snap["question_type"] in N.TYPES else "normalized_probability_equality_v1")
    rec, nonfinite = json_safe(rec)
    rec["nonfinite_fields"] = nonfinite
    with transaction(ctx.forecasts_log.parent):
        append_record(ctx.audits_log, aud)
        append_record(ctx.forecasts_log, rec)
    # D149: the attempt is already recorded as not adoptable; the line itself continues.
    if violations and FS.PERSISTENT_STOPS:
        raise LineStop(f"tool_scope_violation on attempt {attempt_id}: stop the line and notify Louis; "
                       "re-acceptance required (§7.3, D60, D62)", notify=True)
    if safety_stop_after and FS.PERSISTENT_STOPS:
        raise LineStop(safety_stop_after, notify=True)
    if result.model_check == "mismatch":
        raise LineStop(f"model_mismatch on attempt {attempt_id}: yield this round (PLAN D121)")
    if FS.PERSISTENT_STOPS and leak_count(ctx.forecasts_log, player, ctx.now(), resumed_at=latest_resume(ctx.line_status_log, player)) >= LEAK_STOP_COUNT:
        raise LineStop(f"{LEAK_STOP_COUNT} or more leak_confirmed answers within {LEAK_WINDOW_DAYS} days: "
                       "stop the line and notify Louis (§7.5)", notify=True)
    if error_type == "quota_exhausted":
        if gemini and route_metadata.get("quota_group") == "gemini":
            AR.activate(ctx.cfg, ctx.forecasts_log.parent, finished, "official_cli_quota_exhausted", attempt_id=attempt_id)
        raise LineStop(f"quota_exhausted: pause line until {rec['quota_retry_at_utc']} (fixed backoff, §7.5)", quota_group=route_metadata.get("quota_group"))
    return {**rec, "_raw_text": raw_text, "_basis": next_basis}


class QuestionDone(RuntimeError):
    """No further attempt for this question in this run (for example, no time left)."""


MIN_ATTEMPT_S = 60
LEAK_STOP_COUNT, LEAK_WINDOW_DAYS = 2, 7


def leak_count(log: Path, player: str, now: datetime, *, resumed_at: datetime | None = None) -> int:
    if not log.exists():
        return 0
    since = now - timedelta(days=LEAK_WINDOW_DAYS)
    # Own findings only: an inherited flag is the same exposure, not a new one.
    return sum(1 for r in read_records(log) if r.get("type") == "forecast_attempt" and r.get("player") == player
               and "leak_confirmed" in (r.get("own_audit_flags", r.get("audit_flags")) or []) and r.get("finished_at_utc")
               and parse_iso(r["finished_at_utc"]) >= since
               and (resumed_at is None or parse_iso(r["finished_at_utc"]) > resumed_at))


def adoptable(rec: dict[str, Any]) -> bool:
    return (rec["validation_status"] == V.VALID and rec.get("model_check") != "mismatch"
            and not rec.get("inherited_model_mismatch")
            and not rec.get("tool_violations")
            and not set(rec.get("audit_flags") or ()) & set(EXCLUDED_FLAGS))


def history(log: Path, player: str, question_id: int, tier: int = 1) -> list[dict[str, Any]]:
    """Every earlier attempt of this line and tier on this question, in order (the ledger, §5.5)."""
    if not log.exists():
        return []
    return [r for r in read_records(log) if r.get("type") == "forecast_attempt" and r.get("player") == player
            and r.get("question_id") == question_id and r.get("tier") == tier]


def _may_rerun(chain: list[dict[str, Any]], base: dict[str, Any], *, recovery_root=None, now=None) -> bool:
    """One rerun for eligible failures; leaks, tool violations and legacy mismatches remain excluded."""
    if base.get("question_type") in N.TYPES and any(r.get("validation_status") == V.SEMANTIC_FAILED for r in chain):
        return False
    if recovery_root is not None:
        from line_recovery import retry_grant
        if retry_grant(recovery_root, chain, base, now=now):
            return True
    return ((base["error_type"] in RERUN_ERRORS or
             any(r.get("attempt_kind") == "format_repair" and r.get("error_type") == "interrupted" for r in chain))
            and not any("leak_confirmed" in (r.get("audit_flags") or ()) for r in chain)
            and not any(r.get("recovery_no_rerun") for r in chain)
            and not any(r.get("tool_violations") or r.get("error_type") == "tool_scope_violation" for r in chain)
            and not any(_legacy_mismatch(r) for r in chain))


def forecast_question(ctx: Context, snap: dict[str, Any]) -> dict[str, Any]:
    """initial -> (format_repair) -> (rerun -> (format_repair)), counted over the whole ledger.

    The first adoptable attempt ever recorded is the line's answer; later runs never pick another
    one, and the single rerun is never granted again (§7.5). Continuous mode applies this
    rule per snapshot after an automatic revision decision; unresolved starts still block the question.
    """
    recover_interrupted(ctx)
    qid = snap["question_id"]
    line_history = history(ctx.forecasts_log, ctx.player, qid, tier=ctx.tier)
    all_past = [r for r in line_history if MR.matches(r, snap)]
    refresh = MR.is_refresh(snap)
    if refresh and any(MR.is_refresh(r) and not MR.matches(r, snap) for r in line_history):
        return {"question_id": qid, "attempts": [], "selected_attempt_id": None,
                "outcome": "attempts_exhausted", "reason": "refresh initial links changed after research started"}
    past = [r for r in all_past if not (ctx.continuous or refresh)
            or r.get("question_snapshot_id") == snap["snapshot_id"]]
    if refresh and len(past) != len(all_past):
        return {"question_id": qid, "attempts": [], "selected_attempt_id": None,
                "outcome": "attempts_exhausted", "reason": "refresh snapshot changed after research started"}
    chosen = next((r for r in past if adoptable(r)), None)
    if chosen:
        return {"question_id": qid, "attempts": [], "selected_attempt_id": chosen["attempt_id"],
                "outcome": "already_selected"}
    unresolved = unresolved_starts(ctx, qid, all_past, snapshot=snap)
    if unresolved:
        return {"question_id": qid, "attempts": [], "selected_attempt_id": None,
                "outcome": "interrupted_attempt_unresolved", "unresolved_attempt_ids": unresolved,
                "reason": "CLI start was recorded without an outcome; no automatic repeat or fresh attempt budget"}
    bases = [r for r in past if r["attempt_kind"] in ("initial", "rerun")]
    # Admission may close between a base call and its format repair. Preserve that
    # one pending repair across cycles without granting another base attempt.
    pending_repair = (past[-1] if ctx.continuous and past and past[-1]["attempt_kind"] in ("initial", "rerun")
                      and past[-1].get("repair_basis") is not None
                      and isinstance(past[-1].get("repair_raw_text"), str) else None)
    if pending_repair is None and any(r["attempt_kind"] == "rerun" for r in bases):
        return {"question_id": qid, "attempts": [], "selected_attempt_id": None, "outcome": "attempts_exhausted"}
    if pending_repair is None and bases and (refresh or not _may_rerun(
            past, bases[0], recovery_root=ctx.forecasts_log.parent, now=ctx.now())):
        return {"question_id": qid, "attempts": [], "selected_attempt_id": None,
                "outcome": "attempts_exhausted", "reason": f"initial failed with {bases[0]['error_type'] or bases[0]['validation_status']}"}
    kinds = ([] if bases else ["initial"]) if refresh else (["rerun"] if bases else ["initial", "rerun"])
    prev = past[-1] if past else None
    sch = V.question_schema(snap, tier=ctx.tier)
    prompt = ctx.reconciliation["prompt"] if ctx.tier == 2 else forecast_prompt(snap, ctx.now().date().isoformat())
    chain: list[dict[str, Any]] = []
    reason = None
    try:
        if pending_repair is not None:
            raw = pending_repair["repair_raw_text"]
            prev = {**pending_repair, "_raw_text": raw}
            last = run_attempt(ctx, snap, kind="format_repair", sch=sch, prev=prev,
                               basis=pending_repair["repair_basis"],
                               prompt=repair_prompt(snap, raw, pending_repair["repair_basis"], tier=ctx.tier))
            chain.append(last)
            if adoptable(last) or refresh or pending_repair["attempt_kind"] == "rerun" or not _may_rerun(past + chain, bases[0], recovery_root=ctx.forecasts_log.parent, now=ctx.now()):
                kinds = []
            prev = last
        for kind in kinds:
            base = last = run_attempt(ctx, snap, kind=kind, prompt=prompt, sch=sch, prev=prev)
            chain.append(base)
            if not adoptable(base) and base["_basis"] is not None:
                last = run_attempt(ctx, snap, kind="format_repair", sch=sch, prev=base, basis=base["_basis"],
                                   prompt=repair_prompt(snap, base["_raw_text"], base["_basis"], tier=ctx.tier))
                chain.append(last)
            if adoptable(last) or refresh or kind == "rerun" or not _may_rerun(past + chain, bases[0] if bases else base, recovery_root=ctx.forecasts_log.parent, now=ctx.now()):
                break
            prev = last
    except QuestionDone as exc:
        reason = str(exc)
    selected = next((r for r in chain if adoptable(r)), None)
    outcome = "selected" if selected else ("stopped_waiting" if reason else
                                          (chain[-1]["error_type"] or chain[-1]["validation_status"]) if chain else "not_started")
    out = {"question_id": qid, "attempts": [r["attempt_id"] for r in chain],
           "selected_attempt_id": selected["attempt_id"] if selected else None, "outcome": outcome}
    if reason:
        out["reason"] = reason
    return out


def eligible(snap: dict[str, Any] | None, cfg: dict[str, Any], now: datetime) -> str | None:
    """Reason a question is not forecast now, or None."""
    if snap is None:
        return "no snapshot (run poll_questions.py first)"
    if not is_supported(snap.get("question_type")) or (
            snap.get("question_type") not in N.TYPES and not snap.get("supported")):
        return "unsupported_type"
    if snap.get("question_type") in N.TYPES:
        try:
            N.scaling(snap)
        except N.UnsupportedScaling:
            return "unsupported_scaling"
    if snap.get("status") != "open":
        return f"status {snap.get('status')!r}"
    decide_by = decision_deadline(snap, cfg)
    if decide_by is not None and now >= decide_by:
        return "past the decision deadline"
    return None


@dataclass
class Lock:
    path: Path = LOCK_PATH

    def __enter__(self) -> "Lock":
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._fh = self.path.open("a")
        try:
            fcntl.flock(self._fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            self._fh.close()
            raise PreflightError("another forecast.py is running")
        paths = set(getattr(_HELD_LOCKS, "paths", set()))
        paths.add(self.path.resolve())
        _HELD_LOCKS.paths = paths
        return self

    def __exit__(self, *exc: object) -> None:
        fcntl.flock(self._fh, fcntl.LOCK_UN)
        self._fh.close()
        _HELD_LOCKS.paths.discard(self.path.resolve())


_HELD_LOCKS = threading.local()

def run(player: str, question_ids: list[int], *, allow_unapproved_baseline: bool = False,
        adapter_loader: Callable[[str], Any] = lambda p: importlib.import_module(f"adapters.{p}"),
        snapshots: dict[int, dict[str, Any]] | None = None, runs_log: Path = RUNS_LOG,
        lock: Lock | None = None, **ctx_overrides: Any) -> dict[str, Any]:
    cfg = load_run_config()
    run_id = new_id("run")
    with (lock or Lock(DATA / f"forecast.{player}.lock")):
        adapter = adapter_loader(player)
        pf = ctx_overrides.pop("preflight", None) or preflight(
            player, cfg=cfg, allow_unapproved_baseline=allow_unapproved_baseline, adapter=adapter)
        ctx = Context(player=player, adapter=adapter, cfg=cfg, run_id=run_id, preflight=pf, **ctx_overrides)
        recover_interrupted(ctx)
        if ctx.tier != 1:
            raise PreflightError("forecast.run is tier 1 only; use the gated reconciliation API for tier 2")
        stop = line_stopped(ctx.line_status_log, player, ctx.forecasts_log, now=ctx.now(), cfg=ctx.cfg)
        if stop:
            pf.problems.append(f"line stopped since {stop['at']}: {stop['reason']} (resume with forecast.py resume)")
        for r in read_records(ctx.forecasts_log) if ctx.forecasts_log.exists() else []:
            if r.get("player") == player and r.get("error_type") == "quota_exhausted" and not AR.supersedes_quota_wait(cfg, ctx.forecasts_log.parent, ctx.now(), r):
                retry_at = r.get("quota_retry_at_utc") or to_iso(parse_iso(r["finished_at_utc"]) + timedelta(seconds=QUOTA_BACKOFF_S))
                if ctx.now() < parse_iso(retry_at):
                    pf.problems.append(f"quota_exhausted: line paused until {retry_at}")
        if FS.PERSISTENT_STOPS and pf.ok and leak_count(ctx.forecasts_log, player, ctx.now(), resumed_at=latest_resume(ctx.line_status_log, player)) >= LEAK_STOP_COUNT:
            pf.problems.append(f"{LEAK_STOP_COUNT} or more leak_confirmed answers within {LEAK_WINDOW_DAYS} days (§7.5)")
        summary: dict[str, Any] = {"type": "forecast_run", "run_id": run_id, "player": player, "mode": "local",
                                   "pipeline_version": PIPELINE_VERSION,
                                   "started_at": to_iso(utc_now()), "preflight": pf.summary(), "questions": []}
        if stop:
            summary["notify_louis"] = True
        if pf.ok:
            snaps = snapshots if snapshots is not None else latest_snapshots()
            for qid in question_ids:
                snap = snaps.get(qid)
                reason = eligible(snap, cfg, ctx.now())
                if reason:
                    summary["questions"].append({"question_id": qid, "outcome": "skipped", "reason": reason})
                    continue
                try:
                    summary["questions"].append(forecast_question(ctx, snap))
                except LineStop as exc:
                    summary["questions"].append({"question_id": qid, "outcome": exc.outcome,
                                                  "reason": str(exc), "quota_retry_at_utc": exc.quota_retry_at_utc})
                    summary["line_stopped"] = str(exc)
                    if exc.notify:
                        with transaction(ctx.line_status_log.parent):
                            append_record(ctx.line_status_log, {"type": "line_stop", "player": player, "run_id": run_id,
                                                                "question_id": qid, "reason": str(exc),
                                                                "at": to_iso(utc_now())})
                        summary["notify_louis"] = True
                    break
        summary["finished_at"] = to_iso(utc_now())
        append_record(runs_log, summary)
        return summary


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--player", required=True, choices=("claude", "gemini", "gpt"))
    r.add_argument("--questions", required=True, help="comma-separated question IDs")
    r.add_argument("--allow-unapproved-baseline", action="store_true",
                   help="local mode only: run before the first baseline approval; recorded as a waiver")
    res = sub.add_parser("resume", help="record Louis's decision to lift a line stop")
    res.add_argument("--player", required=True, choices=("claude", "gemini", "gpt"))
    res.add_argument("--by", required=True, help="who decided (Louis)")
    res.add_argument("--reason", required=True, help="why the stop is lifted, e.g. the re-acceptance record ID")
    args = ap.parse_args(argv)
    if args.cmd == "resume":
        with Lock(LINE_STATUS_LOG.parent / f"forecast.{args.player}.lock"), transaction(LINE_STATUS_LOG.parent):
            stop = line_stopped(LINE_STATUS_LOG, args.player, FORECASTS_LOG)
            if stop is None:
                print(f"{args.player} is not stopped", file=sys.stderr)
                return 1
            append_record(LINE_STATUS_LOG, {"type": "line_resume", "player": args.player, "by": args.by,
                                            "reason": args.reason, "lifts": stop, "at": to_iso(utc_now())})
        return 0
    try:
        summary = run(args.player, [int(x) for x in args.questions.split(",") if x.strip()],
                      allow_unapproved_baseline=args.allow_unapproved_baseline)
    except PreflightError as exc:
        print(f"stopped: {exc}", file=sys.stderr)
        return 2
    pf = summary["preflight"]
    if not pf["ok"]:
        print("pre-run checks failed:\n  " + "\n  ".join(pf["problems"]), file=sys.stderr)
        return 1
    for q in summary["questions"]:
        print(json.dumps(q, ensure_ascii=False))
    if summary.get("line_stopped"):
        print(f"line stopped: {summary['line_stopped']}", file=sys.stderr)
        return 3
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
