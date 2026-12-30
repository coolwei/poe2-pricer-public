"""國際服貼上繁中裝備：打包的對照表搭配真實服務，外部 API 以 MockTransport 取代。"""

import importlib.util
import json
import time
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from poe2_pricer.appraiser.service import AppraisalService
from poe2_pricer.appraiser.zh_names import ZhNames, load_zh_names
from poe2_pricer.config import Settings
from poe2_pricer.mcp_server import create_server
from poe2_pricer.parser.text_parser import parse_mod
from poe2_pricer.trade.rate_limiter import RateLimiter
from poe2_pricer.web.app import create_app
from tests.test_api_e2e import LEAGUE, FakeWorld

INTL, TW = "www.pathofexile.com", "pathofexile.tw"

# 使用者實際貼過的裝備：（繁中名稱, 繁中基底, 詞綴, 英文名稱, 英文基底）
UNIQUES = [
    ("瓦拉庫之吼", "黃玉護符", ["增加33%獲得的充能", "使用時賦予一顆狂怒球 — 無法變動的值"],
     "Valako's Roar", "Topaz Charm"),
    ("嗜血英雄", "止血護符", ["當你開始流血時使用", "每秒獲得0.18充能"],
     "Sanguis Heroum", "Staunching Charm"),
    ("三龍戰紀", "堅固之面", ["增加40%閃避和能量護盾", "+13%全元素抗性"],
     "The Three Dragons", "Solid Mask"),
    ("赤紅短刃", "短劍", ["附加13至22物理傷害", "+5%暴擊率"], "Redbeak", "Shortsword"),
    ("通往天堂之窗", "障壁塔盾", ["賦予技能: 舉盾", "增加60%護甲值"],
     "Window to Paradise", "Barricade Tower Shield"),
]  # fmt: skip
DEATH_NAMES = [("Death Articulated", "Topaz Charm"), ("Deathrattle", "Solid Mask")]


def paste(rarity, *header, mods=()):
    return "\n".join(
        ["物品種類: 裝備", f"稀有度: {rarity}", *header, "--------", "物品等級: 80", "--------", *mods]
    )


def unique(name, base, mods=("+10%全元素抗性",)):
    return paste("傳奇", name, base, mods=mods)


def entries(*pairs, bases=()):
    return [{"type": base, "name": name, "flags": {"unique": True}} for name, base in pairs] + [
        {"type": base} for base in bases
    ]


@pytest.fixture
def world():
    world = FakeWorld()
    world.items = {
        INTL: entries(
            *((name, base) for *_, name, base in UNIQUES),
            *DEATH_NAMES,
            bases=["Sapphire Ring", "Taut Crossbow", "Tense Crossbow", "Regal Orb"],
        ),
        TW: entries(*((name, base) for name, base, *_ in UNIQUES)),
    }
    world.stats = {
        INTL: [("explicit.life", "# to maximum Life"), ("explicit.fire", "#% to Fire Resistance"),
               ("implicit.cold", "#% to Cold Resistance")],
        TW: [("explicit.life", "#最大生命"), ("explicit.fire", "#%火焰抗性"),
             ("implicit.cold", "#%冰冷抗性"), ("explicit.tw_only", "#最大魔力")],
    }  # fmt: skip

    def items(request):
        return httpx.Response(200, json={"result": [{"entries": world.items[request.url.host]}]})

    def stats(request):
        rows = [{"id": key, "text": text} for key, text in world.stats[request.url.host]]
        return httpx.Response(200, json={"result": [{"entries": rows}]})

    world.overrides |= {
        "/data/items": items,
        "/data/stats": stats,
        "poe2scout": httpx.Response(
            200,
            json=[
                {"ApiId": None, "Name": name, "Type": base, "CurrentPrice": 7}
                for *_, name, base in UNIQUES
            ],
        ),
    }
    return world


@pytest.fixture
def settings(tmp_path):
    """New API 未設定：文字查價不得依賴它。"""
    return Settings(_env_file=None, poe2_realm="intl", poe2_league=LEAGUE, db_path=tmp_path / "z.db")


@pytest.fixture(autouse=True)
def instant_limiter(monkeypatch):
    """一次查 5 件會觸發限流等待；改用假時鐘，不實際等待。"""
    now = [0.0]

    async def sleep(seconds):
        now[0] += seconds

    monkeypatch.setattr(
        "poe2_pricer.appraiser.service.RateLimiter",
        lambda: RateLimiter(clock=lambda: now[0], sleep=sleep),
    )


@pytest.fixture
def http(world):
    return httpx.AsyncClient(transport=httpx.MockTransport(world))


@pytest.fixture
def appraise(settings, http):
    with TestClient(create_app(settings, http=http)) as client:

        def send(text, realm="intl"):
            form = {"realm": realm, "league": LEAGUE, "text": text}
            return client.post("/api/appraise", data=form).json()["results"]

        yield send


# --- 對照表 ---


