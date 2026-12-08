"""Тонкий OpenAI-compatible LLM-адаптер (без агентных фреймворков).

БЗ-2: API-ключ — только из переменной окружения LLM_API_KEY; не попадает
ни в код, ни в логи, ни в трейсы (в сообщения об ошибках не включаются
заголовки запроса).
НД-1: до 3 повторов с экспоненциальной задержкой на сетевые сбои и 429/5xx.
ФТ-1.2: tool_calls разбираются в dict; невалидный JSON — ошибка LLMToolCallError,
которую агент получает как наблюдение (а не исключение на весь прогон).
"""
from __future__ import annotations

import json
import os

import httpx
import tenacity

from src.etiquette import USER_AGENT

# Оценка стоимости, USD за 1 млн токенов (класс gpt-4o-mini; оценка для
# бюджета ФТ-1.4, точный расчёт — в отчёте Этапа 4).
PRICE_USD_PER_MTOK = {"input": 0.15, "output": 0.60}

_RETRYABLE_STATUS = {429, 500, 502, 503, 504}


class LLMError(RuntimeError):
    """Ошибка LLM API: нет ключа, 4xx (без ретраев), сетевой сбой после ретраев."""


class LLMToolCallError(RuntimeError):
    """LLM вернула невалидный JSON аргументов инструмента (ФТ-1.2)."""


class _RetryableHTTPError(httpx.HTTPError):
    """Внутренний маркер: статус из _RETRYABLE_STATUS — повторить (НД-1)."""


def estimate_cost(usage: dict) -> float:
    """Оценка стоимости вызова в USD по usage (prompt/completion tokens)."""
    mtok_in = usage.get("prompt_tokens", 0) / 1_000_000
    mtok_out = usage.get("completion_tokens", 0) / 1_000_000
    return mtok_in * PRICE_USD_PER_MTOK["input"] + mtok_out * PRICE_USD_PER_MTOK["output"]


def _is_retryable(exc: BaseException) -> bool:
    return isinstance(exc, (httpx.TransportError, _RetryableHTTPError))


class LLMClient:
    """Тонкая обёртка над OpenAI-compatible API (chat/completions)."""

    def __init__(
        self,
        model: str,
        base_url: str = "https://api.openai.com/v1",
        max_response_tokens: int = 2048,
        client: httpx.Client | None = None,
    ) -> None:
        self.model = model
        self.base_url = base_url.rstrip("/")
        self.max_response_tokens = max_response_tokens
        self._api_key = os.environ.get("LLM_API_KEY", "")
        self._client = client or httpx.Client(timeout=httpx.Timeout(60.0, connect=10.0))

    def _post(self, payload: dict) -> dict:
        """POST /chat/completions с ретраями (НД-1: ≤3 попытки, экспоненциальная задержка)."""
        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "User-Agent": USER_AGENT,
        }

        @tenacity.retry(
            retry=tenacity.retry_if_exception(_is_retryable),
            wait=tenacity.wait_exponential(multiplier=1, min=1, max=10),
            stop=tenacity.stop_after_attempt(3),
            reraise=True,
        )
        def _attempt() -> dict:
            resp = self._client.post(
                f"{self.base_url}/chat/completions", json=payload, headers=headers
            )
            if resp.status_code in _RETRYABLE_STATUS:
                # тело ответа не включаем: там может быть контент, а ключа в нём нет
                raise _RetryableHTTPError(f"HTTP {resp.status_code}")
            if resp.status_code >= 400:
                raise LLMError(f"LLM API: HTTP {resp.status_code}: {resp.text[:200]}")
            return resp.json()

        try:
            return _attempt()
        except _RetryableHTTPError as e:
            # НД-1: ретраев было 3 — остаток 429/5xx не сырым httpx, а
            # LLMError (контракт адаптера): core → status "llm_error",
            # частичный результат, прогон не уезжает в «аварию».
            raise LLMError(f"LLM API: {e} (ретраи исчерпаны)") from e
        except httpx.HTTPError as e:
            # НД-1: сетевой сбой после ретраев (ReadTimeout, ConnectError…)
            # — та же деградация: LLMError, а не исключение на весь прогон.
            raise LLMError(
                f"LLM API: сетевая ошибка {type(e).__name__}"
            ) from e

    def complete(self, messages: list[dict], tools: list[dict] | None = None) -> dict:
        """Один вызов LLM.

        :param messages: история диалога (system + user/assistant/tool).
        :param tools: спецификации инструментов (OpenAI-compatible / MCP-совместимо).
        :returns: ``{"content": str | None, "tool_calls": [{"id", "name", "arguments"}],
                    "usage": {"prompt_tokens", "completion_tokens"}, "finish_reason"}``
        """
        if not self._api_key or self._api_key == "sk-CHANGE-ME":
            raise LLMError("LLM_API_KEY не задан (БЗ-2: секрет — только в переменной окружения)")
        if not self.model:
            raise LLMError("LLM_MODEL не задан (env LLM_MODEL)")

        payload: dict = {
            "model": self.model,
            "messages": messages,
            "max_tokens": self.max_response_tokens,
        }
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = "auto"

        data = self._post(payload)
        message = data["choices"][0]["message"]

        tool_calls: list[dict] = []
        for tc in message.get("tool_calls") or []:
            fn = tc["function"]
            raw = fn.get("arguments") or "{}"
            try:
                args = json.loads(raw)
            except json.JSONDecodeError as e:
                raise LLMToolCallError(
                    f"невалидный JSON аргументов инструмента {fn.get('name')!r}: {e}"
                ) from e
            if not isinstance(args, dict):
                raise LLMToolCallError(
                    f"аргументы инструмента {fn.get('name')!r} — не объект: {type(args).__name__}"
                )
            tool_calls.append({"id": tc.get("id", ""), "name": fn["name"], "arguments": args})

        usage = data.get("usage") or {}
        return {
            "content": message.get("content"),
            "tool_calls": tool_calls,
            "usage": {
                "prompt_tokens": usage.get("prompt_tokens", 0),
                "completion_tokens": usage.get("completion_tokens", 0),
            },
            "finish_reason": data["choices"][0].get("finish_reason", ""),
        }
