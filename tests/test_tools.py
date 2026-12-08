"""Смоук-тесты инструментов: реестр, валидация схем, парсинг прокси."""
import pytest

from src.tools import REGISTRY
from src.tools.base import ToolError
from src.tools.parse_proxy_list import parse_candidates

EXPECTED = {
    "web_search", "fetch_page", "parse_proxy_list",
    "check_proxy", "extract_structured", "db_query",
}


def test_registry_has_six_tools():
    assert EXPECTED <= set(REGISTRY)


def test_tool_specs_are_valid():
    for name, tool in REGISTRY.items():
        assert tool.description, f"{name}: нет описания"
        assert tool.parameters.get("type") == "object", f"{name}: параметры не object"
        assert tool.spec()["name"] == name


def test_validate_missing_required():
    with pytest.raises(ToolError):
        REGISTRY["web_search"].validate({})


def test_validate_unknown_param():
    with pytest.raises(ToolError):
        REGISTRY["web_search"].validate({"query": "x", "typo": 1})


def test_validate_ok():
    args = REGISTRY["web_search"].validate({"query": "free proxies"})
    assert args["query"] == "free proxies"


def test_db_query_without_db():
    with pytest.raises(ToolError):
        REGISTRY["db_query"].run({"sql": "SELECT 1"})


def test_parse_candidates():
    html = "<a href='http://1.2.3.4:8080'>x</a> 1.2.3.4:8080 10.0.0.1:9050 999.1.1.1:12"
    assert parse_candidates(html) == [("1.2.3.4", 8080), ("10.0.0.1", 9050)]


def test_parse_candidates_empty():
    assert parse_candidates("<p>прокси здесь нет</p>") == []
