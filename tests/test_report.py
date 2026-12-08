"""Тесты HTML-отчёта (src/report): пять вкладок (включая «Метрики (4.6)»),
бейджи уровней,
экранирование данных из БД (XSS), встроенный трейс, page_cache без
содержимого (html), пустая БД, запись в файл."""
import json
import os

from src.report import (
    _card_run_map,
    build_cards_report,
    build_report,
    write_cards_report,
    write_report,
)
from src.store.db import Database

CARD = {
    "name": "Тест <карта>",
    "type": "посольство",
    "country": "Австрия",
    "city": None,
    "address": "Prinz-Eugen-Straße 28, 1010 Wien",  # нет на сайте → каталог
    "phones": [],
    "fax": None,
    "email": [],
    "website": "https://austria.mid.ru",
    "working_hours": None,
    "head": "А.Ю. Грозов",
    "fields_provenance": {
        "type": {"source": "каталог mid.ru", "confidence": 0.4},
        "address": {"source": "каталог mid.ru", "confidence": 0.4},
        "website": {"source": "сайт представительства",
                    "level": "l2_heuristic", "confidence": 0.7},
        "head": {"source": "сайт представительства",
                 "level": "l3_llm", "confidence": 0.5},
    },
    "conflicts_with_mid": [],
    "collected_at": "2026-11-23T00:00:00+00:00",
    "run_id": "r1",
    "missing": ["email", "phones", "working_hours"],
}


def _fill_db(db: Database) -> None:
    db.write("INSERT INTO cards (run_id, name, card_json, collected_at) "
             "VALUES (?,?,?,?)",
             ("r1", CARD["name"], json.dumps(CARD, ensure_ascii=False),
              CARD["collected_at"]))
    db.write("INSERT INTO traces (run_id, step, thought, action, action_input,"
             " observation, ts) VALUES (?,?,?,?,?,?,?)",
             ("r1", 0, "\n\nдумаю", "extract_structured", "{}",
              "ошибка: no such column: office", "2026-11-23T00:00:01+00:00"))
    db.write("INSERT INTO episodes (run_id, domain, field, level, found, at) "
             "VALUES (?,?,?,?,?,?)",
             ("r1", "austria.mid.ru", "head", "l3_llm", 1,
              "2026-11-23T00:00:02+00:00"))
    db.write("INSERT INTO failures (domain, kind, at) VALUES (?,?,?)",
             ("x.mid.ru", "captcha: не решена за 300 с",
              "2026-11-23T00:00:03+00:00"))
    db.write("INSERT INTO selector_templates (domain, field, selector,"
             " created_at, hits, misses) VALUES (?,?,?,?,?,?)",
             ("austria.mid.ru", "email", "a[href^='mailto:']",
              "2026-11-23T00:00:04+00:00", 3, 0))
    db.write("INSERT INTO page_cache (url, fetched_at, ttl_s, html) "
             "VALUES (?,?,?,?)",
             ("https://austria.mid.ru/", "2026-11-23T00:00:00+00:00", 3600,
              "<html>СЕКРЕТНОЕ_СОДЕРЖИМОЕ</html>"))
    db.write("INSERT INTO catalog (url, name, country) VALUES (?,?,?)",
             ("https://austria.mid.ru", "Посольство России в Австрии",
              "Австрия"))
    db.write("INSERT INTO proxies (ip, port, protocol) VALUES (?,?,?)",
             ("1.2.3.4", 8080, "http"))


