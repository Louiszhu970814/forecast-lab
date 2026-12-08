"""Synthetic routing, accounting, permission, and exact restore-boundary checks."""
import copy
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace

import pytest
import agy_routing as AR
import forecast as F
import quota
import scheduler as S
from adapters import gemini
from flab.config import load_run_config, load_quota_policy, validate_run_config
from flab.ids import hash_obj
from flab.jsonl import append_record
from flab.ledger import read_complete
from flab.timeutil import parse_iso, to_iso
from test_forecast import env, _good
from test_adapter_gemini import _make_req, _write_stream, OK_RESULT
from test_budget import ledger, reserve, attempt
from test_comment import row, make

NOW = parse_iso('2026-11-18T00:00:00.000Z')
END = parse_iso(AR.RESTORE)


def snap(g=.9, c=.8, *, now=NOW, credits=253, short=.9, **kw):
    values = [(quota.GEMINI_WEEKLY_BUCKET_ID,g,'weekly','Gemini Models'),
              (quota.GEMINI_5H_BUCKET_ID,short,'5h','Gemini Models'),
              (quota.THIRD_PARTY_WEEKLY_BUCKET_ID,c,'weekly','Claude and GPT models'),
              (quota.THIRD_PARTY_5H_BUCKET_ID,short,'5h','Claude and GPT models')]
    buckets = {k:quota.BucketQuota(k,v,to_iso(now+timedelta(days=3 if period=='weekly' else 0,hours=4)),period,group_name=group)
               for k,v,period,group in values}
    return quota.QuotaSnapshot(buckets,credits,taken_at=to_iso(now),**kw)


def select(root, s, now=NOW, cfg=None, tier=1):
    return AR.select(cfg or load_run_config(),root,now,s,load_quota_policy(),tier=tier)


@pytest.mark.parametrize('tier',[1,2])
def test_primary_preserves_profiles_and_no_credits_before_restore(tmp_path,tier):
    profile,bound,meta=select(tmp_path,snap(),tier=tier)
    assert {k:profile[k] for k in ('model','effort')}==AR.PRIMARY_PROFILES[tier]
    assert meta['model_family']=='gemini' and meta['source_cli']=='agy'
    assert bound.allow_ai_credits is False
    assert not quota.credits_available(bound,load_quota_policy(),NOW)
    assert quota.credits_ok(bound,policy=load_quota_policy())
    assert read_complete(tmp_path/'agy_routing.jsonl')==[]


@pytest.mark.parametrize('tier',[1,2])
def test_exhaustion_latches_opus_until_exact_restore_across_restart(tmp_path,tier):
    cfg=load_run_config(); original=snap(0)
    profile,bound,meta=select(tmp_path,original,tier=tier)
    assert profile['model']==AR.FALLBACK and profile['effort']=='high'
    assert meta['quota_group']=='3p' and meta['model_family']=='claude'
    assert quota.argon_buckets(bound).weekly.id==quota.THIRD_PARTY_WEEKLY_BUCKET_ID
    assert bound.buckets==original.buckets and original.quota_group is None
    # A new context with an apparently recovered Gemini reading stays on fallback.
    assert select(tmp_path,snap(),NOW+timedelta(minutes=1))[0]['model']==AR.FALLBACK
    assert select(tmp_path,snap(now=END-timedelta(microseconds=1)),END-timedelta(microseconds=1))[0]['model']==AR.FALLBACK
    profile,bound,meta=select(tmp_path,snap(now=END),END,tier=tier)
    assert profile['model']==AR.PRIMARY_PROFILES[tier]['model'] and meta['quota_group']=='gemini'
    assert bound.allow_ai_credits is True  # existing D153/D156 policy resumes
    assert select(tmp_path,snap(0,now=END+timedelta(days=1)),END+timedelta(days=1))[0]['model']==AR.PRIMARY
    events=read_complete(tmp_path/'agy_routing.jsonl')
    assert [r['type'] for r in events]==['agy_fallback_activated','agy_primary_restored']
    assert all(r['restore_at_utc']==AR.RESTORE for r in events)
    assert cfg==load_run_config()


