"""Тесты fetch_page: санитизация (БЗ-1), кэш (ФТ-5.2), robots (БЗ-4),
rate-limit (БЗ-4), ретраи (НД-1), headless-ветка (Playwright), прокси."""
import httpx
import pytest

from src.etiquette import USER_AGENT, RateLimiter, RobotsChecker
from src.store.db import Database
from src.tools.fetch_page import (
    FetchPageTool,
    _default_client,
    _deps,
    configure,
    fetch_full_html,
    sanitize_html,
)


@pytest.fixture(autouse=True)
def reset_deps(tmp_path):
    """Каждый тест — со своими зависимостями и чистой БД."""
    db = Database(str(tmp_path / "t.db"))
    db.init()
    sleeps: list[float] = []
    rate_limiter = RateLimiter(min_interval_s=1.0, sleep=sleeps.append)
    rate_limiter.sleep_log = sleeps  # для ассертов: факты ожиданий (БЗ-4)
    configure(
        db=db,
        http=None,
        make_proxy_client=None,
        headless_fetch=None,
        headless_browser=None,
        rate_limiter=rate_limiter,
        robots=RobotsChecker(fetch_text=lambda domain: ""),
    )
    yield _deps
    configure(db=None, http=None, make_proxy_client=None,
              headless_fetch=None, headless_browser=None,
              rate_limiter=RateLimiter(min_interval_s=1.0), robots=RobotsChecker())


def make_tool(handler) -> FetchPageTool:
    # Мок-клиент повторяет продакшен-клиент (USER_AGENT, БЗ-4).
    configure(http=httpx.Client(
        transport=httpx.MockTransport(handler),
        headers={"User-Agent": USER_AGENT},
    ))
    return FetchPageTool()


def test_default_client_has_identifying_ua():
    """БЗ-4: реальный клиент ходит с идентифицирующим UA, не маскируясь."""
    client = _default_client()
    try:
        assert client.headers["User-Agent"].startswith("nir-web-agent")
    finally:
        client.close()


def html_page(body: str, status: int = 200) -> httpx.Response:
    return httpx.Response(status, html=f"<html><body>{body}</body></html>")


# -- санитизация (БЗ-1) --------------------------------------------------------
def test_sanitize_strips_scripts_and_inline_js():
    html = (
        '<div onclick="steal()"><a href="javascript:alert(1)">x</a>'
        "<script>fetch('/leak')</script><style>p{}</style>текст</div>"
    )
    out = sanitize_html(html)
    assert "steal" not in out
    assert "javascript:" not in out
    assert "<script" not in out.lower()
    assert "<style" not in out.lower()
    assert "текст" in out


def test_sanitize_truncates_to_fragment_limit():
    out = sanitize_html("<p>" + "а" * 40_000 + "</p>")
    assert len(out) <= 32_000


# -- основная работа ------------------------------------------------------------
def test_fetch_page_stores_full_html_returns_fragment(reset_deps):
    """БЗ-1 ограничивает то, что видит LLM: кэш держит полный санитизированный
    HTML (парсеру каталога нужен весь), инструмент возвращает фрагмент ≤32K."""
    tool = make_tool(lambda r: html_page("<p>" + "а" * 40_000 + "</p>"))
    url = "https://a.example/long"
    out = tool.run({"url": url})
    assert len(out["html"]) <= 32_000
    stored = reset_deps.db.read(
        "SELECT html FROM page_cache WHERE url = ?", (url,)
    )[0]["html"]
    assert len(stored) > 32_000
    # повтор из кэша тоже отдаёт фрагмент (а не переполняет LLM)
    out2 = tool.run({"url": url})
    assert out2["from_cache"] is True
    assert len(out2["html"]) <= 32_000


def test_fetch_full_html_no_fragment_cap(reset_deps):
    """fetch_full_html (для парсеров) — полный HTML без лимита 8K токенов."""
    make_tool(lambda r: html_page("<p>" + "б" * 40_000 + "</p>"))
    full = fetch_full_html("https://a.example/full")
    assert len(full) > 32_000


