"""端對端測試：真實的應用程式與 SQLite，只以 MockTransport 取代所有外部 API。"""

import asyncio
import base64
import json
import logging
import re
import shutil
import sqlite3
import subprocess
from io import BytesIO
from pathlib import Path
from urllib.parse import quote

import httpx
import pytest
import uvicorn
from fastapi.testclient import TestClient
from PIL import Image
from uvicorn.logging import AccessFormatter

from poe2_pricer.config import Settings, get_settings
from poe2_pricer.trade.cache import SQLiteStore
from poe2_pricer.web.app import MAX_IMAGE_BYTES, MAX_IMAGES, MAX_TOTAL_BYTES, create_app
from tests.screenshots import draw_tooltip, encode, scene

# 含特殊字元，讓原值與 URL 編碼形式不同
API_KEY = "sk-e2e/api+key="
SESSION_ID = "e2e/sess+id="
LEAGUE = "Test League"

RARE_RING = """\
Item Class: Rings
Rarity: Rare
Dread Loop
Sapphire Ring
--------
Item Level: 75
--------
+28% to Cold Resistance (implicit)
--------
+92 to maximum Life
+40% to Fire Resistance
+30 to maximum Mana
Totally unknown modifier 5"""

UNIQUE_BELT = """\
Item Class: Belts
Rarity: Unique
Headhunter
Heavy Belt
--------
Item Level: 80
--------
+52 to maximum Life"""

DIVINE_ORB = "Rarity: Currency\nDivine Orb\n--------\nStack Size: 3/10"

VISION_ITEMS = [
    {
        "name": "Vast Sapphire Ring of the Fox",
        "base_type": "Vast Sapphire Ring of the Fox",
        "rarity": "Magic",
        "item_level": 60,
        "mods": [{"text": "+50 to maximum Life"}],
    },
    {
        "name": "恐懼 足跡",
        "base_type": "皮革長靴",
        "rarity": "稀有",
        "mods": [{"text": "+45 最大生命"}, {"text": "+20% 火焰抗性"}],
    },
]

# 小圖會原樣送往 Vision，因此可用內容對應模擬的辨識結果
TWO_ITEMS = encode(Image.new("RGB", (8, 8), "red"))
UNREADABLE = encode(Image.new("RGB", (8, 8), "green"))
ECHO = encode(Image.new("RGB", (8, 8), "blue"))

STATS = {
    "www.pathofexile.com": [
        ("explicit.per_str", "#% increased Damage per 10 Strength"),
        ("explicit.life", "# to maximum Life"),
        ("explicit.mana", "# to maximum Mana"),
        ("explicit.fire", "#% to Fire Resistance"),
        ("explicit.cold", "#% to Cold Resistance"),
        ("implicit.cold", "#% to Cold Resistance"),
    ],
    "pathofexile.tw": [("explicit.life", "#最大生命"), ("explicit.fire", "#%火焰抗性"),
                      ("explicit.per_str", "每10點力量增加#%傷害")],
}  # fmt: skip
ITEMS = {
    "www.pathofexile.com": [
        {"type": "Ring"},
        {"type": "Sapphire Ring"},
        {"type": "Divine Orb"},
        {"type": "Heavy Belt", "name": "Headhunter", "flags": {"unique": True}},
    ],
    "pathofexile.tw": [{"type": "皮革長靴"}],
}
STATIC = {
    "www.pathofexile.com": [{"id": "divine", "text": "Divine Orb"}],
    "pathofexile.tw": [{"id": "divine", "text": "神聖石"}],
}
SCOUT_ITEMS = [
    {"ApiId": "divine", "Name": None, "Type": None, "CurrentPrice": 400},
    {"ApiId": None, "Name": "Headhunter", "Type": "Heavy Belt", "CurrentPrice": 8000},
]


