"""Смоук-тесты ядра: бюджеты, память (working), ReAct-цикл на мок-LLM."""
from typing import ClassVar

import pytest

from src.agent.budgets import BudgetExceeded, Budgets
from src.agent.core import AgentCore, Step
from src.agent.llm import LLMError, LLMToolCallError
from src.agent.memory import Memory
from src.agent.planner import Planner
from src.store.db import Database


# -- моки --------------------------------------------------------------------
class FakeLLM:
    """Мок LLM: выдаёт выстроенные в очередь ответы complete()."""

    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def complete(self, messages, tools=None):
        self.calls.append({"messages": messages, "tools": tools})
        return self.responses.pop(0)


def tc_response(name, arguments, content=None, usage=(100, 20)):
    return {
        "content": content,
        "tool_calls": [{"id": "c", "name": name, "arguments": arguments}],
        "usage": {"prompt_tokens": usage[0], "completion_tokens": usage[1]},
        "finish_reason": "tool_calls",
    }


class FlakyLLM:
    """Мок LLM: первые n вызовов бросает LLMToolCallError, дальше — очередь."""

    def __init__(self, responses, fail_times=1):
        self.responses = FakeLLM(responses)
        self.fail_times = fail_times

    def complete(self, messages, tools=None):
        if self.fail_times:
            self.fail_times -= 1
            raise LLMToolCallError("невалидный JSON аргументов: мок")
        return self.responses.complete(messages, tools)


class EchoTool:
    name = "echo"
    description = "эхо-инструмент"
    parameters: ClassVar[dict] = {
        "type": "object", "properties": {"x": {"type": "string"}}, "required": []
    }

    def spec(self):
        return {"name": self.name, "description": self.description, "parameters": self.parameters}

    def validate(self, args):
        return args

    def run(self, args):
        return {"echo": args.get("x")}


class BoomTool:
    name = "boom"
    description = "всегда падает"
    parameters: ClassVar[dict] = {"type": "object", "properties": {}, "required": []}

    def spec(self):
        return {"name": self.name, "description": self.description, "parameters": self.parameters}

    def validate(self, args):
        return args

    def run(self, args):
        raise RuntimeError("внутренний сбой мока")


def make_core(tmp_path, responses, budgets, registry, llm=None):
    db = Database(str(tmp_path / "t.db"))
    db.init()
    llm = llm or FakeLLM(responses)
    planner = Planner(llm, router_prompt="тестовый роутер")
    core = AgentCore(llm=llm, planner=planner, memory=Memory(db),
                     budgets=budgets, registry=registry)
    return core, llm, db


# -- бюджеты -----------------------------------------------------------------
def test_budgets_steps_limit():
    b = Budgets(max_steps=3)
    for _ in range(3):
        b.consume(steps=1)
    with pytest.raises(BudgetExceeded):
        b.consume(steps=1)


def test_budgets_cost_limit():
    b = Budgets(max_steps=25, max_cost_usd=0.5)
    with pytest.raises(BudgetExceeded):
        b.consume(cost_usd=0.6)


def test_budgets_snapshot():
    b = Budgets(max_steps=25)
    b.consume(steps=2, tokens=100, cost_usd=0.01)
    snap = b.snapshot()
    assert snap == {"steps": 2, "tokens": 100, "cost_usd": 0.01}
    assert b.steps_left == 23


# -- ReAct-цикл ---------------------------------------------------------------
def test_run_finishes_and_traces_every_step(tmp_path):
    """ФТ-1.3: каждый шаг (включая finish) — в traces; ответ — из finish."""
    responses = [
        tc_response("echo", {"x": "hi"}),
        tc_response("finish", {"answer": {"ok": True}, "summary": "готово"}),
    ]
    core, _llm, db = make_core(
        tmp_path, responses, Budgets(max_steps=5), {"echo": EchoTool()}
    )
    out = core.run("эхо-тест")
    assert out["status"] == "finished"
    assert out["answer"] == {"ok": True}
    assert out["budgets"]["steps"] == 2
    rows = db.read(
        "SELECT action, action_input, observation FROM traces WHERE run_id = ? "
        "ORDER BY step",
        (out["run_id"],),
    )
    assert [r["action"] for r in rows] == ["echo", "finish"]
    assert '"x": "hi"' in rows[0]["action_input"]  # аргументы в трейсе (ФТ-1.3)
    assert rows[0]["observation"].startswith('{"echo"')


