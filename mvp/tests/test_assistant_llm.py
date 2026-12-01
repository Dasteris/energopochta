from datetime import date
import io
import json

import assistant_llm
from assistant_intent import parse_question
from assistant_llm import AssistantModel, OPENROUTER, PRIMARY_MODEL, ALTERNATIVE_MODEL


def test_sanitized_openrouter_requests_keep_scope_and_zero_price(monkeypatch, tmp_path):
    fake_key = 'sk-or-v1-' + '0' * 64
    (tmp_path / '.env').write_text('OPENROUTER_API_KEY=' + fake_key, encoding='utf-8')
    monkeypatch.setenv('AI_PROVIDER', 'openrouter')
    monkeypatch.delenv('OPENROUTER_USE_PAID_ALTERNATIVE', raising=False)
    calls = []

    class FakeOpener:
        def open(self, request, timeout):
            payload = json.loads(request.data)
            calls.append(payload)
            assert request.full_url == OPENROUTER + '/chat/completions'
            assert request.get_header('Authorization') == 'Bearer ' + fake_key
            result = {'metric': 'cost', 'region': 'outside', 'branch_id': 42} if len(calls) == 1 else {'heading': 'source'}
            return io.BytesIO(json.dumps({'choices': [{'message': {'content': json.dumps(result)}}]}).encode())

    monkeypatch.setattr(assistant_llm, 'build_opener', lambda _: FakeOpener())
    model = AssistantModel.from_env(tmp_path)
    question = 'Цена электричества за 2026-10 в ОПС 100000 для Иванова'
    original = parse_question(question, date(2026, 12, 1), [], {'electricity': ('Электроэнергия', 'кВт·ч')})
    query = model.interpret(question, original)
    assert query.metric == 'cost' and query.branch_id == 100000 and query.period == '2026-10' and query.region is None
    assert model.answer_heading(query.metric, True, True) == 'По данным ЭнергоПочты'
    assert all(call['model'] == PRIMARY_MODEL and call['provider']['max_price']['prompt'] == 0 for call in calls)
    published = json.dumps(calls, ensure_ascii=False)
    assert '100000' not in published and '2026-10' not in published and 'Иванов' not in published


def test_paid_alternative_is_explicit_and_unavailable_service_preserves_local_answer(monkeypatch, tmp_path):
    monkeypatch.setenv('AI_PROVIDER', 'openrouter')
    monkeypatch.setenv('OPENROUTER_API_KEY', 'sk-or-v1-' + '0' * 64)
    monkeypatch.delenv('OPENROUTER_USE_PAID_ALTERNATIVE', raising=False)
    assert AssistantModel.from_env(tmp_path) is None
    (tmp_path / '.env').write_text('OPENROUTER_API_KEY=sk-or-v1-' + '0' * 64, encoding='utf-8')
    assert AssistantModel.from_env(tmp_path).model == PRIMARY_MODEL
    monkeypatch.setenv('OPENROUTER_MODEL', ALTERNATIVE_MODEL)
    assert AssistantModel.from_env(tmp_path) is None
    monkeypatch.setenv('OPENROUTER_USE_PAID_ALTERNATIVE', '1')
    model = AssistantModel.from_env(tmp_path)
    assert model.model == ALTERNATIVE_MODEL and not model.free_only

    class Offline:
        def open(self, request, timeout):
            raise TimeoutError

    monkeypatch.setattr(assistant_llm, 'build_opener', lambda _: Offline())
    query = parse_question('Какова цена воды?', date(2026, 12, 1), [], {'water': ('Вода', 'м³')})
    assert model.interpret('Какова цена воды?', query) == query
    assert model.failed
    assert model.answer_heading(query.metric, False, False) == 'Ответ'