class FakeWorld:
    """模擬 trade2、poe2scout 與 New API；`overrides` 以路徑片段指定替代回應。"""

    def __init__(self):
        self.requests = []
        self.overrides = {}
        self.vision = {TWO_ITEMS: VISION_ITEMS}

    def __call__(self, request):
        self.requests.append(request)
        host, path = request.url.host, request.url.path
        for fragment, response in self.overrides.items():
            if fragment in f"{host}{path}":
                return response(request) if callable(response) else response
        if host == "new-api.test":
            return self._llm(json.loads(request.content))
        if host == "api.poe2scout.com":
            return httpx.Response(200, json=SCOUT_ITEMS)
        return self._trade(request, host, path)

    def _llm(self, body):
        content = body["messages"][1]["content"]
        if isinstance(content, str):
            answer = [1, 2]
        else:
            encoded = content[1]["image_url"]["url"].partition("base64,")[2]
            answer = self.vision.get(base64.b64decode(encoded), "nonsense")
        message = {"role": "assistant", "content": json.dumps(answer)}
        choice = {"index": 0, "finish_reason": "stop", "message": message}
        return httpx.Response(
            200,
            json={
                "id": "x", "object": "chat.completion", "created": 0, "model": "m",
                "choices": [choice],
            },
        )  # fmt: skip

    def _trade(self, request, host, path):
        if path.endswith("/data/leagues"):
            leagues = [
                {"id": LEAGUE, "realm": "poe2", "text": LEAGUE},
                {"id": "PoE1", "realm": "pc", "text": "PoE1"},
            ]
            return httpx.Response(200, json={"result": leagues})
        if path.endswith("/data/stats"):
            entries = [{"id": key, "text": text} for key, text in STATS[host]]
            return httpx.Response(200, json={"result": [{"id": "all", "entries": entries}]})
        if path.endswith("/data/items"):
            return httpx.Response(200, json={"result": [{"id": "all", "entries": ITEMS[host]}]})
        if path.endswith("/data/static"):
            return httpx.Response(200, json={"result": [{"id": "all", "entries": STATIC[host]}]})
        if "/search/" in path:
            ids = [f"id{n}" for n in range(10)]
            return httpx.Response(200, json={"id": "Qid", "total": 10, "result": ids})
        assert "/fetch/" in path, f"未預期的請求：{request.url}"
        result = [
            {
                "id": item_id,
                "listing": {"price": {"amount": 1 if n < 2 else 10 + n, "currency": "exalted"}},
                "item": {},
            }
            for n, item_id in enumerate(path.rsplit("/", 1)[1].split(","))
        ]
        return httpx.Response(200, json={"result": result})

    def to(self, fragment):
        return [r for r in self.requests if fragment in f"{r.url.host}{r.url.path}"]

    def searches(self):
        return [json.loads(r.content)["query"] for r in self.to("/search/")]


@pytest.fixture
def world():
    return FakeWorld()


@pytest.fixture
def settings(tmp_path):
    return Settings(
        _env_file=None,
        new_api_base_url="http://new-api.test/v1",
        new_api_api_key=API_KEY,
        new_api_vision_model="vision",
        new_api_text_model="text",
        poe2_realm="intl",
        poe2_poesessid=SESSION_ID,
        db_path=tmp_path / "e2e.db",
    )


@pytest.fixture
def client(world, settings):
    http = httpx.AsyncClient(transport=httpx.MockTransport(world))
    with TestClient(create_app(settings, http=http), raise_server_exceptions=False) as client:
        yield client


def appraise(client, text="", images=(), **fields):
    return client.post(
        "/api/appraise",
        data={"realm": "intl", "league": LEAGUE, "text": text, **fields},
        files=[("images", (f"{n}.png", content, "image/png")) for n, content in enumerate(images)],
    )


def rarity(query):
    return query["filters"]["type_filters"]["filters"]["rarity"]["option"]


def assert_no_secrets(response):
    exposed = response.text + str(response.headers)
    for secret in (API_KEY, SESSION_ID, "Traceback", 'File "'):
        assert secret not in exposed


# --- 主流程 ---


def test_two_texts_and_one_screenshot_with_two_items(client, world, settings):
    response = appraise(client, f"{RARE_RING}\n{UNIQUE_BELT}", [TWO_ITEMS])
    assert response.status_code == 200, response.text
    assert_no_secrets(response)
    body = response.json()

    assert set(body) == {
        "batch_id", "created_at_tw", "realm", "league", "results", "rate_limit_status",
    }  # fmt: skip
    assert (body["realm"], body["league"]) == ("intl", LEAGUE)
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\+08:00", body["created_at_tw"])

    results = body["results"]
    labels = [result["item"]["source_label"] for result in results]
    assert labels == ["文字 #1", "文字 #2", "截圖 #1-A", "截圖 #1-B"]
    for result in results:
        assert result["status"] == "ok"
        # 10 筆中剔除最低 15%（2 筆 1 崇高石的釣魚單）
        assert (result["filtered_outliers"], result["sample_count"]) == (2, 8)
        assert result["currency"] == "exalted"
        assert result["quick_sell"] >= 12
        assert result["trade_url"] == (
            "https://www.pathofexile.com/trade2/search/poe2/Test%20League/Qid"
        )

    rate = body["rate_limit_status"]
    assert rate["remaining"] == 1  # 5 次額度用掉 4 次
    assert rate["limit"] == 5
    assert rate["limited"] is True  # 保留 1 次安全額度，下一次查詢必須等待
    assert 0 < rate["retry_after"] <= 10

    # 歷史紀錄：API 與 SQLite 內容一致
    batch = {key: value for key, value in body.items() if key != "rate_limit_status"}
    assert client.get("/api/history").json() == [batch]
    [stored] = SQLiteStore(settings.db_path).list_history()
    assert stored.model_dump() == batch


