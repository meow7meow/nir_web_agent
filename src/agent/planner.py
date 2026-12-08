"""Планировщик: выбирает следующее действие ReAct-цикла (ФТ-1.1, ФТ-1.5).

План строится итеративно, а не «одной выкладкой»: по цели, выполненным
шагам и подсказкам памяти LLM выбирает инструмент и его аргументы
(только JSON-вызовы, ФТ-1.2). Завершение прогона — специальный tool ``finish``
(его нет в реестре инструментов: это управляющий вызов цикла).
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

PROMPTS_DIR = Path(__file__).resolve().parents[2] / "prompts"

# Управляющий вызов завершения цикла (ФТ-1.4: частичный результат при исчерпании
# бюджета формируется детерминированно, здесь — только «нормальный» финал).
FINISH_TOOL = {
    "name": "finish",
    "description": (
        "Завершить прогон: отправить итоговый результат "
        "(таблица прокси / карточка представительства) и краткую сводку."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "answer": {"type": "object", "description": "Итоговый результат (JSON)"},
            "summary": {"type": "string", "description": "Краткая сводка для пользователя"},
        },
        "required": ["answer"],
    },
}

# Наблюдение в истории промпта ограничиваем (БЗ-1: веб-контент — недоверенный
# и громоздкий; LLM нужен смысл, а не весь HTML).
MAX_OBSERVATION_CHARS = 2000


class Planner:
    def __init__(self, llm, router_prompt: str | None = None) -> None:
        self.llm = llm
        if router_prompt is None:
            router_prompt = (PROMPTS_DIR / "router.md").read_text(encoding="utf-8")
        self.router_prompt = router_prompt
        # usage последнего plan() — для учёта токенов/стоимости в AgentCore (ФТ-1.4)
        self.last_usage: dict = {}

    def system_message(self, tool_specs: list[dict]) -> str:
        """Системный промпт: инструкции-роутер + каталог инструментов (ФТ-1.5).

        Первая строка — текущая дата (UTC): без неё LLM не знает, какой сейчас
        год, и в поисковых запросах подставляет «год из обучения»
        (живые прогоны 2026-11: «proxy list 2024»/«2025»/«2026» вперемешку).
        """
        specs = "\n\n".join(
            f"- {s['name']}: {s['description']}\n"
            f"  Аргументы (JSON-схема): {json.dumps(s['parameters'], ensure_ascii=False)}"
            for s in tool_specs
        )
        return (
            f"Текущая дата: {datetime.now(timezone.utc).date().isoformat()}.\n\n"
            f"{self.router_prompt}\n\n"
            "## Доступные инструменты\n"
            f"{specs}\n\n"
            "Для завершения прогона вызови инструмент `finish` с итоговым "
            "результатом в аргументе `answer` (JSON)."
        )

    def _openai_tools(self, tool_specs: list[dict]) -> list[dict]:
        """Спецификации в формате OpenAI tools + управляющий finish."""
        return [
            {"type": "function", "function": s} for s in tool_specs
        ] + [{"type": "function", "function": FINISH_TOOL}]

    def _history(self, steps: list) -> list[dict]:
        """История шагов → сообщения (assistant tool_call + tool-наблюдение)."""
        messages: list[dict] = []
        for step in steps:
            if step.action == "(невалидный вызов)":
                messages.append({
                    "role": "user",
                    "content": (
                        f"Твой предыдущий вызов инструмента был отклонён: "
                        f"{step.observation[:MAX_OBSERVATION_CHARS]}. "
                        "Вызови инструмент снова с корректным JSON."
                    ),
                })
                continue
            messages.append({
                "role": "assistant",
                "content": step.thought or None,
                "tool_calls": [{
                    "id": f"step_{step.index}",
                    "type": "function",
                    "function": {
                        "name": step.action,
                        "arguments": json.dumps(step.action_input, ensure_ascii=False),
                    },
                }],
            })
            messages.append({
                "role": "tool",
                "tool_call_id": f"step_{step.index}",
                "content": step.observation[:MAX_OBSERVATION_CHARS],
            })
        return messages

    def plan(self, goal: str, steps: list, memory_hints: list[str],
             tool_specs: list[dict] | None = None) -> tuple[str, dict, str]:
        """Следующий шаг цикла: ``(tool_name, args, thought)``.

        :returns: имя инструмента (или ``"finish"``), аргументы-JSON по схеме
            (ФТ-1.2) и рассуждение LLM (content, может быть пустым).
        :raises LLMToolCallError: LLM вернула невалидный JSON аргументов —
            агент обрабатывает это как повод повторить вызов.
        """
        tool_specs = tool_specs or []
        hints = "\n".join(f"- {h}" for h in memory_hints) or "подсказок нет"
        messages = [
            {"role": "system", "content": self.system_message(tool_specs)},
            {"role": "user", "content": f"Цель: {goal}\n\nПодсказки памяти:\n{hints}"},
        ] + self._history(steps)
        result = self.llm.complete(messages, tools=self._openai_tools(tool_specs))
        self.last_usage = result.get("usage") or {}
        if result["tool_calls"]:
            tc = result["tool_calls"][0]
            return tc["name"], tc["arguments"], result["content"] or ""
        # LLM не вызвала инструмент, а «ответила словами»: просим её оформить
        # ответ как finish (следующий plan() получит эту ремарку в истории).
        return (
            "finish",
            {"answer": {}, "summary": result["content"] or "LLM не вызвала инструментов"},
            "LLM не вызвала инструментов — завершаю",
        )

    def final_answer(self, goal: str, steps: list) -> dict:
        """Детерминированный частичный результат при исчерпании бюджета (ФТ-1.4):
        сводка по выполненным шагам — без домысливания LLM."""
        return {
            "partial": True,
            "note": "бюджет прогона исчерпан — частичный результат (ФТ-1.4)",
            "goal": goal,
            "completed_steps": [
                {
                    "step": s.index,
                    "action": s.action,
                    "args": s.action_input,
                    "observation": s.observation[:500],
                }
                for s in steps
            ],
        }
