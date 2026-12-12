"""D157: one bounded subscription fallback, retained across restarts.

The Gemini *slot* keeps its attempt/token budget. Only its model and official agy
quota group change. No question body or prediction value participates in routing.
"""
from __future__ import annotations

from flab.ids import hash_obj
from flab.jsonl import append_record
from flab.ledger import read_complete, transaction
from flab.timeutil import parse_iso, to_iso
import quota

VERSION = "agy_routing_v1"
PRIMARY = "gemini-4-neon-high"
PRIMARY_PROFILES = {1: {"model": PRIMARY, "effort": "high"},
                    2: {"model": "gemini-4-neon-xhigh", "effort": "xhigh"}}
CARBON_PROFILES = {1: {"model": "gemini-4-carbon-medium", "effort": "medium"},
                    2: {"model": "gemini-4-carbon-high", "effort": "high"}}
FALLBACK = "claude-opus-5-5-high"
RESTORE = "2026-11-21T00:30:00.000Z"
SETTING = {
    "version": VERSION, "authorization": "PLAN D157",
    "start_at": "2026-11-17T15:00:00.000Z", "restore_at": RESTORE,
    "fallback_model": FALLBACK, "fallback_effort": "high",
    "use_ai_credits_before_restore": False,
}


NEON_RUN_CONFIGS = {"run_config_v8", "run_config_v9"}
SUPPORTED_RUN_CONFIGS = {"run_config_v6", "run_config_v7"} | NEON_RUN_CONFIGS


def validate(cfg):
    setting = cfg.get("agy_routing")
    if setting is None:
        return
    if cfg.get("version") not in SUPPORTED_RUN_CONFIGS or setting != SETTING or type(setting.get("use_ai_credits_before_restore")) is not bool:
        raise ValueError("D157 requires the exact bounded routing authorization")
    profiles = PRIMARY_PROFILES if cfg["version"] in NEON_RUN_CONFIGS else CARBON_PROFILES
    for tier, expected in profiles.items():
        profile = cfg["players"]["gemini"][f"tier{tier}"]
        if any(profile.get(key) != value for key, value in expected.items()):
            raise ValueError("Gemini model and effort differ from the authorized run configuration")
    if cfg["players"]["gemini"]["tier2"].get("subagents_enabled") is not False:
        raise ValueError("D157 does not enable subagent tools")


def enabled(cfg):
    return cfg.get("agy_routing") == SETTING and cfg.get("version") in SUPPORTED_RUN_CONFIGS


def active(cfg, now):
    return enabled(cfg) and now >= parse_iso(SETTING["start_at"])


def bounded(cfg, now):
    return enabled(cfg) and parse_iso(SETTING["start_at"]) <= now < parse_iso(RESTORE)


def fallback_active(cfg, root, now):
    if not bounded(cfg, now):
        return False
    return any(r.get("type") == "agy_fallback_activated" and r.get("setting_sha256") == hash_obj(SETTING)
               and parse_iso(SETTING["start_at"]) <= parse_iso(r["at"]) <= now
               for r in read_complete(root / "agy_routing.jsonl"))


def metadata(cfg, root, now):
    if not active(cfg, now):
        return {}
    fallback = fallback_active(cfg, root, now)
    primary_route = "neon" if cfg["version"] in NEON_RUN_CONFIGS else "carbon"
    return {"agy_routing_version": VERSION, "agy_route": "opus_fallback" if fallback else primary_route,
            "source_cli": "agy", "model_family": "claude" if fallback else "gemini",
            "quota_group": "3p" if fallback else "gemini", "restore_at_utc": RESTORE}


