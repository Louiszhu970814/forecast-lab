"""D154 cap change preserves accounting, bot reservations and D153 credit behavior."""
import copy
import json
from datetime import timedelta

import pytest

import budget as B
import budget_handoff as H
import continuous as C
import live_window as W
import quota
from flab.config import load_quota_policy, load_run_config, validate_quota_policy
from flab.ids import hash_obj
from flab.jsonl import append_record
from flab.ledger import read_complete
from flab.timeutil import to_iso
from test_budget_handoff import finished
from test_d151_gemini_carbon import _base_v11_campaign, START, MID, END


def prepare(root, monkeypatch, source_cap=130):
    current = load_quota_policy()
    current['version'] = 'quota_policy_v7'
    current['players']['gemini'].pop('advisory_editing_ai_credits',None)
    current['players']['gpt']['weekly_attempts_cap'] = 130
    current['_notes'].pop('gpt_cap', None)
    previous = copy.deepcopy(current)
    previous['version'] = 'quota_policy_v6'
    previous['players']['claude']['weekly_attempts_cap'] = 130
    previous['_notes'].pop('claude_cap')
    cfg = load_run_config()
    old = _base_v11_campaign(hash_obj(cfg), cap=130)
    old['weekly_attempt_caps']['gemini'] = 200
    old['weekly_attempt_caps']['claude'] = source_cap
    old['quota_policy_sha256'] = hash_obj(previous)
    monkeypatch.setattr(C, 'load_quota_policy', lambda: previous)
    C.register(root, old, now=lambda: START)
    new = copy.deepcopy(old)
    new.update(campaign_id='d154_cap', budget_window_start=to_iso(MID),
               quota_policy_sha256=hash_obj(current),
               budget_handoff={'version': H.CAP_HANDOFF_VERSION, 'authorization': 'PLAN D154',
                               'source_campaign_id': old['campaign_id'], 'source_sha256': hash_obj(old),
                               'accounting_start': to_iso(START)})
    new['weekly_attempt_caps']['claude'] = 200
    monkeypatch.setattr(C, 'load_quota_policy', lambda: current)
    return old, new, current


def reserve(root, campaign, policy, aid='new', protected=22):
    budget = B.Budget(root, campaign, policy, 'd154-test', now=lambda: MID,
                      acceptance_log=root/'acceptance.jsonl')
    return budget.reserve({'player':'claude','tier':1,'question_id':7,'attempt_id':aid},
                          pending_tier1=0, expected_new=0, repair_reserve=0,
                          advisory_protected=protected)


def test_existing_usage_and_bot_reserve_survive_cap_increase(tmp_path, monkeypatch):
    old, new, policy = prepare(tmp_path, monkeypatch)
    for i in range(114):
        finished(tmp_path, f'past-{i}', START+timedelta(minutes=i+1))
    before = reserve(tmp_path, old, policy, aid='before')
    assert not before['allowed'] and before['weekly_attempts_used'] == 114
    history = (tmp_path/'continuous_campaigns.jsonl').read_bytes()
    forecasts = (tmp_path/'forecasts.jsonl').read_bytes()
    C.register(tmp_path, new, now=lambda: MID)
    after = reserve(tmp_path, new, policy)
    assert after['allowed'] and after['weekly_attempts_used'] == 114
    assert after['protected_attempts'] == 22
    assert H.accounting_start(tmp_path, new) == START
    assert (tmp_path/'continuous_campaigns.jsonl').read_bytes().startswith(history)
    assert (tmp_path/'forecasts.jsonl').read_bytes() == forecasts
    with pytest.raises(ValueError, match='superseded'):
        reserve(tmp_path, old, policy, aid='old-again')


def test_new_cap_and_reserved_capacity_still_bind(tmp_path, monkeypatch):
    _, new, policy = prepare(tmp_path, monkeypatch)
    for i in range(178):
        finished(tmp_path, f'past-{i}', START+timedelta(minutes=i+1))
    C.register(tmp_path, new, now=lambda: MID)
    decision = reserve(tmp_path, new, policy)
    assert not decision['allowed']
    assert decision['reason'] == 'weekly_attempt_capacity_reserved_or_exhausted'
    assert decision['weekly_attempts_used'] == 178