def test_build_report(tmp_path):
    dbp = str(tmp_path / "t.db")
    db = Database(dbp)
    db.init()
    _fill_db(db)
    doc = build_report(dbp)

    # самодостаточный файл: без внешних скриптов/стилей
    assert doc.startswith("<!DOCTYPE html>")
    assert "<script src" not in doc and "<link" not in doc
    # пять вкладок
    for pane in ("pane-cards", "pane-metrics", "pane-traces",
                 "pane-memory", "pane-data"):
        assert f'id="{pane}"' in doc
    # карточка: экранирование (XSS), L3-строка и бейджи уровней
    assert "Тест &lt;карта&gt;" in doc
    assert "Тест <карта>" not in doc
    assert 'class="l3row"' in doc
    assert '<span class="badge l3">L3 · 0.5</span>' in doc
    assert '<span class="badge l2">L2 · 0.7</span>' in doc
    assert '<span class="badge mid">каталог · 0.4</span>' in doc
    # трейс: встроенный JSON, шаг с ошибкой помечен
    assert "extract_structured" in doc
    assert '"err": true' in doc
    assert '"r1"' in doc
    # память
    assert "captcha: не решена за 300 с" in doc
    # кавычки в селекторе экранируются html.escape
    assert "a[href^=&#x27;mailto:&#x27;]" in doc
    # кэш/каталог: домен и прокси, но содержимое страниц НЕ попадает в отчёт
    assert "austria.mid.ru" in doc
    assert "1.2.3.4:8080" in doc
    assert "СЕКРЕТНОЕ_СОДЕРЖИМОЕ" not in doc


def test_build_report_empty(tmp_path):
    dbp = str(tmp_path / "empty.db")
    Database(dbp).init()
    doc = build_report(dbp)
    assert doc.startswith("<!DOCTYPE html>")
    assert "Карточек нет" in doc


def test_write_report(tmp_path):
    dbp = str(tmp_path / "t.db")
    db = Database(dbp)
    db.init()
    _fill_db(db)
    out = write_report(dbp, str(tmp_path / "sub" / "report.html"))
    assert os.path.exists(out)
    with open(out, encoding="utf-8") as f:
        assert f.read().startswith("<!DOCTYPE html>")


def test_build_report_watch(tmp_path):
    """--watch: meta refresh в файле + индикатор; обычный отчёт — без них."""
    dbp = str(tmp_path / "t.db")
    db = Database(dbp)
    db.init()
    _fill_db(db)
    doc = build_report(dbp, refresh_s=7)
    assert '<meta http-equiv="refresh" content="7">' in doc
    assert "автообновление каждые 7 с" in doc
    doc_static = build_report(dbp)
    assert "http-equiv" not in doc_static
    assert "автообновление" not in doc_static
    out = write_report(dbp, str(tmp_path / "r.html"), refresh_s=5)
    with open(out, encoding="utf-8") as f:
        assert 'content="5"' in f.read()


def _fill_metrics_db(db: Database) -> None:
    """Данные для вкладки «Метрики»: 4 прокси (2 живых, 1 из них аноним),
    карточка полностью на L2, live-ночной цикл, прогон r-m с 5 трейсами."""
    for ip, fail, anon, src in (
            ("1.1.1.1", 0, 1, "https://p.example/"),
            ("2.2.2.2", 0, 0, "https://p.example/"),
            ("3.3.3.3", 3, 1, "https://p.example/"),
            ("4.4.4.4", 1, 0, "https://q.example/")):
        db.write("INSERT INTO proxies (ip, port, fail_count, anonymous, "
                 "source_url) VALUES (?,?,?,?,?)", (ip, 8080, fail, anon, src))
    card = {
        "name": "Офис Тест",
        "address": "Prinz-Eugen-Straße 28, 1010 Wien",
        "phones": ["+43 1280 2008", "+4312802010"],
        "email": ["X@MID.RU"],
        "website": "https://austria.mid.ru",
        "fields_provenance": {
            f: {"source": "сайт", "level": "l2_heuristic",
                "confidence": 0.7}
            for f in ("address", "phones", "email", "website")
        },
        "collected_at": "2026-11-24T00:00:00+00:00",
        "run_id": "r-m",
    }
    db.write("INSERT INTO cards (run_id, name, card_json, collected_at) "
             "VALUES (?,?,?,?)",
             ("r-m", card["name"], json.dumps(card, ensure_ascii=False),
              card["collected_at"]))
    db.write("INSERT INTO night_runs (run_id, started_at, offline, "
             "proxies_checked, proxies_alive) VALUES (?,?,?,?,?)",
             ("night-m", "2026-11-24T01:00:00+00:00", 0, 4, 2))
    db.write("INSERT INTO runs (run_id, goal, status, steps, error_steps, "
             "started_at, finished_at, duration_s, tokens, cost_usd) "
             "VALUES (?,?,?,?,?,?,?,?,?,?)",
             ("r-m", "Найти прокси", "finished", 5, 1,
              "2026-11-24T00:00:00+00:00", "2026-11-24T00:02:00+00:00",
              120.0, 5000, 0.02))
    for i in range(5):
        db.write("INSERT INTO traces (run_id, step, thought, action, "
                 "action_input, observation, ts) VALUES (?,?,?,?,?,?,?)",
                 ("r-m", i, "t", "a", "{}", "ok",
                  "2026-11-24T00:00:00+00:00"))


