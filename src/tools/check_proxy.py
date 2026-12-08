"""Инструмент check_proxy: проверка живости, анонимности и задержки
(ФТ-2.4, ФТ-2.5) + управление пулом (таблица proxies) + диагностика
неудач (WHY #20).

- живость: МУЛЬТИСИГНАЛ — HTTP-запрос через прокси к трём эхо-сервисам,
  «жив» = ответил хотя бы один (ФТ-2.4, таймаут ≤10 с). Один эндпоинт —
  не вердикт: прокси может быть жив, а его uplink к одному сервису мёртв
  (живой случай 2026-11-24: до ipify не доходило, ifconfig.me отвечал);
- задержка: замер в ms, порог 5 с (ФТ-2.5) — по первому успешному эху;
- анонимность: эхо-сервис видит не наш IP, а IP прокси → anonymous=1;
  видит наш IP (прозрачный прокси) → 0;
- egress-контроль (WHY #20): ПЕРЕД проверкой прокси — прямой запрос
  (без прокси) к тем же эхо-сервисам. Если и он не прошёл, проблема в
  сети/егрессе, а НЕ в прокси: проверка пропускается, fail_count не
  меняется (иначе «мёртвыми» помечался бы весь пул из-за чужого сбойного
  окна);
- результат пишется в proxies (БЗ-3: запись — только кодом модуля):
  дедупликация по (ip, port), fail_count растёт при неудаче и сбрасывается
  при успехе; fail_reason — стадия неудачи (диагностика, ТЗ допускает
  «исчерпание + диагностику»).

fail_reason:
- ok — работает; transparent — жив, но прозрачный (видит наш IP);
  slow — жив и анонимный, но задержка выше порога;
- upstream_dead — прокси жив, но запрос по дороге/на uplink умер;
  proxy_error — прокси ответил 5xx (его проблема, не наша сеть);
- not_a_proxy — ответил 4xx (часто обычный веб-сервер, а не прокси);
  auth_required — требует авторизации (407);
- port_closed — хост жив (соединение отказано), порт закрыт;
  host_dead_or_blocked — TCP-соединение к прокси таймаут (хост мёртв или
  порт отфильтрован — из нашей точки не различить).

Проверка — не сетевой сбор контента: rate-limit (БЗ-4) здесь не применяется,
лимиты задают таймауты; эхо-сервисы и egress-контроль опрашиваются
один раз на прогон (кэш в _deps).
"""
from __future__ import annotations

import ipaddress
import re
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import ClassVar

import httpx

from src.etiquette import USER_AGENT

from .base import Tool, ToolError, register

# Мультисигнал (WHY #20): (url, формат ответа) — «json» = {"ip": "..."},
# «text» = голый IP в теле.
_ECHO_URLS: tuple[tuple[str, str], ...] = (
    ("https://api.ipify.org?format=json", "json"),
    ("https://ifconfig.me/ip", "text"),
    ("https://2ip.io/ip", "text"),
)


def _proxy_error_status(err: httpx.ProxyError) -> int | None:
    """Статус прокси из сообщения исключения (в httpx 0.28 у ProxyError нет
    атрибута response): httpcore пишет «<status> <reason>»,
    например «407 Proxy Authentication Required»."""
    m = re.match(r"^(\d{3})", str(err))
    return int(m.group(1)) if m else None


def _parse_ip(resp: httpx.Response, kind: str) -> str | None:
    """IP из ответа эхо-сервиса; None — не 200-подобный/мусор в теле."""
    try:
        ip = resp.json().get("ip") if kind == "json" else resp.text.strip()
        ipaddress.ip_address(str(ip or ""))
        return str(ip)
    except (ValueError, KeyError):
        return None


@dataclass
class _Deps:
    """Зависимости инструмента; инжектятся в main/тестах (паттерн db_query)."""

    db: object = None
    http: httpx.Client | None = None
    make_proxy_client: object = None  # callable(proxy_url) -> Client (инжект в тестах)
    own_ip: str | None = None  # если задано — egress-контроль не выполняется (тесты)
    echo_urls: tuple[tuple[str, str], ...] = _ECHO_URLS  # инжект в тестах
    liveness_timeout_s: float = 10.0  # config.yaml mode1.liveness_timeout_s (ФТ-2.4)
    latency_threshold_ms: int = 5000  # config.yaml mode1.latency_threshold_s (ФТ-2.5)
    _egress_ip: str | None = None  # наш IP (None — egress мёртв), один раз на прогон
    _egress_checked: bool = False  # сбой кэшируем: не жечь 20×10 с на один прогон


