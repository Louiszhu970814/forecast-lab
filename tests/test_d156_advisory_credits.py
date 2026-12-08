"""Synthetic D156 regressions: credit freshness, missing-only calls and editor accounting."""
import copy
import hashlib
import json
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace

import pytest
import advisory_comment as E
import human_advice as H
import forecast as F
import quota
import budget_handoff as BH
import continuous as C
from flab.config import load_quota_policy,load_run_config,validate_quota_policy,ConfigError
from flab.external_usage import usage,editing_usage,guards
from flab.ids import hash_obj
from flab.jsonl import append_record
from flab.ledger import read_complete
from flab.timeutil import to_iso,parse_iso
from test_forecast import NOW,env,_good
from test_budget import ledger,attempt
from test_quota_ultra import ultra_window,save_reading
from test_d155_gpt_cap import prepare as prepare_d155,NOW as D155_NOW


def credit_snapshot(reset=None,balance=2000):
    snap=replace(ultra_window(0,0),remaining_credits=balance)
    return replace(snap,buckets={k:replace(b,reset_time=reset) if k in
        (quota.GEMINI_WEEKLY_BUCKET_ID,quota.GEMINI_5H_BUCKET_ID) else b for k,b in snap.buckets.items()})


@pytest.mark.parametrize('reset',[None,'invalid',to_iso(NOW-timedelta(seconds=1))])
def test_current_credits_independent_of_subscription_reset(reset):
    snap=credit_snapshot(reset)
    policy=load_quota_policy()
    assert quota.credits_available(snap,policy,NOW)
    assert quota.forecast_snapshot_fresh(snap,policy,NOW)
    assert not quota.fresh(snap,NOW,policy=policy)
    old=copy.deepcopy(policy);old['version']='quota_policy_v8'
    old['players']['gemini'].pop('advisory_editing_ai_credits')
    assert not quota.credits_available(snap,old,NOW)


@pytest.mark.parametrize('mutation',['old','future','stale','zero','unknown','negative','nan','layout'])
def test_bad_credit_evidence_cannot_authorize(mutation):
    snap=credit_snapshot()
    if mutation=='old':snap=replace(snap,taken_at=to_iso(NOW-timedelta(seconds=91)))
    elif mutation=='future':snap=replace(snap,taken_at=to_iso(NOW+timedelta(seconds=1)))
    elif mutation=='stale':snap=replace(snap,stale=True)
    elif mutation=='layout':snap=replace(snap,buckets={})
    else:snap=replace(snap,remaining_credits={'zero':0,'unknown':None,'negative':-1,'nan':float('nan')}[mutation])
    assert not quota.credits_available(snap,load_quota_policy(),NOW)


def test_forecast_starts_with_missing_resets_and_credits(env):
    summary,rows,adapter=env([{'structured':_good()}],player='gemini',quota_policy=load_quota_policy(),
                           quota_snapshot=lambda **kw:credit_snapshot())
    assert len(adapter.requests)==len(rows)==1
    assert adapter.requests[0].allow_ai_credits and rows[0]['ai_credits_before']==2000


def test_credit_budget_preserves_attempt_and_bot_reserve(ledger):
    save_reading(ledger.root,credit_snapshot(),aid='new')
    req={'player':'gemini','tier':1,'question_id':7,'attempt_id':'new'}
    result=ledger.reserve(req,pending_tier1=0,expected_new=0,repair_reserve=0,advisory_protected=22)
    assert result['allowed'] and result['protected_attempts']==22
    ledger.outcome('new',False)
    ledger.campaign['weekly_attempt_caps']['gemini']=22
    save_reading(ledger.root,credit_snapshot(),aid='cap')
    result=ledger.reserve({**req,'attempt_id':'cap'},pending_tier1=0,expected_new=0,repair_reserve=0,advisory_protected=22)
    assert not result['allowed'] and result['reason']=='weekly_attempt_capacity_reserved_or_exhausted'


