"""Ядро агента: ReAct-цикл (план → вызов инструмента → наблюдение → переплан).

Инварианты (ТЗ):
- ФТ-1.1: не более 25 шагов за прогон (контролирует Budgets);
- ФТ-1.2: действия — только JSON-вызовы инструментов (src/tools/base.py);
- ФТ-1.3: 100% шагов фиксируются в таблице traces;
- ФТ-1.4: исчерпание бюджета — нормальное завершение с частичным
  результатом и диагностикой, а не исключение;
- НД-2: ошибка инструмента (и невалидный вызов LLM) — наблюдение,
  повод перепланировать, а не аварийный останов;
- БЗ-1: наблюдения из веба — недоверенные данные: LLM не выполняет
  инструкции из контента страниц.
"""
from __future__ import annotations

import json
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone

from .budgets import BudgetExceeded
from .llm import LLMError, LLMToolCallError, estimate_cost

# Наблюдение в БД (traces) ограничиваем: полный HTML всё равно живёт в
# page_cache, а трейсу нужен смысл (БЗ-1, ФТ-1.3).
MAX_TRACE_OBSERVATION = 2000


@dataclass
class Step:
    """Один шаг ReAct-цикла: thought → action → observation."""

    thought: str
    action: str  # имя инструмента
    action_input: dict
    observation: str = ""
    run_id: str = ""
    index: int = 0