_deps = _Deps()


def configure(**kwargs) -> None:
    """Связать зависимости (вызывается в src.main; в тестах — для моков)."""
    for key, value in kwargs.items():
        setattr(_deps, key, value)


@register
class CheckProxyTool(Tool):
    name = "check_proxy"
    description = (
        "Проверяет прокси: живость (мультисигнал — 3 эхо-сервиса, нужен хотя "
        "бы один ответ; таймаут ≤10 с), задержка (мс, порог 5 с), "
        "анонимность. Если прямой выход в интернет недоступен — вернёт "
        "fail_reason=egress_dead: проблема в сети/егрессе, а не в прокси "
        "(пул при этом не трогаем). Результат записывает в пул (proxies): "
        "fail_count и fail_reason — стадия неудачи (ok/transparent/slow/"
        "upstream_dead/proxy_error/not_a_proxy/auth_required/port_closed/"
        "host_dead_or_blocked). "
        "Возвращает {proxy, live, latency_ms, anonymous, ok, fail_reason}."
    )
    parameters: ClassVar[dict] = {
        "type": "object",
        "properties": {
            "ip": {"type": "string", "description": "IP прокси"},
            "port": {"type": "integer", "description": "Порт прокси"},
            "source_url": {"type": "string", "description": "Откуда взят прокси (каталог/SERP)"},
        },
        "required": ["ip", "port"],
    }

    def run(self, args: dict) -> dict:
        ip = str(args["ip"]).strip()
        port = int(args["port"])
        if not ip or not (1 <= port <= 65535):
            raise ToolError(f"check_proxy: некорректные ip/port: {ip}:{port}")

        own_ip = self._egress_ip()
        if own_ip is None:
            # Egress-контроль (WHY #20): прямой запрос в интернет не прошёл —
            # вердикт «прокси мёртв» невалиден, проблема в сети. Пул не трогаем.
            return {
                "proxy": f"{ip}:{port}",
                "live": None,
                "latency_ms": None,
                "anonymous": None,
                "ok": False,
                "fail_reason": "egress_dead",
                "message": ("egress-контроль: прямой запрос в интернет не "
                            "прошёл — проблема в сети/егрессе, а не в прокси; "
                            "проверка прокси в этом прогоне пропускается"),
            }

        started = time.monotonic()
        seen_ip, reason = self._echoes_through_proxy(f"http://{ip}:{port}")
        latency_ms = int((time.monotonic() - started) * 1000)
        live = seen_ip is not None
        anonymous = self._anonymity(seen_ip, own_ip) if live else None
        if live:
            if anonymous == 0:
                reason = "transparent"
            elif latency_ms > _deps.latency_threshold_ms:
                reason = "slow"
            else:
                reason = "ok"
        # Цель режима 1 — живые АНОНИМНЫЕ прокси (ФТ-2.6); прозрачный/медленный — не ок.
        ok = bool(live and latency_ms <= _deps.latency_threshold_ms and anonymous == 1)
        self._upsert_pool(ip, port, anonymous, latency_ms,
                          args.get("source_url") or "", ok, reason)
        return {
            "proxy": f"{ip}:{port}",
            "live": live,
            "latency_ms": latency_ms,
            "anonymous": anonymous,
            "ok": ok,
            "fail_reason": reason,
        }

    # -- подзадачи ---------------------------------------------------------
    def _egress_ip(self) -> str | None:
        """Наш IP = egress-контроль (WHY #20): один раз на прогон, прямой
        запрос (без прокси), мультисигнал. None — прямой выход не работает:
        все «мёртвые прокси» в этом прогоне — на самом деле наша сеть."""
        if _deps.own_ip is not None:
            return _deps.own_ip
        if _deps._egress_checked:
            return _deps._egress_ip
        ip = None
        client = _deps.http or httpx.Client(
            timeout=httpx.Timeout(_deps.liveness_timeout_s,
                                  connect=_deps.liveness_timeout_s),
            headers={"User-Agent": USER_AGENT},
        )
        try:
            for url, kind in _deps.echo_urls:
                try:
                    resp = client.get(url)
                except httpx.HTTPError:
                    continue
                if resp.status_code == 200:
                    ip = _parse_ip(resp, kind)
                    if ip:
                        break
        finally:
            if _deps.http is None:
                client.close()  # свой клиент закрываем; инжект — за владельцем
        _deps._egress_ip, _deps._egress_checked = ip, True
        return ip

    def _echoes_through_proxy(self, proxy_url: str) -> tuple[str | None, str]:
        """Мультисигнал (WHY #20): эхо-сервисы по очереди, пока не ответит
        хотя бы один.

        :returns: (виденный IP или None, стадия): успех — "ok"; неудача —
        последняя/определяющая стадия. Ошибки TCP-соединения и ответы прокси
        407/4xx — «определяющие» (остальные сервисы не изменят исхода);
        5xx, таймауты чтения и мусор в эхо — пробуем следующий сервис.
        """
        injected = _deps.make_proxy_client is not None
        client = self._proxy_client(proxy_url)
        reason = "upstream_dead"
        try:
            for url, kind in _deps.echo_urls:
                try:
                    resp = client.get(url)
                except httpx.ConnectTimeout:
                    return None, "host_dead_or_blocked"  # TCP к прокси не установился
                except httpx.ProxyError as e:
                    status = _proxy_error_status(e)
                    if status == 407:
                        return None, "auth_required"  # прокси требует авторизации
                    if status is not None and 400 <= status < 500:
                        return None, "not_a_proxy"  # сервер, но не прокси
                    reason = "proxy_error"  # 5xx: его проблема — пробуем следующий
                    continue
                except httpx.ConnectError:
                    return None, "port_closed"  # хост жив (RST), порт закрыт
                except httpx.HTTPError:
                    reason = "upstream_dead"  # прокси принял, запрос по дороге умер
                    continue
                if resp.status_code == 200:
                    ip = _parse_ip(resp, kind)
                    if ip:
                        return ip, "ok"
                reason = "upstream_dead"  # эхо жив, но ответ непригоден
        finally:
            if not injected:
                client.close()  # свой клиент закрываем; инжект — за владельцем
        return None, reason

    def _proxy_client(self, proxy_url: str) -> httpx.Client:
        if _deps.make_proxy_client is not None:
            return _deps.make_proxy_client(proxy_url)
        return httpx.Client(
            timeout=httpx.Timeout(_deps.liveness_timeout_s,
                                  connect=_deps.liveness_timeout_s),
            headers={"User-Agent": USER_AGENT},
            proxy=proxy_url,
        )

    def _anonymity(self, seen_ip: str, own_ip: str) -> int | None:
        """1 — прокси скрывает наш IP, 0 — прозрачный, None — не определить."""
        if not own_ip or not seen_ip:
            return None
        return 0 if seen_ip == own_ip else 1

    def _upsert_pool(self, ip: str, port: int, anonymous: int | None,
                     latency_ms: int, source_url: str, ok: bool,
                     fail_reason: str) -> None:
        """БЗ-3: запись в пул — только кодом модуля. Дедупликация по (ip, port)."""
        if _deps.db is None:
            return
        now = datetime.now(timezone.utc).isoformat()
        _deps.db.write(
            "INSERT INTO proxies (ip, port, protocol, country, anonymous, "
            "latency_ms, source_url, checked_at, fail_count, rating, "
            "fail_reason) "
            "VALUES (?, ?, 'http', '', ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(ip, port) DO UPDATE SET "
            "anonymous = excluded.anonymous, "
            "latency_ms = excluded.latency_ms, "
            "checked_at = excluded.checked_at, "
            "fail_count = CASE WHEN excluded.fail_count = 0 THEN 0 "
            "ELSE proxies.fail_count + 1 END, "
            "rating = excluded.rating, "
            "fail_reason = excluded.fail_reason",
            (
                ip, port, anonymous, latency_ms, source_url, now,
                0 if ok else 1, 1.0 if ok else 0.0, fail_reason,
            ),
        )
