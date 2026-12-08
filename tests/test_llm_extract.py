"""Тесты хука L3 llm_extract (уровень 3 каскада) на httpx.MockTransport.

Покрывают: разбор ответа (строка/массив/null/мусор/markdown-ограды),
БЗ-1 (фрагмент ≤32K символов), НД-2 (LLMError -> None, прогон не падает),
выключенный LLM (нет LLM_MODEL -> None), неизвестное поле.
"""
import httpx
from bs4 import BeautifulSoup

from src.agent.llm import LLMClient
from src.tools.extract_structured import _Page
from src.tools.fetch_page import _MAX_FRAGMENT_CHARS
from src.tools.llm_extract import _fragment, build_llm_extract

BASE = "http://llm.test/v1"


def make_pages(*texts: str) -> list[_Page]:
    return [
        _Page(
            url=f"http://x.test/{i}",
            domain="x.test",
            origin="http://x.test",
            soup=BeautifulSoup(text, "html.parser"),
            text=text,
        )
        for i, text in enumerate(texts)
    ]


def client_with(content: str, monkeypatch, status: int = 200) -> LLMClient:
    monkeypatch.setenv("LLM_API_KEY", "sk-test-key")
    payload = {
        "choices": [{"message": {"role": "assistant", "content": content},
                     "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 10, "completion_tokens": 5},
    }
    return LLMClient(
        model="test-model",
        base_url=BASE,
        client=httpx.Client(
            transport=httpx.MockTransport(lambda r: httpx.Response(status, json=payload))
        ),
    )


def test_string_value(monkeypatch):
    hook = build_llm_extract(client_with('{"value": "Дипломат Имя Отчество"}', monkeypatch))
    assert hook("head", make_pages("Посол: Дипломат Имя Отчество")) == "Дипломат Имя Отчество"


def test_null_value_is_missing(monkeypatch):
    hook = build_llm_extract(client_with('{"value": null}', monkeypatch))
    assert hook("head", make_pages("текст без имени")) is None


def test_invalid_json_is_missing(monkeypatch):
    hook = build_llm_extract(client_with("просто текст без JSON", monkeypatch))
    assert hook("head", make_pages("текст")) is None


def test_markdown_fence_stripped(monkeypatch):
    hook = build_llm_extract(client_with('```json\n{"value": ["a@x.test"]}\n```', monkeypatch))
    assert hook("email", make_pages("почта a@x.test")) == ["a@x.test"]


def test_string_for_list_field_wrapped(monkeypatch):
    hook = build_llm_extract(client_with('{"value": "+43 1 234"}', monkeypatch))
    assert hook("phones", make_pages("тел +43 1 234")) == ["+43 1 234"]


def test_wrong_type_is_missing(monkeypatch):
    # для строкового поля пришёл объект — не додумываем, честно missing
    hook = build_llm_extract(client_with('{"value": {"nested": 1}}', monkeypatch))
    assert hook("head", make_pages("текст")) is None


def test_llm_error_is_honest_missing(monkeypatch):
    bad = client_with("", monkeypatch, status=401)
    hook = build_llm_extract(bad)
    assert hook("head", make_pages("текст")) is None  # не исключение (НД-2)


def test_no_llm_model_env(monkeypatch):
    monkeypatch.delenv("LLM_MODEL", raising=False)
    hook = build_llm_extract(None)  # client из env: LLM_MODEL пуст -> None
    assert hook("head", make_pages("текст")) is None


def test_unknown_field(monkeypatch):
    hook = build_llm_extract(client_with('{"value": "x"}', monkeypatch))
    assert hook("nonexistent_field", make_pages("текст")) is None


def test_empty_pages(monkeypatch):
    hook = build_llm_extract(client_with('{"value": "x"}', monkeypatch))
    assert hook("head", make_pages("")) is None


def test_fragment_respects_bz1_limit(monkeypatch):
    big = "А" * 60_000
    frag = _fragment(make_pages(big, "Б" * 60_000))
    # суммарный лимит БЗ-1 (32K символов) + межстрочные разделители
    assert len(frag) <= _MAX_FRAGMENT_CHARS + 2
    assert frag.startswith("--- http://x.test/0 ---\n")
    assert "http://x.test/1" not in frag  # второй страницы не осталось места