def test_search_payloads(client, world):
    body = appraise(client, f"{RARE_RING}\n{UNIQUE_BELT}", [TWO_ITEMS]).json()
    by_type = {query.get("type"): query for query in world.searches()}

    ring = next(q for q in world.searches() if rarity(q) == "rare" and "type" in q)
    assert ring["type"] == "Sapphire Ring"
    # New API 選了候選的第 1、2 條，門檻放寬為 85%
    assert ring["stats"][0]["filters"] == [
        {"id": "explicit.life", "value": {"min": 78.2}},
        {"id": "explicit.fire", "value": {"min": 34}},
    ]
    first = body["results"][0]
    assert first["selected_mods"] == ["+92 to maximum Life", "+40% to Fire Resistance"]
    assert [mod["stat_id"] for mod in first["item"]["mods"]] == [
        "implicit.cold", "explicit.life", "explicit.fire", "explicit.mana", None,
    ]  # fmt: skip
    assert "1 條詞綴無法對應" in first["note"]

    belt = by_type["Heavy Belt"]
    assert belt["name"] == "Headhunter"
    # 傳奇只以變動詞綴搜尋：52 位於 40–60 的 60%
    assert belt["stats"] == [
        {"type": "and", "filters": [{"id": "explicit.life", "value": {"min": 48}}]}
    ]
    assert body["results"][1]["selected_mods"] == ["+52 to maximum Life"]
    assert "to maximum Life 52 (40–60, 60% Roll)" in body["results"][1]["note"]
    assert "參考價約 8000 崇高石" in body["results"][1]["note"]

    # 魔法物品由名稱推得基底
    magic = next(q for q in world.searches() if rarity(q) == "magic")
    assert magic["type"] == "Sapphire Ring"

    # 國際服搭配中文截圖：詞綴仍可對應，但市集不認得中文基底
    [chinese] = [query for query in world.searches() if "type" not in query]
    assert {f["id"] for f in chinese["stats"][0]["filters"]} == {"explicit.life", "explicit.fire"}
    assert "無法確認基底" in body["results"][3]["note"]


@pytest.mark.parametrize("realm", ["intl", "tw"])
def test_minimum_uses_the_rolled_value_instead_of_the_fixed_number(client, world, realm):
    base, mod = ("Sapphire Ring", "每 10 點力量增加 3% 傷害")
    if realm == "tw":
        base = "皮革長靴"
    text = f"Rarity: Rare\nX\n{base}\n--------\nItem Level: 1\n--------\n{mod}"
    [result] = appraise(client, text, realm=realm).json()["results"]
    assert result["item"]["mods"][0]["value"] == 3
    [query] = world.searches()
    assert query["stats"][0]["filters"] == [{"id": "explicit.per_str", "value": {"min": 2.55}}]


def test_mixed_language_mods_are_matched_individually(client, world):
    text = (
        "Rarity: Rare\nX\nSapphire Ring\n--------\nItem Level: 1\n--------\n"
        "+92 to maximum Life\n+40% 火焰抗性\n+30 to maximum Mana"
    )
    [result] = appraise(client, text).json()["results"]
    assert [(mod["stat_id"], mod["value"]) for mod in result["item"]["mods"]] == [
        ("explicit.life", 92), ("explicit.fire", 40), ("explicit.mana", 30),
    ]  # fmt: skip
    assert len(world.to("/data/stats")) == 2


