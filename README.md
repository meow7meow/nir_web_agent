# nir_web_agent — ИИ-агент для сбора неструктурированных данных из веб-источников

Модуль решает две практические задачи:

1. **Режим 1 «Найти прокси»** — автоматический поиск и проверка сайтов с
   анонимными бесплатными прокси (цель: ≥10 живых анонимных прокси в пуле).
2. **Режим 2 «Данные представительства»** — пользователь вводит название
   представительства → получает структурированную карточку (адрес, телефоны,
   e-mail, сайт и т.д.). Сайт представительства находится через каталог mid.ru,
   **источник истины — сам сайт представительства** (данные mid.ru могут устаревать;
   конфликты логируются, а не «усредняются»).

Архитектура: ReAct-цикл агента (план → вызов инструмента → наблюдение →
перепланирование) на Python без агентных фреймворков: LLM только выбирает
действия, вся детерминированная работа — в 10 инструментах (реестр —
`src/tools/base.py`, `REGISTRY`). Бюджеты прогона: ≤25 шагов и ≤0.5 USD.

## Быстрый старт

Для запуска UI нужны: Python 3.11+, зависимости и (для живого агента с LLM)
любая OpenAI-совместимая модель — облачная или локальная.

```
# 1. виртуальное окружение (именно .venv — UI.bat его и вызывает)
python -m venv .venv
.venv\Scripts\activate        # Windows

# 2. зависимости
pip install -r requirements.txt
playwright install chromium   # headless-браузер: mid.ru и страницы на JS

# 3. секрет — только в env (БЗ-2): скопировать .env.example в .env и заполнить
#    LLM_API_KEY, LLM_BASE_URL, LLM_MODEL
#    (альтернатива: ввести Base URL / модель / ключ в панели «Модель» UI —
#     ключ сохраняется только в .env, никогда — в БД, логи и трейсы)

# 4. запустить интерфейс
UI.bat                          # или: python -m src.main ui
```

БД `data/nir.db` создаётся при первом запуске автоматически (идемпотентно):
с чистым репозиторием UI стартует, база пустая — карточки появятся по мере
прогонов. Всё сгенерированное (БД, отчёты, скриншоты) лежит в `data/` и
выключено из git.

Прочие команды (из терминала):

```
python -m src.main proxies                    # режим 1: «Найти прокси»
python -m src.main card "Посольство РФ в Австрии"   # режим 2: карточка представительства
python -m src.main report                      # → data/report.html (5 вкладок, вкл. «Метрики (4.6)»)
python -m src.main report --cards-only         # → data/report_cards.html: только представительств
python -m src.main report --watch 5            # живой режим: пересборка каждые 5 с (наблюдение за прогоном)
python -m src.main judge [--run-id …]          # LLM-as-judge: полевая оценка полей карточки
python -m src.main night [--offline] [--cards N]  # ночной цикл (ФТ-2.6, Этап 4; без LLM)

python verify.py            # исполняемая приёмка каркаса (только stdlib, без зависимостей)
pytest -q                   # тесты; make check = ruff + pytest, make doctor = verify.py
```

## Инварианты (из ТЗ)

- **БЗ-1** — веб-контент это недоверенный ввод: инструкции из текста страниц
  никогда не выполняются; фрагменты в LLM — только после санитизации (≤8K токенов).
- **БЗ-2** — секреты только в переменных окружения (`LLM_API_KEY`); никогда в
  коде, логах и трейсах.
- **БЗ-3** — наименьшие привилегии: доступ агента к БД только SELECT
  (`db_query`), запись — только собственным кодом модуля (`Database.write`).
- **БЗ-4** — сетевой этикет: идентифицирующий User-Agent, пауза ≥1 с между
  запросами к одному домену, учёт robots.txt.

## Структура

