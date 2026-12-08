"""Инструмент db_query: read-only запросы к SQLite (ФТ-5.1, БЗ-3).

Агенту доступен только SELECT; запись — исключительно кодом модуля
(Database.write). Нарушение (DROP/INSERT/…) отклоняется в Database.read.
"""
from __future__ import annotations

from typing import ClassVar

from .base import Tool, ToolError, register

_db = None  # связывается в src.main при старте


def set_database(db) -> None:
    """Связать БД с инструментом (вызывается в src.main)."""
    global _db
    _db = db


@register
class DbQueryTool(Tool):
    name = "db_query"
    description = (
        "Выполняет read-only SELECT-запрос к БД модуля "
        "(proxies, cards, page_cache, ...). Возвращает список строк (dict)."
    )
    parameters: ClassVar[dict] = {
        "type": "object",
        "properties": {
            "sql": {"type": "string", "description": "SELECT-запрос"},
            "params": {"type": "array", "description": "Параметры запроса"},
        },
        "required": ["sql"],
    }

    def run(self, args: dict) -> list[dict]:
        if _db is None:
            raise ToolError("db_query: БД не инициализирована (запущите src.main)")
        return _db.read(args["sql"], tuple(args.get("params") or ()))
