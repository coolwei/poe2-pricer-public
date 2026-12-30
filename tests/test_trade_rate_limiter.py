import asyncio
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime

import pytest

from poe2_pricer.trade.rate_limiter import RateLimitedError, RateLimiter


class FakeTime:
    def __init__(self):
        self.now = 1000.0
        self.sleeps = []

    def __call__(self):
        return self.now

    async def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds


@pytest.fixture
def fake():
    return FakeTime()


def make(fake, **kwargs):
    kwargs.setdefault("safety_margin", 0)
    return RateLimiter(clock=fake, sleep=fake.sleep, **kwargs)


def headers(limit, state, rule="Ip"):
    return {
        "X-Rate-Limit-Rules": rule,
        f"X-Rate-Limit-{rule}": limit,
        f"X-Rate-Limit-{rule}-State": state,
    }


async def test_waits_until_oldest_hit_leaves_window(fake):
    limiter = make(fake)
    limiter.update("p", headers("2:10:60", "0:10:0"))
    await limiter.acquire("p")
    fake.now += 4
    await limiter.acquire("p")
    assert fake.sleeps == []
    assert await limiter.acquire("p") == 6
    assert fake.sleeps == [6]


async def test_strictest_of_multiple_rules_wins(fake):
    limiter = make(fake)
    limiter.update(
        "p",
        {
            "x-rate-limit-rules": "Ip,Account",
            "x-rate-limit-ip": "5:10:60,15:60:300",
            "x-rate-limit-ip-state": "1:10:0,15:60:0",
            "x-rate-limit-account": "3:5:60",
            "x-rate-limit-account-state": "3:5:0",
        },
    )
    rules = limiter.get_status()["policies"]["p"]["rules"]
    assert [(r["rule"], r["period"], r["remaining"]) for r in rules] == [
        ("Ip", 10, 4),
        ("Ip", 60, 0),
        ("Account", 5, 0),
    ]
    assert await limiter.acquire("p") == 60


async def test_safety_margin_stops_before_the_limit(fake):
    limiter = make(fake, safety_margin=1)
    limiter.update("p", headers("3:10:60", "2:10:0"))
    assert await limiter.acquire("p") == 10


async def test_limits_apply_before_any_header_is_seen(fake):
    limiter = make(fake)
    for _ in range(5):
        assert await limiter.acquire("intl:search") == 0
    assert await limiter.acquire("intl:search") == 10


async def test_local_hits_survive_header_update(fake):
    limiter = make(fake)
    await limiter.acquire("intl:search")
    await limiter.acquire("intl:search")
    limiter.update("intl:search", headers("5:10:60", "1:10:0"))
    assert limiter.get_status()["policies"]["intl:search"]["rules"][0]["used"] == 2


async def test_429_backs_off_for_retry_after(fake):
    limiter = make(fake)
    limiter.update("p", {"Retry-After": "30"}, 429)
    status = limiter.get_status()
    assert status["limited"] is True
    assert status["policies"]["p"]["cooldown_seconds"] == 30
    assert await limiter.acquire("p") == 30
    assert limiter.get_status()["policies"]["p"]["in_cooldown"] is False


async def test_retry_after_accepts_http_date(fake):
    limiter = make(fake)
    future = format_datetime(datetime.now(UTC) + timedelta(seconds=90), usegmt=True)
    past = format_datetime(datetime.now(UTC) - timedelta(seconds=90), usegmt=True)
    limiter.update("future", {"Retry-After": future}, 429)
    limiter.update("past", {"Retry-After": past}, 429)
    policies = limiter.get_status()["policies"]
    assert 85 <= policies["future"]["cooldown_seconds"] <= 90
    assert policies["past"]["cooldown_seconds"] == 60  # 日期已過，改用預設退避


async def test_429_without_retry_after_uses_state_then_default(fake):
    limiter = make(fake)
    limiter.update("a", headers("5:10:60", "6:10:45"), 429)
    limiter.update("b", {}, 429)
    policies = limiter.get_status()["policies"]
    assert policies["a"]["cooldown_seconds"] == 45
    assert policies["b"]["cooldown_seconds"] == 60


async def test_raises_instead_of_waiting_too_long(fake):
    limiter = make(fake, max_wait=120)
    limiter.update("p", {"Retry-After": "1800"}, 429)
    with pytest.raises(RateLimitedError) as caught:
        await limiter.acquire("p")
    assert caught.value.retry_after == 1800
    assert fake.sleeps == []


async def test_policies_are_independent(fake):
    limiter = make(fake)
    limiter.update("a", {"Retry-After": "30"}, 429)
    assert await limiter.acquire("b") == 0


async def test_concurrent_requests_do_not_exceed_limit(fake):
    limiter = make(fake)
    limiter.update("p", headers("2:10:60", "0:10:0"))
    await asyncio.gather(*(limiter.acquire("p") for _ in range(5)))
    assert fake.sleeps == [10, 10]


async def test_malformed_headers_are_ignored(fake):
    limiter = make(fake)
    limiter.update("p", {**headers("oops", "1:2"), "Retry-After": "soon"})
    assert await limiter.acquire("p") == 0
