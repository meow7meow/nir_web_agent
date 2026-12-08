"""Настройки LLM из UI: логика панели «Модель» без Qt (2026-12-07).

Две чистые функции (тестируются без окна):
- ``save_llm_env`` — переписать в .env ТОЛЬКО переменные LLM_*
  (БЗ-2: ключ нигде не показывается — не в UI, не в БД, не в отчёте,
  не в сообщениях об ошибках); другие строки .env сохранить;
- ``check_llm_server`` — GET {base}/models (таймаут 10 с): сервер жив
  И ключ принят; сообщение-результат никогда не содержит сам ключ.

«Провайдер» — любой OpenAI-совместимый сервер: локальный vLLM
(192.168.30.239:8010), OpenAI, DeepSeek, Ollama, OpenRouter — один
протокол, поэтому отдельных «драйверов» нет. Новые настройки
применяются с следующего прогона (main.py читает env в _make_core).
"""
from __future__ import annotations

import os

import httpx

from src.etiquette import USER_AGENT

#: Три переменные, которые панель «Модель» имеет право менять в .env.
LLM_KEYS = ("LLM_BASE_URL", "LLM_MODEL", "LLM_API_KEY")


def save_llm_env(env_path: str, base_url: str, model: str, key: str) -> dict:
    """Записать LLM_* в .env: чужие строки сохраняются, свои — заменяются.

    Пустой key на входе = «не трогать существующий ключ» (можно сменить
    только модель, не вводя секрет заново). Если и в .env ключа нет —
    переменную не пишем (пустой ключ в .env = «не задан»).

    :returns: ``{"saved": {...}, "note": ...}`` — БЕЗ значений ключа (БЗ-2).
    """
    base_url = (base_url or "").strip()
    model = (model or "").strip()
    key = (key or "").strip()
    if not base_url or not model:
        return {"saved": {}, "note": "Заполните Base URL и модель"}
    values = {"LLM_BASE_URL": base_url, "LLM_MODEL": model,
              "LLM_API_KEY": key}
    lines: list[str] = []
    if os.path.exists(env_path):
        with open(env_path, encoding="utf-8") as f:
            lines = f.read().splitlines()
    out: list[str] = []
    seen: set[str] = set()
    for line in lines:
        stripped = line.strip()
        name = stripped.split("=", 1)[0].strip() if "=" in stripped else ""
        if name in values:
            if name == "LLM_API_KEY" and not key:
                if line:  # существующий ключ — сохранить, не перезаписать
                    out.append(line)
                seen.add(name)
            else:
                out.append(f"{name}={values[name]}")
                seen.add(name)
        else:
            out.append(line)
    for name in LLM_KEYS:
        if name in seen:
            continue
        if name == "LLM_API_KEY" and not key:
            continue  # нового ключа нет — пустую переменную не пишем
        out.append(f"{name}={values[name]}")
    with open(env_path, "w", encoding="utf-8", newline="\n") as f:
        f.write("\n".join(out).rstrip("\n") + "\n")
    return {
        "saved": {"base_url": bool(base_url), "model": bool(model),
                  "key": bool(key)},
        "note": "Сохранено в .env (БЗ-2: ключ нигде не отображается)",
    }


def check_llm_server(base_url: str, key: str, timeout_s: float = 10.0,
                     client: httpx.Client | None = None) -> dict:
    """GET {base}/models — «жив ли сервер и принят ли ключ» (кнопка
    «Проверить» панели «Модель»).

    БЗ-2: ключ уходит только в заголовок Authorization (не в URL),
    а сообщение-результат никогда не содержит сам ключ — ни в случае
    успеха, ни в сообщении об ошибке.

    :param client: инжект httpx.Client (тесты: MockTransport).
    :returns: ``{"ok": bool, "message": str, "models": [id, …]}``.
    """
    base = (base_url or "").strip().rstrip("/")
    if not base:
        return {"ok": False,
                "message": "Укажите Base URL сервера (напр. http://…:8010/v1)",
                "models": []}
    url = base if base.endswith("/models") else f"{base}/models"
    headers = {"Authorization": f"Bearer {key}", "User-Agent": USER_AGENT}
    own_client = client is None
    c = client or httpx.Client(
        timeout=httpx.Timeout(timeout_s, connect=min(10.0, timeout_s)))
    try:
        try:
            resp = c.get(url, headers=headers)
        except httpx.HTTPError as e:
            # тип ошибки, а не её текст: в тексте httpx может быть URL
            # (без ключа — ключ в заголовке, но правила есть правила)
            return {"ok": False,
                    "message": f"Сервер недоступен: {type(e).__name__}",
                    "models": []}
        if resp.status_code == 401:
            return {"ok": False, "message": "Сервер отклонил API-ключ (HTTP 401)",
                    "models": []}
        if resp.status_code == 404:
            return {"ok": False,
                    "message": "Сервер жив, но эндпоинта /models нет (HTTP 404)",
                    "models": []}
        if resp.status_code >= 400:
            return {"ok": False,
                    "message": f"Ошибка сервера: HTTP {resp.status_code}",
                    "models": []}
    finally:
        if own_client:
            c.close()
    try:
        data = resp.json()
        models = [str(m.get("id", "")) for m in data.get("data", [])
                  if isinstance(m, dict) and m.get("id")]
    except ValueError:
        models = []
    if not models:
        return {"ok": True,
                "message": "Сервер жив, ключ принят (список моделей пуст)",
                "models": []}
    shown = ", ".join(models[:3]) + ("…" if len(models) > 3 else "")
    return {"ok": True,
            "message": f"OK: сервер жив, ключ принят — моделей: {len(models)} "
                       f"({shown})",
            "models": models}