def test_unique_search_is_relaxed_once_when_rolls_are_too_strict(client, world):
    def search(request):
        strict = "stats" in json.loads(request.content)["query"]
        ids = ["a", "b"] if strict else [f"id{n}" for n in range(10)]
        body = {"id": "Strict" if strict else "Relaxed", "total": len(ids), "result": ids}
        return httpx.Response(200, json=body)

    world.overrides["/search/"] = search
    [result] = appraise(client, UNIQUE_BELT).json()["results"]
    strict, relaxed = world.searches()
    assert strict.pop("stats")
    assert relaxed == strict and relaxed["name"] == "Headhunter"
    assert (result["status"], result["sample_count"]) == ("ok", 8)
    assert result["trade_url"].endswith("/Relaxed")
    assert result["selected_mods"] == []  # 只列出實際用於搜尋的詞綴
    assert "掛單僅 2 筆，已降級為傳奇名稱搜尋" in result["note"]
    assert "52 (40–60, 60% Roll)" in result["note"]


def test_history_is_newest_first_and_deletable(client):
    ids = [appraise(client, UNIQUE_BELT).json()["batch_id"] for _ in range(3)]
    assert [batch["batch_id"] for batch in client.get("/api/history").json()] == ids[::-1]

    deleted = client.delete(f"/api/history/{ids[1]}")
    assert (deleted.status_code, deleted.json()) == (200, {"deleted": True, "batch_id": ids[1]})
    assert [b["batch_id"] for b in client.get("/api/history").json()] == [ids[2], ids[0]]
    assert client.delete(f"/api/history/{ids[1]}").status_code == 404


def test_currency_uses_reference_price_without_searching(client, world):
    [english, chinese] = appraise(
        client, f"{DIVINE_ORB}\n稀有度: 通貨\n神聖石\n--------"
    ).json()["results"]
    for result in (english, chinese):
        assert (result["status"], result["currency"]) == ("reference", "exalted")
        assert (result["ideal_price"], result["sample_count"]) == (400, 0)
    assert world.to("/search/") == []


def test_repeated_items_share_reference_data(client, world):
    appraise(client, "\n".join([RARE_RING] * 3))
    for fragment in ("/data/stats", "/data/items", "poe2scout"):
        assert len(world.to(fragment)) == 1


# --- 失敗隔離 ---


def test_failed_screenshot_is_marked_and_never_searched(client, world):
    body = appraise(client, UNIQUE_BELT, [UNREADABLE, TWO_ITEMS]).json()
    results = body["results"]
    assert [(r["item"]["source_label"], r["status"]) for r in results] == [
        ("文字 #1", "ok"), ("截圖 #1", "error"), ("截圖 #2-A", "ok"), ("截圖 #2-B", "ok"),
    ]  # fmt: skip
    assert "JSON" in results[1]["note"]
    assert (results[1]["p25"], results[1]["trade_url"]) == (None, "")
    assert len(world.to("/search/")) == 3


def test_llm_outage_falls_back_to_local_rules(client, world):
    world.overrides["new-api.test"] = httpx.Response(401, json={"error": {"message": API_KEY}})
    response = appraise(client, RARE_RING, [TWO_ITEMS])
    assert_no_secrets(response)
    ring, screenshot = response.json()["results"]
    assert ring["status"] == "ok"
    assert "+92 to maximum Life" in ring["selected_mods"]
    assert screenshot["status"] == "error"


def test_trade_failure_only_affects_its_item_and_hides_secrets(client, world):
    def fail_rares(request):
        if b'"rare"' in request.content:
            message = f"boom POESESSID={SESSION_ID} {SESSION_ID}"
            return httpx.Response(400, json={"error": {"message": message}})
        return httpx.Response(200, json={"id": "Qid", "result": []})

    world.overrides["/search/"] = fail_rares
    response = appraise(client, f"{RARE_RING}\n{UNIQUE_BELT}")
    assert response.status_code == 200
    assert_no_secrets(response)
    assert_no_secrets(client.get("/api/history"))
    ring, belt = response.json()["results"]
    assert ring["status"] == "error"
    assert "boom" in ring["note"]
    # 市集沒有掛單時改用參考價，並換算為神聖石
    assert (belt["status"], belt["currency"], belt["ideal_price"]) == ("reference", "divine", 20)
    assert belt["trade_url"].endswith("/Qid")


def test_rate_limited_search_reports_wait_time(client, world):
    world.overrides["/search/"] = httpx.Response(429, headers={"Retry-After": "600"})
    body = appraise(client, f"{RARE_RING}\n{RARE_RING}").json()
    assert [r["status"] for r in body["results"]] == ["error", "error"]
    assert "限流" in body["results"][0]["note"]
    assert body["rate_limit_status"]["message"] == "限流中"
    assert body["rate_limit_status"]["retry_after"] > 590
    assert len(world.to("/search/")) == 1