def test_fetch_page_ok_and_caches(reset_deps):
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        assert request.headers["User-Agent"].startswith("nir-web-agent")  # БЗ-4
        return html_page("<p>список прокси</p>")

    tool = make_tool(handler)
    out = tool.run({"url": "https://catalog.example/list"})
    assert out["status"] == 200
    assert "список прокси" in out["html"]
    assert out["from_cache"] is False and out["used_headless"] is False

    out2 = tool.run({"url": "https://catalog.example/list"})
    assert out2["from_cache"] is True
    assert calls["n"] == 1  # повторный запрос — без сети (ФТ-5.2)


def test_fetch_page_cache_expires(reset_deps):
    db = reset_deps.db
    tool = make_tool(lambda r: html_page("x"))
    tool.run({"url": "https://a.example/"})
    # «выжили» время дальше TTL
    db.write(
        "UPDATE page_cache SET fetched_at = '2020-01-01T00:00:00+00:00'"
    )
    out = tool.run({"url": "https://a.example/"})
    assert out["from_cache"] is False


def test_fetch_page_robots_blocks(reset_deps):
    configure(robots=RobotsChecker(fetch_text=lambda d: "User-agent: *\nDisallow: /private\n"))
    tool = make_tool(lambda r: html_page("secret"))
    with pytest.raises(Exception, match="robots.txt"):
        tool.run({"url": "https://a.example/private/x"})
    assert reset_deps.db.read("SELECT COUNT(*) AS n FROM page_cache")[0]["n"] == 0


def test_fetch_page_rate_limit_between_same_domain(reset_deps):
    """БЗ-4: пауза ≥1 с только между запросами к ОДНОМУ домену."""
    tool = make_tool(lambda r: html_page("x"))
    tool.run({"url": "https://a.example/1"})
    tool.run({"url": "https://b.example/1"})  # другой домен — без паузы
    assert reset_deps.rate_limiter.sleep_log == []
    tool.run({"url": "https://a.example/2"})  # тот же домен — пауза
    assert len(reset_deps.rate_limiter.sleep_log) == 1
    assert reset_deps.rate_limiter.sleep_log[0] > 0


def test_fetch_page_http_error_is_toolerror(reset_deps):
    tool = make_tool(lambda r: httpx.Response(404, text="нет"))
    with pytest.raises(Exception, match="HTTP 404"):
        tool.run({"url": "https://a.example/missing"})


def test_fetch_page_network_error_after_retries(reset_deps):
    """НД-1: ретраи, затем — ToolError (наблюдение, а не краш)."""
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        raise httpx.ConnectError("нет сети")

    tool = make_tool(handler)
    with pytest.raises(Exception, match="сетевая ошибка"):
        tool.run({"url": "https://a.example/"})
    assert calls["n"] == 3  # ≤3 попытки (НД-1)


# -- headless-ветка (Playwright, mid.ru) -----------------------------------------
def make_headless_fake(reset_deps, html="<html><body>headless-контент</body></html>"):
    """Инжект вместо реального браузера; возвращает список вызовов (url, proxy)."""
    calls: list[tuple] = []

    def fake(url, proxy):
        calls.append((url, proxy))
        return html

    configure(headless_fetch=fake)
    return calls


def test_fetch_page_mid_ru_uses_headless(reset_deps):
    """DECISIONS.md: основной домен mid.ru — headless; контент санитизируется
    (БЗ-1), кэшируется (ФТ-5.2), браузер на повторе не открывается."""
    calls = make_headless_fake(
        reset_deps, '<html><body><script>bad()</script><p>МИД</p></body></html>'
    )
    tool = FetchPageTool()
    out = tool.run({"url": "https://mid.ru/company/list"})
    assert out["used_headless"] is True
    assert "МИД" in out["html"] and "<script" not in out["html"].lower()
    assert calls == [("https://mid.ru/company/list", None)]
    out2 = tool.run({"url": "https://mid.ru/company/list"})
    assert out2["from_cache"] is True
    assert len(calls) == 1


