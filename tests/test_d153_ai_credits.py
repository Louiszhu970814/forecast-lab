"""D153: paid fallback authorization, quota admission, and accounting continuity. Synthetic only."""
import copy
import json
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace

import pytest
import budget_handoff as H
import continuous as C
import forecast as F
import quota
from adapters import gemini
from flab.config import load_quota_policy, validate_quota_policy, ConfigError
from flab.ids import hash_obj
from flab.ledger import read_complete
from flab.timeutil import to_iso
from test_adapter_gemini import _make_req
from test_budget import ledger, reserve, attempt
from test_forecast import NOW, env, _good
from test_quota_ultra import ultra_window, save_reading
from test_d152_forecast_timeouts import _chain, _successor, D152_START, START
from test_budget_handoff import finished, reserve as reserve_claude


def legacy_policy():
    p = load_quota_policy()
    p['version'] = 'quota_policy_v5'
    p['players']['gemini']['credits_must_be_zero'] = True
    p['players']['gemini'].pop('ai_credits_fallback')
    p['players']['gemini'].pop('advisory_editing_ai_credits',None)
    return p


@pytest.mark.parametrize('profile', ['tier1', 'tier2', 'format_repair'])
def test_adapter_opt_in_changes_only_billing_setting(tmp_path, profile):
    req = _make_req(tmp_path, profile=profile)
    off = gemini.build_argv(req)
    on = gemini.build_argv(replace(req, allow_ai_credits=True))
    index = off.index('--settings') + 1
    old, new = json.loads(off[index]), json.loads(on[index])
    assert old['useG1Credits'] is False and new.pop('useG1Credits') is True
    old.pop('useG1Credits')
    assert old == new
    on[index] = off[index]
    assert on == off


def test_acceptance_and_other_players_cannot_opt_in(tmp_path):
    req = _make_req(tmp_path)
    with pytest.raises(ValueError): replace(req, profile='acceptance', allow_ai_credits=True)
    with pytest.raises(ValueError): replace(req, player='claude', allow_ai_credits=True)
    with pytest.raises(ValueError): replace(req, allow_ai_credits='true')


@pytest.mark.parametrize('balance', [0, 2500])
def test_policy_permits_nonnegative_balance_but_legacy_stays_zero(balance):
    snap = replace(ultra_window(), remaining_credits=balance)
    assert quota.credits_ok(snap, policy=load_quota_policy())
    assert quota.credits_ok(snap) is (balance == 0)
    assert quota.credits_available(snap, load_quota_policy(), NOW) is (balance > 0)
    assert not quota.credits_available(snap, legacy_policy(), NOW)


@pytest.mark.parametrize('bad', [None, -1, float('nan'), float('inf'), True, '2500', 10**400])
def test_invalid_credit_balance_never_authorizes_fallback(bad):
    snap = replace(ultra_window(), remaining_credits=bad)
    assert not quota.credits_ok(snap, policy=load_quota_policy())
    assert not quota.credits_available(snap, load_quota_policy(), NOW)


def test_stale_snapshot_cannot_authorize_fallback():
    snap = replace(ultra_window(), remaining_credits=2500, taken_at=to_iso(NOW-timedelta(minutes=5)))
    assert not quota.credits_available(snap, load_quota_policy(), NOW)


def test_explicit_policy_required():
    p = load_quota_policy()
    assert quota.ai_credits_enabled(validate_quota_policy(p))
    p['players']['gemini']['credits_must_be_zero'] = True
    with pytest.raises(ConfigError): validate_quota_policy(p)
    assert not quota.ai_credits_enabled(p)


def test_paid_fallback_forecast_and_repair_record_balances_without_claiming_cost(env):
    snaps = iter([replace(ultra_window(0, 0), remaining_credits=n) for n in (2500,2495,2495,2494)])
    summary, rows, adapter = env([{'text':'The probability is 0.31 https://example.com/a'}, {'structured':_good()}],
        player='gemini', quota_policy=load_quota_policy(), quota_snapshot=lambda **kw: next(snaps))
    assert [r.profile for r in adapter.requests] == ['tier1','format_repair']
    assert all(r.allow_ai_credits for r in adapter.requests)
    assert summary['questions'][0]['selected_attempt_id'] == rows[-1]['attempt_id']
    assert rows[0]['ai_credits_before'] == 2500 and rows[-1]['ai_credits_after'] == 2494
    assert all(r['safety_stop_reason'] is None for r in rows)
    assert all(r['ai_credits_cost_status'] == 'unattributed_balance_observations' for r in rows)
    assert all(r['quota_policy_version'] == load_quota_policy()['version'] for r in rows)


def test_empty_credits_does_not_bypass_empty_subscription(env):
    summary, rows, adapter = env([], player='gemini', quota_policy=load_quota_policy(),
        quota_snapshot=lambda **kw: ultra_window(0, 0))
    assert not rows and not adapter.requests and summary.get('line_stopped')


