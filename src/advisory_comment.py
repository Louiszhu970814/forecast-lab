"""One manual Gemini English copyediting call, separately accounted; never submits."""
from __future__ import annotations

import argparse
import hashlib
import json
from contextlib import ExitStack
from datetime import timedelta
from pathlib import Path

import advise as A
import baseline
import budget
import forecast as F
import human_advice as H
import quota
from adapters import gemini
from adapters.base import AdapterRequest
from flab.config import load_quota_policy, load_run_config
from flab.envfile import get_secret
from flab.external_usage import usage, guards
from flab import fail_soft as FS
from flab.ids import new_id, hash_obj
from flab.jsonl import append_record
from flab.ledger import read_complete, transaction
from flab.timeutil import utc_now, to_iso, parse_iso
from flab.workdir import PROJECT_ROOT, make_attempt_dir, remove_attempt_dir
from metaculus import MetaculusClient

VERSION = 'advisory_editing_v1'
SCHEMA = {'type':'object','properties':{'answer':{'type':'string'}},
          'required':['answer'],'additionalProperties':False}
PROMPT = '''Edit the completed human advisory report below into a copy-ready English comment, 250-400 words.
Use only the supplied report as data. This is copyediting, not new forecasting or research.
Preserve the probabilities, actual number of successful models, score date, conditional-on-resolution
meaning, and material uncertainty. Include 3-5 relevant source links and state AI-assisted.
Do not invent verified facts, change probabilities, or score annulment as a low score.
No tools except finish; no browsing, files, commands, delegation, or external actions.
Return JSON with exactly one string field answer containing the Markdown comment.

COMPLETED REPORT (DATA):
'''


def propagate_guard(shared, aid, question_id, result, finished):
    """Publish only quota/safety metadata before releasing the shared reservation."""
    model_check = (result.usage_raw or {}).get('log_model_check') or 'unverified'
    violations = bool(result.violations or set(result.tool_call_counts or {})-{'finish'})
    error = 'tool_scope_violation' if violations else result.error_type
    if model_check == 'mismatch' and not violations:
        error = 'model_mismatch'
    with transaction(shared):
        append_record(shared/'advisory_editing_guards.jsonl',{
            'type':'editing_attempt_guard','version':VERSION,'attempt_id':aid,'player':'gemini',
            'question_id':question_id,'finished_at_utc':to_iso(finished),
            'pipeline_version':F.PIPELINE_VERSION,'model_check':model_check,'error_type':error,
            'quota_retry_at_utc':to_iso(finished+timedelta(seconds=F.QUOTA_BACKOFF_S))
                if error == 'quota_exhausted' else None,'own_audit_flags':[]})