def test_report_metrics_tab(tmp_path):
    """Вкладка «Метрики (4.6)»: прокси/60 мин/без LLM/F1/сквозные из БД."""
    dbp = str(tmp_path / "t.db")
    db = Database(dbp)
    db.init()
    _fill_metrics_db(db)
    ann = {
        "Офис Тест": {"address": "Prinz-Eugen-Straße 28, 1010 Wien",
                      "phones": ["+4312802008", "+4312802009"],
                      "email": ["x@mid.ru"]},
        "Офис Нет": {"address": "ул. Нет 1", "phones": ["+43000"],
                     "email": []},
    }
    with open(str(tmp_path / "golden_annotation.json"), "w",
              encoding="utf-8") as f:
        json.dump(ann, f, ensure_ascii=False)
    doc = build_report(dbp)
    assert 'id="pane-metrics"' in doc
    # прокси: 2/4 живых (ниже 60%), 1/2 анонимных (ниже 70%)
    assert "50% (2/4)" in doc
    assert "50% (1/2)" in doc
    assert "ниже цели" in doc
    assert "≥1 новый за запуск" in doc
    # 60 минут: измерен по последнему live-циклу (2/4)
    assert "50% (2/4, цикл 2026-11-24T01:00:00+00:00)" in doc
    # карточки без LLM: обязательные поля все L2 → 1/1
    assert "100% (1/1)" in doc
    assert "цель выполнена" in doc
    # F1: 2 офиса разметки, 1 без карточки; phones tp1/fp1/fn2 (P=0.5),
    # email совпал по регистру (tp1), address совпал по диакритике (tp1)
    assert "офисов: 2" in doc
    assert "без карточки: 1" in doc
    assert "1/1/2" in doc
    assert "&lt;0.8" in doc
    assert "≥0.8" in doc
    # сквозные: 1 прогон finished → 0% с ошибкой, 120 с, 0.0200 USD
    assert "0% (0/1)" in doc
    assert "120 с" in doc
    assert "0.0200 USD" in doc
    # покрытие трейсом: 5 трейсов на 5 шагов → 100%
    assert 'class="badge ok">100%</span>' in doc


def test_report_metrics_empty(tmp_path):
    """Пустая БД без разметки: метрики — «нет данных», а не падение."""
    dbp = str(tmp_path / "empty.db")
    Database(dbp).init()
    doc = build_report(dbp)
    assert "пул пуст" in doc
    assert "ещё не измерено" in doc
    assert "ожидает разметки" in doc
    assert "Журнал прогонов пуст" in doc


def test_report_proxy_diagnostics(tmp_path):
    """WHY #20: блок «Диагностика прокси» — пул по fail_reason + список
    не-ok; пустой пул — честная подсказка, не крах."""
    dbp = str(tmp_path / "t.db")
    db = Database(dbp)
    db.init()
    doc = build_report(dbp)
    assert "Диагностика прокси" in doc
    assert "Пул пуст или ещё не проверялся" in doc
    for ip, fail, reason, lat in (
            ("1.1.1.1", 0, "ok", 4406),
            ("2.2.2.2", 2, "not_a_proxy", None),
            ("3.3.3.3", 3, "host_dead_or_blocked", None)):
        db.write("INSERT INTO proxies (ip, port, fail_count, anonymous, "
                 "source_url, fail_reason, latency_ms, checked_at) "
                 "VALUES (?,?,?,?,?,?,?,?)",
                 (ip, 8080, fail, 0, "https://p.example/", reason, lat,
                  "2026-11-26T00:00:00+00:00"))
    doc = build_report(dbp)
    # колонка «причина» в пуле (вкладка «Кэш и каталог»)
    assert "работает" in doc
    assert "не прокси (отвечает 4xx)" in doc
    assert "хост мёртв / недостижим" in doc
    # блок диагностики: стадия с кодом fail_reason и список не-ok
    assert "not_a_proxy" in doc
    assert "Не «ok» — последние 15" in doc
    assert "2.2.2.2:8080" in doc


