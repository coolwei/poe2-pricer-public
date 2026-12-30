import json
import logging
import traceback

import httpx
import pytest

from poe2_pricer.config import Settings
from poe2_pricer.trade.cache import SQLiteStore
from poe2_pricer.trade.rate_limiter import RateLimitedError, RateLimiter
from poe2_pricer.trade.scout_client import ScoutClient, ScoutError
from poe2_pricer.trade.trade2_client import Trade2Client, TradeAPIError

PAYLOAD = {"query": {"status": {"option": "securable"}}, "sort": {"price": "asc"}}


class FakeTime:
    now = 1000.0

    def __call__(self):
        return self.now

    async def sleep(self, seconds):
        self.now += seconds


@pytest.fixture
def clock():
    return FakeTime()


@pytest.fixture
def store(tmp_path, clock):
    return SQLiteStore(tmp_path / "test.db", clock=clock)


def make_client(handler, store, clock, **settings):
    return Trade2Client(
        Settings(_env_file=None, **settings),
        store,
        RateLimiter(clock=clock, sleep=clock.sleep),
        httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )


def market(requests, result_count=25):
    """模擬 search 與 fetch；ID 尾數為 3 的項目已售出，為 4 的未標價。"""

    def handler(request):
        requests.append(request)
        if "/search/" in request.url.path:
            ids = [f"id{n}" for n in range(result_count)]
            return httpx.Response(200, json={"id": "Qx/1=", "total": 99, "result": ids})
        entries = []
        for item_id in request.url.path.rsplit("/", 1)[1].split(","):
            price = {"amount": 5, "currency": "divine"}
            if item_id.endswith("3"):
                entries.append(None)
                continue
            entries.append(
                {
                    "id": item_id,
                    "listing": {
                        "price": None if item_id.endswith("4") else price,
                        "account": {"name": "seller"},
                        "indexed": "2026-01-01T00:00:00Z",
                    },
                    "item": {"name": "", "baseType": "Gold Ring"},
                }
            )
        return httpx.Response(200, json={"result": entries})

    return handler


async def test_search_fetches_in_batches_of_ten(store, clock):
    requests = []
    client = make_client(market(requests), store, clock)
    result = await client.search_and_fetch(PAYLOAD, limit=25)
    batches = [r.url.path.rsplit("/", 1)[1].split(",") for r in requests[1:]]
    assert [len(b) for b in batches] == [10, 10, 5]
    assert requests[1].url.params["query"] == "Qx/1="
    assert json.loads(requests[0].content) == PAYLOAD
    assert result.total == 99
    assert len(result.listings) == 19  # 25 筆扣掉 3 筆售出與 3 筆未標價
    assert result.listings[0].currency == "divine"


async def test_search_result_is_cached_for_five_minutes(store, clock):
    requests = []
    client = make_client(market(requests), store, clock)
    first = await client.search_and_fetch(PAYLOAD)
    second = await client.search_and_fetch(PAYLOAD)
    assert (first.cached, second.cached) == (False, True)
    assert second.listings == first.listings
    assert len(requests) == 2
    clock.now += 301
    await client.search_and_fetch(PAYLOAD)
    assert len(requests) == 4


async def test_no_results_skips_fetch(store, clock):
    requests = []
    client = make_client(market(requests, result_count=0), store, clock)
    assert (await client.search_and_fetch(PAYLOAD)).listings == []
    assert len(requests) == 1


@pytest.mark.parametrize(
    ("realm", "league", "api", "web"),
    [
        (
            "intl",
            "Dawn of the Hunt",
            "https://www.pathofexile.com/api/trade2/search/poe2/Dawn%20of%20the%20Hunt",
            "https://www.pathofexile.com/trade2/search/poe2/Dawn%20of%20the%20Hunt/Qx%2F1%3D",
        ),
        (
            "tw",
            "Standard",
            "https://pathofexile.tw/api/trade2/search/poe2/%E6%A8%99%E6%BA%96%E6%A8%A1%E5%BC%8F",
            "https://pathofexile.tw/trade2/search/poe2/%E6%A8%99%E6%BA%96%E6%A8%A1%E5%BC%8F/Qx%2F1%3D",
        ),
    ],
)
async def test_realm_urls(store, clock, realm, league, api, web):
    requests = []
    client = make_client(
        market(requests), store, clock, poe2_realm=realm, poe2_league=league
    )
    result = await client.search_and_fetch(PAYLOAD)
    assert str(requests[0].url) == api
    assert result.trade_url == web


async def test_session_cookie_only_sent_when_configured(store, clock):
    requests = []
    await make_client(market(requests), store, clock).search_and_fetch(PAYLOAD)
    assert "cookie" not in requests[0].headers
    client = make_client(market(requests), store, clock, poe2_poesessid="s3cret")
    await client.search_and_fetch(PAYLOAD, limit=5)
    assert requests[-1].headers["cookie"] == "POESESSID=s3cret"


async def test_retries_after_429(store, clock):
    calls = []

    def handler(request):
        calls.append(clock.now)
        if len(calls) == 1:
            return httpx.Response(429, headers={"Retry-After": "30"})
        return httpx.Response(200, json={"result": [{"id": "Standard", "realm": "poe2"}]})

    assert len(await make_client(handler, store, clock).get_leagues()) == 1
    assert calls[1] - calls[0] == 30


async def test_gives_up_after_repeated_429(store, clock):
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(429, headers={"Retry-After": "10"})

    with pytest.raises(RateLimitedError):
        await make_client(handler, store, clock).get_stats()
    assert len(calls) == 3


