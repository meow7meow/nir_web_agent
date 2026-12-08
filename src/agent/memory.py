"""Память агента (ФТ-4.1..4.4).

- working  — текущий план и история шагов (в памяти, не персистится);
- episodic — журнал запусков (таблица episodes: что искали, что нашли,
  какие стратегии удались, ФТ-4.2);
- semantic — шаблоны селекторов по доменам (таблица
  selector_templates, ФТ-4.3): успешная стратегия извлечения
  сохраняется и применяется при следующих обращениях к домену;
- self-healing — при систематической неудаче уровня 1 (≥3 промаха
  подряд) домен помечается «требует обновления шаблонов» (таблица
  failures, kind='l1_degraded', ФТ-4.4), сбор продолжается уровнями
  2–3; отметка снимается после первого успешного попадания
  (самоисцеление).

Все методы — детерминированные (без LLM): «мозг» подключается
в самый последний момент (решение 2026-11-20). Записи в таблицы —
только кодом модуля (БЗ-3).
"""
from __future__ import annotations

from datetime import datetime, timezone

from .core import Step


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


# Уровни каскада извлечения (словарь extract_structured).
_LEVELS = ("l1_selector", "l2_heuristic", "l3_llm")


class Memory:
    def __init__(self, db) -> None:
        self.db = db
        self._scratchpad: list[Step] = []

    # -- working ---------------------------------------------------------
    def scratchpad(self) -> list[Step]:
        """История шагов текущего прогона (рабочая память)."""
        return list(self._scratchpad)

    def note_step(self, step: Step) -> None:
        self._scratchpad.append(step)

    # -- подсказки планировщика ------------------------------------------
    def hints(self) -> list[str]:
        """Подсказки планировщику из эпизодической и self-healing памяти.

        ФТ-4.2/4.4: домен с деградировавшими L1-шаблонами — «собираем
        уровнями 2–3»; из свежего журнала запусков — сколько полей домен
        даёт и на каких уровнях. Детерминированно; без памяти — пусто.
        """
        if self.db is None:
            return []
        hints: list[str] = []
        flagged = {
            r["domain"]
            for r in self.db.read(
                "SELECT domain FROM failures WHERE kind = 'l1_degraded'"
            )
        }
        for domain in sorted(flagged):
            hints.append(
                f"{domain}: шаблоны L1 деградировали — собираем уровнями 2–3 "
                f"(ФТ-4.4), домен требует обновления шаблонов"
            )
        rows = self.db.read(
            "SELECT domain, field, level FROM episodes "
            "ORDER BY at DESC, rowid DESC LIMIT 30"
        )
        by_domain: dict[str, dict[str, int]] = {}
        for row in rows:
            stats = by_domain.setdefault(
                row["domain"], {"found": 0, "total": 0, "l1": 0}
            )
            stats["total"] += 1
            if row["level"] in _LEVELS:
                stats["found"] += 1
                if row["level"] == "l1_selector":
                    stats["l1"] += 1
        for domain in sorted(by_domain):
            if domain in flagged:
                continue
            stats = by_domain[domain]
            hints.append(
                f"{domain}: недавние запуски — найдено {stats['found']}/"
                f"{stats['total']} полей (из них {stats['l1']} по L1-шаблонам)"
            )
        return hints[:5]

    # -- episodic (ФТ-4.2) -------------------------------------------------
    def remember_strategy(self, run_id: str, strategy: dict) -> None:
        """Пункт журнала запусков (ФТ-4.2).

        :param strategy: ``{"domain": …, "fields": {field: level}}`` —
            что искали (fields) и какие стратегии удались (level);
            пустой level — поле не найдено.
        """
        domain = str(strategy.get("domain", ""))
        for field, level in (strategy.get("fields") or {}).items():
            level = str(level) if level in _LEVELS else ""
            self.db.write(
                "INSERT INTO episodes (run_id, domain, field, level, found, at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (run_id, domain, field, level, 1 if level else 0, _now()),
            )

    def recall_strategies(self, domain: str) -> list[dict]:
        """Удачные стратегии прошлых прогонов по домену (свежие первые).
        ФТ-4.2."""
        return self.db.read(
            "SELECT run_id, field, level, at FROM episodes "
            "WHERE domain = ? AND found = 1 ORDER BY at DESC, rowid DESC "
            "LIMIT 50",
            (domain,),
        )

    # -- semantic (ФТ-4.3) -------------------------------------------------
    def save_selector_template(
        self, domain: str, field: str, selector: str, run_id: str
    ) -> None:
        """Сохранить рабочий селектор для домена (self-healing). ФТ-4.3.

        Существующий шаблон заменяется (переобучение после смены
        вёрстки), счётчики попаданий/промахов сбрасываются. run_id
        сохраняется в API для совместимости (журнал — в episodes).
        """
        self.db.write(
            "INSERT INTO selector_templates "
            "(domain, field, selector, created_at, hits, misses) "
            "VALUES (?, ?, ?, ?, 0, 0) "
            "ON CONFLICT(domain, field) DO UPDATE SET "
            "selector = excluded.selector, created_at = excluded.created_at, "
            "hits = 0, misses = 0",
            (domain, field, selector, _now()),
        )

    def get_selector_template(self, domain: str, field: str) -> str | None:
        """Шаблон селектора для (domain, field), если известен и не
        деградирован (misses < 3)."""
        rows = self.db.read(
            "SELECT selector, misses FROM selector_templates "
            "WHERE domain = ? AND field = ?",
            (domain, field),
        )
        if not rows or rows[0]["misses"] >= 3:
            return None
        return rows[0]["selector"]

    # -- self-healing (ФТ-4.4) ---------------------------------------------
    def note_failure(self, domain: str, kind: str) -> None:
        """Занести неудачу домена (без дублей для одного kind)."""
        if not self.db.read(
            "SELECT 1 FROM failures WHERE domain = ? AND kind = ?",
            (domain, kind),
        ):
            self.db.write(
                "INSERT INTO failures (domain, kind, at) VALUES (?, ?, ?)",
                (domain, kind, _now()),
            )

    def is_flagged(self, domain: str) -> bool:
        """Помечен ли домен как «требует обновления шаблонов» (ФТ-4.4)?"""
        return bool(self.db.read(
            "SELECT 1 FROM failures WHERE domain = ? AND kind = 'l1_degraded'",
            (domain,),
        ))
