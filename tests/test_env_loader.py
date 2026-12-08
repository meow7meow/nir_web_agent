"""Тесты загрузчика .env (БЗ-2): файл заполняет отсутствующие ключи,
реальные переменные окружения имеют приоритет, формат — KEY=VALUE/#/кавычки."""
import os

from src import main


def test_load_env_file(tmp_path, monkeypatch):
    envf = tmp_path / ".env"
    envf.write_text(
        "# комментарий\n"
        "\n"
        "FOO=bar\n"
        'QUOTED="va lue"\n'
        "SINGLE='sq'\n"
        "EMPTY=\n"
        "NOEQUALS\n",
        encoding="utf-8",
    )
    for key in ("FOO", "QUOTED", "SINGLE", "EMPTY"):
        monkeypatch.delenv(key, raising=False)
    main._load_env_file(str(envf))
    assert os.environ["FOO"] == "bar"
    assert os.environ["QUOTED"] == "va lue"
    assert os.environ["SINGLE"] == "sq"
    assert os.environ["EMPTY"] == ""
    assert "NOEQUALS" not in os.environ


def test_real_env_wins(tmp_path, monkeypatch):
    envf = tmp_path / ".env"
    envf.write_text("FOO=file-value\n", encoding="utf-8")
    monkeypatch.setenv("FOO", "real-value")
    main._load_env_file(str(envf))
    assert os.environ["FOO"] == "real-value"


def test_missing_file_is_noop(tmp_path, monkeypatch):
    monkeypatch.delenv("FOO", raising=False)
    main._load_env_file(str(tmp_path / "absent.env"))  # не бросает
    assert "FOO" not in os.environ
