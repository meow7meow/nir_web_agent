"""Тесты памяти агента (Этап 3, ФТ-4.2/4.3/4.4): журнал запусков (episodes),
селектор-шаблоны по доменам, отметка «требует обновления шаблонов»."""
import pytest

from src.agent.memory import Memory
from src.store.db import Database


@pytest.fixture
def mem(tmp_path):
    db = Database(str(tmp_path / "t.db"))
    db.init()
    return Memory(db)


# -- эпизодическая память (ФТ-4.2) ---------------------------------------------------

def test_remember_and_recall_strategies(mem):
    """Журнал: что искали (fields), какие стратегии удались (level).
    recall — только удачные, свежие первыми."""
    mem.remember_strategy(
        "r1",
        {"domain": "austria.mid.ru", "fields": {
            "phones": "l2_heuristic",
            "email": "l1_selector",
            "head": "",  # не найдено — в recall не попадает
        }},
    )
    rows = mem.recall_strategies("austria.mid.ru")
    assert [r["field"] for r in rows] == ["email", "phones"]
    assert {r["field"]: r["level"] for r in rows} == {
        "email": "l1_selector", "phones": "l2_heuristic",
    }
    assert all(r["run_id"] == "r1" for r in rows)
    assert mem.recall_strategies("other.mid.ru") == []


def test_hints_empty_without_memory(mem):
    assert mem.hints() == []


def test_hints_after_flag_and_runs(mem):
    """ФТ-4.4: помеченный домен — «собираем уровнями 2–3»;
    ФТ-4.2: из журнала — сколько полей даёт домен."""
    mem.note_failure("broken.mid.ru", "l1_degraded")
    mem.remember_strategy(
        "r1",
        {"domain": "austria.mid.ru", "fields": {
            "website": "l2_heuristic", "phones": "l2_heuristic",
            "email": "l2_heuristic", "address": "l1_selector",
            "head": "", "working_hours": "",
        }},
    )
    hints = mem.hints()
    assert any("broken.mid.ru" in h and "2–3" in h for h in hints)
    assert any("austria.mid.ru" in h and "4/6" in h for h in hints)


# -- семантическая память (ФТ-4.3) ----------------------------------------------------

def test_selector_template_roundtrip_and_degraded(mem):
    mem.save_selector_template("austria.mid.ru", "phones", 'a[href^="tel:"]', "r1")
    assert (
        mem.get_selector_template("austria.mid.ru", "phones")
        == 'a[href^="tel:"]'
    )
    assert mem.get_selector_template("austria.mid.ru", "address") is None
    # 3 промаха — шаблон деградирован: не возвращается (ФТ-4.4)
    mem.db.write(
        "UPDATE selector_templates SET misses = 3 "
        "WHERE domain = 'austria.mid.ru'"
    )
    assert mem.get_selector_template("austria.mid.ru", "phones") is None


def test_save_selector_template_replaces_degraded(mem):
    """Self-healing: переобучение заменяет мёртвый шаблон и сбрасывает счётчики."""
    mem.save_selector_template("x.mid.ru", "phones", "div.old > p", "r1")
    mem.db.write(
        "UPDATE selector_templates SET misses = 3 WHERE domain = 'x.mid.ru'"
    )
    mem.save_selector_template("x.mid.ru", "phones", 'a[href^="tel:"]', "r2")
    row = mem.db.read(
        "SELECT selector, hits, misses FROM selector_templates "
        "WHERE domain = 'x.mid.ru'"
    )[0]
    assert (row["selector"], row["hits"], row["misses"]) == (
        'a[href^="tel:"]', 0, 0,
    )


# -- self-healing (ФТ-4.4) -------------------------------------------------------------

def test_note_failure_no_duplicates_and_flag(mem):
    assert mem.is_flagged("x.mid.ru") is False
    mem.note_failure("x.mid.ru", "l1_degraded")
    mem.note_failure("x.mid.ru", "l1_degraded")  # дубль не пишется
    assert mem.db.read("SELECT COUNT(*) AS n FROM failures")[0]["n"] == 1
    assert mem.is_flagged("x.mid.ru") is True
    assert mem.is_flagged("y.mid.ru") is False
    # другая kind не снимает и не дублирует отметку
    mem.note_failure("x.mid.ru", "captcha: recaptcha")
    assert mem.db.read("SELECT COUNT(*) AS n FROM failures")[0]["n"] == 2
    assert mem.is_flagged("x.mid.ru") is True
