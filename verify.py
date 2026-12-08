"""Исполняемая приёмка каркаса (харнесс: verify).

Запуск:  python verify.py        (или `make doctor`)
Код выхода 0 — каркас целен, ненулевой — что-то сломалось.

Проверки на stdlib — работают даже без установленных зависимостей:
1. все ожидаемые файлы существуют и непусты;
2. config.yaml разбирается и содержит обязательные секции (если yaml установлен);
3. stdlib-модули импортируются и базовые инварианты держатся
   (реестр инструментов, SELECT-only в БД, бюджеты, валидация карточки).
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

EXPECTED = [
    "AGENTS.md", "config.yaml", "requirements.txt", "Makefile", "verify.py",
    "conftest.py", ".env.example", "PROGRESS.md", "DECISIONS.md",
    "prompts/router.md",
    "src/main.py",
    "src/agent/core.py", "src/agent/llm.py", "src/agent/planner.py",
    "src/agent/memory.py", "src/agent/budgets.py",
    "src/tools/base.py", "src/tools/web_search.py", "src/tools/fetch_page.py",
    "src/tools/parse_proxy_list.py", "src/tools/check_proxy.py",
    "src/tools/extract_structured.py", "src/tools/db_query.py",
    "src/tools/catalog.py", "src/tools/collect_pages.py",
    "src/tools/captcha.py", "src/tools/build_card.py",
    "src/store/db.py", "src/schemas/card.py", "src/schemas/proxy.py",
    "src/night/loop.py",
    "tests/test_agent.py", "tests/test_tools.py", "tests/test_db.py",
    "tests/test_catalog.py", "tests/test_collect_pages.py",
    "tests/test_extract_structured.py", "tests/test_captcha.py",
    "tests/test_build_card.py",
    "tests/test_stage3_memory.py", "tests/test_stage3_self_healing.py",
]

EXPECTED_TOOLS = {
    "web_search", "fetch_page", "parse_proxy_list",
    "check_proxy", "extract_structured", "db_query",
    "catalog_search", "collect_pages", "build_card",
}


def check_files() -> list[str]:
    failures = []
    for rel in EXPECTED:
        p = ROOT / rel
        if not p.is_file() or not p.read_text(encoding="utf-8").strip():
            failures.append(f"отсутствует или пуст: {rel}")
    return failures


def check_config() -> list[str]:
    failures = []
    try:
        import yaml  # type: ignore
    except ImportError:
        return failures  # yaml не установлен — достаточно проверки существования
    data = yaml.safe_load((ROOT / "config.yaml").read_text(encoding="utf-8"))
    for key in ("llm", "budgets", "mode1", "mode2", "memory", "cache"):
        if key not in data:
            failures.append(f"config.yaml: нет секции {key}")
    if data.get("budgets", {}).get("max_steps", 0) > 25:
        failures.append("config.yaml: max_steps > 25 (нарушение ФТ-1.1)")
    return failures


def check_modules() -> list[str]:
    failures = []
    try:
        from src.tools import REGISTRY
        missing = EXPECTED_TOOLS - set(REGISTRY)
        if missing:
            failures.append(f"инструменты не в реестре: {sorted(missing)}")

        from src.store.db import Database
        db = Database(os.path.join(tempfile.gettempdir(), "nir_verify.db"))
        db.init()
        try:
            db.read("DELETE FROM cards")
            failures.append("db: разрешён DELETE (нарушение БЗ-3)")
        except PermissionError:
            pass

        from src.agent.budgets import BudgetExceeded, Budgets
        b = Budgets(max_steps=1)
        b.consume(steps=1)
        try:
            b.consume(steps=1)
            failures.append("budgets: перерасход шагов не зафиксирован")
        except BudgetExceeded:
            pass

        from src.schemas.card import validate_card
        errors = validate_card({"name": "x", "website": "https://x.mid.ru",
                                "collected_at": "2026-11-13", "run_id": "r1"})
        if errors:
            failures.append(f"card: корректная карточка отвергнута: {errors}")
        errors = validate_card({"name": "x", "website": "https://x.mid.ru",
                                "collected_at": "2026-11-13", "run_id": "r1",
                                "phones": ["+7 495 123-45-67"]})
        if not any("E.164" in e for e in errors):
            failures.append("card: не-E.164 телефон не пойман")

        # Этап 3: память жива (не заглушки), журнал и шаблоны работают
        from src.agent.memory import Memory
        mem = Memory(db)
        mem.save_selector_template("v.mid.ru", "phones", 'a[href^="tel:"]', "v")
        if mem.get_selector_template("v.mid.ru", "phones") != 'a[href^="tel:"]':
            failures.append("memory: round-trip селектор-шаблона не работает")
        mem.remember_strategy(
            "v", {"domain": "v.mid.ru", "fields": {"phones": "l1_selector"}}
        )
        if not mem.recall_strategies("v.mid.ru"):
            failures.append("memory: журнал запусков (episodes) не пишется")
        if "v.mid.ru" not in " ".join(mem.hints()):
            failures.append("memory: hints не строятся из журнала")
    except Exception as e:  # noqa: BLE001
        failures.append(f"проверка модулей: {type(e).__name__}: {e}")
    return failures


def main() -> int:
    failures = check_files() + check_config() + check_modules()
    if failures:
        print("VERIFY FAILED:")
        for f in failures:
            print(f"  - {f}")
        return 1
    print("OK: каркас цел — все проверки пройдены.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
