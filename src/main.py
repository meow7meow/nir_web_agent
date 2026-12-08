"""Точка входа CLI (обвязка режимов).

Использование:
    python -m src.main proxies                    # режим 1 «Найти прокси» (ФТ-2.x)
    python -m src.main card "Посольство РФ в ..." # режим 2 (ФТ-3.x)
    python -m src.main report [--watch [SEC]]     # HTML-отчёт; --watch — живой режим
    python -m src.main judge [--run-id …]         # LLM-as-judge: полевая оценка карточки
    python -m src.main night [--offline] [--cards N]  # ночной цикл (ФТ-2.6, Этап 4)

Обвязка (БД, память, бюджеты, реестр инструментов) и ReAct-цикл
(AgentCore.run) реальны; инструменты fetch_page/web_search/check_proxy
дополняются по ходу Этапа 1 (пока не реализован — его вызов возвращает
агенту наблюдение-ошибку, НД-2).
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from datetime import datetime, timezone

from src.agent.budgets import Budgets
from src.agent.core import AgentCore
from src.agent.llm import LLMClient
from src.agent.memory import Memory
from src.agent.planner import Planner
from src.judge import judge_card
from src.night import loop as night_loop
from src.report import write_cards_report, write_report
from src.store.db import Database
from src.tools import REGISTRY
from src.tools.build_card import configure as configure_build_card
from src.tools.captcha import configure as configure_captcha
from src.tools.catalog import configure as configure_catalog
from src.tools.check_proxy import configure as configure_check_proxy
from src.tools.collect_pages import configure as configure_collect_pages
from src.tools.db_query import set_database
from src.tools.extract_structured import configure as configure_extract_structured
from src.tools.fetch_page import configure as configure_fetch_page
from src.tools.llm_extract import build_llm_extract

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _load_env_file(path: str | None = None) -> None:
    """Загрузить .env из корня проекта (БЗ-2: секреты — только через env).

    Реальные переменные окружения имеют приоритет: .env заполняет только
    отсутствующие ключи (стандартное поведение dotenv). Значения нигде
    не логируются. Формат: KEY=VALUE, комментарии #, кавытки допустимы.
    """
    path = path or os.path.join(PROJECT_ROOT, ".env")
    if not os.path.exists(path):
        return
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            key = key.strip()
            value = value.strip().strip('"').strip("'")
            if key and key not in os.environ:
                os.environ[key] = value


def _load_config() -> dict:
    """Весь config.yaml; без yaml — пустой конфиг (значения по умолчанию)."""
    try:
        import yaml  # type: ignore

        with open(os.path.join(PROJECT_ROOT, "config.yaml"), encoding="utf-8") as f:
            return yaml.safe_load(f) or {}
    except Exception:  # noqa: BLE001
        return {}


def _load_budgets() -> Budgets:
    """Бюджеты из config.yaml (ФТ-1.1/1.4); без yaml — значения по умолчанию."""
    b = _load_config().get("budgets", {})
    return Budgets(
        max_steps=b.get("max_steps", 25),
        max_tokens=b.get("max_tokens", 0),
        max_cost_usd=b.get("max_cost_usd", 0.0),
    )


def _make_core(db: Database) -> AgentCore:
    llm = LLMClient(
        model=os.environ.get("LLM_MODEL", ""),
        base_url=os.environ.get("LLM_BASE_URL", "https://api.openai.com/v1"),
    )
    return AgentCore(
        llm=llm,
        planner=Planner(llm),
        memory=Memory(db),
        budgets=_load_budgets(),
        registry=REGISTRY,
    )


def run_mode1(db: Database, on_step=None, stop_check=None) -> dict:
    """Режим 1: найти ≥10 живых анонимных прокси (ФТ-2.1..2.6)."""
    return _make_core(db).run(
        goal="Найти ≥10 живых анонимных прокси: SERP → каталоги → парсинг → проверка",
        on_step=on_step, stop_check=stop_check,
    )


def run_mode2(db: Database, name: str, on_step=None, stop_check=None) -> dict:
    """Режим 2: структурированные данные о представительстве (ФТ-3.1..3.9)."""
    return _make_core(db).run(
        goal=f"Данные о представительстве «{name}» (источник истины — сайт представительства)",
        on_step=on_step, stop_check=stop_check,
    )


def budget_limits() -> dict:
    """Лимиты бюджетов (config.yaml, ФТ-1.1/1.4) — для отображения в UI."""
    b = _load_config().get("budgets", {})
    return {
        "max_steps": int(b.get("max_steps", 25)),
        "max_cost_usd": float(b.get("max_cost_usd", 0.0)),
    }


def run_ui(db: Database) -> int:
    """PyQt-интерфейс (ФТ-5.3): живое наблюдение за работой агента.

    PyQt импортируется лениво (только для ui) — CLI-подкоманды не
    требуют его. UI — чистый наблюдатель: агент крутится в QThread
    (та же сборка, что у CLI), записи в БД — только кодом модуля (БЗ-3),
    окно само к БД не обращается.
    """
    from PyQt6.QtWidgets import QApplication

    from src.ui.window import MainWindow

    app = QApplication.instance() or QApplication(sys.argv)
    win = MainWindow(db, limits=budget_limits())
    win.show()
    return app.exec()


def main(argv: list[str] | None = None) -> int:
    _load_env_file()  # БЗ-2: ключ из .env (реальные env имеют приоритет)
    parser = argparse.ArgumentParser(prog="nir-web-agent")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("proxies", help="Режим 1: «Найти прокси» (ФТ-2.x)")
    p2 = sub.add_parser("card", help="Режим 2: «Данные представительства» (ФТ-3.x)")
    p2.add_argument("name", help="название представительства, напр. «Посольство РФ в Австрии»")
    sub.add_parser("ui", help="PyQt-интерфейс: живое наблюдение за агентом (ФТ-5.3)")
    pr = sub.add_parser(
        "report", help="HTML-отчёт по data/nir.db → data/report.html "
                       "(только SELECT, без сети и LLM)")
    pr.add_argument(
        "--watch", nargs="?", const=5, type=int, default=None, metavar="SEC",
        help="режим наблюдения: пересобирать отчёт каждые SEC секунд "
             "(по умолчанию 5); браузер подхватывает автообновление. "
             "Остановка — Ctrl+C")
    pr.add_argument(
        "--cards-only", action="store_true",
        help="отдельный отчёт только по представительствам → "
             "data/report_cards.html: карточки (фильтр по прогону), "
             "статусы прогонов, трейсы только этих прогонов; без "
             "прокси и метрик. report.html не меняется")
    pj = sub.add_parser(
        "judge", help="LLM-as-judge: полевая оценка карточки "
                      "против текста сайта (page_cache)")
    pj.add_argument("--run-id", help="run_id карточки (по умолчанию — последняя)")
    pn = sub.add_parser(
        "night", help="Ночной цикл (ФТ-2.6, Этап 4): перепроверка пула прокси "
                      "+ пересборка последних карточек; без LLM")
    pn.add_argument("--offline", action="store_true",
                    help="без сети: страницы из page_cache, прокси пропускаются")
    pn.add_argument("--cards", type=int, default=5,
                    help="сколько последних карточек перепроверить (по умолчанию 5)")
    args = parser.parse_args(argv)

    db_path = os.path.join(PROJECT_ROOT, "data", "nir.db")
    if args.command == "report":
        # Отчёт не трогает инструменты/LLM — отдельная ветка до их настройки.
        Database(db_path).init()  # идемпотентно: недостающие таблицы (judgments, night_runs)
        writer = write_cards_report if args.cards_only else write_report
        out = os.path.join(PROJECT_ROOT, "data",
                           "report_cards.html" if args.cards_only else "report.html")
        if args.watch is None:
            writer(db_path, out)
            print(f"Отчёт сформирован: {out}")
            return 0
        # Наблюдение: агент пишет трейс в БД по ходу прогона (core._trace),
        # поэтому пересборка показывает прогресс в реальном времени.
        print(f"Наблюдение: отчёт обновляется каждые {args.watch} с → {out} "
              "(Ctrl+C — стоп)")
        try:
            while True:
                writer(db_path, out, refresh_s=args.watch)
                print(f"  {datetime.now(timezone.utc).strftime('%H:%M:%S')} — отчёт обновлён")
                time.sleep(args.watch)
        except KeyboardInterrupt:
            print("\nОстановлено.")
        return 0
    if args.command == "judge":
        # Пост-прогоновая оценка: карточка (БД) + текст сайта из кэша.
        # Без инструментов и сети; LLM — только для вердиктов.
        db = Database(db_path)
        db.init()
        result = judge_card(db, run_id=args.run_id)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    if args.command == "night":
        # Ночной цикл (ФТ-2.6, Этап 4): пул прокси + карточки, БЕЗ LLM.
        # Настройка инструментов — как у агента, но: L3 отключён («мозга»
        # ночью нет) и капча unattended (человека нет: немедленный провал,
        # решение 2026-11-20).
        db = Database(db_path)
        db.init()
        cfg = _load_config()
        mode1 = cfg.get("mode1", {})
        configure_check_proxy(
            db=db,
            liveness_timeout_s=mode1.get("liveness_timeout_s", 10),
            latency_threshold_ms=int(mode1.get("latency_threshold_s", 5) * 1000),
        )
        captcha_cfg = cfg.get("captcha", {})
        configure_captcha(
            db=db,
            enabled=bool(captcha_cfg.get("enabled", True)),
            interactive=False,  # ночью человека у капчи нет (unattended)
            wait_s=float(captcha_cfg.get("wait_s", 300)),
            poll_s=float(captcha_cfg.get("poll_s", 2)),
        )
        mode2 = cfg.get("mode2", {})
        if args.offline:
            # Без сети: страницы — из page_cache; fetch_page не задействован.
            configure_extract_structured(
                db=db, llm_extract=None, fetch=night_loop.make_cache_fetch(db))
        else:
            configure_fetch_page(
                db=db, page_ttl_s=cfg.get("cache", {}).get("page_ttl_s", 3600))
            configure_collect_pages(
                max_depth=int(mode2.get("max_depth", 2)),
                max_pages=int(mode2.get("max_pages_http", 20)))
            configure_extract_structured(db=db, llm_extract=None)
        result = night_loop.run_night_cycle(
            db, offline=args.offline, card_limit=args.cards)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0

    db = Database(db_path)
    db.init()
    set_database(db)
    cfg = _load_config()
    configure_fetch_page(
        db=db, page_ttl_s=cfg.get("cache", {}).get("page_ttl_s", 3600)
    )
    mode1 = cfg.get("mode1", {})
    configure_check_proxy(
        db=db,
        liveness_timeout_s=mode1.get("liveness_timeout_s", 10),
        latency_threshold_ms=int(mode1.get("latency_threshold_s", 5) * 1000),
    )
    mode2 = cfg.get("mode2", {})
    captcha_cfg = cfg.get("captcha", {})
    configure_captcha(
        db=db,
        enabled=bool(captcha_cfg.get("enabled", True)),
        interactive=bool(captcha_cfg.get("interactive", True)),
        wait_s=float(captcha_cfg.get("wait_s", 300)),
        poll_s=float(captcha_cfg.get("poll_s", 2)),
    )
    catalog_cfg = cfg.get("catalog", {})
    configure_catalog(
        db=db,
        catalog_ttl_s=int(catalog_cfg.get("ttl_s", 0)),
    )
    configure_collect_pages(
        max_depth=int(mode2.get("max_depth", 2)),
        max_pages=int(mode2.get("max_pages_http", 20)),
    )
    # L3-хук (LLM) — «мозг», подключён последним (решение 2026-11-20);
    # без LLM_MODEL хук честно возвращает None (missing, ФТ-3.8).
    configure_extract_structured(db=db, llm_extract=build_llm_extract())
    configure_build_card(db=db)
    if args.command == "ui":
        # Инструменты уже сконфигурированы выше — UI запускает того же
        # агента в QThread (run_mode1/run_mode2 с хуками on_step/stop_check).
        return run_ui(db)
    # Ошибки (включая незавершённые инструменты) обрабатывает AgentCore
    # как наблюдения (НД-2) — run() всегда возвращает dict с отчётом.
    result = run_mode1(db) if args.command == "proxies" else run_mode2(db, args.name)
    print(result)
    return 0


if __name__ == "__main__":
    sys.exit(main())