async def test_api_error_message_is_reported_and_not_cached(store, clock):
    def handler(request):
        return httpx.Response(400, json={"error": {"code": 2, "message": "Invalid query"}})

    client = make_client(handler, store, clock)
    with pytest.raises(TradeAPIError, match="Invalid query") as caught:
        await client.search_and_fetch(PAYLOAD)
    assert caught.value.status_code == 400


@pytest.mark.parametrize(
    "echo",
    [
        "bad header Cookie: POESESSID={sid}; path=/",
        "session {sid} is invalid",
        'cookies {{"poesessid": "{sid}"}}',
        "POESESSID%3D{quoted}",
        "expired POESESSID=another-session-value",
    ],
)
async def test_error_never_leaks_session_id(store, clock, caplog, echo):
    session_id = "s3cret/value+1"
    message = echo.format(sid=session_id, quoted="s3cret%2Fvalue%2B1")

    def handler(request):
        assert request.headers["cookie"] == f"POESESSID={session_id}"
        return httpx.Response(400, json={"error": {"code": 2, "message": message}})

    client = make_client(handler, store, clock, poe2_poesessid=session_id)
    with caplog.at_level(logging.DEBUG), pytest.raises(TradeAPIError) as caught:
        await client.search_and_fetch(PAYLOAD)
    logging.getLogger("test").error("failed", exc_info=caught.value)
    output = "".join(traceback.format_exception(caught.value)) + caplog.text
    assert "***" in str(caught.value)
    for leaked in ("s3cret", "value+1", "value%2B1", "another-session-value"):
        assert leaked not in output


def test_httpcore_debug_log_is_disabled(caplog):
    with caplog.at_level(logging.DEBUG):
        assert not logging.getLogger("httpcore.http11").isEnabledFor(logging.DEBUG)


async def test_connection_error_never_leaks_session_id(store, clock):
    def handler(request):
        raise httpx.LocalProtocolError(f"Illegal header value {request.headers['cookie']}")

    client = make_client(handler, store, clock, poe2_poesessid="s3cret")
    with pytest.raises(TradeAPIError) as caught:
        await client.get_leagues()
    assert "s3cret" not in "".join(traceback.format_exception(caught.value))


async def test_stats_are_cached_for_a_day(store, clock):
    calls = []
    groups = [{"id": "explicit", "entries": [{"id": "explicit.a", "text": "# to Spirit"}]}]

    def handler(request):
        calls.append(request.url.path)
        return httpx.Response(200, json={"result": groups})

    client = make_client(handler, store, clock)
    assert await client.get_stats() == groups
    clock.now += 24 * 3600 - 1
    assert await client.get_stats() == groups
    assert calls == ["/api/trade2/data/stats"]
    clock.now += 1
    await client.get_stats()
    assert len(calls) == 2


async def test_leagues_are_filtered_and_cached(store, clock):
    calls = []

    def handler(request):
        calls.append(request)
        leagues = [{"id": "A", "realm": "poe2"}, {"id": "B", "realm": "pc"}]
        return httpx.Response(200, json={"result": leagues})

    client = make_client(handler, store, clock)
    for _ in range(2):
        assert [league["id"] for league in await client.get_leagues()] == ["A"]
    assert len(calls) == 1


SCOUT_ITEMS = [
    {"ApiId": "divine", "Name": None, "Type": None, "CurrentPrice": 400},
    {"ApiId": "chaos", "Name": None, "Type": None, "CurrentPrice": None},
    {"ApiId": None, "Name": "Igniferis", "Type": "Crimson Amulet", "CurrentPrice": 3},
    {"ApiId": None, "Name": "Twin", "Type": "Gold Ring", "CurrentPrice": 1},
    {"ApiId": None, "Name": "Twin", "Type": "Iron Ring", "CurrentPrice": 2},
]


def scout(store, calls, status=200):
    def handler(request):
        calls.append(str(request.url))
        if status != 200:
            return httpx.Response(status)
        if request.url.path.endswith("/Leagues"):
            names = [("Old", False), ("HC New", True), ("New", True)]
            return httpx.Response(200, json=[{"Value": n, "IsCurrent": c} for n, c in names])
        return httpx.Response(200, json=SCOUT_ITEMS)

    return ScoutClient(store, httpx.AsyncClient(transport=httpx.MockTransport(handler)))


async def test_scout_rates_and_uniques_share_one_cached_request(store, clock):
    calls = []
    client = scout(store, calls)
    assert await client.get_currency_rates("Standard") == {"divine": 400.0, "exalted": 1.0}
    assert await client.get_unique_price("Standard", "igniferis") == 3
    assert await client.get_unique_price("Standard", "Twin", "Iron Ring") == 2
    assert await client.get_unique_price("Standard", "Twin") is None
    assert await client.get_unique_price("Standard", "Missing") is None
    assert calls == ["https://api.poe2scout.com/poe2/Leagues/Standard/Items"]
    clock.now += 301
    await client.get_items("Standard")
    assert len(calls) == 2


@pytest.mark.parametrize(
    ("league", "expected"),
    [
        ("標準模式", "Standard"),
        ("專家模式", "Hardcore"),
        ("瓦爾克拉斯征服者", "New"),
        ("專家模式 瓦爾克拉斯征服者", "HC%20New"),
    ],
)
async def test_scout_maps_tw_leagues(store, league, expected):
    calls = []
    await scout(store, calls).get_items(league)
    assert calls[-1].endswith(f"/Leagues/{expected}/Items")


async def test_scout_failure_raises(store):
    with pytest.raises(ScoutError):
        await scout(store, [], status=500).get_items("Standard")
