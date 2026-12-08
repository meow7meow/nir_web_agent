"""Тесты check_proxy: живость (ФТ-2.4), задержка (ФТ-2.5), анонимность,
управление пулом (fail_count, дедупликация по ip:port) + мультисигнал и
стадии неудач (fail_reason), egress-контроль (WHY #20)."""
import httpx
import pytest

from src.store.db import Database
from src.tools.check_proxy import CheckProxyTool, configure

# Подстроки URL для поведения фейка (мультисигнал: три эхо-сервиса).
_LIVE = {"ipify": "1.2.3.4", "ifconfig": "1.2.3.4", "2ip": "1.2.3.4"}
# «Определяющие» стадии: TCP к прокси не установился / хост жив, порт закрыт.
_DEAD_TIMEOUT = {k: httpx.ConnectTimeout("timed out") for k in _LIVE}
_DEAD_REFUSED = {k: httpx.ConnectError("refused") for k in _LIVE}


def _resp_for(url: str, ip: str) -> httpx.Response:
    """Эхо-ответ в формате конкретного сервиса (json для ipify, text для ост.)."""
    if "ipify" in url:
        return httpx.Response(200, json={"ip": ip})
    return httpx.Response(200, text=ip)


class FakeClient:
    """Клиент «через прокси»: поведение на каждый эхо-URL (WHY #20).

    state: подстрока URL → str (IP, ответ 200) | Exception (бросить)
    | int (ProxyError со статусом 400/407/5xx — прокси ответил сам).
    """

    def __init__(self, state):
        self.state = state

    def get(self, url, timeout=None):
        for key, behavior in self.state.items():
            if key in url:
                if isinstance(behavior, Exception):
                    raise behavior
                if isinstance(behavior, int):
                    # Формат сообщения как у httpcore (httpx 0.28):
                    # «<status> <reason>» — статус только в тексте.
                    req = httpx.Request("GET", url)
                    raise httpx.ProxyError(f"{behavior} Proxy reason",
                                           request=req)
                return _resp_for(url, behavior)
        return _resp_for(url, "1.2.3.4")


@pytest.fixture()
def env(tmp_path):
    """БД + зависимости: наш IP известен (9.9.9.9), прокси-клиент — фабрика."""
    db = Database(str(tmp_path / "t.db"))
    db.init()
    state = {"proxy": dict(_LIVE)}

    def factory(proxy_url):
        return FakeClient(state["proxy"])

    configure(
        db=db,
        own_ip="9.9.9.9",
        make_proxy_client=factory,
        liveness_timeout_s=10.0,
        latency_threshold_ms=5000,
    )
    tool = CheckProxyTool()
    yield {"db": db, "tool": tool, "state": state}
    configure(db=None, own_ip=None, make_proxy_client=None, http=None,
              _egress_ip=None, _egress_checked=False)


def check(env, ip="1.2.3.4", port=8080, **kw):
    return env["tool"].run({"ip": ip, "port": port, **kw})


def pool_row(env, ip, port):
    rows = env["db"].read("SELECT * FROM proxies WHERE ip=? AND port=?", (ip, port))
    assert len(rows) == 1
    return rows[0]


def test_live_anonymous_proxy_ok(env):
    out = check(env)
    assert out == {"proxy": "1.2.3.4:8080", "live": True,
                   "latency_ms": out["latency_ms"], "anonymous": 1, "ok": True,
                   "fail_reason": "ok"}
    assert out["latency_ms"] >= 0
    row = pool_row(env, "1.2.3.4", 8080)
    assert row["anonymous"] == 1 and row["rating"] == 1.0 and row["fail_count"] == 0
    assert row["fail_reason"] == "ok"


