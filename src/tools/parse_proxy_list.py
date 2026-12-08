"""Инструмент parse_proxy_list: извлечение кандидатов ip:port из HTML (ФТ-2.3).

Регулярка + проверка диапазонов октетов/порта + дедупликация по ip:port.
Сам парсинг реализован; сетевая часть (откуда берётся HTML) — Этап 1.
"""
from __future__ import annotations

import re
from typing import ClassVar

from .base import Tool, register

_PROXY_RE = re.compile(r"\b(\d{1,3}(?:\.\d{1,3}){3}):(\d{2,5})\b")


def _is_ipv4(ip: str) -> bool:
    parts = ip.split(".")
    return len(parts) == 4 and all(p.isdigit() and 0 <= int(p) <= 255 for p in parts)


def parse_candidates(text: str) -> list[tuple[str, int]]:
    """Уникальные (ip, port)-кандидаты из текста/HTML, отсортированные."""
    seen: set[tuple[str, int]] = set()
    for ip, port_s in _PROXY_RE.findall(text):
        if not _is_ipv4(ip):
            continue
        port = int(port_s)
        if not 1 <= port <= 65535:
            continue
        seen.add((ip, port))
    return sorted(seen)


@register
class ParseProxyListTool(Tool):
    name = "parse_proxy_list"
    description = "Извлекает уникальный набор кандидатов ip:port из HTML страницы каталога прокси."
    parameters: ClassVar[dict] = {
        "type": "object",
        "properties": {
            "html": {"type": "string", "description": "HTML скачанной страницы"},
        },
        "required": ["html"],
    }

    def run(self, args: dict) -> dict:
        return {"candidates": [f"{ip}:{port}" for ip, port in parse_candidates(args["html"])]}
