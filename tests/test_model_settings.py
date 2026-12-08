"""Тесты панели «Модель» (src/ui/model_settings): .env — только LLM_*
(чужие строки не трогаются), ключ в UI/сообщениях нигде не мелькает
(БЗ-2), «Проверить» — через MockTransport (живой сервер не нужен)."""
import httpx

from src.etiquette import USER_AGENT
from src.ui.model_settings import LLM_KEYS, check_llm_server, save_llm_env


def _read(p: str) -> str:
    with open(p, encoding="utf-8") as f:
        return f.read()


# -- save_llm_env ---------------------------------------------------------------

def test_save_creates_env_with_llm_vars(tmp_path):
    p = str(tmp_path / ".env")
    res = save_llm_env(p, "http://192.168.30.239:8010/v1",
                       "Qwen/Qwen3.8-27B-FP8", "sk-test-key")
    assert res["saved"] == {"base_url": True, "model": True, "key": True}
    lines = _read(p).splitlines()
    assert "LLM_BASE_URL=http://192.168.30.239:8010/v1" in lines
    assert "LLM_MODEL=Qwen/Qwen3.8-27B-FP8" in lines
    assert "LLM_API_KEY=sk-test-key" in lines


def test_save_preserves_foreign_lines(tmp_path):
    """Чужие переменные и комментарии .env сохраняются, свои заменяются."""
    p = str(tmp_path / ".env")
    with open(p, "w", encoding="utf-8") as f:
        f.write("# комментарий\nOTHER_VAR=stay\nLLM_MODEL=old-model\n"
                "LLM_BASE_URL=http://old/v1\nLLM_API_KEY=old-key\n")
    save_llm_env(p, "http://new:8010/v1", "new-model", "")
    lines = _read(p).splitlines()
    assert "# комментарий" in lines
    assert "OTHER_VAR=stay" in lines
    assert "LLM_MODEL=new-model" in lines
    assert "LLM_BASE_URL=http://new:8010/v1" in lines
    # пустой ключ на входе — старый ключ НЕ перезаписан пустотой
    assert "LLM_API_KEY=old-key" in lines
    assert "LLM_API_KEY=" not in lines


def test_save_new_key_replaces_old(tmp_path):
    p = str(tmp_path / ".env")
    with open(p, "w", encoding="utf-8") as f:
        f.write("LLM_API_KEY=old-key\nLLM_MODEL=m\nLLM_BASE_URL=http://x/v1\n")
    save_llm_env(p, "http://x/v1", "m", "fresh-key")
    content = _read(p)
    assert "LLM_API_KEY=fresh-key" in content
    assert "old-key" not in content


def test_save_appends_missing_vars(tmp_path):
    p = str(tmp_path / ".env")
    with open(p, "w", encoding="utf-8") as f:
        f.write("LLM_MODEL=m\n")
    save_llm_env(p, "http://x/v1", "m", "k")
    lines = _read(p).splitlines()
    assert lines.count("LLM_MODEL=m") == 1  # не дублируется
    assert "LLM_BASE_URL=http://x/v1" in lines
    assert "LLM_API_KEY=k" in lines


def test_save_without_base_url_writes_nothing(tmp_path):
    p = str(tmp_path / ".env")
    with open(p, "w", encoding="utf-8") as f:
        f.write("LLM_MODEL=m\n")
    res = save_llm_env(p, "  ", "m", "k")
    assert res["saved"] == {}
    assert "модель" in res["note"].lower() or "base" in res["note"].lower()
    assert _read(p).splitlines() == ["LLM_MODEL=m"]


def test_save_result_never_contains_key(tmp_path):
    """БЗ-2: возвращаемый summary не несёт текст ключа."""
    p = str(tmp_path / ".env")
    res = save_llm_env(p, "http://x/v1", "m", "sk-super-secret")
    for v in (res["note"], *res["saved"].values()):
        assert "sk-super-secret" not in str(v)
    assert LLM_KEYS == ("LLM_BASE_URL", "LLM_MODEL", "LLM_API_KEY")


# -- check_llm_server -----------------------------------------------------------

def _client(handler) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler),
                        headers={"User-Agent": USER_AGENT})


def test_check_ok_lists_models():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/models"
        assert request.headers["Authorization"] == "Bearer sk-abc"
        assert request.headers["User-Agent"].startswith("nir-web-agent")
        return httpx.Response(200, json={
            "data": [{"id": "m1"}, {"id": "m2"}, {"id": "m3"}, {"id": "m4"}]})
    res = check_llm_server("http://srv:8010/v1", "sk-abc",
                           client=_client(handler))
    assert res["ok"] is True
    assert res["models"] == ["m1", "m2", "m3", "m4"]
    assert "моделей: 4" in res["message"]
    assert "m1" in res["message"] and "…" in res["message"]
    assert "sk-abc" not in res["message"]  # БЗ-2


def test_check_url_normalization():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["path"] = str(request.url.path)
        return httpx.Response(200, json={"data": [{"id": "m"}]})
    check_llm_server("http://srv/v1/", "k", client=_client(handler))
    assert seen["path"] == "/v1/models"  # хвостовой / не ломает URL
    check_llm_server("http://srv", "k", client=_client(handler))
    assert seen["path"] == "/models"
    check_llm_server("http://srv/v1/models", "k", client=_client(handler))
    assert seen["path"] == "/v1/models"  # не удваиваем /models


def test_check_401_rejected_key():
    res = check_llm_server("http://srv/v1", "wrong",
                           client=_client(lambda r: httpx.Response(401)))
    assert res["ok"] is False
    assert "401" in res["message"]
    assert "wrong" not in res["message"]  # БЗ-2


def test_check_network_error_degrades_not_crash():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("нет сервера")
    res = check_llm_server("http://dead:8010/v1", "k", client=_client(handler))
    assert res["ok"] is False
    assert "недоступен" in res["message"]
    assert "k" not in res["message"]


def test_check_empty_base_url():
    res = check_llm_server("   ", "k")
    assert res["ok"] is False and "Base URL" in res["message"]
