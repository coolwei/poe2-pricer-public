"""MCP Server 測試：真實的服務與 SQLite，只以 MockTransport 取代所有外部 API。"""

import json
import re
import sys

import httpx
import pytest
from fastapi.testclient import TestClient
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.server.fastmcp.exceptions import ToolError

from poe2_pricer import mcp_server
from poe2_pricer.appraiser.service import AppraisalService
from poe2_pricer.config import Settings
from poe2_pricer.trade.cache import SQLiteStore
from poe2_pricer.web.app import create_app
from tests.test_api_e2e import (
    API_KEY,
    DIVINE_ORB,
    LEAGUE,
    RARE_RING,
    SESSION_ID,
    UNIQUE_BELT,
    FakeWorld,
)

TOOLS = [
    "poe2_appraise_text",
    "poe2_appraise_structured",
    "poe2_search_stats",
    "poe2_get_leagues_and_status",
]
RESULT_FIELDS = [
    "source_label", "name", "currency", "p25", "p75", "quick_sell", "ideal_price",
    "sample_count", "filtered_outliers", "selected_mods", "trade_url", "note", "status",
]  # fmt: skip
RING = {
    "source_label": "截圖 1 左",
    "name": "Dread Loop",
    "base_type": "Sapphire Ring",
    "rarity": "Rare",
    "mods": ["+92 to maximum Life", "+40% to Fire Resistance", "+30 to maximum Mana"],
}


@pytest.fixture
def world():
    return FakeWorld()


@pytest.fixture
def settings(tmp_path):
    """刻意設定可用的 New API，才能證明 MCP 流程不會呼叫它。"""
    return Settings(
        _env_file=None,
        new_api_base_url="http://new-api.test/v1",
        new_api_api_key=API_KEY,
        new_api_vision_model="vision",
        new_api_text_model="text",
        poe2_realm="intl",
        poe2_league=LEAGUE,
        poe2_poesessid=SESSION_ID,
        bind_host="192.168.1.10",
        db_path=tmp_path / "mcp.db",
    )


@pytest.fixture
def http(world):
    return httpx.AsyncClient(transport=httpx.MockTransport(world))


@pytest.fixture
def server(settings, http):
    return mcp_server.create_server(AppraisalService(settings, http=http), settings)


async def call(server, name, **arguments):
    [content] = await server.call_tool(name, arguments)
    for secret in (API_KEY, SESSION_ID):
        assert secret not in content.text
    return content.text


async def call_error(server, name, **arguments):
    with pytest.raises(ToolError) as caught:
        await server.call_tool(name, arguments)
    return str(caught.value)


def allow_stat_ids(world, *stat_ids):
    entries = [{"id": stat_id, "text": f"unrelated {stat_id}"} for stat_id in stat_ids]
    world.overrides["/data/stats"] = httpx.Response(200, json={"result": [{"entries": entries}]})


def history(settings):
    return SQLiteStore(settings.db_path).list_history()


async def test_unique_with_rolls_is_compact_and_never_calls_new_api(server, world):
    text = await call(server, "poe2_appraise_text", raw_text=UNIQUE_BELT)
    assert len(text) < 1200
    [result] = json.loads(text)["results"]
    assert list(result) == RESULT_FIELDS
    assert result["selected_mods"] == ["+52 to maximum Life"]
    assert result["note"].startswith("變動詞綴：to maximum Life 52 (40–60, 60% Roll)")
    assert result["trade_url"].endswith("/Qid")
    assert world.to("new-api.test") == []


async def test_relaxed_unique_note_survives_shortening(server, world):
    """降級說明必須在截短後仍看得到；所有欄位都很長時總長也不可超過上限。"""
    long_id = "Q" * 700

    def search(request):
        strict = "stats" in json.loads(request.content)["query"]
        ids = [] if strict else [f"id{n}" for n in range(10)]
        return httpx.Response(200, json={"id": long_id, "total": len(ids), "result": ids})

    world.overrides["/search/"] = search
    text = await call(server, "poe2_appraise_text", raw_text=UNIQUE_BELT)
    assert len(text) < 1200
    [result] = json.loads(text)["results"]
    assert "已降級為傳奇名稱搜尋" in result["note"]