def select(cfg, root, now, snapshot, policy, *, tier=1):
    """Latch only on observed subscription exhaustion/reserve denial, never unknown data."""
    if not active(cfg, now):
        return cfg["players"]["gemini"][f"tier{tier}"], snapshot, {}
    validate(cfg)
    if bounded(cfg, now) and not fallback_active(cfg, root, now):
        primary = quota.for_model(snapshot, cfg["players"]["gemini"][f"tier{tier}"]["model"], allow_ai_credits=False)
        buckets = quota.argon_buckets(primary)
        cause = None
        if quota.observation_fresh(primary, now) and buckets.layout != "unknown":
            if any(b and b.remaining_fraction <= quota.QUOTA_EPSILON
                   and (b.reset_time is None or parse_iso(b.reset_time) > now)
                   for b in (buckets.weekly, buckets.five_hour)):
                cause = "subscription_exhausted"
            elif quota.fresh(primary, now, policy=policy):
                forecasts = read_complete(root / "forecasts.jsonl")
                snapshots = read_complete(root / "quota.jsonl")
                estimate, _ = quota.estimate(forecasts, snapshots, current=primary,
                    fallback=policy["players"]["gemini"]["tier2_per_question_cap"], tier=tier,
                    **quota.estimate_settings(policy))
                if buckets.weekly.remaining_fraction - estimate < 1-policy["players"]["gemini"]["weekly_cap"]-quota.QUOTA_EPSILON:
                    cause = "subscription_admission_exhausted"
                elif quota.five_hour_gate(primary, estimate)[0] == "quota_5h_wait":
                    cause = "subscription_5h_exhausted"
        if cause:
            activate(cfg, root, now, cause, snapshot_id=primary.snapshot_id)
    if now >= parse_iso(RESTORE):
        with transaction(root):
            events = read_complete(root / "agy_routing.jsonl")
            own = [r for r in events if r.get("setting_sha256") == hash_obj(SETTING)]
            if any(r.get("type") == "agy_fallback_activated" for r in own) and not any(r.get("type") == "agy_primary_restored" for r in own):
                append_record(root / "agy_routing.jsonl", {"type": "agy_primary_restored", "at": to_iso(now),
                    "version": VERSION, "setting_sha256": hash_obj(SETTING), "authorization": "PLAN D157",
                    "from_model": FALLBACK, "to_model": cfg["players"]["gemini"]["tier1"]["model"], "restore_at_utc": RESTORE})
    meta = metadata(cfg, root, now)
    profile = dict(cfg["players"]["gemini"][f"tier{tier}"])
    fallback = meta["agy_route"] == "opus_fallback"
    if fallback:
        profile.update(model=FALLBACK, effort="high")
    # D153/D156 credits resume with Gemini at the fixed boundary. Opus never uses credits.
    credits = not bounded(cfg, now) and quota.ai_credits_enabled(policy)
    bound = quota.for_model(snapshot, profile["model"], allow_ai_credits=credits)
    return profile, bound, meta


def activate(cfg, root, now, reason, **evidence):
    if not bounded(cfg, now):
        return
    with transaction(root):
        if not fallback_active(cfg, root, now):
            append_record(root / "agy_routing.jsonl", {"type": "agy_fallback_activated", "at": to_iso(now),
                "version": VERSION, "setting_sha256": hash_obj(SETTING), "authorization": "PLAN D157",
                "from_model": cfg["players"]["gemini"]["tier1"]["model"], "to_model": FALLBACK, "restore_at_utc": RESTORE,
                "reason": reason, **evidence})


def supersedes_quota_wait(cfg, root, now, row):
    """A quota wait follows its provider bucket, never the entire logical slot."""
    if not active(cfg, now) or row.get("player") != "gemini":
        return False
    current = metadata(cfg, root, now)["quota_group"]
    old = quota_group_at(cfg, root, row)
    return old is not None and current != old


def quota_group_at(cfg, root, row):
    """Conservatively attribute old records using their timestamp and activation."""
    if row.get("quota_group") in ("gemini", "3p"):
        return row["quota_group"]
    if row.get("agy_route") in ("carbon", "neon", "opus_fallback"):
        return "3p" if row["agy_route"] == "opus_fallback" else "gemini"
    if row.get("requested_model_id"):
        return "3p" if row["requested_model_id"] == FALLBACK else "gemini"
    stamp = next((row.get(k) for k in ("started_at_utc", "started_at", "finished_at_utc", "finished_at", "at") if row.get(k)), None)
    if not stamp or not enabled(cfg):
        return None
    at = parse_iso(stamp)
    starts = [parse_iso(r["at"]) for r in read_complete(root / "agy_routing.jsonl")
              if r.get("type") == "agy_fallback_activated" and r.get("setting_sha256") == hash_obj(SETTING)]
    return "3p" if any(start <= at < parse_iso(RESTORE) for start in starts) else "gemini"


def quota_wait_until(cfg, root, now, row, value):
    if value and bounded(cfg, now) and row.get("player") == "gemini" and quota_group_at(cfg, root, row) == "3p":
        return to_iso(min(parse_iso(value), parse_iso(RESTORE)))
    return value
