"""Тесты captcha: детект (чистая функция) + human-in-the-loop (решение
2026-11-20): interactive (человек решает в окне), unattended (фиксация
неудачи), тайм-аут — наблюдение (НД-2)."""
import time

import pytest

from src.store.db import Database
from src.tools import captcha
from src.tools.base import ToolError
from src.tools.captcha import check, detect_captcha

CAPTCHA_HTML = (
    '<html><head><title>Just a moment...</title></head><body>'
    '<div class="g-recaptcha" data-sitekey="k"></div>'
    "<p>Я не робот. Подтвердите, что вы человек</p>"
    "</body></html>"
)
CLEAN_HTML = "<html><body><p>Посольство РФ в Австрии</p></body></html>"


@pytest.fixture
def env(tmp_path):
    db = Database(str(tmp_path / "t.db"))
    db.init()
    captcha.configure(
        db=db, enabled=True, interactive=True, wait_s=300.0, poll_s=2.0,
        handler=None, browser_factory=None, sleep=lambda s: None,
        monotonic=time.monotonic,
    )
    yield db
    captcha.configure(
        db=None, enabled=True, interactive=True, wait_s=300.0, poll_s=2.0,
        handler=None, browser_factory=None, sleep=time.sleep,
        monotonic=time.monotonic,
    )


# -- детект (чистая функция) -------------------------------------------------------

def test_detect_captcha_markers():
    assert detect_captcha(CAPTCHA_HTML)  # g-recaptcha
    assert detect_captcha('<div id="challenge-platform">cf-challenge</div>')
    assert detect_captcha("<span>Just a moment</span>")
    assert detect_captcha("Подтвердите, что вы человек")
    assert detect_captcha("are you a robot")


def test_detect_captcha_clean_page():
    assert detect_captcha(CLEAN_HTML) is None
    assert detect_captcha("") is None
    # страница, которая О КАПЧЕ рассказывает, — не капча (нет маркеров виджетов)
    assert detect_captcha("<p>Как работают капчи</p>") is None


# -- check(): режимы -----------------------------------------------------------------

def test_check_passthrough_when_no_captcha(env):
    assert check("https://a.mid.ru/", CLEAN_HTML) == CLEAN_HTML


def test_check_disabled(env):
    """enabled=false — капча вообще не обрабатывается (деградация режима)."""
    captcha.configure(enabled=False)
    assert check("https://a.mid.ru/", CAPTCHA_HTML) == CAPTCHA_HTML


def test_interactive_human_solves(env):
    """Человек решил в окне: хендлер вернул чистую страницу — используем её."""
    calls: list[str] = []
    captcha.configure(handler=lambda url: calls.append(url) or CLEAN_HTML)
    assert check("https://a.mid.ru/", CAPTCHA_HTML) == CLEAN_HTML
    assert calls == ["https://a.mid.ru/"]


def test_interactive_timeout_is_failure(env):
    """НД-2: не решили вовремя — ToolError + запись в failures."""
    captcha.configure(handler=lambda url: None)
    with pytest.raises(ToolError, match="не решил вовремя"):
        check("https://a.mid.ru/", CAPTCHA_HTML)
    row = env.read("SELECT domain, kind FROM failures")[0]
    assert row["domain"] == "a.mid.ru"
    assert "captcha: не решена" in row["kind"]


def test_interactive_handler_still_captcha(env):
    """Хендлер вернул страницу, которая ВСЁ ЕЩЁ капча — считаем неудачей."""
    captcha.configure(handler=lambda url: CAPTCHA_HTML)
    with pytest.raises(ToolError, match="не решил вовремя"):
        check("https://a.mid.ru/", CAPTCHA_HTML)
    assert env.read("SELECT COUNT(*) AS n FROM failures")[0]["n"] == 1


def test_interactive_handler_error_is_observation(env):
    def boom(url):
        raise RuntimeError("окно закрыто")

    captcha.configure(handler=boom)
    with pytest.raises(ToolError, match="captcha-хендлера.*окно закрыто"):
        check("https://a.mid.ru/", CAPTCHA_HTML)


def test_unattended_records_failure_without_waiting(env):
    """Ночной цикл: не ждать, не открывать окно — сразу неудача + запись."""
    called = {"n": 0}

    def boom(url):
        called["n"] += 1

    captcha.configure(interactive=False, handler=boom)
    with pytest.raises(ToolError, match="unattended-режим"):
        check("https://a.mid.ru/", CAPTCHA_HTML)
    assert called["n"] == 0  # хендлер не вызывался — человека нет
    row = env.read("SELECT domain, kind FROM failures")[0]
    assert row["domain"] == "a.mid.ru"
    assert "unattended" in row["kind"]


# -- реальный хендлер (фейковый браузер) ----------------------------------------------

class _CaptchaPage:
    """«Живая» страница: первые вызовы — капча, потом чистая страница."""

    def __init__(self, contents):
        self._contents = list(contents)
        self._i = 0
        self.goto_urls: list[str] = []

    def goto(self, url, wait_until=None, timeout=None):
        self.goto_urls.append(url)

    def content(self):
        c = self._contents[min(self._i, len(self._contents) - 1)]
        self._i += 1
        return c


class _CaptchaContext:
    def __init__(self, page):
        self._page = page
        self.closed = False

    def new_page(self):
        return self._page

    def close(self):
        self.closed = True


class _CaptchaBrowser:
    def __init__(self, page):
        self._page = page
        self.closed = False

    def new_context(self, **kwargs):
        return _CaptchaContext(self._page)

    def close(self):
        self.closed = True


def test_default_handler_waits_for_human(env):
    """Реальный хендлер (фейковый браузер): goto → опрос каждые poll_s →
    человек решил → контент; окно headless=False (ВИДИМОЕ), закрыт точно."""
    page = _CaptchaPage([CAPTCHA_HTML, CAPTCHA_HTML, CLEAN_HTML])
    browser = _CaptchaBrowser(page)
    sleeps: list[float] = []
    headless_flags: list[bool] = []

    def factory(headless):
        headless_flags.append(headless)
        return browser

    captcha.configure(browser_factory=factory, sleep=sleeps.append, wait_s=300)
    out = captcha._default_handler("https://a.mid.ru/")
    assert out == CLEAN_HTML
    assert page.goto_urls == ["https://a.mid.ru/"]
    assert sleeps == [2.0, 2.0]  # два опроса, на третьем — уже решено
    assert headless_flags == [False]  # видимое окно — человек видит капчу
    assert browser.closed is True


def test_default_handler_timeout(env):
    """Человек не решил (контент так и не поменялся) — None, окно закрыто.

    Виртуальные часы: фейковый sleep сдвигает их, deadline детерминирован
    (реальный monotonic с фейковым sleep — гонка)."""
    page = _CaptchaPage([CAPTCHA_HTML])
    browser = _CaptchaBrowser(page)
    sleeps: list[float] = []
    clock = [0.0]

    def fake_sleep(s):
        sleeps.append(s)
        clock[0] += s

    captcha.configure(
        browser_factory=lambda headless: browser, sleep=fake_sleep,
        monotonic=lambda: clock[0], wait_s=0.001,
    )
    out = captcha._default_handler("https://a.mid.ru/")
    assert out is None
    # 1-й опрос: часы 0 < 0.001 → sleep(2.0); 2-й: 2.0 >= 0.001 → тайм-аут
    assert sleeps == [2.0]
    assert browser.closed is True