async def test_requested_unique_mods_are_limited_to_rolled_ones(server, world):
    item = {
        "name": "Headhunter", "base_type": "Heavy Belt", "rarity": "Unique",
        "mods": ["+58 to maximum Life", "+19 to Strength", "Leech things"],
        "selected_mod_texts": ["+58 to maximum Life", "Leech things"],
    }  # fmt: skip
    text = await call(server, "poe2_appraise_structured", items=[item])
    [query] = world.searches()
    assert [f["id"] for group in query["stats"] for f in group["filters"]] == ["explicit.life"]
    assert "1 條指定詞綴不是可比對的變動詞綴" in json.loads(text)["results"][0]["note"]


# --- 工具清單 ---


async def test_only_four_compact_tools_are_registered(server):
    tools = await server.list_tools()
    assert [tool.name for tool in tools] == TOOLS
    assert await server.list_resources() == []
    assert await server.list_prompts() == []
    assert all(tool.outputSchema is None for tool in tools)
    schemas = [tool.model_dump(exclude_none=True) for tool in tools]
    assert '"title"' not in json.dumps(schemas)
    assert len(json.dumps(schemas, ensure_ascii=False)) < 2000


# --- 查價 ---


async def test_appraise_text_is_compact_and_saved(server, world, settings):
    text = await call(server, "poe2_appraise_text", raw_text=RARE_RING)
    assert len(text) < 1200
    body = json.loads(text)
    assert list(body) == ["batch_id", "created_at_tw", "results"]
    [result] = body["results"]
    assert list(result) == RESULT_FIELDS
    assert (result["name"], result["status"], result["currency"]) == ("Dread Loop", "ok", "exalted")
    assert (result["filtered_outliers"], result["sample_count"]) == (2, 8)
    assert result["quick_sell"] >= 12  # 1 崇高石的釣魚單已剔除
    assert result["trade_url"].endswith("/trade2/search/poe2/Test%20League/Qid")
    assert world.to("new-api.test") == []

    [saved] = history(settings)
    assert (saved.batch_id, saved.created_at_tw) == (body["batch_id"], body["created_at_tw"])
    assert (saved.realm, saved.league) == ("intl", LEAGUE)
    assert saved.results[0].ideal_price == result["ideal_price"]


async def test_appraise_text_handles_multiple_items(server, world):
    text = await call(
        server, "poe2_appraise_text", raw_text=f"{RARE_RING}\n{UNIQUE_BELT}\n{DIVINE_ORB}"
    )
    results = json.loads(text)["results"]
    assert [result["source_label"] for result in results] == ["文字 #1", "文字 #2", "文字 #3"]
    assert [result["status"] for result in results] == ["ok", "ok", "reference"]
    assert world.to("new-api.test") == []


async def test_appraise_structured_uses_requested_mods(server, world, settings):
    # 指定的文字可與詞綴的數值不同
    item = RING | {"selected_mod_texts": ["+30 to maximum Mana", "+41% to Fire Resistance"]}
    text = await call(server, "poe2_appraise_structured", items=[item])
    assert len(text) < 1200
    body = json.loads(text)
    [result] = body["results"]
    assert (result["source_label"], result["status"]) == ("截圖 1 左", "ok")
    assert result["selected_mods"] == ["+40% to Fire Resistance", "+30 to maximum Mana"]
    assert result["filtered_outliers"] == 2
    [query] = world.searches()
    assert query["stats"][0]["filters"] == [
        {"id": "explicit.fire", "value": {"min": 34}},
        {"id": "explicit.mana", "value": {"min": 25.5}},
    ]
    assert world.to("new-api.test") == []

    [saved] = history(settings)
    assert saved.batch_id == body["batch_id"]
    assert [mod.stat_id for mod in saved.results[0].item.mods] == [
        "explicit.life", "explicit.fire", "explicit.mana",
    ]  # fmt: skip


async def test_appraise_structured_defaults(server, world):
    items = [
        # 物件形式的詞綴、中文稀有度，以及對不到的指定詞綴改用本地規則
        RING | {
            "rarity": "稀有",
            "mods": [{"text": "+50 to maximum Life", "value": 1}, {"text": "?", "stat_id": "a.b"}],
            "selected_mod_texts": ["nope"],
        },
        # 只有名稱的通貨
        {"name": "Divine Orb", "rarity": "Currency"},
    ]  # fmt: skip
    ring, orb = json.loads(await call(server, "poe2_appraise_structured", items=items))["results"]
    assert ring["status"] == "ok"
    assert "1 條指定詞綴無法對應" in ring["note"]
    [query] = world.searches()
    assert query["stats"][0]["filters"] == [
        {"id": "explicit.life", "value": {"min": 42.5}},
    ]
    assert "1 個指定的 stat_id 不存在於此伺服器" in ring["note"]
    assert (orb["source_label"], orb["status"], orb["ideal_price"]) == ("物品 #2", "reference", 400)


