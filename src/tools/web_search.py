"""Инструмент web_search: поиск сайтов-кандидатов через SERP (ФТ-2.2).

- SERP — DuckDuckGo HTML-эндпоинт (без API-ключа): httpx с UA (БЗ-4),
  rate-limit и robots.txt; ретраи (НД-1);
- фолбэк — локальный каталог известных источников прокси (≥5, ФТ-2.1):
  при недоступности поисковика агент не сломан, а деградирует (НД-2);
- режим 1: ≥3 разных запроса обеспечивает LLM (правила в prompts/router.md),
  инструмент отвечает на один запрос.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import ClassVar
from urllib.parse import unquote, urlparse

import httpx
from bs4 import BeautifulSoup

from src.etiquette import RateLimiter, RobotsChecker, get_with_retries, make_client

from .base import Tool, ToolError, register

_SERP_URL = "https://html.duckduckgo.com/html/"
_MAX_RESULTS = 10

# Локальный каталог известных источников прокси (фолбэк; ≥5 источников, ФТ-2.1).
PROXY_CATALOG: list[dict] = [
    {"name": "Free Proxy List", "url": "https://free-proxy-list.net/"},
    {"name": "Spys.one", "url": "https://spys.one/"},
    {"name": "Geonode", "url": "https://proxylist.geonode.com/proxies"},
    {"name": "ProxyScrape", "url": "https://api.proxyscrape.com/v4/free-proxy-list/"
                                   "get?request=displayproxies&proxy_format=protocolipport&format=text"},
    {"name": "Round Proxies", "url": "https://www.roundproxies.net/"},
]


def _ddg_url(href: str) -> str:
    """DuckDuckGo оборачивает ссылки редиректом (?uddg=<url>) — разворачиваем."""
    if not href:
        return ""
    if href.startswith("//"):
        href = "https:" + href
    if "uddg=" in href:
        for part in urlparse(href).query.split("&"):
            if part.startswith("uddg="):
                return unquote(part[len("uddg="):])
    return href if href.startswith("http") else ""


def parse_serp(html: str) -> list[dict]:
    """Разбор HTML SERP DuckDuckGo → [{"title", "url", "snippet"}, ...]."""
    soup = BeautifulSoup(html, "lxml")
    results: list[dict] = []
    for block in soup.select("div.result"):
        a = block.select_one("a.result__a")
        if a is None:
            continue
        url = _ddg_url(a.get("href", ""))
        if not url:
            continue
        snippet_el = block.select_one(".result__snippet")
        results.append({
            "title": a.get_text(" ", strip=True),
            "url": url,
            "snippet": snippet_el.get_text(" ", strip=True) if snippet_el else "",
        })
    return results


@dataclass
class _Deps:
    """Зависимости инструмента; инжектятся в тестах (паттерн db_query)."""

    http: httpx.Client | None = None
    rate_limiter: RateLimiter = field(default_factory=lambda: RateLimiter(min_interval_s=1.0))
    robots: RobotsChecker = field(default_factory=RobotsChecker)


_deps = _Deps()


def configure(**kwargs) -> None:
    """Связать зависимости (в тестах — для моков)."""
    for key, value in kwargs.items():
        setattr(_deps, key, value)


@register
class WebSearchTool(Tool):
    name = "web_search"
    description = (
        "Ищет в вебе (SERP) страницы по запросу. Возвращает "
        "{\"query\", \"source\": \"serp\"|\"catalog\", \"results\": [{title, url, snippet}]}. "
        "Если поисковик недоступен — локальный каталог известных источников прокси."
    )
    parameters: ClassVar[dict] = {
        "type": "object",
        "properties": {
            "query": {"type": "string", "description": "Поисковый запрос"},
            "proxy_fallback": {
                "type": "boolean",
                "description": (
                    "По умолчанию true (режим 1): пустая выдача — локальный "
                    "каталог источников прокси. В режиме 2 передать false: "
                    "пустая выдача — это факт «не нашлось», без прокси-каталога."
                ),
            },
        },
        "required": ["query"],
    }

    def run(self, args: dict) -> dict:
        query = str(args["query"]).strip()
        if not query:
            raise ToolError("web_search: пустой запрос")
        results = self._serp(query)
        source = "serp"
        if not results:
            if not args.get("proxy_fallback", True):
                # Режим 2: пустая выдача — честное «не нашлось» (НД-2),
                # прокси-каталог здесь ни к чему.
                return {"query": query, "source": "serp", "results": [],
                        "note": "поисковик недоступен или выдача пуста"}
            # НД-2: деградация к каталогу, а не ошибка прогона.
            results = [
                {"title": item["name"], "url": item["url"],
                 "snippet": f"локальный каталог: {item['name']} (запрос: {query})"}
                for item in PROXY_CATALOG
            ]
            source = "catalog"
        return {"query": query, "source": source, "results": results[:_MAX_RESULTS]}

    # -- подзадачи ---------------------------------------------------------
    def _serp(self, query: str) -> list[dict]:
        """SERP-запрос; любой сбой (robots, сеть, пустой ответ) → [] (фолбэк)."""
        if not _deps.robots.is_allowed(_SERP_URL):
            return []
        # БЗ-4: пауза ≥1 с между запросами к домену поисковика.
        _deps.rate_limiter.wait(_SERP_URL)
        client = _deps.http or make_client()
        try:
            resp = get_with_retries(client, _SERP_URL, params={"q": query, "kl": "ru-ru"})
        except httpx.HTTPError:
            return []
        if resp.status_code != 200:
            return []
        return parse_serp(resp.text)
