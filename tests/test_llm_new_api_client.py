import asyncio
import base64
import json
import logging
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime

import httpx
import pytest

from poe2_pricer.config import Settings
from poe2_pricer.llm.new_api_client import FailedItemSpec, NewApiClient
from poe2_pricer.schemas import ItemMod, ItemSpec

RING = {
    "name": "Dread Loop",
    "base_type": "Sapphire Ring",
    "rarity": "Rare",
    "item_level": 75,
    "corrupted": True,
    "mods": [{"text": "+92 to maximum Life"}, {"text": "Adds 10 to 20 Cold Damage"}],
}
BOOTS = {
    "name": "恐懼 足跡",
    "base_type": "皮革長靴",
    "rarity": "稀有",
    "item_level": None,
    "corrupted": False,
    "mods": [{"text": "增加 30% 移動速度"}],
}
STATS = [
    {"id": "light", "text": "15% increased Light Radius", "value": 15},
    {"id": "life", "text": "+100 to maximum Life", "value": 100},
    {"id": "thorns", "text": "500 Thorns damage", "value": 500},
    {"id": "fire", "text": "+40% to Fire Resistance", "value": 40},
    {"id": "speed", "text": "30% increased Movement Speed", "value": 30},
]
ITEM = ItemSpec(
    source_label="文字 #1",
    name="Dread Track",
    base_type="Leather Boots",
    rarity="Rare",
    item_level=75,
    corrupted=False,
    mods=[ItemMod(text=s["text"], value=s["value"], stat_id=s["id"]) for s in STATS],
)


def _settings(**overrides):
    values = {
        "new_api_base_url": "http://new-api.test/v1",
        "new_api_api_key": "test-key",
        "new_api_vision_model": "vision-model",
        "new_api_text_model": "text-model",
    }
    return Settings(_env_file=None, **(values | overrides))


def _client(handler, *, settings=None, timeout=5.0):
    return NewApiClient(
        settings or _settings(),
        timeout=timeout,
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )


def _reply(content, requests=None):
    """模擬 New API：以 `content` 作為模型輸出，並記錄收到的請求。"""

    def handler(request):
        if requests is not None:
            requests.append(request)
        return httpx.Response(
            200,
            json={
                "id": "x",
                "object": "chat.completion",
                "created": 0,
                "model": "m",
                "choices": [
                    {
                        "index": 0,
                        "finish_reason": "stop",
                        "message": {"role": "assistant", "content": content},
                    }
                ],
            },
        )

    return handler


def _read_timeout(request):
    raise httpx.ReadTimeout("timeout", request=request)


async def _hang(request):
    await asyncio.sleep(30)


BAD_HANDLERS = {
    "read-timeout": _read_timeout,
    "hang": _hang,
    "http-401": lambda r: httpx.Response(401, json={"error": {"message": "test-key"}}),
    "html": lambda r: httpx.Response(200, html="<html>login</html>"),
    "empty-object": lambda r: httpx.Response(200, json={}),
    "no-choices": lambda r: httpx.Response(200, json={"choices": []}),
    "null-content": _reply(None),
    "prose": _reply("抱歉，我無法處理。"),
    "truncated": _reply('[{"name": "Dre'),
    "not-array": _reply('{"items": []}'),
}


@pytest.fixture(params=BAD_HANDLERS.values(), ids=BAD_HANDLERS.keys())
def bad_client(request):
    return _client(request.param, timeout=1.0)


async def test_single_item_image():
    requests = []
    client = _client(_reply(json.dumps([RING]), requests))
    [item] = await client.extract_items_from_image(b"png-bytes", "image/png", 1)

    assert item.source_label == "截圖 #1"
    assert (item.name, item.rarity, item.item_level) == ("Dread Loop", "Rare", 75)
    assert item.corrupted is True
    assert [mod.value for mod in item.mods] == [92, 15]

    [request] = requests
    assert request.url == "http://new-api.test/v1/chat/completions"
    assert request.headers["authorization"] == "Bearer test-key"
    body = json.loads(request.content)
    assert body["model"] == "vision-model"
    encoded = base64.b64encode(b"png-bytes").decode()
    assert body["messages"][1]["content"][1]["image_url"]["url"] == (
        f"data:image/png;base64,{encoded}"
    )


async def test_multiple_items_image_with_code_fence():
    content = f"```json\n{json.dumps([RING, BOOTS], ensure_ascii=False)}\n```"
    items = await _client(_reply(content)).extract_items_from_image(b"x", "image/png", 2)
    assert [item.source_label for item in items] == ["截圖 #2-A", "截圖 #2-B"]
    assert [item.name for item in items] == ["Dread Loop", "恐懼 足跡"]
    assert items[1].rarity == "Rare"