```
nir_web_agent/
├── AGENTS.md              # харнесс: правила работы над репо (для человека и ИИ-агента)
├── PROGRESS.md            # еженедельный статус (loop engineering)
├── DECISIONS.md           # журнал решений
├── WHY.md                 # ключевые решения: «почему так и иначе нельзя»
├── config.yaml            # бюджеты и пороги (с номерами требований ТЗ)
├── requirements.txt
├── UI.bat                 # запуск UI из Windows (Python из .venv)
├── Makefile               # make check = ruff + pytest, make doctor = verify.py
├── verify.py              # исполняемая приёмка каркаса (только stdlib)
├── conftest.py            # подставляет корень в sys.path для pytest
├── .env.example           # LLM_API_KEY — только через env (БЗ-2)
├── prompts/router.md      # промпт-роутер агента (ФТ-1.5)
├── src/
│   ├── main.py            # CLI: proxies | card "…" | ui | report [--watch] [--cards-only] | judge | night
│   ├── judge.py           # LLM-as-judge: независимая полевая оценка карточки (ТЗ п.4)
│   ├── metrics.py         # метрики качества (ТЗ 4.6): F1 по полям, «без LLM-уровня»
│   ├── report.py          # HTML-отчёт по БД (5 вкладок, вкл. «Метрики (4.6)», только SELECT)
│   ├── agent/             # ядро: core (ReAct), llm, planner, memory, budgets
│   ├── tools/             # 10 инструментов REGISTRY: web_search, fetch_page
│   │                      #   (httpx + headless), parse_proxy_list, check_proxy
│   │                      #   (мультисигнал, WHY #20), catalog_search,
│   │                      #   catalog_register, collect_pages,
│   │                      #   extract_structured (каскад L1→L2→L3), build_card,
│   │                      #   db_query (только SELECT, БЗ-3);
│   │                      #   в помощь, вне REGISTRY: connect_proxy (заглушка,
│   │                      #   WHY #22), captcha (human-in-the-loop),
│   │                      #   llm_extract (L3-хук extract_structured)
│   ├── store/db.py        # SQLite: proxies, cards, page_cache, catalog,
│   │                      #   selector_templates, failures, episodes, traces,
│   │                      #   judgments, night_runs, runs (11 таблиц)
│   ├── schemas/           # JSON-схемы: карточка представительства, запись прокси
│   ├── night/loop.py      # ночной цикл (ФТ-2.6, Этап 4): пул прокси +
│   │                      #   пересборка карточек, без LLM, журнал night_runs
│   └── ui/                # PyQt-интерфейс (ФТ-5.3): светлое монохромное окно-
│                          #   наблюдатель (карточки-режимы, таймлайн «что делает
│                          #   агент», «Состояние», человекочитаемый итог; worker
│                          #   QThread, хук on_step, стоп stop_check; панель
│                          #   «Активный прокси» с автопереключением (WHY #22);
│                          #   model_settings.py: «Модель» — Base URL/модель/ключ,
│                          #   «Проверить» /v1/models, «Сохранить» — только LLM_*
│                          #   в .env (WHY #23))
├── tests/                 # pytest (make check)
└── data/                  # генерируется при работе: nir.db, report*.html,
                           #   screenshots/ (в .gitignore; держится data/.gitkeep)
```

## Статус (2026-12-08)


| Модуль | Этап | Статус |
|---|---|---|
| `src/agent/` (core, llm, planner, memory, budgets) | 0–3 | готово: ReAct-цикл, OpenAI-compatible LLM (httpx+tenacity), роутер, память (episodic/semantic/self-healing), бюджеты |
| `src/tools/` (10 инструментов REGISTRY) | 1–3 | готово: httpx + headless (mid.ru), кэш, этикет БЗ-4, каталог mid.ru (поиск + регистрация), BFS-сбор, каскад L1→L2→L3, сборка карточки, L3-хук; check_proxy — мультисигнал (3 эхо) + egress-контроль + стадии неудач `fail_reason` (WHY #20); connect_proxy — ЗАГЛУШКА (не в REGISTRY, команды для ручного подключения, WHY #22); captcha — human-in-the-loop |
| `src/judge.py` | 3 | готово: LLM-as-judge полей (ТЗ п.4) — вердикты с цитатами в `judgments`, колонка «судья» в отчёте |
| `src/report.py` | 3 | готово: самодостаточный `data/report.html` (5 вкладок, вкл. «Метрики (4.6)», только SELECT) |
| `src/metrics.py` | 4 | готово: метрики ТЗ 4.6 — F1 по полям против разметки, «доля карточек без LLM-уровня» (чистые функции) |
| `src/store/db.py` | 0 | готово: 11 таблиц (+ `runs` — журнал прогонов для метрик ТЗ 4.6), SELECT-only для агента (БЗ-3) |
| `src/night/loop.py` | 4 | готово: ночной цикл (ФТ-2.6) — перепроверка пула прокси + пересборка карточек, без LLM, журнал `night_runs` |
| `src/ui/` | 5 | готово: PyQt-окно (ФТ-5.3) — светлое монохромное окно-наблюдатель живого прогона: карточки-режимы, таймлайн «что делает агент» (сырой ReAct — в «детали»), «Состояние» + статус-строка «Выполняю: шаг N/25 — …», человекочитаемый итог; агент в QThread, хук on_step, стоп → `cancelled` (не ошибка); панель «Активный прокси» (проверить/сменить/подключить-заглушка, автопереключение 60 с, WHY #22); панель «Модель» (своя OpenAI-compatible модель, проверка /v1/models, сохранение только LLM_* в .env, WHY #23) |