def test_unexpected_error_is_contained(client, world, caplog):
    world.overrides["/data/items"] = httpx.Response(200, json={"result": [{"entries": [{}]}]})
    response = appraise(client, RARE_RING)
    assert response.status_code == 200
    assert_no_secrets(response)
    assert response.json()["results"][0]["note"] == "鑑價時發生內部錯誤"
    assert "KeyError" in caplog.text


def test_scout_outage_still_prices_items(client, world):
    world.overrides["poe2scout"] = httpx.Response(500)
    results = appraise(client, f"{RARE_RING}\n{UNIQUE_BELT}").json()["results"]
    assert [result["status"] for result in results] == ["ok", "ok"]


@pytest.mark.parametrize(
    ("text", "note"),
    [
        (RARE_RING.replace("Rare", "Quest"), "稀有度"),
        (UNIQUE_BELT.replace("Headhunter", "Nope"), "傳奇名稱"),
        ("Rarity: Rare\nA\nSapphire Ring\n--------\nItem Level: 1\n--------\nGibberish 5", "詞綴"),
        ("Rarity: Normal\nUnknown Base\n--------", "物品名稱"),
    ],
)
def test_items_without_enough_information_are_not_searched(client, world, text, note):
    [result] = appraise(client, text).json()["results"]
    assert result["status"] == "no_data"
    assert note in result["note"]
    assert world.to("/search/") == []


@pytest.mark.parametrize("encode", [str, lambda s: quote(s, safe=""), lambda s: f"POESESSID={s}"])
@pytest.mark.parametrize("secret", [API_KEY, SESSION_ID])
def test_secrets_echoed_by_successful_upstreams_are_masked(
    client, world, settings, secret, encode
):
    echoed = f"x-{encode(secret)}-y"
    normal = world._trade

    def search(request):
        response = json.loads(normal(request, request.url.host, request.url.path).content)
        headers = {
            "X-Rate-Limit-Rules": echoed,
            f"X-Rate-Limit-{echoed}": "5:10:60",
        }
        return httpx.Response(200, json=response | {"id": echoed}, headers=headers)

    world.overrides["/search/"] = search
    world.overrides["/data/leagues"] = httpx.Response(
        200, json={"result": [{"id": echoed, "realm": "poe2", "text": echoed}]}
    )
    world.vision[ECHO] = [
        {
            "name": echoed,
            "base_type": echoed,
            "rarity": "Rare",
            "mods": [{"text": "+50 to maximum Life"}, {"text": f"5 {echoed}"}],
        }
    ]
    response = appraise(client, RARE_RING, [ECHO])
    assert response.status_code == 200
    ring, screenshot = response.json()["results"]
    assert (ring["status"], screenshot["status"]) == ("ok", "ok")
    assert "***" in screenshot["item"]["name"]
    assert ring["trade_url"].startswith("https://www.pathofexile.com/trade2/search/poe2/")

    history = client.get("/api/history")
    assert len(history.json()) == 1
    leagues = client.get("/api/leagues?realm=intl")
    with sqlite3.connect(settings.db_path) as db:
        cached = db.execute("SELECT kind, key, payload FROM cache").fetchall()
        stored = db.execute("SELECT payload FROM appraisal_history").fetchall()
    assert cached and stored
    for exposed in (response.text, history.text, leagues.text, str(cached), str(stored)):
        for form in (secret, quote(secret, safe=""), quote(quote(secret, safe=""), safe="")):
            assert form.casefold() not in exposed.casefold()


@pytest.mark.parametrize("secret", [API_KEY, SESSION_ID])
def test_history_written_by_older_versions_is_masked(client, settings, secret):
    batch_id = appraise(client, UNIQUE_BELT).json()["batch_id"]
    with sqlite3.connect(settings.db_path) as db:
        [payload] = db.execute("SELECT payload FROM appraisal_history").fetchone()
        old = json.loads(payload)
        old["results"][0]["item"]["name"] = f"x {secret}"
        old["results"][0]["trade_url"] = f"https://example.test/{quote(secret, safe='')}"
        db.execute("UPDATE appraisal_history SET payload = ?", (json.dumps(old),))

    response = client.get("/api/history")
    [batch] = response.json()
    assert batch["batch_id"] == batch_id
    assert batch["results"][0]["item"]["name"] == "x ***"
    assert batch["results"][0]["trade_url"] == "https://example.test/***"
    assert secret not in response.text
    assert client.delete(f"/api/history/{batch_id}").status_code == 200


