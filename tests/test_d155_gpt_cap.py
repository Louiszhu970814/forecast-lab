"""D155 preserves the two-link accounting root while raising only GPT's cap."""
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
from test_d154_claude_cap import prepare as prepare_claude
from test_d151_gemini_carbon import START, MID, END

NOW = MID + timedelta(hours=1)


def prepare(root, monkeypatch):
    _, old, _ = prepare_claude(root, monkeypatch)
    C.register(root, old, now=lambda: MID)
    policy = load_quota_policy()
    monkeypatch.setattr(C, 'load_quota_policy', lambda: policy)
    new = copy.deepcopy(old)
    new.update(campaign_id='d155_gpt_cap', budget_window_start=to_iso(NOW),
               quota_policy_sha256=hash_obj(policy),
               budget_handoff={'version':H.GPT_CAP_HANDOFF_VERSION,'authorization':'PLAN D155',
                   'source_campaign_id':old['campaign_id'],'source_sha256':hash_obj(old),
                   'accounting_start':to_iso(START)})
    new['weekly_attempt_caps']['gpt'] = 200
    return old, new, policy


def finished(root, aid, when, result=True):
    row = {'type':'forecast_attempt','attempt_id':aid,'player':'gpt','tier':1,
           'question_id':100,'attempt_kind':'initial','started_at_utc':to_iso(when),
           'finished_at_utc':to_iso(when+timedelta(seconds=1))}
    append_record(root/'forecast_attempt_starts.jsonl', row)
    if result: append_record(root/'forecasts.jsonl', row)


def reserve(root, campaign, policy, aid='new', protected=22):
    ledger = B.Budget(root, campaign, policy, 'd155-test', now=lambda:NOW,
                      acceptance_log=root/'acceptance.jsonl')
    return ledger.reserve({'player':'gpt','tier':1,'question_id':7,'attempt_id':aid},
                          pending_tier1=0, expected_new=0, repair_reserve=0,
                          advisory_protected=protected)


def test_two_link_handoff_keeps_all_usage_and_reserve(tmp_path, monkeypatch):
    old, new, policy = prepare(tmp_path, monkeypatch)
    for i in range(108): finished(tmp_path, str(i), START+timedelta(minutes=i+1))
    append_record(tmp_path/'acceptance.jsonl', {'type':'acceptance_call_started',
        'attempt_id':'accept','run_id':'probe','player':'gpt','started_at':to_iso(MID)})
    before = reserve(tmp_path, old, policy, aid='before')
    assert not before['allowed'] and before['weekly_attempts_used'] == 109
    history = (tmp_path/'continuous_campaigns.jsonl').read_bytes()
    forecasts = (tmp_path/'forecasts.jsonl').read_bytes()
    C.register(tmp_path, new, now=lambda:NOW)
    after = reserve(tmp_path, new, policy)
    assert after['allowed'] and after['weekly_attempts_used'] == 109
    assert after['protected_attempts'] == 22
    assert H.accounting_start(tmp_path, new) == START
    assert len(H.ancestors(new, read_complete(tmp_path/'continuous_campaigns.jsonl'))) == 2
    assert (tmp_path/'continuous_campaigns.jsonl').read_bytes().startswith(history)
    assert (tmp_path/'forecasts.jsonl').read_bytes() == forecasts
    with pytest.raises(ValueError, match='superseded'): reserve(tmp_path, old, policy)


@pytest.mark.parametrize('used,protected', [(178,22),(200,0)])
def test_new_cap_and_reserved_capacity_bind(tmp_path, monkeypatch, used, protected):
    _, new, policy = prepare(tmp_path, monkeypatch)
    for i in range(used): finished(tmp_path, str(i), START+timedelta(minutes=i+1))
    C.register(tmp_path, new, now=lambda:NOW)
    decision = reserve(tmp_path, new, policy, protected=protected)
    assert not decision['allowed']
    assert decision['reason'] == 'weekly_attempt_capacity_reserved_or_exhausted'
    assert decision['weekly_attempts_used'] == used


def test_unknown_attempt_still_blocks(tmp_path, monkeypatch):
    _, new, policy = prepare(tmp_path, monkeypatch)
    finished(tmp_path, 'unknown', MID, result=False)
    C.register(tmp_path, new, now=lambda:NOW)
    assert reserve(tmp_path, new, policy)['reason'] == 'unresolved_or_running_attempt'


@pytest.mark.parametrize('mutation', ['gpt','claude','gemini','authorization','root','end',
                                     'same_policy','run_config','source_hash','reserve','start'])