async def test_requested_stat_ids_must_exist_on_the_target_realm(server, world, settings):
    # 國際服才有 explicit.mana；台服查詢不得帶入，但其他詞綴照常比對
    item = RING | {
        "mods": [
            {"text": "+92 to maximum Life", "stat_id": "explicit.life"},
            {"text": "+30 to maximum Mana", "stat_id": "explicit.mana"},
            {"text": "+40% to Fire Resistance", "stat_id": "explicit.bogus"},
        ],
    }
    [result] = json.loads(
        await call(server, "poe2_appraise_structured", items=[item], realm="tw")
    )["results"]
    assert "2 個指定的 stat_id 不存在於此伺服器" in result["note"]
    [query] = world.searches()
    assert [entry["id"] for entry in query["stats"][0]["filters"]] == [
        "explicit.life", "explicit.fire",  # 後者改由文字比對取得
    ]  # fmt: skip
    saved = history(settings)[0].results[0].item.mods
    assert [mod.stat_id for mod in saved] == ["explicit.life", None, "explicit.fire"]


async def test_requested_stat_id_reads_the_rolled_value(server, world):
    mod = {"text": "每 10 點力量增加 3% 傷害", "stat_id": "explicit.per_str"}
    await call(server, "poe2_appraise_structured", items=[RING | {"mods": [mod]}])
    [query] = world.searches()
    assert query["stats"][0]["filters"] == [{"id": "explicit.per_str", "value": {"min": 2.55}}]


@pytest.mark.parametrize("secret", [API_KEY, SESSION_ID])
async def test_secrets_in_input_are_rejected_before_any_query(server, world, settings, secret):
    calls = [
        ("poe2_appraise_text", {"raw_text": RARE_RING, "league": secret}),
        ("poe2_appraise_text", {"raw_text": f"{RARE_RING}\n{secret}"}),
        ("poe2_appraise_structured", {"items": [RING], "league": secret}),
        ("poe2_appraise_structured", {"items": [RING | {"mods": [secret]}]}),
        ("poe2_search_stats", {"keyword": secret}),
    ]
    for name, arguments in calls:
        message = await call_error(server, name, **arguments)
        assert "憑證" in message and secret not in message
    assert world.requests == []
    assert history(settings) == []


async def test_oversized_fields_are_shortened(server, world, settings):
    # 官方的搜尋 ID 內含查詢條件，實際長度約 260 字元；網址不可截短
    world.overrides["/search/"] = httpx.Response(200, json={"id": "Q" * 300, "result": ["a"] * 10})
    allow_stat_ids(world, *(f"explicit.s{n}" for n in range(4)))
    long_mods = [f"+{n} to maximum Life " + "x" * 200 for n in range(4)]
    item = {
        "source_label": "標" * 100,
        "name": "名" * 200,
        "base_type": "Sapphire Ring",
        "rarity": "Rare",
        "mods": [
            {"text": text, "stat_id": f"explicit.s{n}"} for n, text in enumerate(long_mods)
        ],
        "selected_mod_texts": long_mods,
    }
    text = await call(server, "poe2_appraise_structured", items=[item])
    assert len(text) < 1200
    [result] = json.loads(text)["results"]
    assert len(result["selected_mods"]) == 4
    assert result["trade_url"].endswith("Q" * 300)
    assert history(settings)[0].results[0].selected_mods == long_mods