def test_cache_keys_are_hashed(client, settings):
    assert appraise(client, UNIQUE_BELT).status_code == 200
    with sqlite3.connect(settings.db_path) as db:
        rows = db.execute("SELECT kind, key FROM cache").fetchall()
    assert "poe2scout" in {kind for kind, _ in rows}
    for _, key in rows:
        assert re.fullmatch(r"[0-9a-f]{64}", key)


@pytest.mark.parametrize(
    "encode",
    [str, lambda s: quote(s, safe=""), lambda s: quote(quote(s, safe=""), safe=""),
     lambda s: s.replace("e", "%65", 1), lambda s: f"x {s} y"],
    ids=["raw", "quoted", "double-quoted", "partly-quoted", "embedded"],
)  # fmt: skip
@pytest.mark.parametrize("secret", [API_KEY, SESSION_ID])
@pytest.mark.parametrize("field", ["league", "text"])
def test_secret_in_input_is_rejected_before_any_request(
    client, world, caplog, field, secret, encode
):
    caplog.set_level("DEBUG", logger="poe2_pricer")
    world.overrides["poe2scout"] = httpx.Response(503)
    fields = {"text": UNIQUE_BELT, field: encode(secret)}
    if field == "text":
        fields["text"] = f"{UNIQUE_BELT}\n{encode(secret)}"
    response = appraise(client, images=[TWO_ITEMS], **fields)
    assert response.status_code == 400
    assert "憑證" in response.json()["detail"]
    assert world.requests == []
    assert client.get("/api/history").json() == []
    for exposed in (response.text, caplog.text):
        assert encode(secret) not in exposed


def test_scout_failures_are_logged_without_url_or_league(client, world, caplog):
    world.overrides["poe2scout"] = httpx.Response(503)
    assert appraise(client, UNIQUE_BELT, league="Private League").status_code == 200
    assert "poe2scout 回應 HTTP 503" in caplog.text
    warnings = [r.getMessage() for r in caplog.records if r.name.startswith("poe2_pricer")]
    assert warnings
    for message in warnings:
        assert "Private" not in message and "/Leagues" not in message and "http" not in message


@pytest.mark.parametrize("secret", [API_KEY, SESSION_ID])
def test_invalid_parameters_are_not_echoed(client, world, secret):
    responses = [
        appraise(client, UNIQUE_BELT, realm=secret),
        appraise(client, UNIQUE_BELT, league=secret * 20),
        client.get("/api/leagues", params={"realm": secret}),
        client.get("/api/history", params={"limit": secret}),
    ]
    for response in responses:
        assert response.status_code == 422
        for entry in response.json()["detail"]:
            assert set(entry) == {"type", "loc", "msg"}
        assert_no_secrets(response)
    assert world.requests == []


# --- 輸入驗證 ---


def test_input_validation(client, world):
    assert appraise(client, "  ").status_code == 400
    assert appraise(client, UNIQUE_BELT, realm="kr").status_code == 422
    assert appraise(client, images=[b"x"] * (MAX_IMAGES + 1)).status_code == 413
    assert world.requests == []


