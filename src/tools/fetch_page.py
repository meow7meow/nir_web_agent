"""Инструмент fetch_page: скачивание страниц (ФТ-2.4, ФТ-3.1, БЗ-1, БЗ-4).

- httpx — для обычных сайтов;
- Playwright headless — для всей зоны mid.ru: основной домен И поддомены
  *.mid.ru (JS-challenge, анти-бот F5 BIG-IP/TSPD; DECISIONS.md). Поддомены
  тоже за тем же F5 — проверено 2026-11-20: austria.mid.ru роняет обычный
  httpx («Server disconnected»), а в реальном браузере с тем же
  идентифицирующим UA открывается (гипотеза «поддомены — по httpx»
  отработана). Браузер запускается лениво один раз на процесс, на страницу
  — отдельный контекст (свежие куки), UA — идентифицирующий (БЗ-4); если
  chromium не установлен — ToolError-наблюдение с подсказкой (НД-2);
- rate limit: пауза ≥1 с между запросами к одному домену, robots.txt (БЗ-4);
- TTL-кэш страниц в page_cache (ФТ-5.2): повторный запрос — без сети;
  в кэше лежит ПОЛНЫЙ санитизированный HTML, фрагмент ≤8K токенов
  возвращается только LLM (БЗ-1 ограничивает то, что видит модель;
  детерминированным парсерам нужен полный HTML — см. DECISIONS.md);
- сетевые сбои: до 3 повторов с экспоненциальной задержкой (НД-1),
  после чего — ToolError, который агент видит как наблюдение (НД-2).
"""
from __future__ import annotations

import atexit
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import ClassVar
from urllib.parse import urlparse

import httpx
from bs4 import BeautifulSoup

from src.etiquette import (
    USER_AGENT,
    RateLimiter,
    RobotsChecker,
    get_with_retries,
    make_client,
)

from .base import Tool, ToolError, register
from .captcha import check as captcha_check

# БЗ-1: ~4 символа на токен (стандартная оценка) → 8K токенов ≈ 32K символов.
_MAX_FRAGMENT_CHARS = 32_000
_DROP_TAGS = ("script", "style", "iframe", "object", "embed", "noscript")


def sanitize_html(html: str, max_chars: int | None = _MAX_FRAGMENT_CHARS) -> str:
    """БЗ-1: убрать <script>/<style>/инлайн-JS; по умолчанию укоротить
    до ≤8K токенов (фрагмент для LLM).

    ``max_chars=None`` — полный HTML: для детерминированных парсеров
    (каталог mid.ru, extract_structured), которым фрагмент мал (БЗ-1
    ограничивает то, что видит модель, а не хранилище).
    """
    soup = BeautifulSoup(html, "lxml")
    for tag in soup.find_all(list(_DROP_TAGS)):
        tag.decompose()
    for tag in soup.find_all(True):
        for attr in list(tag.attrs):
            value = tag.attrs[attr]
            text = value if isinstance(value, str) else " ".join(value)
            if attr.lower().startswith("on") or text.lower().lstrip().startswith("javascript:"):
                del tag[attr]
    result = str(soup)
    return result if max_chars is None else result[:max_chars]


def fetch_full_html(url: str, proxy: str | None = None, headless: bool | None = None,
                    no_cache: bool = False) -> str:
    """Полный санитизированный HTML без лимита 8K токенов — для
    детерминированных парсеров (каталог, extract_structured).

    Этикет, robots, rate-limit и TTL-кэш — те же, что у инструмента
    (БЗ-4/БЗ-1/ФТ-5.2); LLM в эту функцию не ходит.
    ``no_cache`` — чтение из page_cache пропускается (живые данные, например
    каталог mid.ru на каждый прогон, 2026-12-07), свежий HTML в кэш всё равно
    пишется.
    """
    return FetchPageTool()._fetch(url, proxy, headless, no_cache=no_cache)[1]


