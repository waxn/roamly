"""What the user is told when the AI provider says no: the status and the
provider's own words, never a bare guess."""
import pytest

from tracker import ai_tasks


class _Resp:
    def __init__(self, code, body=None):
        self.status_code = code
        self._body = body

    def json(self):
        if self._body is None:
            raise ValueError('not JSON')
        return self._body


def _message(code, body=None):
    with pytest.raises(ai_tasks.AIProviderError) as e:
        ai_tasks._raise_for_status(_Resp(code, body))
    return str(e.value)


def test_ok_passes():
    ai_tasks._raise_for_status(_Resp(200, {}))


def test_unauthorized_carries_the_provider_message():
    msg = _message(401, {'error': {'message': 'User not found.', 'code': 401}})
    assert msg == 'The AI provider rejected the API key (HTTP 401): User not found.'


def test_forbidden_is_not_called_a_bad_key():
    msg = _message(403, {'error': {'message': 'Key limit exceeded', 'code': 403}})
    assert 'API key' not in msg
    assert 'HTTP 403' in msg and 'Key limit exceeded' in msg


def test_openrouter_upstream_error_is_included():
    msg = _message(502, {'error': {'message': 'Provider returned error',
                                   'metadata': {'raw': 'model overloaded'}}})
    assert msg.endswith('(HTTP 502): Provider returned error — model overloaded')


def test_no_json_body_still_names_the_status():
    assert _message(500) == 'The AI provider returned a server error (HTTP 500).'
    assert _message(402) == 'The AI provider account is out of credits (HTTP 402).'


def test_tool_calling_refusal():
    msg = _message(400, {'error': {'message': 'No endpoints found that support tool use.'}})
    assert msg.startswith('This model does not support tool calling (HTTP 400)')


def test_error_chunk_mid_stream_is_raised(monkeypatch):
    class R:
        status_code = 200
        headers = {'Content-Type': 'text/event-stream'}

        def iter_lines(self):
            yield b'data: {"choices":[{"delta":{"content":"Hi"}}]}'
            yield b'data: {"error":{"message":"Provider returned error","metadata":{"raw":"overloaded"}}}'

        def close(self):
            pass

    monkeypatch.setattr(ai_tasks, '_stream_post', lambda *a, **k: R())
    monkeypatch.setattr(ai_tasks, 'validate_outbound_url', lambda *a, **k: None)

    class P:
        ai_base_url, ai_model, ai_effort = 'https://or.example/v1', 'm', ''
    events = ai_tasks._provider_stream(P(), [])
    assert next(events) == ('delta', 'Hi')
    with pytest.raises(ai_tasks.AIProviderError) as e:
        next(events)
    assert str(e.value) == 'The AI provider stopped with an error: Provider returned error — overloaded'