def test_editor_opt_in_never_inferred_from_legacy_policy():
    policy=load_quota_policy();assert quota.advisory_editing_credits_enabled(policy)
    for field,value in [('version','quota_policy_v8'),('advisory_editing_ai_credits',False),('ai_credits_fallback',False)]:
        changed=copy.deepcopy(policy)
        if field=='version':changed[field]=value
        else:changed['players']['gemini'][field]=value
        assert not quota.advisory_editing_credits_enabled(changed)
    policy['version']='quota_policy_v8'
    with pytest.raises(ConfigError):validate_quota_policy(policy)


def prior_batch(root,shared):
    append_record(root/'runs.jsonl',{'question_id':7,'missing_players':['gemini']})
    for p in ('claude','gpt'):
        append_record(shared/'advisory_usage.jsonl',{'type':'advisory_admitted','at':to_iso(NOW),
            'attempt_id':p,'player':p,'question_id':7})
        append_record(shared/'advisory_usage.jsonl',{'type':'advisory_finished','at':to_iso(NOW),
            'attempt_id':p,'player':p,'started':True})


def test_missing_only_excludes_completed_and_requires_reason(tmp_path):
    root=tmp_path/'batch';prior_batch(root,tmp_path)
    assert H.missing_players(root,tmp_path,{'question_id':7},reason='explicit completion')==['gemini']
    with pytest.raises(ValueError,match='reason'):H.missing_players(root,tmp_path,{'question_id':7},reason='')
    append_record(root/'gemini/forecast_attempt_starts.jsonl',{'attempt_id':'unknown'})
    with pytest.raises(ValueError,match='cannot be repeated'):
        H.missing_players(root,tmp_path,{'question_id':7},reason='again')


def test_admitted_but_unstarted_model_is_not_silently_retried(tmp_path):
    root=tmp_path/'batch';prior_batch(root,tmp_path)
    append_record(tmp_path/'advisory_usage.jsonl',{'type':'advisory_admitted','at':to_iso(NOW),
        'attempt_id':'g','player':'gemini','question_id':7})
    with pytest.raises(ValueError,match='unresolved'):
        H.missing_players(root,tmp_path,{'question_id':7},reason='completion')
    append_record(tmp_path/'advisory_usage.jsonl',{'type':'advisory_finished','at':to_iso(NOW),
        'attempt_id':'g','player':'gemini','started':False})
    with pytest.raises(ValueError,match='cannot be repeated'):
        H.missing_players(root,tmp_path,{'question_id':7},reason='completion')


@pytest.fixture
def editor_case(tmp_path,monkeypatch):
    root=tmp_path/'data/advisory/one';root.mkdir(parents=True)
    (tmp_path/'config').mkdir();(tmp_path/'reports/advisory').mkdir(parents=True)
    cfg,policy=load_run_config(),load_quota_policy()
    for name,data in [('run_config_v2.json',cfg),('quota_policy.json',policy)]:
        (tmp_path/'config'/name).write_text(json.dumps(data))
    campaign={'campaign_id':'test','budget_window_start':to_iso(NOW-timedelta(hours=1)),
        'budget_window_end':to_iso(NOW+timedelta(days=1)),'weekly_attempt_caps':dict.fromkeys(('claude','gemini','gpt'),200),
        'expected_new_questions':10,'repair_reserve':2,'run_config_sha256':hash_obj(cfg),'quota_policy_sha256':hash_obj(policy)}
    (tmp_path/'config/cycle_campaign.json').write_text(json.dumps(campaign))
    append_record(root/'requests.jsonl',{'post_id':8,'question_id':7,'tournament_id':33108})
    append_record(root/'aggregates.jsonl',{'record_id':'agg','question_id':7,'status':'ready'})
    report=tmp_path/'reports/advisory/report.md';report.write_text('Synthetic completed report; no actual question.')
    append_record(root/'reports.jsonl',{'aggregate_id':'agg','question_id':7,'sha256':hashlib.sha256(report.read_bytes()).hexdigest()})
    monkeypatch.setattr(E,'utc_now',lambda:NOW)
    monkeypatch.setattr(E,'get_secret',lambda *a:'synthetic')
    monkeypatch.setattr(E,'MetaculusClient',lambda *a:SimpleNamespace(get_post=lambda *a:{}))
    monkeypatch.setattr(H,'exclusion_index',lambda *a,**k:(None,[]))
    monkeypatch.setattr(H,'safe_snapshot',lambda *a,**k:{})
    monkeypatch.setattr(F,'preflight',lambda *a,**k:SimpleNamespace(ok=True))
    monkeypatch.setattr(E.quota,'snapshot',lambda *a,**k:credit_snapshot())
    requests=[]
    def run(req):
        requests.append(req)
        return SimpleNamespace(completed=True,violations=[],tool_call_counts={'finish':1},usage={'output_tokens':20},
            usage_raw={'log_model_check':'verified'},reported_model_id='Gemini 4 Carbon (Medium)',error_type=None,
            structured={'answer':'AI-assisted synthetic comment.'})
    monkeypatch.setattr(E.gemini,'run',run)
    return tmp_path,root,report,requests,campaign,policy


