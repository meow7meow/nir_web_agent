"""Уровень 3 каскада extract_structured (LLM) — «мозг», подключается последним.

Проектные решения:
- БЗ-1: LLM видит только ЧИСТОЙ ТЕКСТ страниц (page.text — без разметки,
  без <script>), суммарно ≤8K токенов ≈ 32K символов (та же оценка
  «~4 символа на токен», что в fetch_page.sanitize_html).
- БЗ-2: ключ — только через env LLM_API_KEY (читает LLMClient); ни ключ,
  ни заголовки запроса не попадают в результат/логи.
- Честность (ФТ-3.8): LLM не подключён, не ответил, ответил невалидным
  JSON или данных в тексте нет — возвращает None, поле явно помечается
  missing в карточке. Прогон никогда не падает из-за LLM (НД-2).
"""
from __future__ import annotations

import json
import os
import re

from src.agent.llm import LLMClient, LLMError

from .fetch_page import _MAX_FRAGMENT_CHARS  # БЗ-1: ≤8K токенов ≈ 32K символов

# Поля каскада: (описание для промпта, ожидаемый тип значения).
_FIELDS: dict[str, tuple[str, str]] = {
    "address": ("адрес представительства (улица, дом, индекс, город)", "строка"),
    "phones": (("список телефонов представительства в международном формате, "
                "как опубликованы на сайте"), "массив строк"),
    "email": ("список e-mail адресов представительства", "массив строк"),
    "website": ("домен сайта представительства", "строка"),
    "head": (("полное имя руководителя представительства (посол, глава "
              "консульского отдела)"), "строка"),
    "working_hours": ("график работы представительства / консульского отдела", "строка"),
}

_SYSTEM = (
    "Ты извлекаешь структурированные данные из текста сайта дипломатического "
    "представительства России (посольство, консульство, представительство). "
    "Опирайся СТРОГО только на приведённый текст: если запрашиваемых данных "
    "в тексте нет — не додумывай и ответь value: null. "
    "Возвращай ТОЛЬКО валидный JSON-объект {\"value\": ...} без комментариев "
    "и без markdown-оформления."
)

_JSON_RE = re.compile(r"\{.*\}", re.DOTALL)
_FENCE_OPEN_RE = re.compile(r"^```[a-zA-Z0-9]*\s*")
_FENCE_CLOSE_RE = re.compile(r"\s*```\s*$")


def _fragment(pages: list) -> str:
    """Суммарный фрагмент страниц для LLM (БЗ-1: ≤32K символов, с URL-заголовками)."""
    parts: list[str] = []
    total = 0
    for p in pages:
        text = (p.text or "").strip()
        if not text:
            continue
        header = f"--- {p.url} ---\n"
        room = _MAX_FRAGMENT_CHARS - total
        if room <= len(header) + 20:
            break
        if len(header) + len(text) > room:
            text = text[: room - len(header)]
        parts.append(header + text)
        total += len(header) + len(text)
    return "\n".join(parts)


def _parse_value(field: str, content: str | None) -> str | list[str] | None:
    """Ответ LLM -> значение поля; невалидный/пустой ответ -> None (честный missing)."""
    if not content:
        return None
    text = content.strip()
    if text.startswith("```"):
        text = _FENCE_OPEN_RE.sub("", text)
        text = _FENCE_CLOSE_RE.sub("", text).strip()
    candidates = [text]
    m = _JSON_RE.search(text)
    if m and m.group(0) != text:
        candidates.append(m.group(0))
    for candidate in candidates:
        try:
            data = json.loads(candidate)
        except json.JSONDecodeError:
            continue
        if not isinstance(data, dict) or "value" not in data:
            continue
        value = data["value"]
        if value in (None, "", []):
            return None
        if _FIELDS[field][1] == "массив строк":
            if isinstance(value, str):
                value = [value]
            if not isinstance(value, list) or not all(isinstance(x, str) for x in value):
                return None
            value = [x.strip() for x in value if x.strip()]
            return value or None
        if isinstance(value, str):
            return value.strip() or None
        return None
    return None


def build_llm_extract(client: LLMClient | None = None):
    """Хук L3 для extract_structured.configure: callable(field, pages) -> значение|None.

    :param client: готовый LLMClient (в тестах — с MockTransport); None —
        создать из env (LLM_MODEL/LLM_BASE_URL/LLM_API_KEY). Если LLM_MODEL
        не задан — хук всегда возвращает None (L3 выключен честно).
    """
    if client is None:
        model = os.environ.get("LLM_MODEL", "")
        client = (
            LLMClient(
                model=model,
                base_url=os.environ.get("LLM_BASE_URL", "https://api.openai.com/v1"),
            )
            if model
            else None
        )

    def llm_extract(field: str, pages: list) -> str | list[str] | None:
        if client is None or field not in _FIELDS:
            return None
        fragment = _fragment(pages)
        if not fragment.strip():
            return None
        description, kind = _FIELDS[field]
        prompt = (
            f"Поле: {field} — {description}.\n"
            f"Требуемый тип value: {kind}. Если данных нет — value: null.\n"
            f"Текст со сайта представительства:\n<<<\n{fragment}\n>>>"
        )
        try:
            data = client.complete(
                [
                    {"role": "system", "content": _SYSTEM},
                    {"role": "user", "content": prompt},
                ]
            )
        except LLMError:
            return None  # НД-2: прогон продолжается, поле уходит в missing
        return _parse_value(field, data.get("content"))

    return llm_extract