@pytest.mark.parametrize(
    ("text", "value", "minimum"),
    [
        ("Adds -10 to 20 Cold Damage", 5, 4.25),
        ("附加 -10 至 20 冰冷傷害", 5, 4.25),
        ("-10 to -5 Physical Damage taken", -7.5, -8.625),
    ],
)
async def test_vision_negative_range_value_and_minimum(text, value, minimum):
    client = _client(_reply(json.dumps([RING | {"mods": [{"text": text}]}])))
    [item] = await client.extract_items_from_image(b"x", "image/png", 1)
    assert item.mods[0].value == value
    [stat] = await client.select_key_mods(item, [{"text": text}])
    assert stat["min"] == pytest.approx(minimum)


async def test_more_than_26_items_have_unique_labels():
    items = await _client(_reply(json.dumps([RING] * 28))).extract_items_from_image(
        b"x", "image/png", 1
    )
    assert [item.source_label for item in items[25:]] == [
        "截圖 #1-Z",
        "截圖 #1-AA",
        "截圖 #1-AB",
    ]


@pytest.mark.parametrize("bad", [{"name": "x"}, "text", None, RING | {"name": "", "base_type": None}])
async def test_one_malformed_item_does_not_affect_others(bad):
    items = await _client(_reply(json.dumps([RING, bad]))).extract_items_from_image(
        b"x", "image/png", 1
    )
    assert not isinstance(items[0], FailedItemSpec)
    assert isinstance(items[1], FailedItemSpec)
    assert items[1].source_label == "截圖 #1-B"
    assert items[1].error


async def test_image_failures_are_reported_as_one_failed_item(bad_client):
    [item] = await bad_client.extract_items_from_image(b"x", "image/png", 3)
    assert isinstance(item, FailedItemSpec)
    assert item.source_label == "截圖 #3"
    assert item.error and "test-key" not in item.error


def _echo_key(request):
    message = f"Incorrect API key provided: {request.headers['authorization']}"
    return httpx.Response(401, json={"error": {"message": message}})


def _raise_with_key(request):
    raise httpx.ConnectError(request.headers["authorization"], request=request)


@pytest.mark.parametrize("handler", [_echo_key, _raise_with_key])
async def test_api_key_never_reaches_logs_or_errors(handler, caplog):
    secret = "fake-test-key-for-redaction"
    caplog.set_level(logging.DEBUG, logger="poe2_pricer")
    client = _client(handler, settings=_settings(new_api_api_key=secret))

    [item] = await client.extract_items_from_image(b"x", "image/png", 1)
    selected = await client.select_key_mods(ITEM, STATS)

    assert isinstance(item, FailedItemSpec)
    assert "New API 請求失敗" in caplog.text
    for output in (caplog.text, item.model_dump_json(), repr(selected)):
        assert secret not in output


@pytest.mark.parametrize("handler", [_read_timeout, _hang])
async def test_timeout_has_specific_message(handler):
    [item] = await _client(handler, timeout=1.0).extract_items_from_image(
        b"x", "image/png", 1
    )
    assert item.error == "New API 請求逾時"


async def test_image_without_items_is_reported():
    [item] = await _client(_reply("[]")).extract_items_from_image(b"x", "image/png", 1)
    assert item.error == "截圖中沒有辨識到物品"


@pytest.mark.parametrize(("data", "mime"), [(b"", "image/png"), (b"x", "text/plain")])
async def test_invalid_image_is_not_sent(data, mime):
    requests = []
    [item] = await _client(_reply("[]", requests)).extract_items_from_image(data, mime, 1)
    assert isinstance(item, FailedItemSpec)
    assert requests == []


@pytest.mark.parametrize(
    "missing", ["new_api_base_url", "new_api_api_key", "new_api_vision_model"]
)
async def test_unconfigured_image_extraction(missing):
    client = NewApiClient(_settings(**{missing: ""}))
    [item] = await client.extract_items_from_image(b"x", "image/png", 1)
    assert isinstance(item, FailedItemSpec)
    assert item.error == "New API 尚未設定"


async def test_llm_selects_key_mods_and_relaxes_to_85_percent():
    requests = []
    selected = await _client(_reply("[4, 3]", requests)).select_key_mods(ITEM, STATS)
    assert [stat["id"] for stat in selected] == ["speed", "fire"]
    assert [stat["min"] for stat in selected] == pytest.approx([25.5, 34])
    assert json.loads(requests[0].content)["model"] == "text-model"
    assert all("min" not in stat for stat in STATS)


