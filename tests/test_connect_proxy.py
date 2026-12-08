"""Тесты connect_proxy — заглушки подключения (решение 2026-12-07).

Жёсткое ограничение: с этого компьютера реально подключаться к прокси
нельзя — инструмент возвращает ЧЕСТНЫЙ результат (connected=False,
stub=True) с командами для ручного выполнения. Регрессии:
- в REGISTRY заглушка НЕ попадает (планировщик LLM её не видит —
  prompt агента и поведение режима 1 не меняются);
- ни один системный вызов не выполняется (в тестах — без subprocess:
  результат — только dict).
"""
import pytest

from src.tools import REGISTRY
from src.tools.base import ToolError
from src.tools.connect_proxy import ConnectProxyTool, connection_commands


def test_stub_result_is_honest():
    out = ConnectProxyTool().run({"ip": "1.2.3.4", "port": 8080})
    assert out["connected"] is False  # НЕ врием: подключение не выполнено
    assert out["stub"] is True
    assert out["proxy"] == "1.2.3.4:8080"
    assert "note" in out and "заглушка" in out["note"]
    # команды для ручного выполнения — оба слоя Windows + оба сброса
    assert "Set-NetProxy -ProxyServer '1.2.3.4:8080'" in out["commands"]["browser_wininet"]
    assert "powershell -NoProfile" in out["commands"]["browser_wininet"]
    assert out["commands"]["console_winhttp"] == (
        'netsh winhttp set proxy "proxy-server=1.2.3.4:8080"')
    assert out["commands"]["reset_browser"] == (
        'powershell -NoProfile -Command "Set-NetProxy -Reset"')
    assert out["commands"]["reset_console"] == "netsh winhttp reset proxy"


def test_connection_commands_format():
    c = connection_commands("10.0.0.1", 3128)
    assert "10.0.0.1:3128" in c["browser_wininet"]
    assert "proxy-server=10.0.0.1:3128" in c["console_winhttp"]


def test_invalid_args_are_tool_errors():
    tool = ConnectProxyTool()
    with pytest.raises(ToolError, match="некорректные ip/port"):
        tool.run({"ip": "1.2.3.4", "port": 0})
    with pytest.raises(ToolError, match="некорректные ip/port"):
        tool.run({"ip": "1.2.3.4", "port": 70000})
    with pytest.raises(ToolError, match="не IP-адрес"):
        tool.run({"ip": "not-an-ip", "port": 8080})
    with pytest.raises(ToolError, match="не IP-адрес"):
        tool.run({"ip": "999.999.999.999", "port": 8080})


def test_missing_required_param():
    with pytest.raises(ToolError, match="нет обязательного параметра"):
        ConnectProxyTool().run({"ip": "1.2.3.4"})


def test_not_registered_in_agent_registry():
    """Регрессия: LLM-планировщик строит tool_specs из REGISTRY (core.py) —
    заглушка в prompt не попадает, шаги режима 1 не тратятся на
    «подключение». Вызывает панель «Активный прокси» в UI."""
    assert "connect_proxy" not in REGISTRY


def test_spec_shape():
    spec = ConnectProxyTool().spec()
    assert spec["name"] == "connect_proxy"
    assert "ЗАГЛУШКА" in spec["description"]
    assert spec["parameters"]["required"] == ["ip", "port"]