@pytest.mark.parametrize("case", UNIQUES, ids=lambda case: case[3])
def test_bundled_table_knows_reported_uniques(case):
    chinese, chinese_base, _, english, english_base = case
    table = load_zh_names()
    assert table.unique(chinese) == (english,)
    assert table.unique(f" {chinese} ") == (english,)
    assert table.base(chinese_base) == (english_base,)


def test_magic_base_is_the_longest_known_suffix():
    table = load_zh_names()
    assert table.magic_base("極地的七鰓鰻之暴君重劍") == table.base("暴君重劍") != ()
    assert table.magic_base("健壯的 藍玉戒指") == ("Sapphire Ring",)
    # 「藍寶石」（珠寶）出現在中間時不是基底
    assert table.magic_base("藍寶石的未知物品") == ()


def test_magic_base_lookup_is_fast_for_long_unmatched_names():
    table = load_zh_names()
    started = time.perf_counter()
    assert table.magic_base("龘" * 20_000) == ()
    assert time.perf_counter() - started < 0.2  # 逐一切片時需要數十億次字元運算
    assert table.magic_base("龘" * 20_000 + "藍玉戒指") == ("Sapphire Ring",)


def test_infer_unique_requires_a_single_candidate_on_both_sides():
    table = ZhNames.build(
        {"uniques": {"Old": "舊"}, "equipment": {"Ring": "戒指", "Belt": "腰帶"}, "others": {}}
    )
    tw = {"舊": {"戒指"}, "新": {"戒指"}}
    intl = {"Old": {"Ring"}, "New": {"Ring"}, "Other": {"Belt"}}
    assert table.infer_unique("新", tw, intl) == "New"
    assert table.infer_unique("不存在", tw, intl) is None
    assert table.infer_unique("新", tw, intl | {"New2": {"Ring"}}) is None
    assert table.infer_unique("新", tw | {"新二": {"戒指"}}, intl) is None


