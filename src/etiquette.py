"""Сетевой этикет (БЗ-4, НД-1): сквозные правила для всех сетевых инструментов.

- идентифицирующий User-Agent: не маскируемся под браузер (только ASCII —
  требование HTTP);
- пауза ≥1 с между запросами к одному домену (RateLimiter);
- robots.txt: Disallow для нашего UA — не идём (RobotsChecker).
"""
from __future__ import annotations

import time
from urllib.parse import urlparse

import httpx
import tenacity

# HTTP-заголовки — только ASCII; UA идентифицирует исследовательский проект (БЗ-4).
USER_AGENT = "nir-web-agent/0.1 (research project, Bauman Moscow State Tech. University)"


def make_client() -> httpx.Client:
    """Стандартный клиент: идентифицирующий UA (БЗ-4), разумные таймауты."""
    return httpx.Client(
        timeout=httpx.Timeout(30.0, connect=10.0),
        headers={"User-Agent": USER_AGENT},
        follow_redirects=True,
    )


def get_with_retries(client: httpx.Client, url: str,
                     params: dict | None = None) -> httpx.Response:
    """НД-1: GET с до 3 попытками, экспоненциальная задержка на сетевые сбои.

    :raises httpx.HTTPError: все попытки исчерпаны — вызывающий превращает
        в наблюдение (НД-2).
    """
    @tenacity.retry(
        retry=tenacity.retry_if_exception_type(httpx.TransportError),
        wait=tenacity.wait_exponential(multiplier=1, min=1, max=10),
        stop=tenacity.stop_after_attempt(3),
        reraise=True,
    )
    def _attempt() -> httpx.Response:
        return client.get(url, params=params)

    return _attempt()


class RateLimiter:
    """Пауза ≥ min_interval_s между запросами к одному домену (БЗ-4).

    ``sleep`` инжектируется для тестов (mock времени), по умолчанию — time.sleep.
    """

    def __init__(self, min_interval_s: float = 1.0, sleep=time.sleep) -> None:
        self.min_interval_s = min_interval_s
        self._sleep = sleep
        self._last_request: dict[str, float] = {}

    def wait(self, url: str) -> float:
        """Подождать, если домен запрашивался недавно. :returns: длительность сна."""
        domain = urlparse(url).netloc
        last = self._last_request.get(domain)
        delay = 0.0
        if last is not None:
            elapsed = time.monotonic() - last
            if elapsed < self.min_interval_s:
                delay = self.min_interval_s - elapsed
                self._sleep(delay)
        self._last_request[domain] = time.monotonic()
        return delay


class RobotsChecker:
    """Учёт robots.txt (БЗ-4): Disallow — не идём.

    Robots.txt кэшируется по домену (TTL). Если robots.txt недоступен —
    домен считается разрешённым (стандартное поведение по RFC 9309).
    """

    def __init__(self, fetch_text=None, ttl_s: float = 3600.0) -> None:
        # fetch_text: callable(domain) -> str (текст robots.txt); None — httpx.
        self._fetch_text = fetch_text
        self.ttl_s = ttl_s
        # Кэшируем ТЕКСТ robots.txt по домену (решение зависит от пути —
        # кэшировать его нельзя): domain -> (fetched_at, text | None).
        self._cache: dict[str, tuple[float, str | None]] = {}

    def is_allowed(self, url: str) -> bool:
        domain = urlparse(url).netloc
        cached = self._cache.get(domain)
        now = time.monotonic()
        if cached is None or now - cached[0] >= self.ttl_s:
            self._cache[domain] = (now, self._robots_text(domain))
        _, text = self._cache[domain]
        if text is None:
            return True  # robots.txt недоступен/404 — не блокируем
        path = urlparse(url).path or "/"
        return not _disallows(text, path)

    def _robots_text(self, domain: str) -> str | None:
        if self._fetch_text is not None:
            try:
                return self._fetch_text(domain)
            except Exception:  # noqa: BLE001 — недоступность не блокирует сбор
                return None
        import httpx

        try:
            resp = httpx.get(
                f"https://{domain}/robots.txt",
                timeout=10.0,
                headers={"User-Agent": USER_AGENT},
            )
        except httpx.HTTPError:
            return None
        if resp.status_code != 200:
            return None
        return resp.text


def _disallows(robots_text: str, path: str) -> bool:
    """robots.txt: блокирует ли path правило Disallow для нашего UA."""
    applies = False
    for line in robots_text.splitlines():
        line = line.split("#", 1)[0].strip()
        if not line:
            continue
        key, _, value = line.partition(":")
        key, value = key.strip().lower(), value.strip()
        if key == "user-agent":
            applies = value in ("*", "nir-web-agent")
        elif key == "disallow" and applies and value and path.startswith(value):
            return True
    return False