@pytest.mark.parametrize(
    "league",
    ["聯" * 40, "聯" * 100, "\x01" * 100],
    ids=["league-cjk-40", "league-cjk-100", "league-control-100"],
)
@pytest.mark.parametrize("filler", ["名", '"', "\x01"], ids=["cjk", "quote", "control"])
async def test_single_result_length_is_strictly_bounded(server, world, settings, league, filler):
    """網址編碼與 JSON 跳脫都會讓長度膨脹，因此必須檢查最終序列化的結果。"""
    world.overrides["/search/"] = httpx.Response(200, json={"id": "Q" * 260, "result": ["a"] * 10})
    allow_stat_ids(world, *(f"explicit.s{n}" for n in range(4)))
    mods = [
        {"text": f"+{n}{n} to maximum Life {filler * 200}", "stat_id": f"explicit.s{n}"}
        for n in range(4)
    ]
    item = RING | {"source_label": "a" + filler * 90 + "a", "name": "a" + filler * 190 + "a"}
    item |= {"mods": mods, "selected_mod_texts": [mod["text"] for mod in mods]}
    text = await call(server, "poe2_appraise_structured", items=[item], league=league)
    assert len(text) < 1200
    [result] = json.loads(text)["results"]
    assert list(result) == RESULT_FIELDS

    # 網址只會完整保留或整個省略，歷史紀錄則一律完整
    [saved] = history(settings)
    full = saved.results[0]
    assert saved.league == league
    assert full.trade_url.endswith("Q" * 260)
    assert (full.item.name, len(full.selected_mods)) == (item["name"], 4)
    if result["trade_url"]:
        assert result["trade_url"] == full.trade_url
    else:
        assert "網址過長已省略" in result["note"]


async def test_plain_result_with_long_chinese_league(server):
    kept = json.loads(
        await call(server, "poe2_appraise_text", raw_text=RARE_RING, league="聯" * 40)
    )["results"][0]
    assert kept["trade_url"].endswith("/Qid")
    text = await call(server, "poe2_appraise_text", raw_text=RARE_RING, league="聯" * 100)
    assert len(text) < 1200


async def test_works_without_new_api_settings(tmp_path, world, http):
    settings = Settings(
        _env_file=None,
        new_api_base_url="",
        new_api_api_key="",
        new_api_vision_model="",
        new_api_text_model="",
        poe2_league=LEAGUE,
        db_path=tmp_path / "bare.db",
    )
    server = mcp_server.create_server(AppraisalService(settings, http=http), settings)
    text = await call(server, "poe2_appraise_text", raw_text=RARE_RING)
    assert json.loads(text)["results"][0]["status"] == "ok"
    assert world.to("new-api.test") == []
    assert len(history(settings)) == 1


# --- 輸入驗證與錯誤處理 ---


@pytest.mark.parametrize(
    ("name", "arguments", "expected"),
    [
        ("poe2_appraise_text", {"raw_text": "hello"}, "沒有辨識到裝備"),
        ("poe2_appraise_text", {"raw_text": RARE_RING, "realm": "kr"}, "realm"),
        ("poe2_appraise_text", {"raw_text": RARE_RING, "league": "x" * 101}, "league"),
        ("poe2_appraise_text", {"raw_text": "x" * 50_001}, "raw_text"),
        ("poe2_appraise_text", {"raw_text": "\n".join([DIVINE_ORB] * 21)}, "20"),
        ("poe2_appraise_text", {}, "raw_text"),
        ("poe2_appraise_structured", {"items": []}, "items"),
        ("poe2_appraise_structured", {"items": [RING] * 21}, "20"),
        ("poe2_appraise_structured", {"items": [RING, {"name": "x"}]}, "items.1.rarity"),
        ("poe2_appraise_structured", {"items": [{"rarity": "Rare"}]}, "base_type"),
        (
            "poe2_appraise_structured",
            {"items": [RING | {"selected_mod_texts": ["x"] * 5}]},
            "selected_mod_texts",
        ),
        (
            "poe2_appraise_structured",
            {"items": [RING | {"mods": [{"text": "x", "stat_id": "../x"}]}]},
            "items.0.mods.0.stat_id",
        ),
        ("poe2_search_stats", {"keyword": "  "}, "keyword"),
        ("poe2_get_leagues_and_status", {"realm": "kr"}, "realm"),
    ],
)
async def test_invalid_input_is_rejected_before_any_query(
    server, world, settings, name, arguments, expected
):
    assert expected in await call_error(server, name, **arguments)
    assert world.requests == []
    assert history(settings) == []


async def test_validation_errors_do_not_echo_input(server):
    message = await call_error(server, "poe2_appraise_structured", items=SESSION_ID)
    assert "items" in message
    assert SESSION_ID not in message
    item = RING | {"rarity": [API_KEY], "mods": {"x": SESSION_ID}}
    message = await call_error(server, "poe2_appraise_structured", items=[item])
    assert API_KEY not in message and SESSION_ID not in message


