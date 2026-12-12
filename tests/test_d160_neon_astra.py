"""D160 profiles, wire arguments, historical routing and same-week accounting."""
from dataclasses import replace
from datetime import timedelta

import pytest

import acceptance
import agy_routing as routing
import budget_handoff
import continuous
import forecast
import quota
from adapters import gemini, gpt
from flab.config import load_quota_policy, load_run_config
from flab.ids import hash_obj
from flab.ledger import read_complete
from flab.timeutil import to_iso
from test_adapter_gemini import OK_RESULT, _make_req, _write_stream
from test_budget_handoff import finished, reserve
from test_forecast import env, _good
from test_d151_gemini_carbon import MID, START, _base_v11_campaign
from test_d152_forecast_timeouts import _successor
from test_d157_agy_routing import END as RESTORE, NOW, snap


@pytest.mark.parametrize("tier,neon,astra", [(1, "high", "high"), (2, "xhigh", "high")])
def test_candidate_profiles_and_repair_argv(tmp_path, tier, neon, astra):
    cfg = load_run_config()
    assert cfg["version"] == "run_config_v9"
    tier_name = f"tier{tier}"
    for profile in (tier_name, "format_repair"):
        for player, effort, model in (("gemini", neon, f"gemini-4-neon-{neon}"),
                                      ("gpt", astra, "gpt-6.3-astra")):
            p = cfg["players"][player][tier_name]
            assert (p["model"], p["effort"]) == (model, effort)
            req = replace(_make_req(tmp_path, profile=profile, model=p["model"], effort=p["effort"]), player=player)
            if player == "gemini":
                argv = gemini.build_argv(req)
                assert argv[argv.index("--model") + 1] == model
                assert argv[argv.index("--effort") + 1] == effort
            else:
                argv = gpt.build_argv(req)
                assert argv[argv.index("-m") + 1] == model
                assert f'model_reasoning_effort="{effort}"' in argv


@pytest.mark.parametrize("label", ["Low", "Medium", "High", "XHigh"])
def test_neon_backend_log_verified(tmp_path, label):
    effort = label.lower()
    req = _make_req(tmp_path, model=f"gemini-4-neon-{effort}", effort=effort)
    _write_stream(req, [], OK_RESULT, log=f'Propagating selected model override to backend: label="Gemini 4 Neon ({label})"\n')
    assert gemini.parse(req, None).usage_raw["log_model_check"] == "verified"


def test_carbon_activation_is_honored_then_restored_to_neon(tmp_path):
    cfg = load_run_config()
    old = load_run_config()
    old["version"] = "run_config_v7"
    for tier, fields in routing.CARBON_PROFILES.items():
        old["players"]["gemini"][f"tier{tier}"].update(fields)
    policy = load_quota_policy()
    assert routing.select(old, tmp_path, NOW, snap(), policy)[2]["agy_route"] == "carbon"
    routing.select(old, tmp_path, NOW, snap(0), policy)
    profile, bound, meta = routing.select(cfg, tmp_path, NOW, snap(), policy)
    assert (profile["model"], bound.quota_group, meta["agy_route"]) == (routing.FALLBACK, "3p", "opus_fallback")
    for tier, model in ((1, "gemini-4-neon-high"), (2, "gemini-4-neon-xhigh")):
        profile, bound, meta = routing.select(cfg, tmp_path, RESTORE, snap(now=RESTORE), policy, tier=tier)
        assert (profile["model"], bound.quota_group, meta["agy_route"]) == (model, "gemini", "neon")
    events = read_complete(tmp_path / "agy_routing.jsonl")
    assert [r["type"] for r in events] == ["agy_fallback_activated", "agy_primary_restored"]
    assert events[-1]["to_model"] == "gemini-4-neon-high"


def test_neon_obeys_legacy_gemini_weekly_reserve(tmp_path):
    bucket = quota.BucketQuota(quota.ARGON_BUCKET_ID, .01, to_iso(NOW + timedelta(days=2)),
                               "weekly", group_name="Gemini 4 Argon")
    snapshot = replace(snap(credits=0), buckets={quota.ARGON_BUCKET_ID: bucket, **snap().buckets})
    reason, info = quota.manual_admission(snapshot, load_quota_policy(), model="gemini-4-neon-xhigh",
                                          history_root=tmp_path, tier=2)
    assert info["quota_layout"] == "legacy_argon" and reason == "quota_exhausted"