def test_fetch_page_subdomain_mid_ru_uses_headless(reset_deps):
    """DECISIONS.md (2026-11-20): анти-бот F5 закрывает всю зону — поддомены
    *.mid.ru тоже идут через headless; чужой домен — по-прежнему httpx."""
    calls = make_headless_fake(reset_deps, "<html><body>посольство</body></html>")
    httpx_calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        httpx_calls.append(str(request.url))
        return httpx.Response(200, text="<html><body>обычный сайт</body></html>")

    configure(http=httpx.Client(
        transport=httpx.MockTransport(handler),
        headers={"User-Agent": USER_AGENT},
    ))
    tool = FetchPageTool()
    out = tool.run({"url": "https://austria.mid.ru/"})
    assert out["used_headless"] is True
    assert calls == [("https://austria.mid.ru/", None)]
    out2 = tool.run({"url": "https://a.example/"})
    assert out2["used_headless"] is False  # чужой домен — httpx-ветка
    assert httpx_calls == ["https://a.example/"]
    assert len(calls) == 1  # headless только на austria.mid.ru


def test_fetch_page_forced_headless(reset_deps):
    """Флаг headless=true — headless-ветка и для обычного домена."""
    calls = make_headless_fake(reset_deps)
    tool = FetchPageTool()
    out = tool.run({"url": "https://a.example/", "headless": True})
    assert out["used_headless"] is True
    assert calls[0][0] == "https://a.example/"


def test_fetch_page_headless_rate_limit(reset_deps):
    """БЗ-4: headless — тоже сбор контента, пауза ≥1 с/домен обязательна."""
    make_headless_fake(reset_deps)
    tool = FetchPageTool()
    tool.run({"url": "https://mid.ru/1"})
    tool.run({"url": "https://www.mid.ru/1"})  # другой домен — без паузы
    assert reset_deps.rate_limiter.sleep_log == []
    tool.run({"url": "https://mid.ru/2"})
    assert len(reset_deps.rate_limiter.sleep_log) == 1
    assert reset_deps.rate_limiter.sleep_log[0] > 0


def test_fetch_page_headless_error_is_observation(reset_deps):
    """НД-2: сбой браузера — ToolError (наблюдение), а не краш."""

    def broken(url, proxy):
        raise RuntimeError("браузер упал")

    configure(headless_fetch=broken)
    tool = FetchPageTool()
    with pytest.raises(Exception, match="headless-ошибка"):
        tool.run({"url": "https://mid.ru/x"})


def test_fetch_page_headless_empty_content(reset_deps):
    configure(headless_fetch=lambda url, proxy: "")
    tool = FetchPageTool()
    with pytest.raises(Exception, match="не вернул контент"):
        tool.run({"url": "https://mid.ru/x"})


def test_fetch_page_headless_proxy(reset_deps):
    """Прокси передаётся в браузер (контекст Playwright)."""
    calls = make_headless_fake(reset_deps)
    tool = FetchPageTool()
    tool.run({"url": "https://mid.ru/x", "proxy": "1.2.3.4:8080"})
    assert calls[0][1] == "1.2.3.4:8080"


# -- warm-up сессии (mid.ru требует PHPSESSID, иначе connection reset) ---------
class _FakePage:
    def __init__(self, html, record):
        self._html, self.record = html, record

    def goto(self, url, wait_until=None, timeout=None):
        self.record.setdefault("gotos", []).append(url)

    def wait_for_load_state(self, state, timeout=None):
        pass  # фейк: ресурсы «загружаются» мгновенно

    def content(self):
        return self._html


class _FakeContext:
    def __init__(self, html, record):
        self._html, self.record = html, record

    def new_page(self):
        return _FakePage(self._html, self.record)

    def close(self):
        self.record["closed"] = True


class _FakeBrowser:
    def __init__(self, html, record):
        self._html, self.record = html, record

    def new_context(self, **kwargs):
        self.record["ctx"] = kwargs
        return _FakeContext(self._html, self.record)


def make_fake_browser(reset_deps, html="<html><body>каталог</body></html>"):
    """Инжект браузера (Playwright не запускаем): record — gotos/ctx/closed."""
    record: dict = {}
    configure(headless_browser=lambda: _FakeBrowser(html, record))
    return record