async def test_upstream_errors_hide_secrets(server, world, settings):
    echoed = {"error": {"message": f"boom POESESSID={SESSION_ID} {API_KEY}"}}
    world.overrides["/search/"] = httpx.Response(400, json=echoed)
    [result] = json.loads(await call(server, "poe2_appraise_text", raw_text=RARE_RING))["results"]
    assert (result["status"], result["p25"]) == ("error", None)
    assert "boom" in result["note"]
    assert API_KEY not in history(settings)[0].model_dump_json()

    world.overrides["/data/stats"] = httpx.Response(500, json=echoed)
    # 中文關鍵字使用尚未快取的台服詞綴表
    message = await call_error(server, "poe2_search_stats", keyword="生命")
    assert "boom" in message
    assert SESSION_ID not in message and API_KEY not in message


@pytest.mark.parametrize("secret", [API_KEY, SESSION_ID])
@pytest.mark.parametrize("session_realm", ["intl", "tw"])
@pytest.mark.parametrize("realm", ["intl", "tw"])
async def test_cold_cache_masks_every_secret(settings, http, world, secret, session_realm, realm):
    """首次查詢尚未經過快取，且兩個伺服器都必須遮蔽全部憑證。"""
    settings = settings.model_copy(update={"poe2_realm": session_realm})
    server = mcp_server.create_server(AppraisalService(settings, http=http), settings)
    entries = [{"id": f"explicit.{secret}", "text": f"# to maximum Life {secret}"}]
    world.overrides["/data/stats"] = httpx.Response(200, json={"result": [{"entries": entries}]})
    leagues = [{"id": f"L {secret}", "realm": "poe2"}]
    world.overrides["/data/leagues"] = httpx.Response(200, json={"result": leagues})

    for name, arguments in (
        ("poe2_search_stats", {"keyword": "maximum life"}),
        ("poe2_get_leagues_and_status", {}),
    ):
        cold = await call(server, name, realm=realm, **arguments)
        warm = await call(server, name, realm=realm, **arguments)
        assert "***" in cold
        assert cold == warm
    assert len(world.requests) == 2


@pytest.mark.parametrize("secret", [API_KEY, SESSION_ID])
@pytest.mark.parametrize("padding", [100, 104, 138, 140, 143])
async def test_secrets_crossing_the_cut_are_masked(server, world, secret, padding):
    message = {"error": {"message": "x" * padding + secret}}
    world.overrides["/data/leagues"] = httpx.Response(500, json=message)
    world.overrides["/search/"] = httpx.Response(400, json=message)
    status = await call(server, "poe2_get_leagues_and_status")
    price = await call(server, "poe2_appraise_text", raw_text=RARE_RING)
    for text in (status, price):
        assert "x" * 50 in text
        # 隨機產生的 batch_id 可能剛好含有相同的 3 個字元
        assert secret[:3] not in re.sub(r'"batch_id":"[0-9a-f]{32}"', "", text)


async def test_long_stat_text_is_masked_before_shortening(server, world):
    entries = [{"id": "explicit.a", "text": "life " + "x" * 190 + API_KEY}]
    world.overrides["/data/stats"] = httpx.Response(200, json={"result": [{"entries": entries}]})
    assert API_KEY[:3] not in await call(server, "poe2_search_stats", keyword="life")


async def test_unexpected_error_is_not_exposed(server, monkeypatch, caplog):
    def explode(_):
        raise RuntimeError(f"secret {SESSION_ID}")

    monkeypatch.setattr(mcp_server, "parse_items", explode)
    message = await call_error(server, "poe2_appraise_text", raw_text=RARE_RING)
    assert message == "伺服器內部錯誤"
    assert "RuntimeError" in caplog.text
    assert SESSION_ID not in caplog.text


# --- 詞綴搜尋與狀態 ---


