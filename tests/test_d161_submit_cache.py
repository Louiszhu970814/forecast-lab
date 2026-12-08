"""D161: submit_v13 parses append-only ledgers once per file state, never serving stale rows."""
import json

import submit as S
from flab.jsonl import append_record


def _row(intent_id, status, **extra):
    return {"type": "submission", "intent_id": intent_id, "status": status, **extra}


def _submitter(tmp_path):
    root = tmp_path / "data"
    root.mkdir()
    return S.Submitter(root), root


def test_cached_rows_reparse_only_when_the_file_changes(tmp_path, monkeypatch):
    sub, root = _submitter(tmp_path)
    append_record(sub.log, _row("intent_a", "intent"))
    calls = []
    real = S.read_complete
    monkeypatch.setattr(S, "read_complete", lambda path: calls.append(path) or real(path))
    for _ in range(50):
        assert [r["status"] for r in sub._rows()] == ["intent"]
        assert [r["status"] for r in sub._history({"intent_id": "intent_a"})] == ["intent"]
    assert calls == [sub.log]


def test_external_append_is_seen_by_rows_and_history(tmp_path):
    sub, root = _submitter(tmp_path)
    append_record(sub.log, _row("intent_a", "intent"))
    assert len(sub._history({"intent_id": "intent_a"})) == 1
    # Another process appends between calls: the next read must include it.
    with sub.log.open("a") as stream:
        stream.write(json.dumps(_row("intent_a", "request_started", operation="forecast")) + "\n")
    assert [r["status"] for r in sub._history({"intent_id": "intent_a"})] == ["intent", "request_started"]
    assert sub._last_operation({"intent_id": "intent_a"}, "forecast")["status"] == "request_started"
    assert len(sub._rows()) == 2


def test_event_append_invalidates_cache_and_history_is_per_intent(tmp_path):
    sub, root = _submitter(tmp_path)
    intent = {"intent_id": "intent_a", "mode": "live", "bot_id": 1, "question_id": 7}
    sub._event(intent, "intent")
    sub._event({"intent_id": "intent_b", "mode": "live"}, "intent")
    sub._event(intent, "request_started", operation="forecast", request_id="req_1")
    assert [r["status"] for r in sub._history(intent)] == ["intent", "request_started"]
    assert [r["status"] for r in sub._history({"intent_id": "intent_b"})] == ["intent"]
    assert sub._history({"intent_id": "intent_missing"}) == []
    assert all(r["version"] == S.VERSION == "submit_v13" for r in sub._rows())


def test_returned_lists_do_not_alias_the_cache(tmp_path):
    sub, root = _submitter(tmp_path)
    append_record(sub.log, _row("intent_a", "intent"))
    sub._rows().clear()
    sub._history({"intent_id": "intent_a"}).clear()
    assert len(sub._rows()) == 1
    assert len(sub._history({"intent_id": "intent_a"})) == 1


def test_missing_ledger_reads_empty_then_picks_up_creation(tmp_path):
    sub, root = _submitter(tmp_path)
    assert sub._rows() == []
    assert sub._history({"intent_id": "intent_a"}) == []
    append_record(sub.log, _row("intent_a", "intent"))
    assert len(sub._history({"intent_id": "intent_a"})) == 1