def test_headless_warms_up_session_for_mid_ru(reset_deps):
    """Глубокий URL mid.ru без сессии роняет connection reset: сначала корень
    домена в том же контексте (куки), затем цель; контекст закрывается."""
    record = make_fake_browser(reset_deps)
    tool = FetchPageTool()
    url = "https://mid.ru/ru/useful_information/links/adresa"
    out = tool.run({"url": url})
    assert out["used_headless"] is True
    assert record["gotos"] == ["https://mid.ru/", url]
    assert record["ctx"]["user_agent"] == USER_AGENT  # БЗ-4
    assert record["closed"] is True
    # БЗ-4: и сам warm-up, и цель — пауза между запросами к домену
    assert len(reset_deps.rate_limiter.sleep_log) == 1


def test_headless_no_warmup_for_other_domains(reset_deps):
    """Warm-up только для headless-доменов; остальные — прямой goto."""
    record = make_fake_browser(reset_deps)
    tool = FetchPageTool()
    tool.run({"url": "https://a.example/deep/page", "headless": True})
    assert record["gotos"] == ["https://a.example/deep/page"]


# -- ретрай транзиентных сбросов (НД-1 для headless, mid.ru нестабилен) --------
class _FlakyPage:
    def __init__(self, html, record):
        self._html, self.record = html, record

    def goto(self, url, wait_until=None, timeout=None):
        self.record.setdefault("gotos", []).append(url)
        # Первые fail_times попыток падают на первом goto (корень warm-up).
        if self.record.get("ctxs", 0) <= self.record["fail_times"]:
            raise RuntimeError(f"Page.goto: net::ERR_CONNECTION_RESET at {url}")

    def wait_for_load_state(self, state, timeout=None):
        pass

    def content(self):
        return self._html


class _FlakyContext:
    def __init__(self, html, record):
        self._html, self.record = html, record

    def new_page(self):
        return _FlakyPage(self._html, self.record)

    def close(self):
        self.record["closed_count"] = self.record.get("closed_count", 0) + 1


class _FlakyBrowser:
    def __init__(self, html, record):
        self._html, self.record = html, record

    def new_context(self, **kwargs):
        self.record["ctxs"] = self.record.get("ctxs", 0) + 1
        self.record["ctx"] = kwargs
        return _FlakyContext(self._html, self.record)


def make_flaky_browser(reset_deps, fail_times, html="каталог"):
    """Браузер, падающий ERR_CONNECTION_RESET первые fail_times попыток;
    отдаёт список backoff-пауз (инжект вместо time.sleep)."""
    record: dict = {"fail_times": fail_times}
    sleeps: list[float] = []
    configure(headless_browser=lambda: _FlakyBrowser(html, record),
              headless_retry_sleep=sleeps.append)
    return record, sleeps


def test_headless_retries_transient_reset(reset_deps):
    """НД-1: reset на warm-up — новая попытка со свежим контекстом,
    экспоненциальная пауза, успех на второй."""
    record, sleeps = make_flaky_browser(reset_deps, fail_times=1)
    tool = FetchPageTool()
    url = "https://mid.ru/deep"
    out = tool.run({"url": url})
    assert out["used_headless"] is True
    assert record["gotos"] == ["https://mid.ru/", "https://mid.ru/", url]
    assert record["closed_count"] == 2  # на каждую попытку — свой контекст
    assert sleeps == [1.0]  # НД-1: экспоненциальная пауза


def test_headless_retry_exhausted_is_observation(reset_deps):
    """НД-1+НД-2: ≤3 попытки, затем ToolError (наблюдение, а не краш)."""
    record, sleeps = make_flaky_browser(reset_deps, fail_times=99)
    tool = FetchPageTool()
    with pytest.raises(Exception, match="headless-ошибка.*ERR_CONNECTION_RESET"):
        tool.run({"url": "https://mid.ru/deep"})
    assert record["ctxs"] == 3
    assert record["closed_count"] == 3
    assert sleeps == [1.0, 2.0]  # паузы между попытками, не после последней


