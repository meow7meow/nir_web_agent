"""Тесты web_search: разбор SERP, фолбэк каталога (ФТ-2.1/НД-2),
rate-limit (БЗ-4), robots (БЗ-4)."""
import httpx
import pytest

from src.etiquette import USER_AGENT, RateLimiter, RobotsChecker
from src.tools.web_search import (
    PROXY_CATALOG,
    WebSearchTool,
    _ddg_url,
    _deps,
    configure,
    parse_serp,
)

SERP_HTML = """
<html><body>
<div class="result">
  <a class="result__a" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Ffree-proxy-list.net%2F&amp;rut=abc">
    Free Proxy List
  </a>
  <a class="result__snippet">список бесплатных прокси с фильтрами</a>
</div>
<div class="result">
  <a class="result__a" href="https://spys.one/">Spys.one</a>
  <a class="result__snippet">прокси и спай</a>
</div>
<div class="result">
  <a class="result__a" href="javascript:void(0)">мусор</a>
</div>
</body></html>
"""


@pytest.fixture(autouse=True)
def reset_deps():
    sleeps: list[float] = []
    rate_limiter = RateLimiter(min_interval_s=1.0, sleep=sleeps.append)
    rate_limiter.sleep_log = sleeps
    configure(
        http=None,
        rate_limiter=rate_limiter,
        robots=RobotsChecker(fetch_text=lambda domain: ""),
    )
    yield _deps
    configure(http=None, rate_limiter=RateLimiter(min_interval_s=1.0),
              robots=RobotsChecker())


def make_tool(handler) -> WebSearchTool:
    configure(http=httpx.Client(
        transport=httpx.MockTransport(handler),
        headers={"User-Agent": USER_AGENT},
    ))
    return WebSearchTool()


# -- разбор SERP ----------------------------------------------------------------
def test_parse_serp_unwraps_redirects():
    results = parse_serp(SERP_HTML)
    assert [r["url"] for r in results] == [
        "https://free-proxy-list.net/", "https://spys.one/"
    ]
    assert results[0]["title"] == "Free Proxy List"
    assert "бесплатных" in results[0]["snippet"]
    assert all(r["url"].startswith("http") for r in results)


def test_ddg_url_variants():
    assert _ddg_url("https://a.example/x") == "https://a.example/x"
    assert _ddg_url("//duckduckgo.com/l/?uddg=https%3A%2F%2Fb.example%2F&rut=1") == "https://b.example/"
    assert _ddg_url("javascript:void(0)") == ""
    assert _ddg_url("") == ""


# -- основной прогон ---------------------------------------------------------------
def test_serp_results_returned(reset_deps):
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        assert request.headers["User-Agent"].startswith("nir-web-agent")  # БЗ-4
        assert request.url.query.startswith(b"q=")  # запрос дошёл до SERP
        return httpx.Response(200, html=SERP_HTML)

    tool = make_tool(handler)
    out = tool.run({"query": "бесплатные прокси"})
    assert out["source"] == "serp"
    assert out["query"] == "бесплатные прокси"
    assert len(out["results"]) == 2
    assert calls["n"] == 1


def test_empty_serp_falls_back_to_catalog(reset_deps):
    tool = make_tool(lambda r: httpx.Response(200, html="<html><body></body></html>"))
    out = tool.run({"query": "прокси"})
    assert out["source"] == "catalog"
    assert len(out["results"]) >= 5  # ФТ-2.1: не менее 5 источников
    assert {r["url"] for r in out["results"]} == {i["url"] for i in PROXY_CATALOG}


def test_empty_serp_no_proxy_fallback(reset_deps):
    """Режим 2 (proxy_fallback=false): пустая выдача — честное «не нашлось»,
    без прокси-каталога (объезд через поиск, 2026-12-07)."""
    tool = make_tool(lambda r: httpx.Response(200, html="<html><body></body></html>"))
    out = tool.run({"query": "Посольство России", "proxy_fallback": False})
    assert out["source"] == "serp"
    assert out["results"] == []
    assert "note" in out


def test_network_error_falls_back_to_catalog(reset_deps):
    """НД-2: сбой поисковика — каталог, а не краш прогона."""

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("нет сети")

    tool = make_tool(handler)
    out = tool.run({"query": "прокси"})
    assert out["source"] == "catalog"
    assert len(out["results"]) >= 5


def test_robots_blocks_serp_fallback(reset_deps):
    configure(robots=RobotsChecker(
        fetch_text=lambda d: "User-agent: *\nDisallow: /html/\n"
    ))
    tool = make_tool(lambda r: httpx.Response(200, html=SERP_HTML))
    out = tool.run({"query": "прокси"})
    assert out["source"] == "catalog"


def test_rate_limit_between_queries(reset_deps):
    """БЗ-4: пауза ≥1 с между запросами к домену поисковика."""
    tool = make_tool(lambda r: httpx.Response(200, html=SERP_HTML))
    tool.run({"query": "один"})
    assert reset_deps.rate_limiter.sleep_log == []
    tool.run({"query": "два"})
    assert len(reset_deps.rate_limiter.sleep_log) == 1
    assert reset_deps.rate_limiter.sleep_log[0] > 0


def test_empty_query_rejected(reset_deps):
    tool = make_tool(lambda r: httpx.Response(200, html=SERP_HTML))
    with pytest.raises(Exception, match="пустой запрос"):
        tool.run({"query": "   "})