def test_report_cards_run_filter(tmp_path):
    """Вкладка «Карточки»: фильтр по прогону (селектор), дефолт — последний
    прогон, давший карточки; прогон без карточек в списке нет (2026-12-07)."""
    import re

    dbp = str(tmp_path / "t.db")
    db = Database(dbp)
    db.init()
    card2 = dict(CARD, name="Офис Б", run_id="r2",
                 collected_at="2026-12-01T00:00:00+00:00")
    db.write("INSERT INTO cards (run_id, name, card_json, collected_at) "
             "VALUES (?,?,?,?)",
             ("r1", CARD["name"], json.dumps(CARD, ensure_ascii=False),
              CARD["collected_at"]))
    db.write("INSERT INTO cards (run_id, name, card_json, collected_at) "
             "VALUES (?,?,?,?)",
             ("r2", card2["name"], json.dumps(card2, ensure_ascii=False),
              card2["collected_at"]))
    for rid, goal, started in (
            ("r1", "Данные о представительстве «Тест <карта>»",
             "2026-11-23T00:00:00+00:00"),
            ("r2", "Данные о представительстве «Офис Б»",
             "2026-12-01T00:00:00+00:00"),
            ("r3", "Найти ≥10 живых анонимных прокси",
             "2026-12-02T00:00:00+00:00")):
        db.write("INSERT INTO runs (run_id, goal, status, steps, error_steps,"
                 " started_at, finished_at, duration_s, tokens, cost_usd) "
                 "VALUES (?,?,?,?,?,?,?,?,?,?)",
                 (rid, goal, "finished", 3, 0, started,
                  started, 60.0, 1000, 0.01))
    doc = build_report(dbp)

    assert 'id="cardsel"' in doc
    assert 'data-run="r1"' in doc and 'data-run="r2"' in doc
    assert "Все прогоны" in doc
    assert "const DEFAULT_CARD_RUN = \"r2\"" in doc
    m = re.search(r"const CARDS_RUNS = (.*?);", doc)
    pairs = json.loads(m.group(1))
    # свежий прогон (r2) первым; прогон без карточек (r3) в списке нет
    assert [p[0] for p in pairs] == ["r2", "r1"]
    assert '"r3"' not in m.group(1)
    # подпись — цель прогона + старт (runs.goal распознан)
    assert pairs[1][1].startswith("Тест <карта> · 2026-11-23 00:00")
    assert pairs[0][1].startswith("Офис Б · 2026-12-01 00:00")


def test_report_cards_filter_empty_db(tmp_path):
    """Карточек нет — и селектора нет (карточки-фильтр без смысла)."""
    dbp = str(tmp_path / "empty.db")
    Database(dbp).init()
    doc = build_report(dbp)
    assert "Карточек нет" in doc
    assert 'id="cardsel"' not in doc
    assert "const DEFAULT_CARD_RUN = \"\"" in doc