@dataclass
class _Deps:
    """Зависимости инструмента; инжектятся в main/тестах (паттерн db_query)."""

    db: object = None
    http: httpx.Client | None = None
    make_proxy_client: object = None  # callable(proxy) -> Client (инжект в тестах)
    headless_fetch: object = None  # callable(url, proxy) -> html (инжект в тестах)
    headless_browser: object = None  # callable() -> browser (инжект в тестах)
    rate_limiter: RateLimiter = field(default_factory=lambda: RateLimiter(min_interval_s=1.0))
    robots: RobotsChecker = field(default_factory=RobotsChecker)
    page_ttl_s: int = 3600  # config.yaml: cache.page_ttl_s (ФТ-5.2)
    headless_domains: set[str] = field(default_factory=lambda: {"mid.ru", "www.mid.ru"})
    headless_timeout_ms: int = 60_000  # JS-challenge + рендер страницы
    headless_settle_ms: int = 15_000  # доп. ожидание "load" (медленные ресурсы не блокируют)
    headless_attempts: int = 3  # НД-1: ≤3 попытки на транзиентные сбросы mid.ru
    headless_retry_sleep: object = time.sleep  # инжект в тестах (mock времени)


_deps = _Deps()


def configure(**kwargs) -> None:
    """Связать зависимости (вызывается в src.main; в тестах — для моков)."""
    for key, value in kwargs.items():
        setattr(_deps, key, value)


def _default_client() -> httpx.Client:
    return make_client()


# Headless-браузер: один экземпляр на процесс (запуск chromium дорог,
# ~1–2 с), закрывается при выходе (atexit). Контекст создаётся на страницу.
_pw: tuple[object, object] | None = None  # (playwright, browser)


def _headless_browser() -> object:
    """Ленивый запуск chromium; ошибка запуска — ToolError (наблюдение, НД-2)."""
    global _pw
    if _pw is None:
        from playwright.sync_api import sync_playwright

        pw = sync_playwright().start()
        try:
            browser = pw.chromium.launch(headless=True)
        except Exception:
            pw.stop()
            raise
        _pw = (pw, browser)
        atexit.register(_close_browser)
    return _pw[1]


def _close_browser() -> None:
    global _pw
    if _pw is not None:
        pw, browser = _pw
        _pw = None
        try:
            browser.close()
            pw.stop()
        except Exception:  # noqa: BLE001, S110 — atexit: best-effort; в UI браузер
            # открыт в воркер-потоке, а atexit выполняется в главном —
            # greenlet-сбой закрытия не должен пугать трейсбэком в консоли.
            pass


# НД-1: транзиентные сетевые сбои навигации (mid.ru нестабилен: reset/timeout).
# HTTP-ошибки сюда не попадают (goto при 404 не бросает ошибку навигации),
# как и логические ошибки Playwright.
_TRANSIENT_NAV_MARKERS = (
    "ERR_CONNECTION_RESET",
    "ERR_CONNECTION_CLOSED",
    "ERR_TIMED_OUT",
    "ERR_INTERNET_DISCONNECTED",
    "ERR_NAME_NOT_RESOLVED",
    "Page.goto: Timeout",  # 60 с до DCL на нестабильном mid.ru — тоже транзиентно
)


def _is_transient_nav_error(e: Exception) -> bool:
    return any(marker in str(e) for marker in _TRANSIENT_NAV_MARKERS)


def _in_headless_zone(url: str) -> bool:
    """Зона mid.ru: основной домен + поддомены *.mid.ru.

    2026-11-20: анти-бот F5 закрывает зону целиком — поддомены
    представительств роняют обычный httpx, браузер проходит (DECISIONS.md).
    """
    netloc = urlparse(url).netloc.lower()
    return any(
        netloc == domain or netloc.endswith("." + domain)
        for domain in _deps.headless_domains
    )


