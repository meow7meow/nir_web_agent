"""Сборщик страниц сайта представительства (режим 2, ФТ-3.2).

BFS от главной страницы: только свой домен, глубина ≤ max_depth
(по умолчанию 2), не более max_pages страниц (по умолчанию 20, ФТ-3.2).
Этикет (robots, паузы ≥1 с/домен, TTL-кэш, санитизация БЗ-1) — через
fetch_full_html из fetch_page: нужен ПОЛНЫЙ HTML (ссылки могут лежать
дальше 32K-фрагмента). Сбой страницы — пропустить и продолжить (НД-2).

LLM не участвует: детерминированная часть режима 2.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import ClassVar
from urllib.parse import urldefrag, urljoin, urlparse

from bs4 import BeautifulSoup

from .base import Tool, ToolError, register
from .fetch_page import fetch_full_html

# Файлы не обходим: структурированные данные дают только HTML-страницы.
_SKIP_EXT = (
    ".css", ".js", ".mjs", ".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg",
    ".ico", ".pdf", ".zip", ".tar", ".gz", ".doc", ".docx", ".xls", ".xlsx",
    ".ppt", ".pptx", ".mp3", ".mp4", ".avi", ".mov", ".woff", ".woff2",
    ".ttf", ".eot",
)


def _normalize(url: str) -> str:
    """URL для дедупликации: без фрагмента, netloc в нижнем регистре,
    хвостовой слаг на непустом пути отброшен (/about == /about/)."""
    url, _ = urldefrag(url)
    p = urlparse(url)
    if not p.netloc:
        return url
    path = p.path
    if len(path) > 1 and path.endswith("/"):
        path = path.rstrip("/")
    return p._replace(netloc=p.netloc.lower(), path=path).geturl()


def extract_links(html: str, base_url: str, domain: str) -> list[str]:
    """Следуемые ссылки страницы: http(s), ТОЛЬКО свой домен, не файлы,
    без mailto/tel/javascript/фрагментов. Отсортированы и дедуплицированы
    (детерминированный порядок обхода)."""
    soup = BeautifulSoup(html, "lxml")
    seen: set[str] = set()
    out: list[str] = []
    for a in soup.find_all("a", href=True):
        href = a["href"].strip()
        if not href or href.startswith(("mailto:", "tel:", "javascript:", "#")):
            continue
        absolute = _normalize(urljoin(base_url, href))
        p = urlparse(absolute)
        if p.scheme not in ("http", "https") or p.netloc.lower() != domain.lower():
            continue
        if p.path.lower().endswith(_SKIP_EXT):
            continue
        if absolute not in seen:
            seen.add(absolute)
            out.append(absolute)
    return sorted(out)


@dataclass
class _Deps:
    """Зависимости; инжектятся в main/тестах (паттерн db_query)."""

    max_depth: int = 2  # config.yaml: mode2.max_depth (ФТ-3.2)
    max_pages: int = 20  # config.yaml: mode2.max_pages_http (ФТ-3.2)
    fetch: object = None  # callable(url, proxy) -> html (инжект в тестах)


_deps = _Deps()


def configure(**kwargs) -> None:
    """Связать зависимости (вызывается в src.main; в тестах — для моков)."""
    for key, value in kwargs.items():
        setattr(_deps, key, value)


@register
class CollectPagesTool(Tool):
    name = "collect_pages"
    description = (
        "Собирает страницы сайта представительства: BFS от главной страницы, "
        "только ссылки своего домена, глубина ≤2, не более 20 страниц. "
        "Возвращает список собранных URL для extract_structured "
        "(источник истины — сайт представительства, ФТ-3.3)."
    )
    parameters: ClassVar[dict] = {
        "type": "object",
        "properties": {
            "start_url": {
                "type": "string",
                "description": "Главная страница сайта представительства, напр. https://austria.mid.ru/",
            },
            "proxy": {"type": "string", "description": "Опциональный прокси ip:port"},
        },
        "required": ["start_url"],
    }

    def run(self, args: dict) -> dict:
        """Возвращает ``{start_url, domain, collected, count, limit_reached, errors}``."""
        start = _normalize(args["start_url"].strip())
        p = urlparse(start)
        if p.scheme not in ("http", "https") or not p.netloc:
            raise ToolError(f"collect_pages: некорректный URL (нужен http/https): {start}")
        fetch = _deps.fetch or (lambda url, proxy: fetch_full_html(url, proxy))
        domain = p.netloc.lower()
        proxy = args.get("proxy")

        collected: list[str] = []
        errors: list[str] = []
        visited: set[str] = {start}
        queue: list[tuple[str, int]] = [(start, 0)]  # (url, глубина; главная = 0)
        while queue and len(collected) < _deps.max_pages:
            url, depth = queue.pop(0)
            try:
                html = fetch(url, proxy)
            except ToolError as e:
                errors.append(f"{url}: {e}")  # НД-2: сбой страницы — не краш
                continue
            collected.append(url)
            if depth < _deps.max_depth:
                for link in extract_links(html, url, domain):
                    if link not in visited:
                        visited.add(link)
                        queue.append((link, depth + 1))
        return {
            "start_url": start,
            "domain": domain,
            "collected": collected,
            "count": len(collected),
            "limit_reached": len(collected) >= _deps.max_pages and bool(queue),
            "errors": errors,
        }