async def test_search_stats(server, world):
    async def search(**arguments):
        return json.loads(await call(server, "poe2_search_stats", **arguments))

    assert await search(keyword="maximum life") == {
        "realm": "intl",
        "stats": [{"id": "explicit.life", "text": "# to maximum Life"}],
    }
    # 單字順序不拘、可直接貼上含數值的詞綴、可容忍錯字
    for keyword in ("life maximum", "+92 to maximum Life", "maximun lief"):
        assert (await search(keyword=keyword))["stats"][0]["id"] == "explicit.life"
    assert len((await search(keyword="resistance"))["stats"]) == 3
    assert len((await search(keyword="resistance", limit=2))["stats"]) == 2
    assert (await search(keyword="zzzzzzzz"))["stats"] == []
    # 未指定伺服器時依關鍵字語言選擇詞綴表
    assert await search(keyword="火焰 抗性") == {
        "realm": "tw",
        "stats": [{"id": "explicit.fire", "text": "#%火焰抗性"}],
    }
    assert len(world.to("/data/stats")) == 2  # 每個伺服器只取一次，其後都用快取


async def test_search_stats_never_returns_the_whole_table(server, world):
    entries = [{"id": f"explicit.s{n}", "text": f"#% to Resistance {n}"} for n in range(500)]
    world.overrides["/data/stats"] = httpx.Response(200, json={"result": [{"entries": entries}]})
    text = await call(server, "poe2_search_stats", keyword="resistance", limit=9999)
    assert len(text) < 1200
    body = json.loads(text)
    assert 10 <= len(body["stats"]) <= mcp_server.MAX_STATS
    assert body["truncated"] is True


@pytest.mark.parametrize("filler", ["x", "詞", '"', "\x01"], ids=["ascii", "cjk", "quote", "control"])
async def test_search_stats_length_is_strictly_bounded(server, world, filler):
    entries = [{"id": f"explicit.s{n}", "text": f"life {n} " + filler * 300} for n in range(30)]
    world.overrides["/data/stats"] = httpx.Response(200, json={"result": [{"entries": entries}]})
    text = await call(server, "poe2_search_stats", keyword="life", limit=25)
    assert len(text) < 1200
    assert json.loads(text)["truncated"] is True


async def test_league_list_length_is_bounded(server, world):
    leagues = [{"id": f"聯盟 {n} " + "x" * 40, "realm": "poe2"} for n in range(60)]
    world.overrides["/data/leagues"] = httpx.Response(200, json={"result": leagues})
    text = await call(server, "poe2_get_leagues_and_status")
    assert len(text) < 1200
    body = json.loads(text)
    assert body["truncated"] is True and body["leagues"][0] == leagues[0]["id"]
    assert body["rate_limit"]["message"] == "正常"


async def test_leagues_and_status(server, world):
    async def status():
        return json.loads(await call(server, "poe2_get_leagues_and_status"))

    assert await status() == {
        "realm": "intl",
        "default_league": LEAGUE,
        "leagues": [LEAGUE],
        "rate_limit": {"message": "正常", "limited": False},
    }
    world.overrides["/search/"] = httpx.Response(429, headers={"Retry-After": "600"})
    await call(server, "poe2_appraise_text", raw_text=RARE_RING)
    limited = (await status())["rate_limit"]
    assert limited["limited"] is True
    assert limited["retry_after"] > 590
    assert len(world.to("/data/leagues")) == 1


async def test_status_survives_league_failure(server, world):
    world.overrides["/data/leagues"] = httpx.Response(500)
    body = json.loads(await call(server, "poe2_get_leagues_and_status"))
    assert body["leagues"] == []
    assert "HTTP 500" in body["note"]
    assert body["rate_limit"]["message"] == "正常"


# --- 傳輸 ---


def rpc(client, method, params=None, **headers):
    return client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}},
        headers={"Accept": "application/json, text/event-stream", **headers},
        follow_redirects=False,
    )


def rpc_result(response):
    assert response.status_code == 200, response.text
    [data] = [line[6:] for line in response.text.splitlines() if line.startswith("data: {")]
    return json.loads(data)["result"]


