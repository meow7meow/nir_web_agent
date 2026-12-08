"""Смоук-тесты хранилища: схема, SELECT-only (БЗ-3), запись/чтение."""
import pytest

from src.schemas.card import validate_card
from src.schemas.proxy import new_proxy_record, validate_proxy
from src.store.db import Database


def test_init_creates_tables(tmp_path):
    db = Database(str(tmp_path / "t.db"))
    db.init()
    cur = db.connect().execute("SELECT name FROM sqlite_master WHERE type='table'")
    tables = {row[0] for row in cur.fetchall()}
    assert {"proxies", "cards", "page_cache", "selector_templates", "failures", "traces"} <= tables


def test_select_only(tmp_path):
    db = Database(str(tmp_path / "t.db"))
    db.init()
    with pytest.raises(PermissionError):
        db.read("DROP TABLE cards")
    with pytest.raises(PermissionError):
        db.read("INSERT INTO cards (run_id, name, card_json, collected_at) VALUES ('r','n','{}','t')")


def test_write_read_roundtrip(tmp_path):
    db = Database(str(tmp_path / "t.db"))
    db.init()
    db.write(
        "INSERT INTO cards (run_id, name, card_json, collected_at) VALUES (?, ?, ?, ?)",
        ("r1", "test", "{}", "2026-11-13"),
    )
    rows = db.read("SELECT name FROM cards WHERE run_id = ?", ("r1",))
    assert rows == [{"name": "test"}]


def test_migration_adds_catalog_source(tmp_path):
    """Старая БД без catalog.source: init() добавляет колонку (2026-12-07)."""
    import sqlite3

    path = str(tmp_path / "old.db")
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE catalog ("
        "url TEXT NOT NULL, name TEXT NOT NULL, country TEXT DEFAULT '', "
        "address TEXT DEFAULT '', email TEXT DEFAULT '', phones TEXT DEFAULT '', "
        "checked_at TEXT DEFAULT '', UNIQUE (name, country, url))"
    )
    conn.execute("INSERT INTO catalog (url, name) VALUES ('https://x.mid.ru/', 'Офис')")
    conn.commit()
    conn.close()
    db = Database(path)
    db.init()
    db.init()  # идемпотентность
    cols = {r["name"] for r in db.connect().execute("PRAGMA table_info(catalog)")}
    assert "source" in cols
    rows = db.read("SELECT source FROM catalog")
    assert rows == [{"source": "mid.ru"}]  # старые строки — по умолчанию каталог


def test_card_validation():
    ok = {"name": "x", "website": "https://x.mid.ru",
          "collected_at": "2026-11-13", "run_id": "r1"}
    assert validate_card(ok) == []
    assert validate_card({**ok, "phones": ["+7 495 123-45-67"]})  # не-E.164 пойман
    assert not validate_card({**ok, "phones": ["+74951234567"]})


def test_proxy_record():
    rec = new_proxy_record("1.2.3.4", 8080, anonymous=True, latency_ms=420)
    assert validate_proxy(rec) == []
    assert validate_proxy({"ip": "1.2.3.4", "port": 99999})  # порт вне диапазона