def test_registered_weekly_successor_retains_d158_usage(tmp_path, monkeypatch):
    cfg = load_run_config()
    old = {"version": "run_config_v7"}
    base = _base_v11_campaign(old_run_hash=hash_obj(old), cap=200)
    base["renewed_from"] = "d158_gpt62_astra_20261118"
    monkeypatch.setattr(continuous, "load_run_config", lambda: old)
    continuous.register(tmp_path, base, now=lambda: START)
    finished(tmp_path, "pre-d160", START + timedelta(minutes=1))
    monkeypatch.setattr(continuous, "load_run_config", lambda: cfg)
    new = _successor(base, "d160_neon_astra_20261201", MID, cfg, "PLAN D160")
    continuous.register(tmp_path, new, now=lambda: MID)
    assert budget_handoff.accounting_start(tmp_path, new) == START
    decision = reserve(tmp_path, new, now=MID)
    assert (decision["weekly_attempts_used"], decision["weekly_attempt_cap"]) == (1, 200)
    with pytest.raises(ValueError, match="superseded"):
        budget_handoff.accounting_start(tmp_path, base)


def test_acceptance_cli_records_unique_prefixed_candidate_run(monkeypatch):
    seen = []
    def line(player, **kwargs):
        seen.append((player, kwargs))
        return {"line_pass": True, "tests": [], "problems": []}
    monkeypatch.setattr(acceptance, "run_line", line)
    assert acceptance.main(["run", "--production", "--tier", "2", "--players", "gpt",
                            "--run-id-prefix", "d160_gpt_t2"]) == 0
    player, kwargs = seen[0]
    assert player == "gpt" and kwargs["production"] and kwargs["tier"] == 2
    assert kwargs["run_id"].startswith("d160_gpt_t2_")


@pytest.mark.parametrize("fraction,allowed", [(0, False), (.9, True)])
def test_neon_acceptance_uses_only_subscription_with_positive_balance(tmp_path, monkeypatch, fraction, allowed):
    from types import SimpleNamespace

    requests = []
    def run(req):
        requests.append(req)
        return SimpleNamespace(completed=True, error_type=None, usage={}, run=None)

    monkeypatch.setattr(acceptance, "ACCEPTANCE_LOG", tmp_path / "acceptance.jsonl")
    monkeypatch.setattr(quota, "snapshot", lambda **kw: snap(fraction, credits=10))
    args = (SimpleNamespace(run=run), "gemini", "tier1", "synthetic", tmp_path, tmp_path,
            {"model": "gemini-4-neon-high", "effort": "high"}, 1800)
    if allowed:
        acceptance._run(*args, run_id="synthetic")
        assert len(requests) == 1 and requests[0].allow_ai_credits is False
    else:
        with pytest.raises(acceptance.AcceptancePaused, match="quota_exhausted"):
            acceptance._run(*args, run_id="synthetic")
        assert requests == []


@pytest.mark.parametrize("player,version", [("gemini", "run_config_v7"), ("gpt", "run_config_v7"),
                                            ("gpt", "run_config_v8")])
def test_deferred_repair_keeps_original_profile_after_cutover(env, monkeypatch, player, version):
    old = load_run_config()
    old["version"] = "run_config_v7"
    for tier, fields in routing.CARBON_PROFILES.items():
        old["players"]["gemini"][f"tier{tier}"].update(fields)
        old["players"]["gpt"][f"tier{tier}"]["effort"] = fields["effort"]
    old["players"]["gpt"]["tier1"]["model"] = "gpt-6.2-astra"
    if version == "run_config_v8":
        old = load_run_config()
        old["version"] = version
        for tier, effort in (("tier1", "xhigh"), ("tier2", "ultra")):
            old["players"]["gpt"][tier].update(model="gpt-6.2-astra", effort=effort)
    now = RESTORE + timedelta(days=9)
    context = dict(player=player, continuous=True, now=now, quota_snapshot=lambda **kw: snap(now=now))

    def pause_repair(kind, attempt_id):
        if kind == "format_repair":
            raise forecast.QuestionDone("synthetic cycle boundary")

    with monkeypatch.context() as old_runtime:
        old_runtime.setattr(forecast, "load_run_config", lambda: old)
        _, base, _ = env([{"text": "Probability is 0.31. Source: https://example.com/a"}],
                         before_attempt=pause_repair, **context)
    assert len(base) == 1 and base[0]["repair_basis"] is not None
    _, records, adapter = env([{"structured": _good()}], **context)
    assert [r["attempt_kind"] for r in records] == ["initial", "format_repair"]
    req, = adapter.requests
    assert (req.model, req.effort) == (base[0]["requested_model_id"], base[0]["requested_effort"])
    if player == "gemini":
        assert records[-1]["agy_route"] == "carbon" and records[-1]["quota_group"] == "gemini"