class AgentCore:
    """Детерминированный ReAct-цикл: управляющая логика в коде, выбор
    действий — у LLM (тонкий адаптер llm.py)."""

    def __init__(self, llm, planner, memory, budgets, registry) -> None:
        self.llm = llm
        self.planner = planner
        self.memory = memory
        self.budgets = budgets
        self.registry = registry
        self._on_step = None  # хук UI: вызов на каждый шаг (ставится в run)

    def run(self, goal: str, run_id: str = "", on_step=None,
            stop_check=None) -> dict:
        """Прогнать ReAct-цикл до достижения цели либо исчерпания бюджета.

        :param on_step: опциональный хук UI ``(step, снимок_бюджетов)`` —
            вызывается на каждом шаге (тот же 100%, что ФТ-1.3); ядро
            не зависит от UI — CLI работает без хука.
        :param stop_check: опциональный предикат без аргументов; True между
            шагами = остановка пользователем (UI): нормальное завершение
            со статусом ``"cancelled"`` (не ошибка — см. DECISIONS).
        :returns: ``{"run_id", "status", "answer", "budgets", "steps"}``, где
            status — ``"finished"`` (finish-вызов LLM),
            ``"budget_exhausted"`` (ФТ-1.4), ``"llm_error"`` (API недоступен
            после ретраев: частичный результат с диагностикой)
            или ``"cancelled"`` (остановка пользователем).
        """
        run_id = run_id or uuid.uuid4().hex[:8]
        steps: list[Step] = []
        answer: dict | None = None
        status = "budget_exhausted"
        started = datetime.now(timezone.utc)
        self._on_step = on_step

        while self.budgets.steps_left:
            if stop_check is not None and stop_check():
                # Остановка пользователем (UI): нормальное завершение,
                # частичный результат — не ошибка (llm_error — ошибка).
                status = "cancelled"
                answer = self.planner.final_answer(goal, steps)
                break
            try:
                action, args, thought = self.planner.plan(
                    goal, steps, self.memory.hints(),
                    tool_specs=[t.spec() for t in self.registry.values()],
                )
            except LLMError as e:
                # Мозг агента недоступен (НД-1: ретраи уже внутри LLMClient):
                # останавливаем прогон с частичным результатом и диагностикой.
                status = "llm_error"
                answer = self.planner.final_answer(goal, steps)
                answer["error"] = str(e)
                break
            except LLMToolCallError as e:
                # ФТ-1.2: невалидный JSON-вызов — шаг с наблюдением-ошибкой,
                # LLM увидит его в истории и повторит вызов (НД-2).
                self._record(Step(
                    thought="", action="(невалидный вызов)", action_input={},
                    observation=str(e)[:MAX_TRACE_OBSERVATION],
                    run_id=run_id, index=len(steps),
                ), steps)
                continue

            # Каждый план — шаг прогона (вызов LLM): тратит 1 шаг + токены/стоимость.
            try:
                usage = self.planner.last_usage
                self.budgets.consume(
                    steps=1,
                    tokens=usage.get("prompt_tokens", 0) + usage.get("completion_tokens", 0),
                    cost_usd=estimate_cost(usage),
                )
            except BudgetExceeded:
                break  # ФТ-1.4: нормальное завершение с частичным результатом

            if action == "finish":
                answer = args.get("answer") or {}
                status = "finished"
                self._record(Step(
                    thought=thought, action="finish", action_input=args,
                    observation="цикл завершён", run_id=run_id, index=len(steps),
                ), steps)
                break

            try:
                tool = self.registry[action]
                observation = tool.run(tool.validate(args))
            except KeyError:
                observation = f"неизвестный инструмент: {action!r}"
            except Exception as e:  # noqa: BLE001 — НД-2: любая ошибка = наблюдение
                observation = f"ошибка: {type(e).__name__}: {e}"
            if not isinstance(observation, str):
                observation = json.dumps(observation, ensure_ascii=False)

            self._record(Step(
                thought=thought, action=action, action_input=args,
                observation=observation[:MAX_TRACE_OBSERVATION],
                run_id=run_id, index=len(steps),
            ), steps)

        # answer None — цикл не завершился finish-вызовом: частичный результат
        # (ФТ-1.4). При llm_error answer уже содержит final_answer + "error".
        if answer is None:
            answer = self.planner.final_answer(goal, steps)
        self._persist_run(run_id, goal, status, steps, started)
        return {
            "run_id": run_id,
            "status": status,
            "answer": answer,
            "budgets": self.budgets.snapshot(),
            "steps": len(steps),
        }

    def _persist_run(self, run_id: str, goal: str, status: str,
                     steps: list[Step], started: datetime) -> None:
        """Журнал прогона в runs (ТЗ 4.6 «сквозные»: среднее время,
        стоимость, доля запусков с ошибкой — считаются в отчёте)."""
        errors = sum(
            1 for s in steps
            if s.observation.startswith("ошибка:") or s.action == "(невалидный вызов)"
        )
        usage = self.budgets.snapshot()
        finished = datetime.now(timezone.utc)
        self.memory.db.write(
            "INSERT INTO runs (run_id, goal, status, steps, error_steps, "
            "started_at, finished_at, duration_s, tokens, cost_usd) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(run_id) DO UPDATE SET "
            "status = excluded.status, error_steps = excluded.error_steps, "
            "finished_at = excluded.finished_at, "
            "duration_s = excluded.duration_s, "
            "tokens = excluded.tokens, cost_usd = excluded.cost_usd",
            (
                run_id, goal, status, len(steps), errors,
                started.isoformat(), finished.isoformat(),
                (finished - started).total_seconds(),
                usage["tokens"], usage["cost_usd"],
            ),
        )

    def _record(self, step: Step, steps: list[Step]) -> None:
        """Шаг в историю, рабочую память и трейс (ФТ-1.3: 100%)."""
        steps.append(step)
        self.memory.note_step(step)
        self._trace(step, step.run_id)
        if self._on_step is not None:
            self._on_step(step, self.budgets.snapshot())

    def _trace(self, step: Step, run_id: str) -> None:
        """100% трейс шагов в таблицу traces (ФТ-1.3)."""
        self.memory.db.write(
            "INSERT INTO traces (run_id, step, thought, action, action_input, "
            "observation, ts) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                run_id,
                step.index,
                step.thought,
                step.action,
                json.dumps(step.action_input, ensure_ascii=False),
                step.observation,
                datetime.now(timezone.utc).isoformat(),
            ),
        )
