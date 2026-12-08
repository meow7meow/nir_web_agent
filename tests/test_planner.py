"""Тесты планировщика: системный промпт, история, finish, невалидный вызов."""
from datetime import datetime, timezone

import pytest

from src.agent.core import Step
from src.agent.llm import LLMToolCallError
from src.agent.planner import FINISH_TOOL, Planner

SPEC_WEB_SEARCH = {
    "name": "web_search",
    "description": "поиск страниц в вебе",
    "parameters": {"type": "object", "properties": {"query": {"type": "string"}},
                   "required": ["query"]},
}


class FakeLLM:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def complete(self, messages, tools=None):
        self.calls.append({"messages": messages, "tools": tools})
        return self.responses.pop(0)


def tc_result(name, arguments, content=None):
    return {
        "content": content,
        "tool_calls": [{"id": "c1", "name": name, "arguments": arguments}],
        "usage": {"prompt_tokens": 100, "completion_tokens": 20},
        "finish_reason": "tool_calls",
    }


def test_plan_returns_tool_call():
    llm = FakeLLM([tc_result("web_search", {"query": "free proxies"})])
    p = Planner(llm, router_prompt="РОУТЕР")
    action, args, _thought = p.plan("найди прокси", [], [], tool_specs=[SPEC_WEB_SEARCH])
    assert action == "web_search"
    assert args == {"query": "free proxies"}
    assert p.last_usage == {"prompt_tokens": 100, "completion_tokens": 20}


def test_plan_system_prompt_has_router_tools_and_finish():
    llm = FakeLLM([tc_result("web_search", {"query": "q"})])
    p = Planner(llm, router_prompt="РОУТЕР-ПРАВИЛА")
    p.plan("цель", [], [], tool_specs=[SPEC_WEB_SEARCH])
    messages = llm.calls[0]["messages"]
    assert messages[0]["role"] == "system"
    assert "РОУТЕР-ПРАВИЛА" in messages[0]["content"]
    assert "web_search" in messages[0]["content"]
    assert "finish" in messages[0]["content"]
    tools = llm.calls[0]["tools"]
    names = [t["function"]["name"] for t in tools]
    assert "web_search" in names
    assert names[-1] == "finish"
    assert tools[-1]["function"]["parameters"] == FINISH_TOOL["parameters"]


def test_plan_goal_and_hints_in_user_message():
    llm = FakeLLM([tc_result("web_search", {"query": "q"})])
    p = Planner(llm, router_prompt="R")
    p.plan("найти 10 прокси", [], ["подсказка: сначала db_query"], tool_specs=[])
    user_msg = llm.calls[0]["messages"][1]["content"]
    assert "найти 10 прокси" in user_msg
    assert "подсказка: сначала db_query" in user_msg


def test_plan_history_renders_steps():
    step = Step(thought="думаю", action="web_search", action_input={"query": "q"},
                observation="3 результата", index=0)
    llm = FakeLLM([tc_result("fetch_page", {"url": "https://x"})])
    p = Planner(llm, router_prompt="R")
    p.plan("цель", [step], [], tool_specs=[])
    msgs = llm.calls[0]["messages"]
    assert any(m.get("role") == "assistant" and m["tool_calls"][0]["function"]["name"] == "web_search"
               for m in msgs)
    tool_msgs = [m for m in msgs if m.get("role") == "tool"]
    assert tool_msgs and tool_msgs[0]["tool_call_id"] == "step_0"
    assert "3 результата" in tool_msgs[0]["content"]


def test_plan_truncates_long_observation():
    step = Step(thought="", action="fetch_page", action_input={"url": "https://x"},
                observation="А" * 10_000, index=0)
    llm = FakeLLM([tc_result("finish", {"answer": {}})])
    p = Planner(llm, router_prompt="R")
    p.plan("цель", [step], [], tool_specs=[])
    tool_msgs = [m for m in llm.calls[0]["messages"] if m.get("role") == "tool"]
    assert len(tool_msgs[0]["content"]) == 2000  # БЗ-1: в промпт — только фрагмент


def test_plan_invalid_json_call_renders_as_user_reminder():
    step = Step(thought="", action="(невалидный вызов)", action_input={},
                observation="невалидный JSON: мок", index=0)
    llm = FakeLLM([tc_result("finish", {"answer": {}})])
    p = Planner(llm, router_prompt="R")
    p.plan("цель", [step], [], tool_specs=[])
    msgs = llm.calls[0]["messages"]
    assert any(m["role"] == "user" and "был отклонён" in m["content"] for m in msgs)
    # невалидный вызов не должен рендериться как assistant tool_call
    assert not any(m.get("role") == "assistant" and m.get("tool_calls") for m in msgs)


def test_plan_no_tool_calls_finishes_with_empty_answer():
    llm = FakeLLM([{
        "content": "всё уже сделано словами",
        "tool_calls": [],
        "usage": {"prompt_tokens": 10, "completion_tokens": 5},
        "finish_reason": "stop",
    }])
    p = Planner(llm, router_prompt="R")
    action, args, _ = p.plan("цель", [], [], tool_specs=[])
    assert action == "finish"
    assert args["answer"] == {}


def test_plan_propagates_invalid_json_error():
    class BadLLM:
        def complete(self, messages, tools=None):
            raise LLMToolCallError("невалидный JSON аргументов")

    p = Planner(BadLLM(), router_prompt="R")
    with pytest.raises(LLMToolCallError):
        p.plan("цель", [], [], tool_specs=[])


def test_final_answer_is_deterministic_partial():
    p = Planner(FakeLLM([]), router_prompt="R")
    steps = [
        Step(thought="", action="web_search", action_input={"query": "q"},
             observation="res", index=0),
        Step(thought="", action="fetch_page", action_input={"url": "u"},
             observation="html...", index=1),
    ]
    out = p.final_answer("найди прокси", steps)
    assert out["partial"] is True
    assert out["goal"] == "найди прокси"
    assert [s["action"] for s in out["completed_steps"]] == ["web_search", "fetch_page"]


def test_system_message_contains_current_date():
    """LLM должна знать сегодняшнюю дату: без неё в запросах плывёт «год из
    обучения» (живые прогоны 2026-11: «proxy list 2024»/«2025»/«2026»)."""
    p = Planner(FakeLLM([]), router_prompt="R")
    before = datetime.now(timezone.utc).date().isoformat()
    msg = p.system_message([SPEC_WEB_SEARCH])
    after = datetime.now(timezone.utc).date().isoformat()
    assert f"Текущая дата: {before}" in msg or f"Текущая дата: {after}" in msg


def test_router_prompt_forbids_year_in_queries():
    """Роутер-промпт (реальный файл) запрещает год в поисковых запросах."""
    p = Planner(FakeLLM([]))
    msg = p.system_message([SPEC_WEB_SEARCH])
    assert "не указывай год в поисковых запросах" in msg
    assert "без указания года" in msg