@pytest.mark.parametrize('bad',['stale','future','old','unknown'])
def test_unknown_observation_never_activates_fallback(tmp_path,bad):
    s=snap(0)
    if bad=='stale':s=replace(s,stale=True)
    elif bad=='future':s=replace(s,taken_at=to_iso(NOW+timedelta(seconds=1)))
    elif bad=='old':s=replace(s,taken_at=to_iso(NOW-timedelta(seconds=91)))
    else:s=replace(s,buckets={})
    assert select(tmp_path,s)[0]['model']==AR.PRIMARY
    assert not read_complete(tmp_path/'agy_routing.jsonl')


def test_missing_gemini_reset_does_not_block_known_empty_to_healthy_third_party(tmp_path):
    s=snap(0);s=replace(s,buckets={k:replace(v,reset_time=None) if k.startswith('gemini') else v for k,v in s.buckets.items()})
    _,bound,_=select(tmp_path,s)
    assert quota.fresh(bound,NOW,policy=load_quota_policy())
    ctx=F.Context('gemini',None,load_run_config(),'test',F.Preflight('gemini'),now=lambda:NOW,
        quota_log=tmp_path/'quota.jsonl',forecasts_log=tmp_path/'forecasts.jsonl')
    assert F.gemini_admission(ctx,bound)[0] is None


@pytest.mark.parametrize('c',[0,.01])
def test_empty_third_party_cannot_use_gemini_credits(tmp_path,c):
    _,bound,_=select(tmp_path,snap(0,c))
    ctx=F.Context('gemini',None,load_run_config(),'test',F.Preflight('gemini'),now=lambda:NOW,
        quota_log=tmp_path/'quota.jsonl',forecasts_log=tmp_path/'forecasts.jsonl')
    reason,info=F.gemini_admission(ctx,bound)
    assert reason.startswith('quota_exhausted')
    assert info['quota_weekly_bucket']=='3p-weekly'
    assert not quota.credits_available(bound,load_quota_policy(),NOW)


def test_actual_fallback_request_and_record_identity(env):
    _,rows,adapter=env([{'structured':_good()}],player='gemini',now=NOW,quota_snapshot=lambda **kw:snap(0))
    assert len(rows)==1 and adapter.requests[0].model==AR.FALLBACK
    assert adapter.requests[0].effort=='high' and adapter.requests[0].allow_ai_credits is False
    assert rows[0]['player']=='gemini' and rows[0]['source_cli']=='agy' and rows[0]['quota_group']=='3p'
    assert rows[0]['requested_model_id']==AR.FALLBACK and rows[0]['safety_stop_reason'] is None


def test_official_quota_error_switches_next_attempt_without_bypassing_retry_limit(env):
    _,rows,adapter=env([{'completed':False,'error_type':'quota_exhausted','error':'quota exceeded'}],
        player='gemini',now=NOW,quota_snapshot=lambda **kw:snap())
    assert adapter.requests[0].model==AR.PRIMARY and rows[0]['error_type']=='quota_exhausted'
    _,rows,adapter=env([{'structured':_good()}],player='gemini',now=NOW+timedelta(seconds=1),quota_snapshot=lambda **kw:snap())
    assert adapter.ran==1 and adapter.requests[0].model==AR.FALLBACK
    assert len(rows)==2 and rows[-1]['attempt_kind']=='rerun'
    _,rows,adapter=env([],player='gemini',now=NOW+timedelta(seconds=2),quota_snapshot=lambda **kw:snap())
    assert adapter.ran==0 and len(rows)==2


def test_boundary_restores_next_call_without_killing_inflight(env):
    _,rows,adapter=env([{'structured':_good()}],player='gemini',now=END-timedelta(seconds=1),
        after=END+timedelta(seconds=10),quota_snapshot=lambda **kw:snap(0,now=END-timedelta(seconds=1)))
    assert adapter.requests[0].model==AR.FALLBACK and rows[0]['quota_group']=='3p'
    _,rows,adapter=env([{'structured':_good()}],player='gemini',ledger='restored',now=END,
        quota_snapshot=lambda **kw:snap(now=END))
    assert adapter.requests[0].model==AR.PRIMARY and adapter.requests[0].allow_ai_credits is True