def _assert_local_selection(selected):
    assert [stat["id"] for stat in selected] == ["life", "speed", "fire"]
    assert [stat["min"] for stat in selected] == pytest.approx([85, 25.5, 34])


async def test_key_mods_fall_back_on_api_failure(bad_client):
    _assert_local_selection(await bad_client.select_key_mods(ITEM, STATS))


@pytest.mark.parametrize(
    "content", ["[]", "[1]", "[0,1,2,3,4]", "[1,1]", "[1,99]", "[-1,1]", '["1","2"]', "[true,2]"]
)
async def test_key_mods_fall_back_on_invalid_selection(content):
    _assert_local_selection(await _client(_reply(content)).select_key_mods(ITEM, STATS))


@pytest.mark.parametrize(
    "missing", ["new_api_base_url", "new_api_api_key", "new_api_text_model"]
)
async def test_key_mods_fall_back_when_unconfigured(missing):
    client = NewApiClient(_settings(**{missing: ""}))
    _assert_local_selection(await client.select_key_mods(ITEM, STATS))


async def test_local_selection_stays_between_two_and_four():
    client = NewApiClient(_settings(new_api_text_model=""))
    unranked = [{"text": f"{n} Thorns damage", "value": n} for n in (1, 3, 2)]
    assert [s["value"] for s in await client.select_key_mods(ITEM, unranked)] == [3, 2]
    resistances = [{"text": "+9% to Fire Resistance", "value": n} for n in range(6)]
    assert len(await client.select_key_mods(ITEM, resistances)) == 4


async def test_few_candidates_and_missing_values():
    client = NewApiClient(_settings())
    assert await client.select_key_mods(ITEM, []) == []
    selected = await client.select_key_mods(
        ITEM, [{"id": "life"}, {"id": "none", "text": "Cannot be Frozen"}]
    )
    assert selected == [{"id": "life", "min": 85}, {"id": "none", "text": "Cannot be Frozen"}]
    [negative] = await client.select_key_mods(ITEM, [{"id": "n", "value": -10}])
    assert negative["min"] == pytest.approx(-11.5)


async def _call_vision(client):
    [item] = await client.extract_items_from_image(b"x", "image/png", 1)
    return item


async def _call_text(client):
    return await client.select_key_mods(ITEM, STATS)


CALLS = pytest.mark.parametrize(
    ("call", "content"),
    [(_call_vision, json.dumps([RING])), (_call_text, "[4, 3]")],
    ids=["vision", "text"],
)


def _assert_succeeded(result):
    if isinstance(result, ItemSpec):
        assert not isinstance(result, FailedItemSpec)
        assert result.name == "Dread Loop"
    else:
        assert [stat["id"] for stat in result] == ["speed", "fire"]


def _assert_degraded(result):
    if isinstance(result, ItemSpec):
        assert isinstance(result, FailedItemSpec)
        assert "test-key" not in result.model_dump_json()
    else:
        _assert_local_selection(result)


def _sequence(*responses, requests):
    """依序回傳 `responses`；用盡後重複最後一個。"""

    def handler(request):
        requests.append(request)
        response = responses[min(len(requests), len(responses)) - 1]
        return response(request) if callable(response) else response

    return handler


def _error(status, message="Incorrect key test-key", **headers):
    return lambda request: httpx.Response(
        status, headers=headers, json={"error": {"message": message}}
    )


@pytest.fixture
def sleeps(monkeypatch):
    delays = []

    async def fake_sleep(delay):
        delays.append(delay)

    monkeypatch.setattr("poe2_pricer.llm.new_api_client.asyncio.sleep", fake_sleep)
    return delays


@CALLS
@pytest.mark.parametrize("effort", ["medium", "high", "", None])
async def test_reasoning_effort_in_request(call, content, effort):
    requests = []
    settings = _settings(new_api_reasoning_effort=effort)
    _assert_succeeded(await call(_client(_reply(content, requests), settings=settings)))
    [request] = requests
    body = json.loads(request.content)
    if effort:
        assert body["reasoning_effort"] == effort
    else:
        assert "reasoning_effort" not in body


@CALLS
async def test_unsupported_reasoning_effort_is_dropped(call, content, sleeps):
    requests = []
    rejected = _error(400, "Unknown parameter: reasoning_effort")
    _assert_succeeded(
        await call(_client(_sequence(rejected, _reply(content), requests=requests)))
    )
    assert ["reasoning_effort" in json.loads(r.content) for r in requests] == [True, False]
    assert sleeps == []