@register
class FetchPageTool(Tool):
    name = "fetch_page"
    description = (
        "Скачивает страницу и возвращает санитизированный HTML "
        "(без <script>/JS, фрагмент ≤8K токенов; повторные запросы — из кэша). "
        "Зона mid.ru (основной домен и поддомены, анти-бот F5) автоматически "
        "идёт через headless-браузер; для других сайтов headless можно "
        "включить флагом."
    )
    parameters: ClassVar[dict] = {
        "type": "object",
        "properties": {
            "url": {"type": "string", "description": "URL страницы (http/https)"},
            "proxy": {"type": "string", "description": "Опциональный прокси ip:port"},
            "headless": {"type": "boolean", "description": "Принудительно headless-браузер"},
        },
        "required": ["url"],
    }

    def run(self, args: dict) -> dict:
        """Возвращает ``{"url", "status", "html", "used_headless", "from_cache"}``.

        ``html`` — санитизированный фрагмент ≤8K токенов (БЗ-1: LLM видит
        только его); полный HTML лежит в page_cache для парсеров.
        """
        url = args["url"]
        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise ToolError(f"fetch_page: некорректный URL (нужен http/https): {url}")
        # БЗ-4: robots.txt до сети и до кэша (запрет не снимается кэшем).
        if not _deps.robots.is_allowed(url):
            raise ToolError(f"fetch_page: robots.txt запрещает путь: {url} (БЗ-4)")
        status, full, used_headless, from_cache = self._fetch(
            url, args.get("proxy"), args.get("headless")
        )
        return {"url": url, "status": status,
                "html": full[:_MAX_FRAGMENT_CHARS],
                "used_headless": used_headless, "from_cache": from_cache}

    def _fetch(self, url: str, proxy: str | None, force_headless: bool | None,
               no_cache: bool = False) -> tuple[int, str, bool, bool]:
        """Страница: TTL-кэш (ФТ-5.2) или сеть. Возвращает
        (status, полный санитизированный HTML, headless, из кэша)."""
        if not no_cache:
            cached = self._cache_get(url)
            if cached is not None:
                return 200, cached, False, True
        if force_headless or _in_headless_zone(url):
            return 200, self._fetch_headless(url, proxy), True, False
        # БЗ-4: пауза ≥1 с между запросами к одному домену.
        _deps.rate_limiter.wait(url)
        resp = self._http_get(url, proxy)
        if resp.status_code >= 400:
            raise ToolError(f"fetch_page: HTTP {resp.status_code} для {url}")
        html = captcha_check(url, resp.text)  # human-in-the-loop (2026-11-20)
        html = sanitize_html(html, max_chars=None)
        self._cache_put(url, html)
        return resp.status_code, html, False, False

    # -- подзадачи ---------------------------------------------------------
    def _fetch_headless(self, url: str, proxy: str | None) -> str:
        """Headless-ветка (Playwright) для mid.ru: JS-challenge F5 BIG-IP/TSPD
        проходит только в реальном браузере. Свежий контекст на страницу
        (свежие куки), санитизация и кэш — те же, что у httpx-ветки (БЗ-1/5.2)."""
        # БЗ-4: headless — тоже сбор контента, пауза ≥1 с/домен обязательна.
        _deps.rate_limiter.wait(url)
        try:
            if _deps.headless_fetch is not None:
                html = _deps.headless_fetch(url, proxy)  # инъекция в тестах
            else:
                html = self._playwright_fetch(url, proxy)
        except ToolError:
            raise
        except Exception as e:
            raise ToolError(
                f"fetch_page: headless-ошибка {url}: {type(e).__name__}: {e}"
            ) from e
        if not html:
            raise ToolError(f"fetch_page: headless не вернул контент: {url}")
        html = captcha_check(url, html)  # human-in-the-loop (2026-11-20)
        html = sanitize_html(html, max_chars=None)
        self._cache_put(url, html)
        return html

    def _playwright_fetch(self, url: str, proxy: str | None) -> str:
        """HTML страницы через headless-chromium (Playwright sync API).

        mid.ru требует «тёплую» сессию: приложение (PHPSESSID) роняет
        connection reset на глубокий URL без куки (проверено 2026-11-20) —
        сначала корень домена в том же контексте, затем целевая страница.
        Транзиентные сбросы соединения (reset/timeout) повторяются ≤
        headless_attempts раз с экспоненциальной паузой (НД-1); на каждую
        попытку — свежий контекст (свежие куки).
        """
        try:
            if _deps.headless_browser is not None:
                browser = _deps.headless_browser()  # инъекция в тестах
            else:
                browser = _headless_browser()
        except Exception as e:
            raise ToolError(
                "fetch_page: не удалось запустить headless-браузер "
                f"({type(e).__name__}: {e}); установите: "
                f"`playwright install chromium`; URL: {url}"
            ) from e
        ctx_kwargs: dict = {"user_agent": USER_AGENT}
        if proxy:
            ctx_kwargs["proxy"] = {"server": proxy if "://" in proxy else f"http://{proxy}"}
        targets = [url]
        parsed = urlparse(url)
        if parsed.netloc in _deps.headless_domains:
            root = f"{parsed.scheme}://{parsed.netloc}/"
            _deps.rate_limiter.wait(root)  # БЗ-4: warm-up — тоже запрос
            targets = [root, url]

        last_error: Exception | None = None
        for attempt in range(1, _deps.headless_attempts + 1):
            context = browser.new_context(**ctx_kwargs)
            try:
                page = context.new_page()
                for target in targets:
                    page.goto(target, wait_until="domcontentloaded",
                              timeout=_deps.headless_timeout_ms)
                    try:
                        # Ждём и "load" (все ресурсы), но не блокируемся на
                        # медленных: собираемый контент — серверный (PHP),
                        # DOM достаточно; зависший трекер/картинка не
                        # отменяет сбор.
                        page.wait_for_load_state(
                            "load", timeout=_deps.headless_settle_ms
                        )
                    # Проглатывание осознанно: контент серверный, медленные
                    # ресурсы не отменяют сбор (см. комментарий выше).
                    except Exception:  # noqa: BLE001, S110
                        pass
                return page.content()
            except Exception as e:  # noqa: BLE001 — дальше фильтр транзиентности
                last_error = e
                if attempt >= _deps.headless_attempts or not _is_transient_nav_error(e):
                    break
                # НД-1: экспоненциальная пауза (1 с, 2 с, …), не считая rate-limit
                _deps.headless_retry_sleep(min(2 ** (attempt - 1), 10))
            finally:
                context.close()  # куки страницы не выходят за пределы одной попытки
        raise last_error  # type: ignore[misc]

    def _http_get(self, url: str, proxy: str | None) -> httpx.Response:
        """GET с UA (БЗ-4) и ретраями (НД-1: ≤3 попытки, экспоненциальная пауза)."""
        if proxy and "://" not in proxy:
            proxy = f"http://{proxy}"
        if proxy is None:
            client = _deps.http or _default_client()
        elif _deps.make_proxy_client is not None:
            client = _deps.make_proxy_client(proxy)  # инъекция в тестах
        else:
            # Прокси в httpx — параметр клиента, не запроса: отдельный клиент.
            client = httpx.Client(
                timeout=httpx.Timeout(30.0, connect=10.0),
                headers={"User-Agent": USER_AGENT},
                follow_redirects=True,
                proxy=proxy,
            )
        try:
            return get_with_retries(client, url)
        except httpx.HTTPError as e:
            raise ToolError(f"fetch_page: сетевая ошибка {url}: {type(e).__name__}") from e

    def _cache_get(self, url: str) -> str | None:
        """Свежая страница из page_cache (ФТ-5.2), если есть."""
        if _deps.db is None:
            return None
        rows = _deps.db.read(
            "SELECT html, fetched_at, ttl_s FROM page_cache WHERE url = ?", (url,)
        )
        if not rows:
            return None
        row = rows[0]
        try:
            fetched_at = datetime.fromisoformat(row["fetched_at"])
        except ValueError:
            return None
        if (datetime.now(timezone.utc) - fetched_at).total_seconds() < (row["ttl_s"] or _deps.page_ttl_s):
            return row["html"]
        return None

    def _cache_put(self, url: str, html: str) -> None:
        if _deps.db is None:
            return
        _deps.db.write(
            "INSERT INTO page_cache (url, fetched_at, ttl_s, html) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(url) DO UPDATE SET fetched_at = excluded.fetched_at, "
            "ttl_s = excluded.ttl_s, html = excluded.html",
            (url, datetime.now(timezone.utc).isoformat(), _deps.page_ttl_s, html),
        )