def test_http_mount_shares_history_with_web(settings, http, world):
    app = create_app(settings, http=http)
    with TestClient(app, base_url="http://192.168.1.10:8088") as client:
        info = rpc_result(
            rpc(
                client,
                "initialize",
                {
                    "protocolVersion": "2025-06-18",
                    "capabilities": {},
                    "clientInfo": {"name": "test", "version": "0"},
                },
            )
        )
        assert info["serverInfo"]["name"] == "poe2-pricer"
        tools = rpc_result(rpc(client, "tools/list"))["tools"]
        assert [tool["name"] for tool in tools] == TOOLS
        assert world.requests == []  # 啟動與連線不觸發任何外部查詢

        arguments = {"name": "poe2_appraise_text", "arguments": {"raw_text": RARE_RING}}
        result = rpc_result(rpc(client, "tools/call", arguments))
        assert not result.get("isError")
        body = json.loads(result["content"][0]["text"])
        assert [batch["batch_id"] for batch in client.get("/api/history").json()] == [
            body["batch_id"]
        ]

        bad = {"name": "poe2_appraise_text", "arguments": {"raw_text": "x", "realm": SESSION_ID}}
        result = rpc_result(rpc(client, "tools/call", bad))
        assert result["isError"] is True
        assert SESSION_ID not in json.dumps(result)

        assert client.get("/mcp").status_code == 405
        assert client.get("/health").json() == {"status": "ok"}

    # 同一個 app 可重複啟動
    with TestClient(app, base_url="http://192.168.1.10:8088") as client:
        assert rpc(client, "tools/list").status_code == 200


def test_http_mount_shares_cache_and_rate_limit_with_web(settings, http, world):
    def ask(name, **arguments):
        result = rpc_result(rpc(client, "tools/call", {"name": name, "arguments": arguments}))
        return json.loads(result["content"][0]["text"])

    def web_appraise(text):
        form = {"realm": "intl", "league": LEAGUE, "text": text}
        return client.post("/api/appraise", data=form).json()

    app = create_app(settings, http=http)
    with TestClient(app, base_url="http://192.168.1.10:8088") as client:
        # 快取：一邊查過後，另一邊不再向上游查詢
        [first] = ask("poe2_appraise_text", raw_text=UNIQUE_BELT)["results"]
        [second] = web_appraise(UNIQUE_BELT)["results"]
        assert first["ideal_price"] == second["ideal_price"]
        assert len(world.to("/search/")) == len(world.to("/data/items")) == 1
        client.get("/api/leagues?realm=intl")
        assert ask("poe2_get_leagues_and_status")["leagues"] == [LEAGUE]
        assert len(world.to("/data/leagues")) == 1

        # 限流：網頁收到 429 後，MCP 立即得知且不再送出搜尋
        world.overrides["/search/"] = httpx.Response(429, headers={"Retry-After": "600"})
        assert web_appraise(RARE_RING)["rate_limit_status"]["limited"] is True
        assert len(world.to("/search/")) == 2
        assert ask("poe2_get_leagues_and_status")["rate_limit"]["retry_after"] > 590
        [blocked] = ask("poe2_appraise_text", raw_text=RARE_RING)["results"]
        assert blocked["status"] == "error"
        assert "限流" in blocked["note"]
        assert len(world.to("/search/")) == 2


def test_http_mount_rejects_foreign_hosts_and_origins(settings, http):
    with TestClient(create_app(settings, http=http), base_url="http://192.168.1.10:8088") as client:
        assert rpc(client, "tools/list", Host="evil.example:8088").status_code == 421
        assert rpc(client, "tools/list", Origin="http://evil.example").status_code == 403
        own = rpc(client, "tools/list", Origin="http://192.168.1.10:8088")
        assert own.status_code == 200


async def test_standalone_http_binds_only_to_configured_host(settings, monkeypatch):
    configs = []

    class FakeUvicorn:
        def __init__(self, config):
            configs.append(config)

        async def serve(self):
            pass

    monkeypatch.setattr("uvicorn.Server", FakeUvicorn)
    await mcp_server._serve(settings, "streamable-http")
    [config] = configs
    assert (config.host, config.port) == ("192.168.1.10", settings.bind_port)
    assert config.access_log is False


async def test_stdio_entry_point(tmp_path):
    """真實子行程；只列出工具並送出會在本地被拒絕的輸入，因此不需要網路。"""
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "poe2_pricer.mcp_server"],
        env={"DB_PATH": str(tmp_path / "stdio.db"), "POE2_POESESSID": SESSION_ID},
        cwd=tmp_path,
    )
    async with stdio_client(params) as streams, ClientSession(*streams) as session:
        await session.initialize()
        assert [tool.name for tool in (await session.list_tools()).tools] == TOOLS
        result = await session.call_tool("poe2_appraise_text", {"raw_text": SESSION_ID})
        assert result.isError
        assert "沒有辨識到裝備" in result.content[0].text
        assert SESSION_ID not in result.content[0].text