@CALLS
async def test_reasoning_effort_rejected_by_error_param(call, content, sleeps):
    requests = []
    error = {"message": "Unsupported parameter", "param": "reasoning_effort"}
    rejected = httpx.Response(400, json={"error": error})
    _assert_succeeded(
        await call(_client(_sequence(rejected, _reply(content), requests=requests)))
    )
    assert len(requests) == 2


@CALLS
async def test_null_response_degrades_after_single_request(call, content, sleeps):
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(200, content=b"null", headers={"content-type": "application/json"})

    _assert_degraded(await call(_client(handler, timeout=1.0)))
    assert len(requests) == 1
    assert sleeps == []


@CALLS
async def test_persistent_or_unrelated_400_degrades(call, content, sleeps):
    for message, count in (
        ("reasoning_effort test-key", 2),
        ("bad request", 1),
        ("Image rejected: reasoning failed", 1),
    ):
        requests = []
        _assert_degraded(
            await call(_client(_sequence(_error(400, message), requests=requests)))
        )
        assert len(requests) == count


@CALLS
@pytest.mark.parametrize(
    ("headers", "expected"),
    [
        ({}, [1, 2]),
        ({"retry-after": "3"}, [3, 3]),
        ({"retry-after": "0"}, [0, 0]),
        ({"retry-after": "3600"}, [10, 10]),
        ({"retry-after": "inf"}, [10, 10]),
        ({"retry-after": "nan"}, [1, 2]),
        ({"retry-after": "-5"}, [1, 2]),
        ({"retry-after": "soon"}, [1, 2]),
        ({"retry-after": "Wed, 21 Oct 2015 07:28:00 GMT"}, [0, 0]),
    ],
)
async def test_rate_limit_retries_then_succeeds(call, content, headers, expected, sleeps):
    requests = []
    limited = _error(429, **headers)
    handler = _sequence(limited, limited, _reply(content), requests=requests)
    _assert_succeeded(await call(_client(handler)))
    assert sleeps == expected
    assert len(requests) == 3
    assert all(json.loads(r.content)["reasoning_effort"] == "medium" for r in requests)


async def test_rate_limit_retry_after_http_date(sleeps):
    retry_at = format_datetime(datetime.now(UTC) + timedelta(seconds=6), usegmt=True)
    limited = _error(429, **{"retry-after": retry_at})
    handler = _sequence(limited, _reply("[4, 3]"), requests=[])
    _assert_succeeded(await _call_text(_client(handler)))
    [delay] = sleeps
    assert 3 < delay <= 6


@CALLS
async def test_rate_limit_exhausted_degrades_without_leaking_key(
    call, content, sleeps, caplog
):
    caplog.set_level(logging.INFO)
    requests = []
    _assert_degraded(await call(_client(_sequence(_error(429), requests=requests))))
    assert len(requests) == 3
    assert sleeps == [1, 2]
    assert "429" in caplog.text
    assert "test-key" not in caplog.text


async def test_rate_limit_exhausted_is_named_in_the_error(sleeps, caplog):
    failed = await _call_vision(_client(_sequence(_error(429), requests=[])))
    assert "New API 上游 429 限流（額度暫滿）" in failed.error
    assert "test-key" not in failed.error
    await _call_text(_client(_sequence(_error(429), requests=[])))
    assert "核心詞綴改用本地規則挑選：New API 上游 429 限流（額度暫滿）" in caplog.text
    # 其他失敗不可誤報為限流
    failed = await _call_vision(_client(_sequence(_error(503), requests=[])))
    assert "429" not in failed.error


async def test_rate_limit_wait_is_bounded_by_overall_timeout():
    requests = []
    handler = _sequence(_error(429, **{"retry-after": "10"}), requests=requests)
    async with asyncio.timeout(2):
        _assert_degraded(await _call_vision(_client(handler, timeout=0.1)))
    assert len(requests) == 1


@CALLS
@pytest.mark.parametrize("failure", [_read_timeout, _error(503)], ids=["timeout", "503"])
async def test_transient_error_is_retried_once(call, content, failure, sleeps):
    requests = []
    handler = _sequence(failure, _reply(content), requests=requests)
    _assert_succeeded(await call(_client(handler)))
    assert len(requests) == 2

    requests = []
    _assert_degraded(await call(_client(_sequence(failure, requests=requests))))
    assert len(requests) == 2
