"""Тесты LLMClient на httpx.MockTransport (без живого API).

Покрывают: разбор tool_calls, content-ответ, ретраи (НД-1), 4xx без ретраев,
БЗ-2 (нет ключа), невалидный JSON аргументов (ФТ-1.2), оценку стоимости.
"""
import json

import httpx
import pytest

from src.agent.llm import (
    LLMClient,
    LLMError,
    LLMToolCallError,
    estimate_cost,
)

BASE = "http://llm.test/v1"


def make_client(handler, monkeypatch, **kwargs) -> LLMClient:
    monkeypatch.setenv("LLM_API_KEY", "sk-test-key")
    return LLMClient(
        model=kwargs.pop("model", "test-model"),
        base_url=BASE,
        client=httpx.Client(transport=httpx.MockTransport(handler)),
        **kwargs,
    )


def static(response: httpx.Response):
    """Handler, всегда возвращающий один и тот же ответ."""
    return lambda request: response


def chat_response(content=None, tool_calls=None, usage=(100, 50), finish="stop") -> httpx.Response:
    message: dict = {"role": "assistant", "content": content}
    if tool_calls is not None:
        message["tool_calls"] = tool_calls
    return httpx.Response(200, json={
        "choices": [{"message": message, "finish_reason": finish}],
        "usage": {"prompt_tokens": usage[0], "completion_tokens": usage[1]},
    })


def tool_call(name, arguments, cid="call_1"):
    return {
        "id": cid,
        "type": "function",
        "function": {"name": name, "arguments": arguments},
    }


def test_tool_calls_parsed(monkeypatch):
    client = make_client(
        static(chat_response(tool_calls=[tool_call("web_search", json.dumps({"query": "free proxies"}))])),
        monkeypatch,
    )
    out = client.complete(
        [{"role": "user", "content": "найди прокси"}],
        tools=[{"type": "function", "function": {"name": "web_search", "parameters": {}}}],
    )
    assert out["content"] is None
    assert out["tool_calls"] == [
        {"id": "call_1", "name": "web_search", "arguments": {"query": "free proxies"}}
    ]
    assert out["usage"] == {"prompt_tokens": 100, "completion_tokens": 50}
    assert out["finish_reason"] == "stop"


def test_plain_content_response(monkeypatch):
    client = make_client(static(chat_response(content="готово")), monkeypatch)
    out = client.complete([{"role": "user", "content": "стоп"}])
    assert out["content"] == "готово"
    assert out["tool_calls"] == []


def test_retry_on_500_then_success(monkeypatch):
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(500, text="boom")
        return chat_response(content="ок после ретрая")

    client = make_client(handler, monkeypatch)
    out = client.complete([{"role": "user", "content": "x"}])
    assert out["content"] == "ок после ретрая"
    assert calls["n"] == 2  # первая попытка 500, вторая — успех (НД-1)


def test_no_retry_on_401(monkeypatch):
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(401, text="unauthorized")

    client = make_client(handler, monkeypatch)
    with pytest.raises(LLMError, match="401"):
        client.complete([{"role": "user", "content": "x"}])
    assert calls["n"] == 1  # 4xx не ретраится


def test_api_key_not_sent_to_body(monkeypatch):
    """БЗ-2: ключ — только в заголовке, не в теле запроса."""
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["auth"] = request.headers.get("Authorization")
        seen["body"] = json.loads(request.content)
        return chat_response(content="ok")

    client = make_client(handler, monkeypatch)
    client.complete([{"role": "user", "content": "x"}])
    assert seen["auth"] == "Bearer sk-test-key"
    assert "sk-test-key" not in json.dumps(seen["body"])


def test_missing_api_key(monkeypatch):
    monkeypatch.delenv("LLM_API_KEY", raising=False)
    client = LLMClient(model="m", base_url=BASE, client=httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200))))
    with pytest.raises(LLMError, match="LLM_API_KEY"):
        client.complete([{"role": "user", "content": "x"}])


def test_invalid_tool_call_json(monkeypatch):
    """ФТ-1.2: невалидный JSON аргументов — LLMToolCallError, а не краш парсера."""
    client = make_client(
        static(chat_response(tool_calls=[tool_call("fetch_page", '{"url": "не json")')])),
        monkeypatch,
    )
    with pytest.raises(LLMToolCallError, match="невалидный JSON"):
        client.complete([{"role": "user", "content": "x"}])


def test_read_timeout_after_retries_is_llm_error(monkeypatch):
    """НД-1/НД-2: ReadTimeout после ретраев — LLMError, а не сырой httpx.

    Regression: raw httpx.ReadTimeout убегал из LLMClient, core ловил
    только LLMError → прогон уезжал в «аварию» вместо status "llm_error"
    с частичным результатом (найдено живым прогоном UI, 2026-11-24).
    """
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        raise httpx.ReadTimeout("timed out")

    client = make_client(handler, monkeypatch)
    with pytest.raises(LLMError, match="сетевая ошибка ReadTimeout"):
        client.complete([{"role": "user", "content": "x"}])
    assert calls["n"] == 3  # ретраи отработали (НД-1), потом — деградация


def test_5xx_after_retries_is_llm_error(monkeypatch):
    """НД-1: 5xx трижды — остаток тоже LLMError «ретраи исчерпаны»."""
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(503, text="unavailable")

    client = make_client(handler, monkeypatch)
    with pytest.raises(LLMError, match="ретраи исчерпаны"):
        client.complete([{"role": "user", "content": "x"}])
    assert calls["n"] == 3


def test_estimate_cost():
    cost = estimate_cost({"prompt_tokens": 1_000_000, "completion_tokens": 1_000_000})
    assert cost == pytest.approx(0.75)
    assert estimate_cost({}) == 0.0