def test_report_night_runs_section(tmp_path):
    """Секция «Ночные циклы»: пустая БД — подсказка; после цикла — строка
    с метриками и журналом в details."""
    dbp = str(tmp_path / "t.db")
    db = Database(dbp)
    db.init()
    _fill_db(db)
    doc = build_report(dbp)
    assert "Ночные циклы" in doc
    assert "Циклов ещё не было" in doc
    db.write(
        "INSERT INTO night_runs (run_id, started_at, offline, proxies_checked, "
        "proxies_alive, proxies_removed, proxies_added, cards_checked, "
        "cards_changed, details) VALUES (?,?,?,?,?,?,?,?,?,?)",
        ("night-x", "2026-11-23T02:00:00+00:00", 1, 0, 0, 0, 0, 1, 0,
         json.dumps({"errors": ["карточка: тестовая ошибка"],
                     "cards_changed": []}, ensure_ascii=False)))
    doc = build_report(dbp)
    assert "night-x" in doc
    assert "карточка: тестовая ошибка" in doc
    assert "offline" in doc


# --------------------------------------------------- cards-only отчёт

def _fill_cards_db(db: Database) -> None:
    """БД для cards-only отчёта: карточка с LLM-меткой run_id, ядерный
    прогон, окно которого содержит collected_at, + чужой прогон вне окна."""
    card = json.loads(json.dumps(CARD))
    card["run_id"] = "austria-20261207"
    card["collected_at"] = "2026-12-07T12:20:18+00:00"
    db.write("INSERT INTO cards (run_id, name, card_json, collected_at) "
             "VALUES (?,?,?,?)",
             ("austria-20261207", card["name"],
              json.dumps(card, ensure_ascii=False), card["collected_at"]))
    old = json.loads(json.dumps(CARD))
    old["run_id"] = "golden-2026-11-20"
    old["collected_at"] = "2026-11-20T10:53:02+00:00"
    db.write("INSERT INTO cards (run_id, name, card_json, collected_at) "
             "VALUES (?,?,?,?)",
             ("golden-2026-11-20", "Офис Старый",
              json.dumps(old, ensure_ascii=False),
              "2026-11-20T10:53:02+00:00"))
    db.write("INSERT INTO runs (run_id, goal, status, steps, error_steps, "
             "started_at, finished_at, duration_s, tokens, cost_usd) "
             "VALUES (?,?,?,?,?,?,?,?,?,?)",
             ("6460c15e",
              ("Данные о представительстве «Австрия» "
               "(источник истины — сайт представительства)"),
              "finished", 8, 0,
              "2026-12-07T12:14:55+00:00", "2026-12-07T12:20:23+00:00",
              328.0, 61146, 0.0103))
    # Чужой прогон — окно НЕ покрывает ни одну collected_at.
    db.write("INSERT INTO runs (run_id, goal, status, steps, error_steps, "
             "started_at, finished_at, duration_s, tokens, cost_usd) "
             "VALUES (?,?,?,?,?,?,?,?,?,?)",
             ("r-other", ("Данные о представительстве «Турция» "
                          "(источник истины — сайт представительства)"),
              "llm_error", 3, 1,
              "2026-12-07T14:00:00+00:00", "2026-12-07T14:01:00+00:00",
              60.0, 1000, 0.001))
    for i, act in enumerate(("db_query", "catalog_search", "collect_pages",
                             "extract_structured", "build_card", "finish")):
        db.write("INSERT INTO traces (run_id, step, thought, action, "
                 "action_input, observation, ts) VALUES (?,?,?,?,?,?,?)",
                 ("6460c15e", i, "думаю", act, "{}", "ok",
                  "2026-12-07T12:15:00+00:00"))
    db.write("INSERT INTO traces (run_id, step, thought, action, "
             "action_input, observation, ts) VALUES (?,?,?,?,?,?,?)",
             ("r-other", 0, "t", "night_probe", "{}", "ok",
              "2026-12-07T14:00:05+00:00"))