def test_transparent_proxy_not_ok(env):
    """Прозрачный прокси (виден наш IP) — не подходит под цель режима 1."""
    env["state"]["proxy"] = {"ipify": "9.9.9.9", "ifconfig": "9.9.9.9",
                             "2ip": "9.9.9.9"}  # эхо видит НАШ ip
    out = check(env)
    assert out["live"] is True and out["anonymous"] == 0 and out["ok"] is False
    assert out["fail_reason"] == "transparent"
    row = pool_row(env, "1.2.3.4", 8080)
    assert row["anonymous"] == 0 and row["fail_count"] == 1 and row["rating"] == 0.0
    assert row["fail_reason"] == "transparent"


def test_dead_proxy_connect_timeout(env):
    """TCP к прокси таймаут — «определяющая» стадия: второй/третий эхо
    даже не пробуется (соединение к прокси всё равно не установится)."""
    env["state"]["proxy"] = dict(_DEAD_TIMEOUT)
    out = check(env)
    assert out["live"] is False and out["ok"] is False and out["anonymous"] is None
    assert out["fail_reason"] == "host_dead_or_blocked"
    row = pool_row(env, "1.2.3.4", 8080)
    assert row["anonymous"] is None and row["fail_count"] == 1
    assert row["fail_reason"] == "host_dead_or_blocked"


def test_dead_proxy_refused_port_closed(env):
    """Хост жив (connection refused), порт закрыт — стадия port_closed."""
    env["state"]["proxy"] = dict(_DEAD_REFUSED)
    out = check(env)
    assert out["live"] is False and out["fail_reason"] == "port_closed"
    assert pool_row(env, "1.2.3.4", 8080)["fail_reason"] == "port_closed"


def test_multi_signal_second_echo_rescues(env):
    """WHY #20, живой случай: до ipify не доходит (ReadTimeout), ifconfig.me
    отвечает — прокси жив. Старый код (один эндпоинт) помечал его мёртвым."""
    env["state"]["proxy"] = {"ipify": httpx.ReadTimeout("read timed out"),
                             "ifconfig": "1.2.3.4", "2ip": "1.2.3.4"}
    out = check(env)
    assert out["live"] is True and out["anonymous"] == 1 and out["ok"] is True
    assert out["fail_reason"] == "ok"
    assert pool_row(env, "1.2.3.4", 8080)["fail_count"] == 0


def test_multi_signal_all_echoes_upstream_dead(env):
    """Прокси жив (TCP ок), но запрос на всех трёх эхо умирает —
    upstream_dead, а не «хост мёртв»."""
    env["state"]["proxy"] = {k: httpx.ReadTimeout("read timed out")
                             for k in _LIVE}
    out = check(env)
    assert out["live"] is False and out["fail_reason"] == "upstream_dead"
    assert pool_row(env, "1.2.3.4", 8080)["fail_reason"] == "upstream_dead"


def test_not_a_proxy_4xx(env):
    """Прокси ответил 400 сам (часто обычный веб-сервер, а не прокси)."""
    env["state"]["proxy"] = {k: 400 for k in _LIVE}
    out = check(env)
    assert out["live"] is False and out["fail_reason"] == "not_a_proxy"
    assert pool_row(env, "1.2.3.4", 8080)["fail_reason"] == "not_a_proxy"


def test_auth_required_407(env):
    env["state"]["proxy"] = {k: 407 for k in _LIVE}
    out = check(env)
    assert out["live"] is False and out["fail_reason"] == "auth_required"
    assert pool_row(env, "1.2.3.4", 8080)["fail_reason"] == "auth_required"


def test_proxy_5xx_not_final_next_echo_rescues(env):
    """5xx — не «определяющая» стадия (502 = uplink именно к этому сервису):
    следующий эхо ещё может ответить."""
    env["state"]["proxy"] = {"ipify": 502, "ifconfig": "1.2.3.4",
                             "2ip": "1.2.3.4"}
    out = check(env)
    assert out["live"] is True and out["ok"] is True and out["fail_reason"] == "ok"