@pytest.mark.parametrize(
    ("images", "status", "detail"),
    [
        ([b"x" * (MAX_IMAGE_BYTES + 1)], 400, "單張截圖不可超過 30 MB"),
        ([b"x" * (MAX_TOTAL_BYTES // 3 + 1)] * 3, 413, "截圖總計不可超過 60 MB"),
        ([TWO_ITEMS, b"not an image"], 400, "截圖 #2 無法使用：不是有效的圖片或檔案已損毀"),
        ([encode(scene(300, 300))[:-5000]], 400, "截圖 #1 無法使用：不是有效的圖片或檔案已損毀"),
    ],
    ids=["too-large", "total-too-large", "not-image", "truncated"],
)
def test_unusable_images_are_rejected_before_any_request(client, world, images, status, detail):
    response = appraise(client, UNIQUE_BELT, images)
    assert (response.status_code, response.json()) == (status, {"detail": detail})
    assert world.requests == []


@pytest.mark.parametrize(
    ("text", "detail"),
    [
        (f"{UNIQUE_BELT}\n" + "x\n" * 50_000, "100,000 字元"),
        (f"{UNIQUE_BELT}\n{'物' * 1_001}", "單行"),
        ("\n".join([DIVINE_ORB] * 21), "20 件"),
    ],
    ids=["too-long", "long-line", "too-many-items"],
)
def test_oversized_text_is_rejected_before_any_request(client, world, text, detail):
    response = appraise(client, text, [TWO_ITEMS])
    assert response.status_code == 413
    assert detail in response.json()["detail"]
    assert world.requests == []


def test_items_beyond_the_limit_from_screenshots_are_reported(client, world):
    world.vision[TWO_ITEMS] = [{"name": "Divine Orb", "rarity": "Currency", "mods": []}] * 30
    results = appraise(client, DIVINE_ORB, [TWO_ITEMS]).json()["results"]
    assert [result["status"] for result in results] == ["reference"] * 20 + ["error"]
    assert "其餘 11 件未查價" in results[-1]["note"]


def test_oversized_request_body_is_cut_off(client, world):
    response = appraise(client, images=[b"x" * (MAX_TOTAL_BYTES // 2)] * 3)
    assert response.status_code == 413
    assert world.requests == []


def test_huge_screenshot_is_cropped_and_compressed_for_vision(client, world):
    image = scene(3840, 2160)
    draw_tooltip(image, 1900, 500, 680, 28)
    original = encode(image)
    assert 10 * 1024 * 1024 < len(original) < MAX_IMAGE_BYTES
    sent = []

    def vision(request):
        body = json.loads(request.content)
        content = body["messages"][1]["content"]
        if not isinstance(content, str):
            prefix, _, encoded = content[1]["image_url"]["url"].partition(";base64,")
            sent.append((prefix, base64.b64decode(encoded)))
            content[1]["image_url"]["url"] = f"x;base64,{base64.b64encode(TWO_ITEMS).decode()}"
        return world._llm(body)

    world.overrides["new-api.test"] = vision
    response = appraise(client, images=[original])
    assert response.status_code == 200, response.text
    assert [result["status"] for result in response.json()["results"]] == ["ok", "ok"]
    [(prefix, content)] = sent
    assert prefix == "data:image/jpeg"
    assert len(content) < 1024 * 1024
    with Image.open(BytesIO(content)) as output:
        assert output.width < 1500 and output.height < 1500


def test_unrecognized_text(client):
    assert appraise(client, "hello").json()["results"] == []
    labels = [
        (r["item"]["source_label"], r["status"])
        for r in appraise(client, "hello", [TWO_ITEMS]).json()["results"]
    ]
    assert labels[0] == ("文字 #1", "error")
    assert len(labels) == 3


# --- 其他端點 ---


def test_pages_and_health(client, world):
    index = client.get("/")
    assert index.status_code == 200
    assert index.headers["content-type"].startswith("text/html")
    assert '<script src="/static/app.js"' in index.text
    script = client.get("/static/app.js")
    assert script.status_code == 200
    assert "/api/appraise" in script.text
    assert '<script src="/static/image_tools.js"' in index.text
    assert client.get("/static/image_tools.js").status_code == 200
    assert client.get("/health").json() == {"status": "ok"}
    assert world.requests == []  # 啟動與頁面本身不觸發任何外部查詢


def test_leagues(client, world):
    expected = [{"id": LEAGUE, "text": LEAGUE}]
    for realm, host in (("intl", "www.pathofexile.com"), ("tw", "pathofexile.tw")):
        response = client.get(f"/api/leagues?realm={realm}")
        assert response.json() == {"realm": realm, "leagues": expected}
        assert world.requests[-1].url.host == host
    # 登入憑證只送往設定的伺服器
    assert SESSION_ID in world.requests[0].headers["cookie"]
    assert "cookie" not in world.requests[1].headers
    assert client.get("/api/leagues?realm=kr").status_code == 422


@pytest.mark.parametrize(
    ("upstream", "status"),
    [
        (httpx.Response(500, json={"error": {"message": f"x {SESSION_ID}"}}), 502),
        (httpx.Response(429, headers={"Retry-After": "600"}), 429),
        (httpx.Response(200, json={"result": [{"realm": "poe2"}]}), 500),
    ],
)
def test_league_errors_hide_secrets(client, world, upstream, status):
    world.overrides["/data/leagues"] = upstream
    response = client.get("/api/leagues?realm=intl")
    assert response.status_code == status
    assert isinstance(response.json()["detail"], str)
    assert_no_secrets(response)
    assert ("retry-after" in response.headers) == (status == 429)


@pytest.mark.skipif(not shutil.which("node"), reason="需要 Node.js")
def test_frontend_batch_races():
    script = Path(__file__).with_name("frontend_races.mjs")
    result = subprocess.run(["node", script], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr


# --- 伺服器日誌 ---


@pytest.mark.parametrize(
    "encode",
    [str, lambda s: quote(s, safe=""), lambda s: quote(quote(s, safe=""), safe=""),
     lambda s: s.replace("e", "%65", 1)],
    ids=["raw", "quoted", "double-quoted", "partly-quoted"],
)  # fmt: skip
@pytest.mark.parametrize("secret", [API_KEY, SESSION_ID])
async def test_uvicorn_logs_never_contain_secrets(settings, world, secret, encode):
    """啟動真正的 uvicorn 且刻意開啟存取日誌，模擬使用者沒有加 --no-access-log。"""
    lines = []

    class Capture(logging.Handler):
        def emit(self, record):
            lines.append(self.format(record))

    loggers = {
        "uvicorn.access": AccessFormatter("%(request_line)s %(status_code)s", use_colors=False),
        "uvicorn.error": logging.Formatter("%(message)s"),
    }
    http = httpx.AsyncClient(transport=httpx.MockTransport(world))
    config = uvicorn.Config(
        create_app(settings, http=http), port=0, log_config=None, log_level="info", access_log=True
    )
    server = uvicorn.Server(config)
    handlers = []
    for name, formatter in loggers.items():
        handlers.append(Capture())
        handlers[-1].setFormatter(formatter)
        logging.getLogger(name).addHandler(handlers[-1])
    levels = {name: logging.getLogger(name).level for name in loggers}
    task = asyncio.create_task(server.serve())
    try:
        async with asyncio.timeout(10):
            while not server.started:
                await asyncio.sleep(0.01)
            port = server.servers[0].sockets[0].getsockname()[1]
            upgrade = {
                "Connection": "Upgrade", "Upgrade": "websocket",
                "Sec-WebSocket-Version": "13", "Sec-WebSocket-Key": base64.b64encode(b"the sample nonce").decode(),
            }  # fmt: skip
            async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}") as browser:
                target = f"/api/leagues?realm={encode(secret)}"
                assert (await browser.get(target)).status_code == 422
                assert (await browser.get(target, headers=upgrade)).status_code == 403
                assert (await browser.get("/health?ok=1")).status_code == 200
    finally:
        server.should_exit = True
        await task
        for (name, level), handler in zip(levels.items(), handlers):
            logging.getLogger(name).removeHandler(handler)
            logging.getLogger(name).setLevel(level)
            assert logging.getLogger(name).filters == []  # 關閉後不殘留
    text = "\n".join(lines)
    assert "GET /health?ok=1 HTTP/1.1 200" in text  # 一般請求不受影響
    assert "***" in text and "422" in text
    assert '"WebSocket ' in text
    for form in (secret, encode(secret), quote(secret, safe="")):
        assert form.casefold() not in text.casefold()


# --- 部署 ---


def test_documented_commands_disable_access_log():
    root = Path(__file__).parents[1]
    dockerfile = (root / "Dockerfile").read_text(encoding="utf-8")
    [command] = [line for line in dockerfile.splitlines() if line.startswith("CMD ")]
    assert "--no-access-log" in json.loads(command.removeprefix("CMD "))
    readme = (root / "README.md").read_text(encoding="utf-8")
    commands = [line for line in readme.splitlines() if "uvicorn poe2_pricer" in line]
    assert commands
    assert all("--no-access-log" in line for line in commands)


def test_module_app_starts_with_container_environment(monkeypatch, tmp_path):
    """容器內 uvicorn 監聽 0.0.0.0，但 BIND_HOST 仍是通過驗證的主機位址。"""
    from poe2_pricer.web.app import app

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("BIND_HOST", "192.168.1.10")
    monkeypatch.setenv("DB_PATH", str(tmp_path / "data" / "poe2.db"))
    get_settings.cache_clear()
    try:
        with TestClient(app) as client:
            assert client.get("/health").status_code == 200
        assert (tmp_path / "data" / "poe2.db").exists()
    finally:
        get_settings.cache_clear()


def test_container_files_keep_security_settings():
    root = Path(__file__).parents[1]
    dockerfile = (root / "Dockerfile").read_text(encoding="utf-8")
    compose = (root / "docker-compose.yml").read_text(encoding="utf-8")
    assert "USER appuser" in dockerfile
    assert "${BIND_HOST:?請設定區網或Tailscale IP}:${BIND_PORT:-8088}:8088" in compose
    for setting in ("read_only: true", "cap_drop: [ALL]", "no-new-privileges:true"):
        assert setting in compose