def test_card_run_map_window(tmp_path):
    """_card_run_map: started_at ≤ collected_at ≤ finished_at (+допуск
    вперёд) — маппится; собранная до старта прогона карточка и кривая
    дата — нет."""
    dbp = str(tmp_path / "m.db")
    db = Database(dbp)
    db.init()
    db.write("INSERT INTO runs (run_id, goal, status, steps, error_steps, "
             "started_at, finished_at, duration_s, tokens, cost_usd) "
             "VALUES (?,?,?,?,?,?,?,?,?,?)",
             ("core1", "цель", "finished", 1, 0,
              "2026-12-07T12:14:55+00:00", "2026-12-07T12:20:23+00:00",
              10.0, 100, 0.001))
    cards = [
        {"run_id": "c-in", "collected_at": "2026-12-07T12:20:18+00:00"},
        # Собрана ДО старта прогона — core1 её написать не мог.
        {"run_id": "c-before", "collected_at": "2026-12-07T12:13:00+00:00"},
        {"run_id": "c-out", "collected_at": "2026-12-07T13:00:00+00:00"},
        {"run_id": "c-bad", "collected_at": "not-a-date"},
    ]
    assert _card_run_map(db, cards) == {"c-in": "core1"}


def test_card_run_map_next_run_not_steals(tmp_path):
    """Карточка прогона A не маппится на прогон B, старт которого
    через секунду ПОСЛЕ collected_at карточки (регресс: Австрия/СПб)."""
    dbp = str(tmp_path / "m2.db")
    db = Database(dbp)
    db.init()
    for rid, start, end in (("coreA", "2026-12-07T12:14:55+00:00",
                             "2026-12-07T12:20:23+00:00"),
                            ("coreB", "2026-12-07T12:20:25+00:00",
                             "2026-12-07T12:20:36+00:00")):
        db.write("INSERT INTO runs (run_id, goal, status, steps, error_steps,"
                 " started_at, finished_at, duration_s, tokens, cost_usd) "
                 "VALUES (?,?,?,?,?,?,?,?,?,?)",
                 (rid, "цель", "finished", 1, 0, start, end, 1.0, 1, 0.001))
    cards = [{"run_id": "cardA", "collected_at": "2026-12-07T12:20:18+00:00"}]
    assert _card_run_map(db, cards) == {"cardA": "coreA"}


def test_cards_report_run_status_join(tmp_path):
    """«Статусы прогонов» и «Трейс» берут данные по РЕАЛЬНОМУ прогону:
    cards.run_id (LLM-метка austria-20261207) ≠ run_id ядра (6460c15e),
    связка — по окну collected_at; чужой прогон (r-other) не попадает."""
    dbp = str(tmp_path / "c.db")
    db = Database(dbp)
    db.init()
    _fill_cards_db(db)
    doc = build_cards_report(dbp)
    # «Статусы прогонов»: ядерный run_id, статус и токены из runs.
    assert "6460c15e" in doc
    assert 'pill ok">завершён' in doc
    assert "<th>токенов</th>" in doc
    assert "61 146" in doc.replace("\xa0", " ") or "61146" in doc
    # Карточная LLM-метка показывается рядом с ядерным.
    assert "austria-20261207" in doc
    assert "ядерный 6460c15e" in doc
    # Карточка без прогона (ночной цикл/старые данные) — честно.
    assert "golden-2026-11-20" in doc
    assert "нет записи в runs" in doc
    # «Трейс» — только шаги реального карточного прогона.
    assert "catalog_search" in doc
    assert "night_probe" not in doc
    assert "r-other" not in doc


def test_cards_report_empty_db(tmp_path):
    """Пустая БД: карточек нет — и прогонов нет, вкладки на месте."""
    dbp = str(tmp_path / "e.db")
    Database(dbp).init()
    doc = build_cards_report(dbp)
    assert 'id="pane-cards"' in doc
    assert 'id="pane-status"' in doc
    assert 'id="pane-traces"' in doc
    assert "Карточек нет" in doc
    assert "Прогонов нет (карточек ещё не было)" in doc


def test_write_cards_report_file(tmp_path):
    """write_cards_report — самодостаточный файл в каталоге (с созданием)."""
    dbp = str(tmp_path / "c.db")
    Database(dbp).init()
    out = str(tmp_path / "out" / "report_cards.html")
    path = write_cards_report(dbp, out)
    assert path == out
    assert os.path.exists(out)
    with open(out, encoding="utf-8") as f:
        doc = f.read()
    assert "отчёт по представительствам" in doc
    assert "<script>" in doc
