import pytest

from src.api import conv_store as store


@pytest.mark.parametrize('mode', ['dual', 'compressed'])
def test_capture_windows_and_audit(tmp_path, monkeypatch, mode):
    monkeypatch.setenv('LCP_COSTS_DB', str(tmp_path / 'costs.db'))
    monkeypatch.setenv('LCP_CONVERSATION_STORAGE', mode)
    question = 'question\0漢字' * 500
    answer = 'answer' * 500
    body = {'messages': [{'role': 'user', 'content': question}]}
    assert store.capture_request('session', body, reply=answer, profile='test') == 2
    assert store.conversation_audit('session')['first_ask'] == question
    assert store.read_messages('session', before=1)[0]['content'] == question
    assert store.read_messages('session', after=0)[0]['content'] == answer
    assert store.read_messages('session', newest=True, limit=1)[0]['content'] == answer
    assert store.capture_request('session', body, reply=answer, profile='test') == 0
    with store._connect() as db:
        assert db.execute('select count(*) from conv_payloads').fetchone()[0] >= 2
