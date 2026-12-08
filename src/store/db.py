"""Хранилище SQLite (ФТ-5.1).

Таблицы:
- proxies            — пул прокси (запись по схеме src/schemas/proxy.py);
- cards              — карточки представительств (JSON, схема
                       src/schemas/card.py, ТЗ п.4.5);
- page_cache         — TTL-кэш скачанных страниц (ФТ-5.2);
- catalog            — каталог загранпредставительств mid.ru: запись на офис
                       (сайт, адрес, e-mail, телефоны) — источник для
                       catalog_search (режим 2, ФТ-3.2);
- selector_templates — семантическая память: селекторы по доменам (ФТ-4.3);
- failures           — журнал неудач по доменам (self-healing, ФТ-4.4);
- episodes           — эпизодическая память: журнал запусков (что искали,
                       что нашли, какие стратегии удались, ФТ-4.2);
- traces             — 100% трейс шагов агента (ФТ-1.3);
- judgments          — полевые вердикты LLM-as-judge (оценка качества, ТЗ п.4);
- night_runs         — журнал ночных циклов: что проверено, что обновлено,
                       что вычищено (ФТ-2.6, Этап 4);
- runs               — журнал прогонов агента: статус, время, токены,
                       стоимость (метрики ТЗ 4.6 «сквозные»).
"""
from __future__ import annotations

import sqlite3

SCHEMA = """
CREATE TABLE IF NOT EXISTS proxies (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ip TEXT NOT NULL,
    port INTEGER NOT NULL,
    protocol TEXT DEFAULT 'http',
    country TEXT DEFAULT '',
    anonymous INTEGER DEFAULT 0,
    latency_ms INTEGER,
    source_url TEXT DEFAULT '',
    checked_at TEXT DEFAULT '',
    fail_count INTEGER DEFAULT 0,
    rating REAL DEFAULT 0.0,
    fail_reason TEXT,  -- диагностика: стадия неудачи (WHY #20); NULL — до первой проверки
    UNIQUE (ip, port)
);
CREATE TABLE IF NOT EXISTS cards (
    run_id TEXT NOT NULL,
    name TEXT NOT NULL,
    card_json TEXT NOT NULL,
    collected_at TEXT NOT NULL,
    PRIMARY KEY (run_id, name)
);
CREATE TABLE IF NOT EXISTS page_cache (
    url TEXT PRIMARY KEY,
    fetched_at TEXT NOT NULL,
    ttl_s INTEGER NOT NULL,
    html TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS catalog (
    url TEXT NOT NULL,
    name TEXT NOT NULL,
    country TEXT DEFAULT '',
    address TEXT DEFAULT '',
    email TEXT DEFAULT '',
    phones TEXT DEFAULT '',
    checked_at TEXT DEFAULT '',
    -- откуда запись: 'mid.ru' (каталог) / 'web_search' (офис не в каталоге,
    -- найден объездом через поиск, 2026-12-07)
    source TEXT DEFAULT 'mid.ru',
    -- идентичность офиса — (name, country, url): «Консульский отдел
    -- Посольства России» существует в ~40 странах без собственного сайта
    -- (url='') — UNIQUE(url, name) это ломал (поймано живым прогоном 2026-11-20)
    UNIQUE (name, country, url)
);
CREATE TABLE IF NOT EXISTS selector_templates (
    domain TEXT NOT NULL,
    field TEXT NOT NULL,
    selector TEXT NOT NULL,
    created_at TEXT NOT NULL,
    hits INTEGER DEFAULT 0,
    misses INTEGER DEFAULT 0,
    PRIMARY KEY (domain, field)
);
CREATE TABLE IF NOT EXISTS failures (
    domain TEXT NOT NULL,
    kind TEXT NOT NULL,
    at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS episodes (
    run_id TEXT NOT NULL,
    domain TEXT NOT NULL,
    field TEXT NOT NULL,
    level TEXT NOT NULL,   -- l1_selector / l2_heuristic / l3_llm; '' — не найдено
    found INTEGER NOT NULL,
    at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_episodes_domain ON episodes (domain, at);
CREATE TABLE IF NOT EXISTS traces (
    run_id TEXT NOT NULL,
    step INTEGER NOT NULL,
    thought TEXT,
    action TEXT,
    action_input TEXT,
    observation TEXT,
    ts TEXT
);
CREATE TABLE IF NOT EXISTS judgments (
    run_id TEXT NOT NULL,
    field TEXT NOT NULL,
    value TEXT NOT NULL,
    verdict TEXT NOT NULL,  -- supported/partial/unsupported/error/no_source
    evidence TEXT DEFAULT '',
    confidence REAL,
    model TEXT DEFAULT '',
    judged_at TEXT NOT NULL,
    PRIMARY KEY (run_id, field)
);
CREATE TABLE IF NOT EXISTS night_runs (
    run_id TEXT PRIMARY KEY,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    offline INTEGER NOT NULL DEFAULT 0,  -- 1 — офлайн (кэш, без сети)
    proxies_checked INTEGER DEFAULT 0,
    proxies_alive INTEGER DEFAULT 0,
    proxies_added INTEGER DEFAULT 0,
    proxies_removed INTEGER DEFAULT 0,
    cards_checked INTEGER DEFAULT 0,
    cards_changed INTEGER DEFAULT 0,
    details TEXT DEFAULT ''  -- JSON: по карточкам (что сменилось) и ошибки
);
CREATE TABLE IF NOT EXISTS runs (
    run_id TEXT PRIMARY KEY,
    goal TEXT NOT NULL,
    status TEXT NOT NULL,  -- finished / budget_exhausted / llm_error
    steps INTEGER NOT NULL DEFAULT 0,
    error_steps INTEGER NOT NULL DEFAULT 0,
    started_at TEXT NOT NULL,
    finished_at TEXT NOT NULL,
    duration_s REAL NOT NULL DEFAULT 0,
    tokens INTEGER NOT NULL DEFAULT 0,
    cost_usd REAL NOT NULL DEFAULT 0
);
"""