def load_update_script():
    path = Path(__file__).parents[1] / "scripts" / "update_zh_names.py"
    spec = importlib.util.spec_from_file_location("update_zh_names", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_update_script_is_reproducible_and_marks_inferred_names(capsys):
    script = load_update_script()

    class Source:
        """`reverse` 模擬上游檔案的項目順序改變。"""

        def __init__(self, reverse):
            self.reverse = reverse

        def get(self, url):
            chinese = "Traditional" in url
            if url.endswith("ndjson"):
                return httpx.Response(200, text="", request=httpx.Request("GET", url))
            if "uniques" in url:
                rows = [("u1", "Old", "舊")]
            else:
                rows = [("b1", "Ring", "指環"), ("b2", "Ring", "戒指"), ("b3", "Ring", "戒指"),
                        ("b4", "Belt", "腰帶甲"), ("b5", "Belt", "腰帶乙")]  # fmt: skip
            rows = rows[::-1] if self.reverse else rows
            data = {key: {"name": zh if chinese else en} for key, en, zh in rows}
            return httpx.Response(200, json=data, request=httpx.Request("GET", url))

    def group(*rows):
        return [{"id": "accessory", "entries": list(rows)}]

    official = {
        "intl": group({"type": "Belt"}, *entries(("Old", "Ring"), ("New", "Ring"))),
        "tw": group({"type": "指環"}, *entries(("舊", "戒指"), ("新", "戒指"))),
    }
    outputs = []
    for reverse in (False, True):
        data = script.build_names(*script.load_bilingual(Source(reverse)), official)
        outputs.append((json.dumps(data, ensure_ascii=False), capsys.readouterr().out))
    assert outputs[0] == outputs[1]
    data, log = json.loads(outputs[0][0]), outputs[0][1]
    assert data["equipment"] == {"Belt": "腰帶甲", "Ring": "戒指"}
    assert data["uniques"] == {"New": "新", "Old": "舊"}
    assert data["inferred"] == ["New"]
    assert "譯名不一致：Ring" in log and "依基底推定：新 → New" in log


def test_bundled_inferred_names_are_reported(appraise, world):
    table = load_zh_names()
    assert table.is_inferred("Goldshaper") and not table.is_inferred("Valako's Roar")
    world.items[INTL] += entries(("Goldshaper", "Sapphire Ring"))
    [result] = appraise(unique("塑金者", "藍玉戒指"))
    assert "Goldshaper" in result["note"] and "推定" in result["note"]


def test_untranslated_client_suffix_is_removed():
    assert parse_mod("使用時賦予一顆狂怒球 — 無法變動的值").text == "使用時賦予一顆狂怒球"


# --- 網頁 ---


def test_chinese_uniques_are_priced_on_intl(appraise, world):
    results = appraise("\n".join(unique(name, base, mods) for name, base, mods, *_ in UNIQUES))
    queries = {query["name"]: query for query in world.searches()}
    assert len(results) == len(queries) == 5
    for result, (chinese, chinese_base, _, english, english_base) in zip(results, UNIQUES):
        assert result["status"] == "ok"
        assert (result["item"]["name"], result["item"]["base_type"]) == (chinese, chinese_base)
        assert result["note"].startswith(f"已自動對應英文：{english}（{english_base}）")
        assert "參考價約 7 崇高石" in result["note"]
        assert result["trade_url"].startswith(f"https://{INTL}/trade2/search/poe2/")
        assert queries[english]["type"] == english_base
    assert world.to(TW) == []  # 對照表已收錄時不需要台服資料


def test_reference_price_is_used_when_search_fails(appraise, world):
    world.overrides["/search/"] = httpx.Response(500)
    [result] = appraise(unique("瓦拉庫之吼", "黃玉護符"))
    assert (result["status"], result["ideal_price"]) == ("reference", 7)
    assert "Valako's Roar" in result["note"]


def test_shared_translation_is_resolved_by_base(appraise, world):
    appraise(unique("死亡之聲", "堅固之面"))
    assert [query["name"] for query in world.searches()] == ["Deathrattle"]


def test_unknown_unique_gets_a_helpful_note(appraise, world):
    [result] = appraise(unique("不存在的傳奇", "黃玉護符"))
    assert result["status"] == "no_data"
    for text in ("「不存在的傳奇」", "英文對應", "改貼英文", "切換台服"):
        assert text in result["note"]
    assert world.searches() == []


def test_unlisted_unique_is_inferred_from_official_items(appraise, world):
    world.items[INTL] += entries(("Brand New", "Sapphire Ring"))
    world.items[TW] += entries(("全新傳奇", "藍玉戒指"))
    [result] = appraise(unique("全新傳奇", "藍玉戒指"))
    assert result["status"] == "ok"
    assert "Brand New" in result["note"]
    assert "推定" in result["note"]


def test_inference_survives_tw_outage(appraise, world):
    intl_items = world.overrides["/data/items"]
    world.overrides["/data/items"] = lambda request: (
        httpx.Response(500) if request.url.host == TW else intl_items(request)
    )
    [result] = appraise(unique("全新傳奇", "藍玉戒指"))
    assert result["status"] == "no_data"
    assert "切換台服" in result["note"]


def test_chinese_rare_uses_shared_stat_ids(appraise, world):
    mods = ["+25%冰冷抗性 (implicit)", "--------", "+60最大生命", "+20%火焰抗性", "+40最大魔力"]
    [result] = appraise(paste("稀有", "亡體 之環", "藍玉戒指", mods=mods))
    assert [mod["stat_id"] for mod in result["item"]["mods"]] == [
        "implicit.cold", "explicit.life", "explicit.fire",
        None,  # 只存在於台服的 stat ID 會讓國際服拒絕整個搜尋
    ]  # fmt: skip
    [query] = world.searches()
    assert query["type"] == "Sapphire Ring"
    assert {"explicit.life", "explicit.fire"} <= {f["id"] for f in query["stats"][0]["filters"]}
    assert result["item"]["base_type"] == "藍玉戒指"
    assert "已自動對應英文：Sapphire Ring" in result["note"]


def test_chinese_magic_and_normal_bases(appraise, world):
    appraise(
        paste("魔法", "健壯的 藍玉戒指", mods=["+60最大生命"]) + "\n" + paste("普通", "藍玉戒指")
    )
    assert [query["type"] for query in world.searches()] == ["Sapphire Ring"] * 2


def test_ambiguous_base_is_reported(appraise, world):
    rare, normal = appraise(
        paste("稀有", "亡體 之弩", "緊繃十字弓", mods=["+60最大生命"])
        + "\n"
        + paste("普通", "緊繃十字弓")
    )
    for result in (rare, normal):
        assert "Taut Crossbow、Tense Crossbow" in result["note"]
    assert (rare["status"], normal["status"]) == ("ok", "no_data")
    [query] = world.searches()
    assert "type" not in query


def test_tw_realm_keeps_chinese_names(appraise, world):
    [result] = appraise(unique("瓦拉庫之吼", "黃玉護符"), realm="tw")
    [query] = world.searches()
    assert (query["name"], query["type"]) == ("瓦拉庫之吼", "黃玉護符")
    assert "英文" not in result["note"]


# --- MCP ---


@pytest.mark.parametrize("case", UNIQUES, ids=lambda case: case[3])
async def test_mcp_prices_chinese_uniques_compactly(settings, http, world, case):
    world.overrides["/search/"] = httpx.Response(200, json={"id": "Q" * 300, "result": ["a"] * 10})
    chinese, base, mods, english, _ = case
    server = create_server(AppraisalService(settings, http=http), settings)
    [content] = await server.call_tool(
        "poe2_appraise_text", {"raw_text": unique(chinese, base, mods), "realm": "intl"}
    )
    assert len(content.text) < 1200
    [result] = json.loads(content.text)["results"]
    assert (result["name"], result["status"]) == (chinese, "ok")
    assert english in result["note"]
    assert result["trade_url"]