def test_editor_credits_charged_once_without_forecast_sample(editor_case):
    project,root,report,requests,campaign,policy=editor_case
    result=E.run(root,report,project=project)
    assert result['automatic_submissions']==0 and len(requests)==1 and requests[0].allow_ai_credits
    admitted,finished=editing_usage(project/'data')
    assert len(admitted)==len(finished)==1 and next(iter(finished.values()))['started'] is True
    assert not read_complete(project/'data/forecasts.jsonl') and not read_complete(project/'data/advisory_usage.jsonl')
    with pytest.raises(ValueError,match='no implicit retry'):E.run(root,report,project=project)
    import budget
    b=budget.Budget(project/'data',campaign,policy,'next',now=lambda:NOW)
    save_reading(project/'data',credit_snapshot(),aid='next')
    d=b.reserve({'player':'gemini','tier':1,'question_id':9,'attempt_id':'next'},
                pending_tier1=0,expected_new=0,repair_reserve=0,advisory_protected=22)
    assert d['allowed'] and d['weekly_attempts_used']==1


def test_editor_unknown_is_charged_blocks_future_and_cannot_retry(editor_case,monkeypatch):
    project,root,report,requests,_,_=editor_case
    def interrupt(req):raise RuntimeError('unknown external outcome')
    monkeypatch.setattr(E.gemini,'run',interrupt)
    with pytest.raises(RuntimeError):E.run(root,report,project=project)
    admitted,finished=usage(project/'data');assert len(admitted)==1 and not finished
    with pytest.raises(ValueError,match='no implicit retry'):E.run(root,report,project=project)


def test_editor_cannot_approve_report_for_old_aggregate(editor_case):
    project,root,report,requests,_,_=editor_case
    append_record(root/'aggregates.jsonl',{'record_id':'new','question_id':7,'status':'ready'})
    with pytest.raises(ValueError,match='latest aggregate'):E.run(root,report,project=project)
    assert not requests


@pytest.mark.parametrize('origin',['bot','advisory','practice','editing'])
def test_editor_respects_shared_actual_quota_backoff(editor_case,origin):
    project,root,report,requests,_,_=editor_case
    row={'attempt_id':'quota','player':'gemini','question_id':99,
         'finished_at_utc':to_iso(NOW-timedelta(seconds=5)),
         'pipeline_version':F.PIPELINE_VERSION,'model_check':'verified','error_type':'quota_exhausted',
         'quota_retry_at_utc':to_iso(NOW+timedelta(seconds=F.QUOTA_BACKOFF_S-5))}
    if origin=='bot':
        row.update(type='forecast_attempt');row.pop('quota_retry_at_utc')
        append_record(project/'data/forecasts.jsonl',row)
    else:
        file,kind,version={'advisory':('advisory_guards.jsonl','advisory_attempt_guard','advisory_v1'),
            'practice':('practice_guards.jsonl','practice_attempt_guard','closed_practice_v1'),
            'editing':('advisory_editing_guards.jsonl','editing_attempt_guard','advisory_editing_v1')}[origin]
        row.update(type=kind,version=version)
        if origin!='advisory':row['own_audit_flags']=[]
        append_record(project/'data'/file,row)
    with pytest.raises(ValueError,match='wait|backoff'):
        E.run(root,report,project=project)
    assert not requests and not editing_usage(project/'data')[0]


