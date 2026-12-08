"""Базовый класс инструментов: JSON-схема, валидация, реестр
(ФТ-1.2, MCP-совместимость).

Каждый инструмент декларирует:
- name / description — то, что уходит в промпт LLM;
- parameters — JSON-схема аргументов (подмножество: type + required);
- validate() — проверка аргументов до run() (ловит опечатки LLM);
- run() — выполнение (детерминированный код; веб-контент — недоверенный
  ввод, БЗ-1).
"""
from __future__ import annotations

from typing import ClassVar

REGISTRY: dict[str, Tool] = {}


class ToolError(RuntimeError):
    """Ошибка инструмента: агенту возвращается как наблюдение, не убивает прогон."""


def register(cls: type[Tool]) -> type[Tool]:
    """Зарегистрировать инструмент (вызывается декоратором при импорте модуля).

    В REGISTRY попадает экземпляр класса; сам класс возвращается неизменным.
    """
    if not cls.name:
        raise ValueError(f"инструмент {cls!r} без имени")
    REGISTRY[cls.name] = cls()
    return cls


def _type_ok(value, expected: str) -> bool:
    if expected == "string":
        return isinstance(value, str)
    if expected == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if expected == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if expected == "boolean":
        return isinstance(value, bool)
    if expected == "array":
        return isinstance(value, list)
    if expected == "object":
        return isinstance(value, dict)
    return True  # неизвестный тип — не валидируем


class Tool:
    """Интерфейс инструмента модуля."""

    name: str = ""
    description: str = ""
    parameters: ClassVar[dict] = {"type": "object", "properties": {}, "required": []}

    def validate(self, args: dict) -> dict:
        """Проверить аргументы по схеме; вернуть их либо бросить ToolError."""
        if not isinstance(args, dict):
            raise ToolError(f"{self.name}: аргументы должны быть объектом, получено {type(args).__name__}")
        props = self.parameters.get("properties", {})
        for key in self.parameters.get("required", []):
            if key not in args:
                raise ToolError(f"{self.name}: нет обязательного параметра: {key}")
        for key, value in args.items():
            spec = props.get(key)
            if spec is None:
                raise ToolError(f"{self.name}: неизвестный параметр: {key}")
            expected = spec.get("type")
            if expected and not _type_ok(value, expected):
                raise ToolError(f"{self.name}: параметр {key} должен быть {expected}")
        return args

    def run(self, args: dict):
        """Выполнить инструмент. Базовая реализация — заглушка."""
        raise NotImplementedError(f"инструмент {self.name} не реализован")

    def spec(self) -> dict:
        """Спецификация для LLM (OpenAI-compatible tools / MCP)."""
        return {
            "name": self.name,
            "description": self.description,
            "parameters": self.parameters,
        }
