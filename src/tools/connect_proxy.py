"""Инструмент connect_proxy — подключение компьютера к прокси (ЗАГЛУШКА).

Решение 2026-12-07, жёсткое ограничение: с ЭТОГО компьютера реально
подключаться к прокси нельзя («просто с этого компьютера подключаться
к прокси не хочу»). Поэтому инструмент — заглушка: валидирует ip:port
и возвращает ЧЕСТНЫЙ результат ``{"connected": False, "stub": True, …}``
с командами для РУЧНОГО выполнения. Ничего в системе не меняется:
без subprocess, без Set-NetProxy, без netsh.

Реальный код подключения (Windows) — написан, но закомментирован и НЕ
выполняется:

- браузеры и WinINET-приложения (Chrome, Firefox, Edge, большинство
  десктопных приложений):

      powershell -NoProfile -Command "Set-NetProxy -ProxyServer '1.2.3.4:8080'"
      # отключить прокси:
      powershell -NoProfile -Command "Set-NetProxy -Reset"

- консольные программы (curl, wget, python, …):

      netsh winhttp set proxy "proxy-server=1.2.3.4:8080"
      # отключить прокси:
      netsh winhttp reset proxy

Если когда-то включат реальное подключение, достаточно раскомментировать
вызов в ``_connect`` — интерфейс и результат (dict) останутся теми же.

Инструмент НАСПОРЯЖЕННО не зарегистрирован в REGISTRY (без @register):
планировщик LLM не видит его (tool_specs — из registry, core.py) и не
тратит шаги режима 1 на «подключение» каждого прокси. Вызывает его
UI-панель «Активный прокси» (кнопка «Подключить (заглушка)») — человек
видит полную цепочку: агент нашёл и проверил прокси → подключение
(заглушка) показывает команды. НД-2: ошибка валидации — ToolError,
а не краш.
"""
from __future__ import annotations

import ipaddress
from typing import ClassVar

from .base import Tool, ToolError


def connection_commands(ip: str, port: int) -> dict[str, str]:
    """Реальные команды подключения к прокси (Windows) — то, что заглушка
    показывает вместо выполнения. Четыре варианта: два «включить»
    (браузер/WinINET и консоль/winhttp) и два «отключить»."""
    p = f"{ip}:{port}"
    return {
        "browser_wininet": (
            f"powershell -NoProfile -Command "
            f"\"Set-NetProxy -ProxyServer '{p}'\""
        ),
        "console_winhttp": f"netsh winhttp set proxy \"proxy-server={p}\"",
        "reset_browser": "powershell -NoProfile -Command \"Set-NetProxy -Reset\"",
        "reset_console": "netsh winhttp reset proxy",
    }


class ConnectProxyTool(Tool):
    """Подключение к прокси — ЗАГЛУШКА: возвращает команды, не выполняет."""

    name = "connect_proxy"
    description = (
        "Подключает компьютер к прокси (ЗАГЛУШКА: системные настройки НЕ "
        "изменяются — возвращает команды для ручного выполнения: "
        "Set-NetProxy / netsh winhttp и варианты отключения). "
        "Возвращает {connected: False, stub: True, proxy, commands, note}."
    )
    parameters: ClassVar[dict] = {
        "type": "object",
        "properties": {
            "ip": {"type": "string", "description": "IP прокси"},
            "port": {"type": "integer", "description": "Порт прокси"},
        },
        "required": ["ip", "port"],
    }

    def run(self, args: dict) -> dict:
        # Сами валидируем (как core: run(validate(args))): UI вызывает
        # run() напрямую — отсутствующий/неверный параметр = ToolError,
        # а не KeyError/ValueError (НД-2: окно не падает).
        args = self.validate(args)
        ip = str(args["ip"]).strip()
        port = int(args["port"])
        if not ip or not (1 <= port <= 65535):
            raise ToolError(f"connect_proxy: некорректные ip/port: {ip}:{port}")
        try:
            ipaddress.ip_address(ip)
        except ValueError as e:
            raise ToolError(f"connect_proxy: не IP-адрес: {ip}") from e
        return self._connect(ip, port)

    @staticmethod
    def _connect(ip: str, port: int) -> dict:
        """«Подключение». Сейчас — только команды (заглушка, 2026-12-07).

        Реальный код (разкомментировать, если ограничения снимут):

            import subprocess
            cmd = connection_commands(ip, port)["browser_wininet"].split()
            subprocess.run(cmd, check=False, capture_output=True, timeout=30)
            # + console: subprocess.run(["netsh", "winhttp", "set", "proxy",
            #                            f"proxy-server={ip}:{port}"], …)
        """
        return {
            "connected": False,
            "stub": True,
            "proxy": f"{ip}:{port}",
            "commands": connection_commands(ip, port),
            "note": ("заглушка: системные настройки прокси компьютера не "
                     "изменяются (решение 2026-12-07) — для ручного "
                     "подключения выполнить одну из команд"),
        }