@pytest.mark.parametrize('tier',[1,2])
def test_budget_quota_exhaustion_with_credits_preserves_attempt_caps(ledger,tier):
    attempt(ledger, player='gemini', total=30)
    save_reading(ledger.root, replace(ultra_window(0,0),remaining_credits=2500),aid='new')
    result=reserve(ledger,player='gemini',tier=tier)
    assert result['allowed'] and result['ai_credits_fallback_available']
    ledger.outcome('new',False)
    ledger.campaign['weekly_attempt_caps']['gemini']=1
    save_reading(ledger.root, replace(ultra_window(0,0),remaining_credits=2500),aid='cap')
    result=reserve(ledger,player='gemini',tier=tier,aid='cap')
    assert not result['allowed'] and result['reason']=='weekly_attempt_capacity_reserved_or_exhausted'


def test_credits_do_not_bypass_tier2_token_capacity(ledger):
    attempt(ledger,player='gemini',total=30)
    attempt(ledger,aid='deep',tier=2,player='gemini',total=100)
    save_reading(ledger.root,replace(ultra_window(0,0),remaining_credits=2500),aid='new')
    result=reserve(ledger,player='gemini',tier=2)
    assert not result['allowed'] and result['reason']=='question_tier2_token_capacity'


def test_credit_policy_handoff_keeps_all_predecessor_usage(tmp_path,monkeypatch):
    new_policy=load_quota_policy();old_policy=legacy_policy()
    monkeypatch.setattr(C,'load_quota_policy',lambda:old_policy)
    # The historical chain's helper reads today's policy; pin the fixture's historical hash.
    import test_d151_gemini_carbon as D151
    monkeypatch.setattr(D151,'load_quota_policy',lambda:old_policy)
    base,d151,d152,cfg=_chain(tmp_path,monkeypatch,cap=1)
    C.register(tmp_path,d152,now=lambda:D152_START)
    finished(tmp_path,'prior',START+timedelta(hours=2))
    start=D152_START+timedelta(hours=1)
    d153=_successor(d152,'d153_credits',start,cfg,'PLAN D153')
    d153['budget_handoff']['version']=H.CREDITS_HANDOFF_VERSION
    d153['quota_policy_sha256']=hash_obj(new_policy)
    monkeypatch.setattr(C,'load_quota_policy',lambda:new_policy)
    C.register(tmp_path,d153,now=lambda:start)
    assert H.accounting_start(tmp_path,d153)==START
    assert len(H.ancestors(d153,read_complete(tmp_path/'continuous_campaigns.jsonl')))==3
    assert not reserve_claude(tmp_path,d153,now=start)['allowed']
    with pytest.raises(ValueError,match='superseded'): reserve_claude(tmp_path,d152,now=start)


@pytest.mark.parametrize('cause,release', [('argon_personal_or_tier1_reserve',True),
    ('quota_5h_wait',True),('quota_weekly_wait',True),('tier2_token_breaker',False),
    ('weekly_attempt_capacity_reserved_or_exhausted',False),('unresolved_or_running_attempt',False)])
def test_credit_snapshot_releases_only_quota_waits(tmp_path,cause,release):
    import scheduler as S
    from test_scheduler import campaign
    from test_d121_review import wait_row
    s=S.Scheduler(tmp_path,campaign(),snapshots=lambda:{},now=lambda:NOW,acceptance_log=tmp_path/'acceptance.jsonl')
    s._wait_snapshot_checked=True
    snap=replace(ultra_window(0,0),remaining_credits=2500)
    save_reading(tmp_path,snap)
    result=s._reevaluate_waits([wait_row(cause)])
    assert result==({'wait-100'} if release else set())
    if release:
        assert read_complete(s.jobs_log)[-1]['reason']=='ai_credits_fallback_available'


@pytest.mark.parametrize('mutation',['run_config','cap','authorization','same_policy','end'])
def test_credits_handoff_rejects_unrelated_changes(tmp_path,monkeypatch,mutation):
    old_policy=legacy_policy();new_policy=load_quota_policy()
    import test_d151_gemini_carbon as D151
    monkeypatch.setattr(C,'load_quota_policy',lambda:old_policy)
    monkeypatch.setattr(D151,'load_quota_policy',lambda:old_policy)
    base,d151,d152,cfg=_chain(tmp_path,monkeypatch)
    C.register(tmp_path,d152,now=lambda:D152_START)
    start=D152_START+timedelta(hours=1)
    d153=_successor(d152,'d153_credits',start,cfg,'PLAN D153')
    d153['budget_handoff']['version']=H.CREDITS_HANDOFF_VERSION
    d153['quota_policy_sha256']=hash_obj(new_policy)
    monkeypatch.setattr(C,'load_quota_policy',lambda:new_policy)
    if mutation=='run_config':
        changed=copy.deepcopy(cfg);changed['timeouts_s']['tier1']+=1
        monkeypatch.setattr(C,'load_run_config',lambda:changed)
        d153['run_config_sha256']=hash_obj(changed)
    elif mutation=='cap':d153['weekly_attempt_caps']['gemini']+=1
    elif mutation=='authorization':d153['budget_handoff']['authorization']='PLAN D152'
    elif mutation=='same_policy':
        d153['quota_policy_sha256']=hash_obj(old_policy)
        monkeypatch.setattr(C,'load_quota_policy',lambda:old_policy)
    elif mutation=='end':d153['budget_window_end']=to_iso(START+timedelta(days=8))
    before=(tmp_path/'continuous_campaigns.jsonl').read_bytes()
    with pytest.raises(ValueError):C.register(tmp_path,d153,now=lambda:start)
    assert (tmp_path/'continuous_campaigns.jsonl').read_bytes()==before