def test_unresolved_attempt_not_cleared(tmp_path, monkeypatch):
    _, new, policy = prepare(tmp_path, monkeypatch)
    finished(tmp_path, 'unknown', START+timedelta(minutes=1), result=False)
    C.register(tmp_path, new, now=lambda: MID)
    assert reserve(tmp_path, new, policy)['reason'] == 'unresolved_or_running_attempt'


@pytest.mark.parametrize('mutation', ['claude', 'gemini', 'gpt', 'authorization', 'accounting_start',
                                     'end', 'same_policy', 'run_config', 'source_hash', 'reserve'])
def test_only_authorized_cap_change_is_admitted(tmp_path, monkeypatch, mutation):
    old, new, policy = prepare(tmp_path, monkeypatch)
    if mutation in ('claude','gemini','gpt'): new['weekly_attempt_caps'][mutation] += 1
    elif mutation == 'authorization': new['budget_handoff']['authorization'] = 'PLAN D153'
    elif mutation == 'accounting_start': new['budget_handoff']['accounting_start'] = to_iso(MID)
    elif mutation == 'end': new['budget_window_end'] = to_iso(END+timedelta(minutes=1))
    elif mutation == 'same_policy': new['quota_policy_sha256'] = old['quota_policy_sha256']
    elif mutation == 'run_config':
        changed = copy.deepcopy(load_run_config()); changed['timeouts_s']['tier1'] += 1
        new['run_config_sha256'] = hash_obj(changed)
        monkeypatch.setattr(C, 'load_run_config', lambda: changed)
    elif mutation == 'source_hash': new['budget_handoff']['source_sha256'] = 'f'*64
    elif mutation == 'reserve': new['repair_reserve'] += 1
    before = (tmp_path/'continuous_campaigns.jsonl').read_bytes()
    with pytest.raises(ValueError): C.register(tmp_path, new, now=lambda: MID)
    assert (tmp_path/'continuous_campaigns.jsonl').read_bytes() == before


def test_successor_unique_and_idempotent(tmp_path, monkeypatch):
    _, new, policy = prepare(tmp_path, monkeypatch)
    C.register(tmp_path, new, now=lambda: MID)
    C.register(tmp_path, new, now=lambda: MID)
    assert len(read_complete(tmp_path/'continuous_campaigns.jsonl')) == 2
    fork = {**new, 'campaign_id':'fork'}
    with pytest.raises(ValueError, match='successor'): C.register(tmp_path, fork, now=lambda: MID)


def test_automatic_renewal_preserves_new_cap_and_normal_week_boundary(tmp_path, monkeypatch):
    _, new, _ = prepare(tmp_path, monkeypatch)
    import flab.config as config
    renewed = W._renewed_campaign(new, END, END, config.DEFAULT_CONFIG_DIR)
    assert renewed['weekly_attempt_caps'] == {'claude':200,'gemini':200,'gpt':130}
    assert renewed['budget_window_start'] == to_iso(END)
    assert renewed['budget_window_end'] == to_iso(END+timedelta(days=7))
    assert 'budget_handoff' not in renewed


@pytest.mark.parametrize('version', ['quota_policy_v6','quota_policy_v7'])
def test_credit_fallback_compatible_with_both_versions(version):
    policy = load_quota_policy(); policy['version'] = version
    policy['players']['gemini'].pop('advisory_editing_ai_credits',None)
    assert quota.ai_credits_enabled(validate_quota_policy(policy))


def test_unrecognized_version_cannot_enable_credits():
    policy = load_quota_policy(); policy['version'] = 'quota_policy_v999'
    with pytest.raises(ValueError): validate_quota_policy(policy)
    assert not quota.ai_credits_enabled(policy)


@pytest.mark.parametrize('player,value', [('claude',199),('gemini',199),('gpt',129)])
def test_sub_ceiling_changes_rejected_by_exact_handoff_rule(tmp_path, monkeypatch, player, value):
    _, new, _ = prepare(tmp_path, monkeypatch)
    new['weekly_attempt_caps'][player] = value
    with pytest.raises(ValueError, match='D154 permits only'):
        C.register(tmp_path, new, now=lambda: MID)