def test_quota_wait_is_bound_to_group_and_caps_remain_separate(tmp_path):
    select(tmp_path,snap(0)); cfg=load_run_config()
    primary={'player':'gemini','quota_group':'gemini'}
    fallback={'player':'gemini','quota_group':'3p'}
    assert AR.supersedes_quota_wait(cfg,tmp_path,NOW,primary)
    assert not AR.supersedes_quota_wait(cfg,tmp_path,NOW,fallback)
    assert AR.supersedes_quota_wait(cfg,tmp_path,END,fallback)
    assert not AR.supersedes_quota_wait(cfg,tmp_path,END,primary)
    assert not AR.supersedes_quota_wait(cfg,tmp_path,NOW,{'player':'claude'})


def test_scheduler_releases_old_group_wait_but_keeps_weekly_cap(tmp_path):
    cfg=load_run_config();policy=load_quota_policy();select(tmp_path,snap(0))
    sched=object.__new__(S.Scheduler)
    sched.root=tmp_path;sched.cfg=cfg;sched.policy=policy;sched.now=lambda:NOW
    sched._wait_snapshot_checked=False;sched.extra=lambda p:{'quota_snapshot':lambda **kw:snap(0)}
    sched.campaign={'budget_window_end':to_iso(NOW+timedelta(days=4))}
    sched.jobs_log=tmp_path/'scheduler_jobs.jsonl'
    sched.budget=SimpleNamespace(log=tmp_path/'budget_events.jsonl')
    common={'version':S.VERSION,'player':'gemini','tier':1,'question_id':7,'finished_at':to_iso(NOW-timedelta(minutes=1))}
    rows=[{**common,'record_id':'quota','outcome':'quota_weekly_wait','quota_retry_at_utc':AR.RESTORE},
          {**common,'record_id':'cap','outcome':'budget_wait','budget_reason':'weekly_attempt_capacity_reserved_or_exhausted'}]
    assert sched._reevaluate_waits(rows)=={'quota'}


def test_fallback_budget_counts_original_slot_and_preserves_cap(ledger):
    ledger.now=lambda:NOW;ledger.campaign.update(budget_window_start=to_iso(NOW-timedelta(days=1)),budget_window_end=to_iso(NOW+timedelta(days=6)))
    ledger.campaign['weekly_attempt_caps']['gemini']=1
    attempt(ledger,player='gemini',started=NOW-timedelta(hours=1))
    _,bound,_=select(ledger.root,snap(0))
    append_record(ledger.root/'quota.jsonl',{'type':'quota_snapshot','attempt_id':'new','when':'before',**bound.to_dict()})
    result=reserve(ledger,player='gemini')
    assert not result['allowed'] and result['weekly_attempts_used']==1
    assert result['reason']=='weekly_attempt_capacity_reserved_or_exhausted'
    assert result['quota_weekly_bucket']=='3p-weekly'


def test_estimation_never_divides_third_party_usage_by_gemini_calls(tmp_path):
    _,bound,_=select(tmp_path,snap(0,.8))
    attempts=[{'player':'gemini','started_at_utc':to_iso(NOW),'requested_model_id':AR.PRIMARY} for _ in range(9)]
    attempts.append({'player':'gemini','started_at_utc':to_iso(NOW),'requested_model_id':AR.FALLBACK,'quota_group':'3p'})
    info=quota.window_usage(attempts,[],current=bound)
    assert info['gemini_calls']==1 and info['bucket']=='3p-weekly'
    roundtrip=quota.parse_snapshot(bound.to_dict())
    assert roundtrip.quota_group=='3p' and roundtrip.allow_ai_credits is False


@pytest.mark.parametrize('model,effort,label',[(AR.PRIMARY,'high','Gemini 4 Neon (High)'),(AR.PRIMARY_PROFILES[2]['model'],'xhigh','Gemini 4 Neon (XHigh)'),(AR.FALLBACK,'high','Claude Opus 5.5 (High)')])
def test_cli_effort_and_permission_profiles_remain_restricted(tmp_path,model,effort,label):
    req=_make_req(tmp_path,model=model,effort=effort)
    argv=gemini.build_argv(req)
    assert '--effort' in argv
    assert '--dangerously-skip-permissions' not in argv and '--sandbox' in argv
    _write_stream(req,[],OK_RESULT,log=f'Propagating selected model override to backend: label="{label}"\n')
    assert gemini.parse(req,None).usage_raw['log_model_check']=='verified'


