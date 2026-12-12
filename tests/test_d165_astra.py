"""GPT 6.3 cutover from D164, including the original accounting window."""
from copy import deepcopy
from datetime import timedelta

import pytest

import budget_handoff as H
import continuous
import d164_handoff as D164
from flab.config import load_run_config
from flab.ids import hash_obj
from flab.ledger import read_complete
from flab.timeutil import parse_iso, to_iso
from test_d164_handoff import NOW, fixture_project


def test_astra_profile_is_only_config_change():
    cfg = load_run_config()
    assert cfg["version"] == "run_config_v9"
    cfg["version"] = "run_config_v8"
    for tier, effort in (("tier1", "xhigh"), ("tier2", "ultra")):
        profile = cfg["players"]["gpt"][tier]
        assert (profile["model"], profile["effort"]) == ("gpt-6.3-astra", "high")
        profile.update(model="gpt-6.2-astra", effort=effort)
    assert hash_obj(cfg) == "936cc71ea947673368aa398dbae1cc89b0dac55d0fcb90c0d1970cf6750fa3a3"


def test_astra_handoff_from_registered_refresh(tmp_path, monkeypatch):
    root, _, base = fixture_project(tmp_path)
    ledger = root / "continuous_campaigns.jsonl"
    old = D164.successor(base, read_complete(ledger), NOW, D164.CANDIDATE)
    continuous.register(root, old, now=lambda: NOW)
    now = NOW + timedelta(days=1)
    cfg = {"version": "synthetic-next"}
    new = dict(old, campaign_id="d165", budget_window_start=to_iso(now), run_config_sha256=hash_obj(cfg),
               budget_handoff=dict(version=H.CONFIG_HANDOFF_VERSION, authorization="PLAN D165",
                                   source_campaign_id=old["campaign_id"], source_sha256=hash_obj(old),
                                   accounting_start=base["budget_window_start"]))
    rows = read_complete(ledger)
    assert H.ancestors(new, rows) == [old, base]
    for key, value in (("renewed_from", "other"), ("weekly_attempt_caps", {}), ("version", "continuous_v11"),
                       ("run_config_sha256", old["run_config_sha256"]), ("budget_window_end", to_iso(now))):
        with pytest.raises(ValueError):
            H.ancestors({**new, key: value}, rows)
    for key, value in (("authorization", "PLAN D160"), ("accounting_start", old["budget_window_start"]),
                       ("source_sha256", "invalid"), ("source_campaign_id", base["campaign_id"])):
        invalid = deepcopy(new)
        invalid["budget_handoff"][key] = value
        with pytest.raises(ValueError):
            H.ancestors(invalid, rows)
    monkeypatch.setattr(continuous, "load_run_config", lambda: cfg)
    continuous.register(root, new, now=lambda: now)
    assert H.accounting_start(root, new) == parse_iso(base["budget_window_start"])
    with pytest.raises(ValueError, match="superseded"):
        H.accounting_start(root, old)
    with pytest.raises(ValueError, match="successor"):
        H.ancestors(dict(new, campaign_id="fork"), read_complete(ledger))