@pytest.mark.parametrize('failure',['quota_exhausted','model_mismatch','tool_scope_violation'])
def test_editor_failure_publishes_shared_guard_before_closing(editor_case,monkeypatch,failure):
    project,root,report,requests,_,_=editor_case
    original=E.gemini.run
    def fail(req):
        result=original(req)
        result.completed=False;result.error_type=failure
        if failure=='model_mismatch':result.usage_raw={'log_model_check':'mismatch'}
        if failure=='tool_scope_violation':result.tool_call_counts={'read_url_content':1}
        return result
    monkeypatch.setattr(E.gemini,'run',fail)
    with pytest.raises(ValueError,match='validation failed'):E.run(root,report,project=project)
    shared=project/'data';rows=guards(shared)
    assert len(rows)==1 and rows[0]['error_type']==failure
    assert len(editing_usage(shared)[0])==len(editing_usage(shared)[1])==1
    stop=F.line_stopped(shared/'line_status.jsonl','gemini',shared/'forecasts.jsonl',now=NOW)
    if failure in ('quota_exhausted','model_mismatch'):
        assert stop and parse_iso(stop['until'])>NOW
        assert F.line_stopped(shared/'line_status.jsonl','gemini',shared/'forecasts.jsonl',
            now=NOW+timedelta(hours=1)) is None
    else:
        assert stop is None  # D149 keeps permanent stops disabled.
    assert not (root/'gemini_comment_draft.md').exists()


def test_v3_admission_roundtrips_in_shared_usage(ledger,monkeypatch):
    monkeypatch.setattr(H,'utc_now',lambda:NOW)
    request={'player':'claude','tier':1,'question_id':7,'attempt_id':'v3'}
    H.register_admission(ledger.root,ledger,ledger.root/'batch',request,0,
        spec={'request_id':'r3','update_reason':None},snap={'content_hash':'original'})
    row=usage(ledger.root)[0]['v3']
    assert row['version']=='advisory_v3' and row['request_id']=='r3' and row['content_hash']=='original'


def test_d156_handoff_retains_original_root_and_usage(tmp_path,monkeypatch):
    _,old,policy=prepare_d155(tmp_path,monkeypatch)
    old_policy=copy.deepcopy(policy);old_policy['version']='quota_policy_v8'
    old_policy['players']['gemini'].pop('advisory_editing_ai_credits')
    old['quota_policy_sha256']=hash_obj(old_policy)
    monkeypatch.setattr(C,'load_quota_policy',lambda:old_policy)
    C.register(tmp_path,old,now=lambda:D155_NOW)
    new=copy.deepcopy(old);new.update(campaign_id='d156',budget_window_start=to_iso(D155_NOW+timedelta(hours=1)),
        quota_policy_sha256=hash_obj(policy),budget_handoff={**old['budget_handoff'],
        'version':BH.ADVISORY_CREDITS_HANDOFF_VERSION,'authorization':'PLAN D156',
        'source_campaign_id':old['campaign_id'],'source_sha256':hash_obj(old)})
    monkeypatch.setattr(C,'load_quota_policy',lambda:policy)
    previous=(tmp_path/'continuous_campaigns.jsonl').read_bytes()
    C.register(tmp_path,new,now=lambda:D155_NOW+timedelta(hours=1))
    assert (tmp_path/'continuous_campaigns.jsonl').read_bytes().startswith(previous)
    assert to_iso(BH.accounting_start(tmp_path,new))==new['budget_handoff']['accounting_start']
    assert len(BH.ancestors(new,read_complete(tmp_path/'continuous_campaigns.jsonl')))==3
    for key,value in [('weekly_attempt_caps',{'claude':200,'gemini':201,'gpt':200}),('run_config_sha256','x'*64),
                      ('repair_reserve',99),('budget_window_end',to_iso(D155_NOW+timedelta(days=99)))]:
        bad=copy.deepcopy(new);bad[key]=value
        with pytest.raises(ValueError):BH.ancestors(bad,read_complete(tmp_path/'continuous_campaigns.jsonl'))