# Миграции существующей БД со старой схемой: идемпотентно, применяются
# в init(). Имена — константы модуля (не пользовательский ввод).
# 2026-11-26: fail_reason — диагностика неудач пула прокси (WHY #20).
# 2026-12-07: catalog.source — откуда запись (mid.ru / web_search, объезд
#             через поиск в режиме 2).
_MIGRATIONS = (
    ("proxies", "fail_reason", "TEXT"),
    ("catalog", "source", "TEXT DEFAULT 'mid.ru'"),
)


class Database:
    """Тонкая обёртка над SQLite; read-доступ агента — только SELECT (БЗ-3)."""

    def __init__(self, path: str = "data/nir.db") -> None:
        self.path = path

    def connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path)
        conn.row_factory = sqlite3.Row
        return conn

    def init(self) -> None:
        """Создать таблицы (идемпотентно) и перенести старую схему
        (ALTER TABLE, идемпотентно — по PRAGMA table_info)."""
        with self.connect() as conn:
            conn.executescript(SCHEMA)
            for table, column, spec in _MIGRATIONS:
                cols = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
                if column not in cols:
                    conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {spec}")

    def read(self, sql: str, params: tuple = ()) -> list[dict]:
        """Read-only запрос (ФТ-5.1, БЗ-3): всё, что не SELECT, отклоняется."""
        first = sql.strip().lstrip("(").split(None, 1)[0].upper()
        if first != "SELECT":
            raise PermissionError("db: разрешён только SELECT (БЗ-3, ФТ-5.1)")
        with self.connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [dict(row) for row in rows]

    def write(self, sql: str, params: tuple = ()) -> None:
        """Запись — только кодом самого модуля (инструменты, кроме db_query),
        а не агентом (БЗ-3)."""
        with self.connect() as conn:
            conn.execute(sql, params)