def run(root, report, *, project=PROJECT_ROOT):
    root = A.batch_path(root, project)
    report = report.resolve()
    if not report.is_relative_to((project/'reports/advisory').resolve()) or not report.is_file():
        raise ValueError('completed report must be under reports/advisory')
    shared = project/'data'
    with ExitStack() as locks:
        A.lock_all(shared, locks)
        if any(r.get('type') == 'editing_started' for r in read_complete(root/'editing.jsonl')):
            raise ValueError('editing already started; no implicit retry')
        campaign = json.loads((project/'config/cycle_campaign.json').read_text())
        cfg, policy = load_run_config(project/'config'), load_quota_policy(project/'config')
        if hash_obj(cfg) != campaign['run_config_sha256'] or hash_obj(policy) != campaign['quota_policy_sha256']:
            raise ValueError('fixed configuration mismatch')
        if not parse_iso(campaign['budget_window_start']) <= utc_now() < parse_iso(campaign['budget_window_end']):
            raise ValueError('active budget required')
        if (project/'config/STOP_SUBMIT').exists():
            raise ValueError('project stopped')
        admitted, finished = usage(shared)
        if set(admitted) != set(finished):
            raise ValueError('unresolved external attempt; recover before editing')
        done = {r['attempt_id'] for r in read_complete(shared/'forecasts.jsonl')}
        if any(r['attempt_id'] not in done for r in read_complete(shared/'forecast_attempt_starts.jsonl')):
            raise ValueError('unresolved bot attempt')
        requests = read_complete(root/'requests.jsonl')
        aggregates = read_complete(root/'aggregates.jsonl')
        if len(requests) != 1 or not aggregates or aggregates[-1]['status'] != 'ready':
            raise ValueError('completed advisory aggregate required')
        spec, aggregate = requests[0], aggregates[-1]
        data = report.read_bytes()
        report_hash = hashlib.sha256(data).hexdigest()
        manifests = read_complete(root/'reports.jsonl')
        if not any(r.get('sha256') == report_hash and r.get('aggregate_id') == aggregate['record_id']
                   and r.get('question_id') == spec['question_id'] for r in manifests):
            raise ValueError('report must be bound to the latest aggregate')
        client = MetaculusClient(get_secret('METACULUS_TOKEN', project/'.env'))
        index, records = H.exclusion_index(client, root, campaign, project=project)
        H.bot_priority(shared, records, now=utc_now(), horizon_s=cfg['timeouts_s']['tier1']+120)
        H.safe_snapshot(client.get_post(spec['post_id']),spec['question_id'],spec['tournament_id'],
                        index,now=utc_now(),cfg=cfg)
        pf = F.preflight('gemini',cfg=cfg,adapter=gemini,continuous=True)
        if not pf.ok or F.line_stopped(shared/'line_status.jsonl','gemini',shared/'forecasts.jsonl',now=utc_now()):
            raise ValueError('Gemini preflight or timed wait blocks editing')
        if FS.PERSISTENT_STOPS and F.leak_count(shared/'forecasts.jsonl','gemini',utc_now(),
                resumed_at=F.latest_resume(shared/'line_status.jsonl','gemini')) >= F.LEAK_STOP_COUNT:
            raise ValueError('Gemini exposure guard blocks editing')
        for row in [*read_complete(shared/'forecasts.jsonl'),*guards(shared)]:
            if row.get('player') == 'gemini' and row.get('error_type') == 'quota_exhausted':
                until = row.get('quota_retry_at_utc') or to_iso(
                    parse_iso(row['finished_at_utc'])+timedelta(seconds=F.QUOTA_BACKOFF_S))
                if utc_now() < parse_iso(until):
                    raise ValueError('Gemini quota backoff blocks editing')
        allow_credits = quota.advisory_editing_credits_enabled(policy)
        # Non-opted-in editing uses the legacy no-credit gate.
        gate_policy = policy if allow_credits else {**policy,'players':{**policy['players'],
            'gemini':{**policy['players']['gemini'],'ai_credits_fallback':False,'credits_must_be_zero':True}}}
        before = quota.snapshot()
        ctx = F.Context(player='gemini',adapter=gemini,cfg=cfg,run_id='editing_gate',preflight=pf,
                        now=utc_now,forecasts_log=shared/'forecasts.jsonl',quota_log=shared/'quota.jsonl',quota_policy=gate_policy)
        reason, gate = F.gemini_admission(ctx,before)
        if reason:
            append_record(root/'editing.jsonl',{'type':'editing_blocked','version':VERSION,
                'at':to_iso(utc_now()),'reason':reason,'forecast_sample':False})
            raise ValueError(reason)
        aid, run_id = new_id('editing'), new_id('advisory_editing')
        b = budget.Budget(shared,campaign,gate_policy,run_id,now=utc_now,acceptance_log=baseline.ACCEPTANCE_LOG)
        protected = 2*campaign['expected_new_questions']+campaign['repair_reserve']
        work = make_attempt_dir()
        started = False
        known_outcome = False
        registered = False
        try:
            with transaction(shared):
                append_record(shared/'quota.jsonl',{'type':'quota_snapshot','attempt_id':aid,'when':'before',
                              **quota.record_snapshot(before)})
                decision = b.reserve({'player':'gemini','tier':1,'question_id':spec['question_id'],
                    'attempt_id':aid,'attempt_kind':'advisory_editing'},pending_tier1=0,expected_new=0,
                    repair_reserve=0,advisory_protected=protected)
                if not decision['allowed']:
                    raise ValueError('editing budget refused: '+decision['reason'])
                append_record(shared/'advisory_editing_usage.jsonl',{'type':'editing_admitted','version':VERSION,
                    'at':to_iso(utc_now()),'attempt_id':aid,'player':'gemini','question_id':spec['question_id'],
                    'batch':root.name,'batch_path':str(root),'campaign_id':campaign['campaign_id'],
                    'protected_attempts':protected,'decision_id':decision['decision_id']})
                registered = True
            if json.loads((project/'config/cycle_campaign.json').read_text()) != campaign:
                raise ValueError('shared campaign changed')
            if not quota.forecast_snapshot_fresh(before,gate_policy,utc_now()):
                raise ValueError('quota observation expired before editing')
            model = cfg['players']['gemini']['tier1']
            raw = root/'editor_raw'
            request = AdapterRequest('gemini','format_repair',PROMPT+data.decode('utf-8'),SCHEMA,
                work,raw,model['model'],model['effort'],600,allow_credits)
            append_record(root/'editing.jsonl',{'type':'editing_started','version':VERSION,'at':to_iso(utc_now()),
                'attempt_id':aid,'model':model['model'],'report_sha256':report_hash,
                'aggregate_id':aggregate['record_id'],'forecast_sample':False,'ai_credits_enabled':allow_credits,
                'quota_policy_version':policy['version'],'before':quota.record_snapshot(before),'admission':gate})
            started = True
            result = gemini.run(request)
            finished_at = utc_now()
            propagate_guard(shared,aid,spec['question_id'],result,finished_at)
            known_outcome = True
            try:
                after = quota.record_snapshot(quota.snapshot())
            except Exception:
                after = None
            append_record(root/'editing.jsonl',{'type':'editing_finished','version':VERSION,'at':to_iso(utc_now()),
                'attempt_id':aid,'completed':result.completed,'error_type':result.error_type,
                'reported_model_id':result.reported_model_id,'log_model_check':(result.usage_raw or {}).get('log_model_check'),
                'tool_counts':result.tool_call_counts,'violations':result.violations,'usage':result.usage,
                'ai_credits_enabled':allow_credits,'after':after,'forecast_sample':False,
                'credit_cost_status':'unattributed_balance_observations'})
            if not result.completed or result.violations or set(result.tool_call_counts or {})-{'finish'} \
                    or (result.usage_raw or {}).get('log_model_check') != 'verified':
                raise ValueError('editing validation failed')
            answer = (result.structured or {}).get('answer')
            if isinstance(answer,str) and answer.lstrip().startswith('{'):
                try:
                    nested = json.loads(answer)
                    if isinstance(nested,dict) and set(nested)=={'answer'}:answer=nested['answer']
                except ValueError:
                    pass
            if not isinstance(answer,str) or not answer.strip():
                raise ValueError('missing comment')
            output = root/'gemini_comment_draft.md'
            with output.open('x') as f:
                f.write(answer.strip()+'\n')
            return {'status':'comment_ready_for_host_verification','path':str(output),'model':result.reported_model_id,
                    'forecast_sample':False,'automatic_submissions':0}
        finally:
            if registered and (not started or known_outcome):
                with transaction(shared):
                    b.outcome(aid,started)
                    append_record(shared/'advisory_editing_usage.jsonl',{'type':'editing_finished','version':VERSION,
                        'at':to_iso(utc_now()),'attempt_id':aid,'player':'gemini','started':started})
            elif registered:
                append_record(root/'editing.jsonl',{'type':'editing_unknown','version':VERSION,
                    'at':to_iso(utc_now()),'attempt_id':aid,'retry':False})
            remove_attempt_dir(work)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--batch',type=Path,required=True)
    parser.add_argument('--report',type=Path,required=True)
    args=parser.parse_args()
    print(json.dumps(run(args.batch,args.report),ensure_ascii=False,indent=2))


if __name__=='__main__':main()