def test_proxy_5xx_all_fails(env):
    env["state"]["proxy"] = {k: 503 for k in _LIVE}
    out = check(env)
    assert out["live"] is False and out["fail_reason"] == "proxy_error"
    assert pool_row(env, "1.2.3.4", 8080)["fail_reason"] == "proxy_error"


def test_echo_garbage_body_not_a_hit(env):
    """200, но в теле мусор (не IP) — эхо непригодно, идём дальше."""
    env["state"]["proxy"] = {k: "not-an-ip" for k in _LIVE}
    out = check(env)
    assert out["live"] is False and out["fail_reason"] == "upstream_dead"


def test_slow_proxy_fail_reason(env):
    """ФТ-2.5: живой и анонимный, но медленный (>порога) — не ok, slow."""
    configure(latency_threshold_ms=-1)  # любой замер выше порога
    out = check(env)
    assert out["live"] is True and out["anonymous"] == 1 and out["ok"] is False
    assert out["fail_reason"] == "slow"
    assert pool_row(env, "1.2.3.4", 8080)["fail_reason"] == "slow"


def test_fail_count_increments_and_resets(env):
    env["state"]["proxy"] = dict(_DEAD_TIMEOUT)
    check(env)
    check(env)
    assert pool_row(env, "1.2.3.4", 8080)["fail_count"] == 2  # рост при неудачах
    env["state"]["proxy"] = dict(_LIVE)
    check(env)
    row = pool_row(env, "1.2.3.4", 8080)
    assert row["fail_count"] == 0 and row["rating"] == 1.0  # сброс при успехе


def test_dedup_by_ip_port(env):
    check(env, port=8080)
    check(env, port=8080)
    assert env["db"].read("SELECT COUNT(*) AS n FROM proxies")[0]["n"] == 1


def test_invalid_ip_port(env):
    with pytest.raises(Exception, match="некорректные ip/port"):
        check(env, port=70000)
    with pytest.raises(Exception, match="некорректные ip/port"):
        env["tool"].run({"ip": "  ", "port": 80})


def test_egress_dead_skips_check_and_pool_untouched(env):
    """WHY #20: прямой выход мёртв — «прокси мёртв» невалиден. Пул не
    трогаем (fail_count не растёт), повторный вызов не опрашивает сеть
    (кэш на прогон)."""
    calls = {"n": 0}

    def down(request):
        calls["n"] += 1
        raise httpx.ConnectError("нет интернета")

    configure(own_ip=None, http=httpx.Client(
        transport=httpx.MockTransport(down)))
    out = check(env)
    assert out["fail_reason"] == "egress_dead" and out["ok"] is False
    assert out["live"] is None and "egress" in out["message"]
    assert calls["n"] == 3  # три эхо-эндпоинта — один проход
    check(env)
    assert calls["n"] == 3  # кэш: не жечь ещё 3 запроса
    # пул не тронут: ни записи, ни fail_count
    assert env["db"].read("SELECT COUNT(*) AS n FROM proxies")[0]["n"] == 0
    # восстановление: egress жив — проверка снова работает
    configure(own_ip="9.9.9.9", http=None, _egress_ip=None, _egress_checked=False)
    out = check(env)
    assert out["ok"] is True and out["fail_reason"] == "ok"


def test_egress_multi_signal_own_ip_from_second_echo(env):
    """Egress-контроль тоже мультисигнал: ipify упал (500), ifconfig.me
    ответил — свой IP определён, анонимность считается."""
    def handler(request):
        if "ipify" in str(request.url):
            return httpx.Response(500)
        return httpx.Response(200, text="9.9.9.9")

    configure(own_ip=None, http=httpx.Client(
        transport=httpx.MockTransport(handler)))
    out = check(env)  # прокси 1.2.3.4 ≠ наш 9.9.9.9
    assert out["live"] is True and out["anonymous"] == 1 and out["ok"] is True
    assert out["fail_reason"] == "ok"