def test_run_budget_exhausted_partial_result(tmp_path):
    """ФТ-1.4: исчерпание бюджета — нормальный останов с частичным результатом."""
    responses = [tc_response("echo", {"x": str(i)}) for i in range(5)]
    core, _llm, _db = make_core(
        tmp_path, responses, Budgets(max_steps=2), {"echo": EchoTool()}
    )
    out = core.run("никогда не кончится")
    assert out["status"] == "budget_exhausted"
    assert out["answer"]["partial"] is True
    assert len(out["answer"]["completed_steps"]) == 2
    assert out["budgets"]["steps"] == 2


def test_tool_error_is_observation(tmp_path):
    """НД-2: ошибка инструмента — наблюдение, цикл продолжается."""
    responses = [
        tc_response("boom", {}),
        tc_response("echo", {"x": "восстановление"}),
        tc_response("finish", {"answer": {"ok": True}}),
    ]
    core, _llm, db = make_core(
        tmp_path, responses, Budgets(max_steps=5),
        {"boom": BoomTool(), "echo": EchoTool()},
    )
    out = core.run("падение и восстановление")
    assert out["status"] == "finished"
    rows = db.read(
        "SELECT action, observation FROM traces WHERE run_id = ? ORDER BY step",
        (out["run_id"],),
    )
    assert rows[0]["action"] == "boom"
    assert "ошибка" in rows[0]["observation"] and "RuntimeError" in rows[0]["observation"]
    assert rows[1]["action"] == "echo"


def test_unknown_tool_is_observation(tmp_path):
    """LLM выдумала инструмент: наблюдение-ошибка, а не краш цикла."""
    responses = [
        tc_response("нет_такого", {}),
        tc_response("finish", {"answer": {"ok": 1}}),
    ]
    core, _llm, db = make_core(tmp_path, responses, Budgets(max_steps=3), {})
    out = core.run("халлюцинация")
    assert out["status"] == "finished"
    rows = db.read(
        "SELECT action, observation FROM traces WHERE run_id = ? ORDER BY step",
        (out["run_id"],),
    )
    assert rows[0]["action"] == "нет_такого"
    assert "неизвестный инструмент" in rows[0]["observation"]


def test_invalid_llm_call_retried(tmp_path):
    """ФТ-1.2/НД-2: невалидный вызов LLM — шаг-наблюдение, LLM пробует снова."""
    responses = [tc_response("finish", {"answer": {"ok": True}})]
    core, _llm, db = make_core(
        tmp_path, responses, Budgets(max_steps=3), {}, llm=FlakyLLM(responses, fail_times=1)
    )
    out = core.run("невалидный вызов")
    assert out["status"] == "finished"
    rows = db.read(
        "SELECT action, observation FROM traces WHERE run_id = ? ORDER BY step",
        (out["run_id"],),
    )
    assert rows[0]["action"] == "(невалидный вызов)"
    assert "невалидный JSON" in rows[0]["observation"]
    assert rows[1]["action"] == "finish"


def test_llm_error_stops_with_diagnostics(tmp_path):
    """LLM API недоступен: частичный результат + диагностика, не исключение."""
    class DownLLM:
        def complete(self, messages, tools=None):
            raise LLMError("LLM API: HTTP 503")

    db = Database(str(tmp_path / "t.db"))
    db.init()
    core = AgentCore(llm=DownLLM(), planner=Planner(DownLLM(), router_prompt="R"),
                     memory=Memory(db), budgets=Budgets(max_steps=5), registry={})
    out = core.run("нет сети")
    assert out["status"] == "llm_error"
    assert out["answer"]["partial"] is True
    assert "503" in out["answer"]["error"]


def test_no_tool_calls_means_finish(tmp_path):
    """LLM «ответила словами» без tool_call — цикл корректно завершается."""
    responses = [{
        "content": "все уже сделано",
        "tool_calls": [],
        "usage": {"prompt_tokens": 10, "completion_tokens": 5},
        "finish_reason": "stop",
    }]
    core, _llm, _db = make_core(tmp_path, responses, Budgets(max_steps=3), {})
    out = core.run("молчание")
    assert out["status"] == "finished"
    assert out["answer"] == {}
    assert out["steps"] == 1


# -- память --------------------------------------------------------------------
def test_memory_working():
    m = Memory(db=None)
    m.note_step(Step(thought="t", action="web_search", action_input={"query": "q"}))
    assert len(m.scratchpad()) == 1
    assert m.hints() == []  # Этап 3: эпизодическая память
