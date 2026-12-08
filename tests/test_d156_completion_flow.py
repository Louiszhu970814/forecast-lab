"""Exercise the manual missing-line entry through real snapshot and aggregation code."""
import copy
import json
from datetime import timedelta
from types import SimpleNamespace

import pytest
import human_advice as H
from flab.config import load_run_config, load_quota_policy
from flab.ids import hash_obj
from flab.jsonl import append_record
from flab.ledger import read_complete
from flab.timeutil import to_iso
from poll_questions import TournamentIndex
from test_aggregate import BIN, answer
from test_d156_advisory_credits import prior_batch
from test_forecast import NOW


@pytest.mark.parametrize('revised', [False, True])
def test_completion_preserves_original_inputs_and_rejects_changed_question(tmp_path, monkeypatch, revised):
    root = tmp_path/'data/advisory/one'
    root.mkdir(parents=True)
    shared = tmp_path/'data'
    (tmp_path/'config').mkdir()
    cfg, policy = load_run_config(), load_quota_policy()
    for name,value in [('run_config_v2.json',cfg),('quota_policy.json',policy)]:
        (tmp_path/'config'/name).write_text(json.dumps(value))
    campaign = {'campaign_id':'test', 'budget_window_start':to_iso(NOW-timedelta(hours=1)),
        'budget_window_end':to_iso(NOW+timedelta(days=1)),
        'run_config_sha256':hash_obj(cfg), 'quota_policy_sha256':hash_obj(policy)}
    (tmp_path/'config/cycle_campaign.json').write_text(json.dumps(campaign))
    snapshot = {**BIN, 'type':'question_snapshot', 'tournament_id':33108, 'content_hash':'original',
        'scheduled_close_time':to_iso(NOW+timedelta(hours=5))}
    append_record(root/'questions.jsonl',snapshot)
    spec = {'post_id':17, 'question_id':7, 'tournament_id':33108, 'request_id':'original',
            'max_initial_calls':3, 'update_reason':None}
    append_record(root/'requests.jsonl',spec)
    prior_batch(root,shared)
    old = [answer(p,snapshot=snapshot) for p in ('claude','gpt')]
    for row in old:
        append_record(root/row['player']/'forecasts.jsonl',row)
    append_record(root/'aggregates.jsonl',H.aggregate.build_aggregate(snapshot,old))
    preserved = {p:(root/p/'forecasts.jsonl').read_bytes() for p in ('claude','gpt')}
    initial_request = (root/'requests.jsonl').read_bytes()
    monkeypatch.setattr(H,'utc_now',lambda:NOW)
    monkeypatch.setattr(H.H,'accounting_start',lambda *a:NOW)
    monkeypatch.setattr(H,'configuration',lambda *a:{'tournaments':[{'id':33108}]})
    monkeypatch.setattr(H,'get_secret',lambda *a:'synthetic')
    monkeypatch.setattr(H,'MetaculusClient',lambda *a:SimpleNamespace(get_post=lambda *a:{}))
    monkeypatch.setattr(H,'exclusion_index',lambda *a,**k:(TournamentIndex(),[]))
    current = copy.deepcopy(snapshot)
    if revised:
        current['content_hash']='changed'
    monkeypatch.setattr(H,'safe_snapshot',lambda *a,**k:current)
    preflights, calls = [], []
    def preflight(player,**kwargs):
        preflights.append(player)
        return SimpleNamespace(ok=True)
    monkeypatch.setattr(H.F,'preflight',preflight)
    def run_line(player,snap,line_root,*args,**kwargs):
        calls.append(player)
        kwargs['recheck']()
        append_record(line_root/'forecasts.jsonl',answer(player,snapshot=snap))
        return {'player':player,'status':'completed'}
    monkeypatch.setattr(H.A,'run_line',run_line)
    if revised:
        with pytest.raises(ValueError,match='question changed'):
            H.run(root,17,7,33108,complete_missing=True,update_reason='explicit completion',project=tmp_path)
        assert not calls
        assert len(read_complete(root/'aggregates.jsonl'))==1
    else:
        result=H.run(root,17,7,33108,complete_missing=True,update_reason='explicit completion',project=tmp_path)
        assert preflights==calls==['gemini'] and result['missing_players']==[]
        aggregates=read_complete(root/'aggregates.jsonl')
        assert len(aggregates)==2
        assert aggregates[-1]['input_attempt_ids']==['claude_1','gemini_1','gpt_1']
        assert read_complete(root/'completion_requests.jsonl')[0]['request_id']=='original'
    assert (root/'requests.jsonl').read_bytes()==initial_request
    assert all((root/p/'forecasts.jsonl').read_bytes()==value for p,value in preserved.items())