@pytest.mark.parametrize('key,value',[('restore_at','2026-11-22T00:30:00.000Z'),('fallback_model','claude-sonnet-5-5-high'),('use_ai_credits_before_restore',True),('authorization','other')])
def test_routing_is_exactly_authorized_and_finite(key,value):
    cfg=load_run_config();cfg['agy_routing'][key]=value
    with pytest.raises(ValueError):validate_run_config(cfg)


def test_comment_discloses_actual_fallback_model():
    result=make([row('gemini',agy_route='opus_fallback',requested_model_id=AR.FALLBACK)])
    assert 'Claude Opus 5.5 High via agy' in result['text'].replace('\\','')


def test_missing_group_is_inferred_conservatively_from_record_time(tmp_path):
    select(tmp_path,snap(0));cfg=load_run_config()
    prior={'player':'gemini','at':to_iso(NOW-timedelta(seconds=1))}
    during={'player':'gemini','at':to_iso(NOW+timedelta(seconds=1))}
    assert AR.supersedes_quota_wait(cfg,tmp_path,NOW,prior)
    assert not AR.supersedes_quota_wait(cfg,tmp_path,NOW+timedelta(seconds=2),during)
    assert not AR.supersedes_quota_wait(cfg,tmp_path,NOW,{'player':'gemini'})
    assert AR.supersedes_quota_wait(cfg,tmp_path,END,during)
    assert not AR.supersedes_quota_wait(cfg,tmp_path,END,prior)


def test_third_party_quota_wait_wakes_at_restoration(tmp_path):
    select(tmp_path,snap(0));cfg=load_run_config()
    row={'player':'gemini','quota_group':'3p'}
    assert AR.quota_wait_until(cfg,tmp_path,NOW,row,to_iso(END+timedelta(days=1)))==AR.RESTORE
    assert AR.quota_wait_until(cfg,tmp_path,NOW,{'player':'gpt'},to_iso(END+timedelta(days=1)))==to_iso(END+timedelta(days=1))
    sched=object.__new__(S.Scheduler);sched.cfg=cfg;sched.root=tmp_path;sched.continuous=True
    sched.now=lambda:END-timedelta(milliseconds=500)
    sched._pending_deadlines=lambda snapshots:[]
    assert sched._wait_timeout({})==.5


@pytest.mark.parametrize('after',[7,None])
def test_credit_disabled_calls_audit_unexpected_spend_or_unknown_balance(env,after):
    snapshots=iter([snap(0,credits=8),snap(0,credits=after)])
    _,rows,adapter=env([{'structured':_good()}],player='gemini',now=NOW,quota_snapshot=lambda **kw:next(snapshots))
    assert adapter.requests[0].allow_ai_credits is False
    assert 'while D157 disables credits' in rows[0]['safety_stop_reason']


def test_restore_after_budget_reservation_closes_without_old_model_call(env,monkeypatch):
    clock=[END-timedelta(seconds=1)]
    original=F.run_attempt
    def wrapped(ctx,*args,**kwargs):
        ctx.now=lambda:clock[0]
        ctx.before_attempt=lambda kind,aid:clock.__setitem__(0,END)
        return original(ctx,*args,**kwargs)
    monkeypatch.setattr(F,'run_attempt',wrapped)
    summary,rows,adapter=env([],player='gemini',now=clock[0],quota_snapshot=lambda **kw:snap(0,now=clock[0]))
    assert adapter.ran==0 and rows==[]
    assert 'route changed during admission' in str(summary)


def test_fresh_zero_with_expired_reset_does_not_latch_fallback(tmp_path):
    observed=snap(0)
    observed=replace(observed,buckets={k:replace(v,reset_time=to_iso(NOW-timedelta(seconds=1))) if k==quota.GEMINI_WEEKLY_BUCKET_ID else v for k,v in observed.buckets.items()})
    assert select(tmp_path,observed)[0]['model']==AR.PRIMARY
    assert not read_complete(tmp_path/'agy_routing.jsonl')
