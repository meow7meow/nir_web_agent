"""Бюджеты прогона (ФТ-1.4, НФ-1..5): шаги, токены, стоимость.

Исчерпание бюджета — нормальное завершение прогона, а не ошибка: агент
возвращает частичный результат с отчётом. Значения по умолчанию — из
config.yaml (max_steps=25, max_cost_usd=0.5).
"""
from __future__ import annotations


class BudgetExceeded(RuntimeError):
    """Бюджет исчерпан: kind — 'steps' | 'tokens' | 'cost'."""

    def __init__(self, kind: str, used: float, limit: float) -> None:
        super().__init__(f"бюджет исчерпан: {kind}: {used} > {limit}")
        self.kind = kind
        self.used = used
        self.limit = limit


class Budgets:
    """Счётчики ресурсов прогона."""

    def __init__(self, max_steps: int, max_tokens: int = 0, max_cost_usd: float = 0.0) -> None:
        self.max_steps = max_steps
        self.max_tokens = max_tokens  # 0 — без лимита
        self.max_cost_usd = max_cost_usd  # 0 — без лимита
        self.steps = 0
        self.tokens = 0
        self.cost_usd = 0.0

    def consume(self, steps: int = 0, tokens: int = 0, cost_usd: float = 0.0) -> None:
        """Начислить расход; при превышении любого бюджета — BudgetExceeded."""
        self.steps += steps
        self.tokens += tokens
        self.cost_usd += cost_usd
        if self.steps > self.max_steps:
            raise BudgetExceeded("steps", self.steps, self.max_steps)
        if self.max_tokens and self.tokens > self.max_tokens:
            raise BudgetExceeded("tokens", self.tokens, self.max_tokens)
        if self.max_cost_usd and self.cost_usd > self.max_cost_usd:
            raise BudgetExceeded("cost", self.cost_usd, self.max_cost_usd)

    @property
    def steps_left(self) -> int:
        return max(0, self.max_steps - self.steps)

    def snapshot(self) -> dict:
        """Фрагмент отчёта для PROGRESS.md / traces."""
        return {
            "steps": self.steps,
            "tokens": self.tokens,
            "cost_usd": round(self.cost_usd, 4),
        }