def test_non_130_source_is_not_authorized(tmp_path, monkeypatch):
    _, new, _ = prepare(tmp_path, monkeypatch, source_cap=129)
    with pytest.raises(ValueError, match='D154 permits only'):
        C.register(tmp_path, new, now=lambda: MID)


def test_same_quota_hash_rejected_by_handoff_itself(tmp_path, monkeypatch):
    old, new, _ = prepare(tmp_path, monkeypatch)
    new['quota_policy_sha256'] = old['quota_policy_sha256']
    with pytest.raises(ValueError, match='requires a changed quota_policy_sha256'):
        H.ancestors(new, read_complete(tmp_path/'continuous_campaigns.jsonl'))


def test_four_link_pre_renewal_chain_preserves_root(tmp_path):
    cfg = load_run_config(); policy = load_quota_policy()
    base = _base_v11_campaign('1'*64, cap=130)
    base['weekly_attempt_caps']['gemini'] = 200
    base['quota_policy_sha256'] = 'a'*64
    previous = base
    append_record(tmp_path/'continuous_campaigns.jsonl', {'campaign':base,'sha256':hash_obj(base)})
    for i, (decision, version, run_hash, quota_hash) in enumerate([
        ('D151', H.CONFIG_HANDOFF_VERSION, '2'*64, 'a'*64),
        ('D152', H.CONFIG_HANDOFF_VERSION, hash_obj(cfg), 'a'*64),
        ('D153', H.CREDITS_HANDOFF_VERSION, hash_obj(cfg), 'b'*64),
        ('D154', H.CAP_HANDOFF_VERSION, hash_obj(cfg), hash_obj(policy)),
    ], 1):
        new = {k:copy.deepcopy(v) for k,v in previous.items() if k != 'budget_handoff'}
        new.update(campaign_id=decision, budget_window_start=to_iso(START+timedelta(hours=i)),
                   run_config_sha256=run_hash, quota_policy_sha256=quota_hash,
                   budget_handoff={'version':version,'authorization':'PLAN '+decision,
                       'source_campaign_id':previous['campaign_id'],'source_sha256':hash_obj(previous),
                       'accounting_start':to_iso(START)})
        if decision == 'D154': new['weekly_attempt_caps']['claude'] = 200
        H.ancestors(new, read_complete(tmp_path/'continuous_campaigns.jsonl'))
        append_record(tmp_path/'continuous_campaigns.jsonl', {'campaign':new,'sha256':hash_obj(new)})
        previous = new
    assert len(H.ancestors(new, read_complete(tmp_path/'continuous_campaigns.jsonl'))) == 4
    assert H.accounting_start(tmp_path, new) == START


def test_full_renewal_then_registration_after_cap_upgrade(tmp_path, monkeypatch):
    data = tmp_path/'data'; data.mkdir()
    _, new, policy = prepare(data, monkeypatch)
    C.register(data, new, now=lambda: MID)
    configs = tmp_path/'config'; configs.mkdir()
    mode = {'mode':'live','approved_bot_id':311763,'live_window':{
        'version':W.VERSION,'campaign_id':new['campaign_id'],'campaign_sha256':hash_obj(new),
        'start':new['budget_window_start'],'end':new['budget_window_end']}}
    for name,obj in [('quota_policy.json',policy),('run_config_v2.json',load_run_config()),
                     ('cycle_campaign.json',new),('submit_mode.json',mode)]:
        (configs/name).write_text(json.dumps(obj))
    prefix = (data/'continuous_campaigns.jsonl').read_bytes()
    event = W.renew(configs, END, schedule_log=data/'live_schedule.jsonl')
    renewed = W.campaign_from(configs)
    C.register(data, renewed, now=lambda: END)
    assert event['start'] == to_iso(END)
    assert renewed['weekly_attempt_caps'] == {'claude':200,'gemini':200,'gpt':130}
    assert H.accounting_start(data, renewed) == END
    assert (data/'continuous_campaigns.jsonl').read_bytes().startswith(prefix)