def test_handoff_itself_rejects_unapproved_changes(tmp_path, monkeypatch, mutation):
    old, new, _ = prepare(tmp_path, monkeypatch)
    if mutation in ('gpt','claude','gemini'): new['weekly_attempt_caps'][mutation] = 199
    elif mutation == 'authorization': new['budget_handoff']['authorization'] = 'PLAN D154'
    elif mutation == 'root': new['budget_handoff']['accounting_start'] = to_iso(MID)
    elif mutation == 'end': new['budget_window_end'] = to_iso(END+timedelta(seconds=1))
    elif mutation == 'same_policy': new['quota_policy_sha256'] = old['quota_policy_sha256']
    elif mutation == 'run_config': new['run_config_sha256'] = 'f'*64
    elif mutation == 'source_hash': new['budget_handoff']['source_sha256'] = 'f'*64
    elif mutation == 'reserve': new['repair_reserve'] += 1
    elif mutation == 'start': new['budget_window_start'] = old['budget_window_start']
    prefix = (tmp_path/'continuous_campaigns.jsonl').read_bytes()
    with pytest.raises(ValueError): H.ancestors(new, read_complete(tmp_path/'continuous_campaigns.jsonl'))
    assert (tmp_path/'continuous_campaigns.jsonl').read_bytes() == prefix


@pytest.mark.parametrize('source_cap', [129,131,200])
def test_source_gpt_must_be_exactly_130(tmp_path, monkeypatch, source_cap):
    old, new, _ = prepare(tmp_path, monkeypatch)
    old = {k:copy.deepcopy(v) for k,v in old.items() if k != 'budget_handoff'}
    old['weekly_attempt_caps']['gpt'] = source_cap
    new['budget_handoff'].update(source_sha256=hash_obj(old), accounting_start=old['budget_window_start'])
    with pytest.raises(ValueError, match='D155 permits only'):
        H.ancestors(new, [{'campaign':old,'sha256':hash_obj(old)}])


def test_single_successor_and_unchanged_legacy_contract(tmp_path, monkeypatch):
    _, new, _ = prepare(tmp_path, monkeypatch)
    legacy = copy.deepcopy(new)
    legacy['budget_handoff'].update(version=H.CAP_HANDOFF_VERSION, authorization='PLAN D154')
    with pytest.raises(ValueError, match='D154 permits only'):
        H.ancestors(legacy, read_complete(tmp_path/'continuous_campaigns.jsonl'))
    C.register(tmp_path, new, now=lambda:NOW)
    prefix = (tmp_path/'continuous_campaigns.jsonl').read_bytes()
    C.register(tmp_path, new, now=lambda:NOW)
    assert (tmp_path/'continuous_campaigns.jsonl').read_bytes() == prefix
    with pytest.raises(ValueError, match='successor'):
        C.register(tmp_path, {**new,'campaign_id':'fork'}, now=lambda:NOW)


def test_full_renewal_and_registration_keep_200_caps(tmp_path, monkeypatch):
    data=tmp_path/'data';data.mkdir()
    _, new, policy = prepare(data, monkeypatch)
    C.register(data, new, now=lambda:NOW)
    configs=tmp_path/'config';configs.mkdir()
    mode={'mode':'live','approved_bot_id':311763,'live_window':{
        'version':W.VERSION,'campaign_id':new['campaign_id'],'campaign_sha256':hash_obj(new),
        'start':new['budget_window_start'],'end':new['budget_window_end']}}
    for name,obj in [('quota_policy.json',policy),('run_config_v2.json',load_run_config()),
                     ('cycle_campaign.json',new),('submit_mode.json',mode)]:
        (configs/name).write_text(json.dumps(obj))
    prefix=(data/'continuous_campaigns.jsonl').read_bytes()
    W.renew(configs,END,schedule_log=data/'live_schedule.jsonl')
    renewed=W.campaign_from(configs)
    C.register(data,renewed,now=lambda:END)
    assert renewed['weekly_attempt_caps']=={'claude':200,'gemini':200,'gpt':200}
    assert renewed['budget_window_end']==to_iso(END+timedelta(days=7))
    assert 'budget_handoff' not in renewed
    assert H.accounting_start(data,renewed)==END
    assert (data/'continuous_campaigns.jsonl').read_bytes().startswith(prefix)


def test_v8_policy_preserves_gemini_credit_fallback():
    policy=load_quota_policy()
    assert policy['version']=='quota_policy_v9'
    assert quota.ai_credits_enabled(validate_quota_policy(policy))
