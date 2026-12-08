"""Капча: детект + human-in-the-loop (решение пользователя 2026-11-20).

Система НЕ решает капчу сама (этика: никаких внешних решателей, OCR или
обхода): детект — чистая функция, реакция зависит от режима
(config.yaml: captcha):

- interactive (человек есть): открыть тот же URL в headed-браузере
  (ВИДИМОЕ окно), пусть пользователь решит капчу; страница опрашивается
  каждые poll_s секунд — как только контент перестал быть капчой, берётся
  этот контент; тайм-аут wait_s — неудача;
- unattended (ночной цикл, interactive: false) — сразу фиксировать неудачу
  (failures, kind='captcha: …'), не ждать человека.

Неудача — всегда ToolError: для агента это наблюдение (НД-2), не краш.

Замечание (DECISIONS): сессия решённой капчи принадлежит окну человека —
мы получаем контент этой страницы. Перенос сессии (куки) в headless-контекст
для следующих страниц — будущая доработка.
"""
from __future__ import annotations

import time
from dataclasses import dataclass
from datetime import datetime, timezone
from urllib.parse import urlparse

from src.etiquette import USER_AGENT

from .base import ToolError

# Маркеры капчи/антробот-челленджей (в нижнем регистре). Осознанно без
# голого слова «captcha»: слишком много ложных срабатываний на страницах,
# которые о капче «рассказывают».
_CAPTCHA_MARKERS = (
    "g-recaptcha", "recaptcha", "hcaptcha", "data-sitekey",
    "challenges.cloudflare.com", "cf-turnstile", "cf-challenge",
    "just a moment",
    "я не робот", "подтвердите, что вы человек", "пройдите проверку",
    "не является роботом", "введите символы с картинки",
    "введите код с картинки",
    "verify you are human", "are you a robot", "prove you are human",
)


def detect_captcha(html: str) -> str | None:
    """Маркер капчи в странице (причина) или None.

    Чистая функция (без сети, без LLM) — детерминированная, юнит-тестируемая.
    """
    low = html.lower()
    for marker in _CAPTCHA_MARKERS:
        if marker in low:
            return marker
    return None


@dataclass
class _Deps:
    """Зависимости; инжектятся в main/тестах (паттерн db_query)."""

    enabled: bool = True  # config.yaml: captcha.enabled
    interactive: bool = True  # config.yaml: captcha.interactive (false — ночной цикл)
    wait_s: float = 300.0  # config.yaml: captcha.wait_s — ждать человека
    poll_s: float = 2.0  # config.yaml: captcha.poll_s — период опроса страницы
    db: object = None  # Database: failures (БЗ-3: запись — только кодом модуля)
    handler: object = None  # callable(url) -> html|None (инжект в тестах)
    browser_factory: object = None  # callable(headless: bool) -> browser (инжект в тестах)
    sleep: object = time.sleep  # инжект в тестах (mock времени)
    monotonic: object = time.monotonic  # инжект в тестах (виртуальные часы)


_deps = _Deps()


def configure(**kwargs) -> None:
    """Связать зависимости (вызывается в src.main; в тестах — для моков)."""
    for key, value in kwargs.items():
        setattr(_deps, key, value)


def _record_failure(url: str, reason: str) -> None:
    """Неудача с капчей в failures (self-healing, ФТ-4.4); сбой записи не
    ломает fetch (ЖУРНАЛ вторичен относительно наблюдения)."""
    db = _deps.db
    if db is None:
        return
    try:
        db.write(
            "INSERT INTO failures (domain, kind, at) VALUES (?, ?, ?)",
            (urlparse(url).netloc.lower(), f"captcha: {reason}",
             datetime.now(timezone.utc).isoformat()),
        )
    except Exception:  # noqa: BLE001, S110 — см. комментарий выше
        pass


def _wait_for_human(browser: object, url: str) -> str | None:
    """Открыть URL в видимом окне и ждать, пока человек решит капчу.

    :returns: контент страницы после решения или None (тайм-аут).
    """
    context = browser.new_context(user_agent=USER_AGENT)
    page = context.new_page()
    try:
        page.goto(url, wait_until="domcontentloaded", timeout=60_000)
        print(
            f"fetch_page: на {url} капча — решите её в открытом окне "
            f"(жду до {float(_deps.wait_s):.0f} с)…"
        )
        deadline = _deps.monotonic() + _deps.wait_s
        while True:
            content = page.content()
            if detect_captcha(content) is None:
                return content
            if _deps.monotonic() >= deadline:
                return None
            _deps.sleep(_deps.poll_s)
    finally:
        context.close()


def _default_handler(url: str) -> str | None:
    """Реальный человек-в-цепи: headed-chromium (видимое окно) на время
    ожидания; закрывается обязательно (try/finally)."""
    if _deps.browser_factory is not None:
        browser = _deps.browser_factory(headless=False)
        try:
            return _wait_for_human(browser, url)
        finally:
            browser.close()
    from playwright.sync_api import sync_playwright

    pw = sync_playwright().start()
    browser = pw.chromium.launch(headless=False)  # видно пользователю
    try:
        return _wait_for_human(browser, url)
    finally:
        browser.close()
        pw.stop()


def check(url: str, html: str) -> str:
    """Обработать полученную страницу на капчу (вызывается из fetch_page).

    :returns: контент страницы, которым пользоваться (отличается от входного
    только если человек решил капчу в окне).
    :raises ToolError: unattended-режим / не решена вовремя / ошибка хендлера
    (НД-2: наблюдение, а не краш); неудача фиксируется в failures.
    """
    if not _deps.enabled:
        return html
    marker = detect_captcha(html)
    if marker is None:
        return html
    if not _deps.interactive:
        _record_failure(url, f"unattended-режим, маркер: {marker}")
        raise ToolError(
            f"fetch_page: капча на {url} ({marker}); unattended-режим — "
            "спрашивать некого, неудача зафиксирована (НД-2)"
        )
    handler = _deps.handler or _default_handler
    try:
        solved = handler(url)
    except ToolError:
        raise
    except Exception as e:
        raise ToolError(
            f"fetch_page: ошибка captcha-хендлера {url}: {type(e).__name__}: {e}"
        ) from e
    if not solved or detect_captcha(solved) is not None:
        _record_failure(
            url, f"не решена за {float(_deps.wait_s):.0f} с, маркер: {marker}"
        )
        raise ToolError(
            f"fetch_page: капча на {url} ({marker}): пользователь не решил "
            "вовремя, неудача зафиксирована (НД-2)"
        )
    return solved