def test_headless_non_transient_error_not_retried(reset_deps):
    """Не-сетевая ошибка навигации (например, таймаут JS-челленджа) —
    без ретрая: ретраим только транзиентные сетевые сбросы."""
    record: dict = {}

    class _BrokenPage:
        def goto(self, url, wait_until=None, timeout=None):
            raise RuntimeError(f"Timeout {timeout} exceeded at {url}")

        def content(self):
            return ""

    class _BrokenContext:
        def new_page(self):
            return _BrokenPage()

        def close(self):
            record["closed"] = True

    class _BrokenBrowser:
        def new_context(self, **kwargs):
            record["ctxs"] = record.get("ctxs", 0) + 1
            return _BrokenContext()

    configure(headless_browser=lambda: _BrokenBrowser())
    tool = FetchPageTool()
    with pytest.raises(Exception, match="headless-ошибка.*Timeout"):
        tool.run({"url": "https://mid.ru/deep"})
    assert record["ctxs"] == 1  # ни одного ретрая


def test_fetch_page_invalid_url(reset_deps):
    tool = make_tool(lambda r: html_page("x"))
    with pytest.raises(Exception, match="некорректный URL"):
        tool.run({"url": "ftp://a.example/"})


def test_fetch_page_proxy_passed(reset_deps):
    """Прокси ip:port дополняется схемой http:// и уходит в клиент (httpx:
    прокси — параметр клиента, не запроса)."""
    seen = {}

    class FakeClient:
        def get(self, url, params=None):
            seen["url"] = url
            return httpx.Response(200, html="<p>ok</p>")

    def factory(proxy):
        seen["proxy"] = proxy
        return FakeClient()

    configure(http=None, make_proxy_client=factory)
    tool = FetchPageTool()
    out = tool.run({"url": "https://a.example/", "proxy": "1.2.3.4:8080"})
    assert out["status"] == 200
    assert seen["proxy"] == "http://1.2.3.4:8080"


# -- капча: human-in-the-loop (решение 2026-11-20) ----------------------------------
CAPTCHA_HTML = (
    '<html><body><div class="g-recaptcha"></div><p>Я не робот</p></body></html>'
)
SOLVED_HTML = "<html><body><p>каталог представительств</p></body></html>"


def test_headless_captcha_hand_to_human(reset_deps):
    """Капча на mid.ru: человек решает в окне — fetch отдаёт решённую
    страницу; в кэше тоже решённая (капча не кэшируется)."""
    from src.tools import captcha

    make_headless_fake(reset_deps, CAPTCHA_HTML)
    handler_calls: list[str] = []
    captcha.configure(
        interactive=True,
        handler=lambda url: handler_calls.append(url) or SOLVED_HTML,
    )
    try:
        out = FetchPageTool().run({"url": "https://mid.ru/company/list"})
        assert "каталог представительств" in out["html"]
        assert "g-recaptcha" not in out["html"]
        assert handler_calls == ["https://mid.ru/company/list"]
        stored = reset_deps.db.read(
            "SELECT html FROM page_cache WHERE url = ?",
            ("https://mid.ru/company/list",),
        )[0]["html"]
        assert "g-recaptcha" not in stored
    finally:
        captcha.configure(interactive=True, handler=None)


def test_headless_captcha_unattended_fails(reset_deps):
    """Ночной цикл: капча — фиксированная неудача (failures), агент не
    виснет; в кэш капча не уходит."""
    from src.tools import captcha

    make_headless_fake(reset_deps, CAPTCHA_HTML)
    captcha.configure(db=reset_deps.db, interactive=False, handler=None)
    try:
        with pytest.raises(Exception, match="unattended-режим"):
            FetchPageTool().run({"url": "https://mid.ru/company/list"})
        n = reset_deps.db.read(
            "SELECT COUNT(*) AS n FROM failures WHERE kind LIKE 'captcha%'"
        )[0]["n"]
        assert n == 1
        assert reset_deps.db.read("SELECT COUNT(*) AS n FROM page_cache")[0]["n"] == 0
    finally:
        captcha.configure(db=None, interactive=True)


def test_httpx_captcha_hand_to_human(reset_deps):
    """httpx-ветка: сайт отдал страницу-капчу с 200 — тот же
    human-in-the-loop, что и для headless."""
    from src.tools import captcha

    tool = make_tool(lambda r: html_page('<div class="hcaptcha"></div><p>форма</p>'))
    captcha.configure(interactive=True, handler=lambda url: SOLVED_HTML)
    try:
        out = tool.run({"url": "https://a.example/contacts"})
        assert "каталог представительств" in out["html"]
    finally:
        captcha.configure(interactive=True, handler=None)
