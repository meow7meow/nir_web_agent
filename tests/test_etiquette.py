"""Тесты сетевого этикета (БЗ-4): rate-limit по доменам, robots.txt."""
from src.etiquette import RateLimiter, RobotsChecker


def test_rate_limiter_first_request_no_wait():
    sleeps = []
    rl = RateLimiter(min_interval_s=1.0, sleep=sleeps.append)
    assert rl.wait("https://a.example/page") == 0.0
    assert sleeps == []


def test_rate_limiter_same_domain_waits():
    sleeps = []
    rl = RateLimiter(min_interval_s=1.0, sleep=sleeps.append)
    rl.wait("https://a.example/1")
    delay = rl.wait("https://a.example/2")
    assert delay > 0
    assert sleeps == [delay]


def test_rate_limiter_other_domain_no_wait():
    sleeps = []
    rl = RateLimiter(min_interval_s=1.0, sleep=sleeps.append)
    rl.wait("https://a.example/1")
    assert rl.wait("https://b.example/1") == 0.0
    assert sleeps == []


def test_robots_disallow_blocks():
    rc = RobotsChecker(fetch_text=lambda domain: "User-agent: *\nDisallow: /private\n")
    assert rc.is_allowed("https://a.example/public") is True
    assert rc.is_allowed("https://a.example/private/x") is False


def test_robots_empty_disallow_allows_all():
    rc = RobotsChecker(fetch_text=lambda domain: "User-agent: *\nDisallow:\n")
    assert rc.is_allowed("https://a.example/anything") is True


def test_robots_unavailable_allows():
    def boom(domain):
        raise RuntimeError("нет сети")

    rc = RobotsChecker(fetch_text=boom)
    assert rc.is_allowed("https://a.example/x") is True


def test_robots_specific_ua_only():
    """Disallow только для чужого UA нас не касается."""
    robots = "User-agent: evil-bot\nDisallow: /\n"
    rc = RobotsChecker(fetch_text=lambda domain: robots)
    assert rc.is_allowed("https://a.example/x") is True
