"""傳奇變動詞綴：打包的雙語資料庫、篩選門檻，以及真實服務（外部 API 以 MockTransport 取代）。"""

import importlib.util
import json
import re
from pathlib import Path

import httpx
import pytest

from poe2_pricer.appraiser.service import AppraisalService
from poe2_pricer.appraiser.stat_matcher import StatMatcher
from poe2_pricer.appraiser.unique_rolls import (
    ROLLS_PATH,
    UniqueRolls,
    build_stat_groups,
    find_rolled_mods,
    load_unique_rolls,
    merge_filters,
    select_filters,
    to_filter,
)
from poe2_pricer.config import Settings
from poe2_pricer.parser.text_parser import parse_items, parse_mod
from tests.test_api_e2e import LEAGUE, FakeWorld

INTL, TW = "www.pathofexile.com", "pathofexile.tw"
CJK = re.compile(r"[\u3400-\u9fff]")
RANGE = re.compile(r"\(([+-]?[\d.]+)-[+-]?[\d.]+\)")

STATS = {
    INTL: [
        ("explicit.fixed", "#% less Attack Damage"),
        ("explicit.quill_speed", "#% increased Attack Speed"),
        ("explicit.dex", "# to Dexterity"),
        ("explicit.arrow", "#% increased Arrow Speed"),
        ("explicit.evasion_es", "#% increased Evasion and Energy Shield (Local)"),
        ("explicit.evasion_es_global", "#% increased Evasion and Energy Shield"),
        ("explicit.all_res", "#% to all Elemental Resistances"),
        ("explicit.bleed", "#% increased Duration of Bleeding on You"),
        ("explicit.ignite", "#% increased Ignite Duration on you"),
        ("explicit.accuracy", "# to Accuracy Rating"),
        ("explicit.cast", "#% increased Cast Speed"),
        ("explicit.cold", "Adds # to # Cold Damage"),
        ("explicit.life", "# to maximum Life"),
        ("implicit.life", "# to maximum Life"),
    ],
    TW: [("explicit.evasion_es", "增加#%閃避和能量護盾"), ("explicit.all_res", "#%全元素抗性")],
}
UNIQUES = [("Quill Rain", "Shortbow"), ("The Three Dragons", "Solid Mask"),
           ("Fixed Thing", "Shortbow"), ("Cloak of Flame", "Silk Robe"),
           ("Headhunter", "Heavy Belt")]  # fmt: skip

QUILL = """\
Item Class: Bows
Rarity: Unique
Quill Rain
Shortbow
--------
Item Level: 80
--------
100% increased Attack Speed
+{dex} to Dexterity
{arrow}% increased Arrow Speed
40% less Attack Damage"""
DRAGONS = """\
物品種類: 頭部
稀有度: 傳奇
三龍戰紀
堅固之面
--------
物品等級: 80
--------
增加{es}%閃避和能量護盾
+{res}%全元素抗性
火焰傷害的擊中可以造成感電，但不會造成點燃"""


def rows(pairs):
    return [{"id": key, "text": text} for key, text in pairs]


@pytest.fixture
def world():
    world = FakeWorld()
    items = [{"type": base, "name": name} for name, base in UNIQUES]
    tw_items = [{"type": "堅固之面", "name": "三龍戰紀"},
                {"type": "華麗護手", "name": "死亡之聲"},
                {"type": "枝條法器", "name": "死亡之聲"}]  # fmt: skip
    world.overrides |= {
        "/data/items": lambda request: httpx.Response(
            200,
            json={"result": [{"entries": items if request.url.host == INTL else tw_items}]},
        ),
        "/data/stats": lambda request: httpx.Response(
            200, json={"result": [{"entries": rows(STATS[request.url.host])}]}
        ),
        "poe2scout": httpx.Response(200, json=[]),
    }
    return world


@pytest.fixture
def appraise(world, tmp_path):
    http = httpx.AsyncClient(transport=httpx.MockTransport(world))
    service = AppraisalService(
        Settings(_env_file=None, db_path=tmp_path / "rolls.db"), http=http
    )

    async def run(text, realm="intl"):
        [result] = (await service.appraise_items(realm, LEAGUE, parse_items(text))).results
        return result

    return run


def conditions(query):
    return {
        f["id"]: f["value"] for group in query.get("stats", ()) for f in group["filters"]
    }


def filters_for(data, *lines, stats=STATS[INTL]):
    """以指定的定義（英文即可）取得裝備詞綴的篩選資料。"""
    mods = [{"kind": "explicit", "zh": mod["en"], **mod} for mod in data]
    matcher = StatMatcher([{"entries": rows(stats)}])
    rolled = find_rolled_mods(
        [parse_mod(line) for line in lines], UniqueRolls({"X": mods}).definitions("x")
    )
    found = []
    for mod in rolled:
        reading = mod.readings[0]
        found.append(to_filter(mod, reading, matcher.match(reading.text, mod_type=mod.kind)))
    return found


# --- 打包的資料庫 ---


def test_database_only_contains_bilingual_rolled_mods():
    uniques = json.loads(ROLLS_PATH.read_text(encoding="utf-8"))["uniques"]
    assert list(uniques) == sorted(uniques)
    assert len(uniques) > 500 and sum(map(bool, uniques.values())) > 450
    table = load_unique_rolls()
    for name, mods in uniques.items():
        for mod in mods:
            assert sorted(RANGE.findall(mod["en"])) == sorted(RANGE.findall(mod["zh"])), name
            assert not CJK.search(mod["en"])
            # 來源有兩條佔位文字（隨機詞綴）沒有中譯
            assert CJK.search(mod["zh"]) or mod["zh"] == mod["en"], (name, mod)
        definitions = table.definitions(name)
        assert len(definitions) == 2 * len(mods)
        assert all(definition.varies for definition in definitions)


@pytest.mark.parametrize("language", ["en", "zh"])
def test_every_mod_is_recognised_in_both_languages(language):
    table = load_unique_rolls()
    for name, mods in json.loads(ROLLS_PATH.read_text(encoding="utf-8"))["uniques"].items():
        lines = []
        for mod in mods:
            *rest, last = RANGE.sub(r"\1", mod[language]).split("\n")
            tag = " (implicit)" if mod["kind"] == "implicit" else ""
            lines += [*rest, last + tag]
        found = find_rolled_mods([parse_mod(line) for line in lines], table.definitions(name))
        assert len(found) == len(mods), name


def test_ranges_verified_against_official_listings():
    """官方掛單顯示 Quill Rain 為 10–20；編年史誤植為 20–40，更新腳本須校正。"""
    slots = [d.slots for d in load_unique_rolls().definitions("quill rain") if d.text.isascii()]
    assert slots == [((10, 20),), ((50, 100),)]


# --- 門檻 ---


def test_high_rolls_are_stricter_and_low_rolls_are_not_locked():
    data = [{"en": "+(0-100) to Dexterity"}]
    limits = {}
    for value in (100, 90, 60, 20):
        [(roll, condition)] = select_filters(filters_for(data, f"+{value} to Dexterity"))
        assert roll.percent == value
        limits[value] = condition["min"]
    assert limits == {100: 90, 90: 78, 60: 42, 20: 0}
    gaps = [value - limit for value, limit in limits.items()][:3]
    assert gaps == sorted(gaps)


def test_only_good_rolls_are_combined():
    data = [{"en": f"+(0-100) {stat}"} for stat in
            ("to Dexterity", "to Accuracy Rating", "to maximum Life")]  # fmt: skip
    found = filters_for(data, "+95 to Dexterity", "+10 to Accuracy Rating", "+70 to maximum Life")
    chosen = select_filters(found)
    assert [roll.text for roll, _ in chosen] == ["+95 to Dexterity", "+70 to maximum Life"]
    # 條件愈多放得愈寬
    [(_, alone)] = select_filters(found[:1])
    assert chosen[0][1]["min"] < alone["min"]

    low = filters_for(data, "+15 to Dexterity", "+10 to Accuracy Rating")
    assert [roll.text for roll, _ in select_filters(low)] == ["+15 to Dexterity"]


@pytest.mark.parametrize(
    ("mod", "line", "percent", "condition"),
    [
        # 官方詞綴為 increased，減少以負數表示；減少得愈少愈好
        ({"en": "(20-10)% reduced Cast Speed"}, "11% reduced Cast Speed", 90, {"min": -12}),
        # 對自己的負面效果，減少得愈多愈好，因此是上限
        ({"en": "(60-40)% reduced Duration of Bleeding on You", "lower": True},
         "58% reduced Duration of Bleeding on You", 90, {"max": -56}),
        ({"en": "(-300--200) to Accuracy Rating"}, "-210 to Accuracy Rating", 90, {"min": -222}),
        # 區間橫跨 0 時，文字的方向可能與資料庫相反
        ({"en": "(10--10)% reduced Cast Speed"}, "8% increased Cast Speed", 90, {"min": 6}),
        # 「附加 # 至 #」與市集相同，以平均值比對
        ({"en": "Adds (10-20) to (30-40) Cold Damage"}, "Adds 20 to 38 Cold Damage", 90,
         {"min": 27.8}),
        ({"en": "+(1-3) to Dexterity"}, "+3 to Dexterity", 100, {"min": 3}),
        ({"en": "+(10-20) to Dexterity"}, "+25 to Dexterity", 100, {"min": 24}),  # 超出區間
    ],
)  # fmt: skip
def test_direction_and_rounding(mod, line, percent, condition):
    [(roll, chosen)] = select_filters(filters_for([mod], line))
    assert (roll.percent, chosen) == (percent, condition)


def official_matcher():
    """由資料庫的英文詞綴產生 increased 寫法的官方詞綴表，模擬 reduced 需要反轉的情況。"""
    texts = {}
    for name in database():
        for definition in load_unique_rolls().definitions(name):
            if definition.text.isascii():
                text = RANGE.sub("#", definition.text).replace("+#", "#").replace("\n", " ")
                text = text.replace("reduced", "increased").replace(" less ", " more ")
                texts.setdefault((definition.kind, text), f"{definition.kind}.s{len(texts)}")
    return StatMatcher([{"entries": [{"id": i, "text": t} for (_, t), i in texts.items()]}])


def database():
    return json.loads(ROLLS_PATH.read_text(encoding="utf-8"))["uniques"]


# 每條「減少」或標記為愈低愈好的詞綴，以原文數字表示較好的一端；逐條人工確認。
SMALLER_NUMBER_IS_BETTER = {
    "(100-150)% increased Charges per use",
    "(15-25)% of Damage taken from Hits bypasses Energy Shield if Energy Shield is below half",
    "(5-10)% increased Cost of Skills for each 200 total Mana Spent Recently",
    "Attack Projectiles Return if they Pierced at least (2-4) times",
    "Enemies in your Presence Gain (6-12)% of Damage as Extra Chaos Damage",
    "Favours at Ritual Altars in Area costs (10-15)% increased Tribute",
    "Gain 1 Explosive Rhythm every (1-2) time you use a Grenade Skill\n"
    "Remove all Explosive Rhythm on reaching 10 to gain Explosive Fervour for 10 Seconds",
    "Gain a random Charge on reaching Maximum Rage, no more than once every (3-6) seconds",
    "Hits against you Break Armour equal to (40-60)% of Physical Damage",
    "Minions Revive (50-30)% slower",
    "Skills have (-2--1) seconds to Cooldown",
    "Take (25-100)% of Mana Costs you pay for Skills as Physical Damage",
    "You take (0-20)% of damage from Blocked Hits",
    "You take (25-40)% of damage from Blocked Hits",
}
LARGER_REDUCTION_IS_BETTER = re.compile(
    r"on you$|Charges per use$|Charges used$|Corrupted Blood$|while you are Chilled$"
    r"|Detonation Time$|Deliriousness to Players$|^Ice Crystals",
    re.I,
)


def expected_best(english):
    first, last = map(float, re.search(r"\(([+-]?[\d.]+)-([+-]?[\d.]+)\)", english).groups())
    if re.search(r"reduced|less ", english):
        larger = bool(LARGER_REDUCTION_IS_BETTER.search(english))
    else:
        larger = english not in SMALLER_NUMBER_IS_BETTER
    return (max if larger else min)(first, last), (min if larger else max)(first, last)


@pytest.mark.parametrize("language", ["en", "zh"])
def test_every_reversed_mod_has_the_right_direction(language):
    """全部「減少」、`lower` 與反向書寫的詞綴：較好的一端必為 100%，門檻不得排除自己。"""
    matcher = official_matcher()
    checked = set()
    for name, mods in database().items():
        table = load_unique_rolls().definitions(name)
        for mod in mods:
            first, last = map(float, re.search(r"\(([+-]?[\d.]+)-([+-]?[\d.]+)\)", mod["en"]).groups())
            if not (mod.get("lower") or first > last or re.search("reduced|less ", mod["en"])):
                continue
            if "[" in mod["en"]:  # 來源的佔位文字
                continue
            checked.add(mod["en"])
            best, worst = expected_best(mod["en"])
            for number, percent in ((best, 100), (worst, 0)):
                line = re.sub(r"\([^()]*\)", f"{number:g}", mod[language]).replace("\n", " ")
                [rolled] = [
                    r
                    for r in find_rolled_mods([parse_mod(line)], table)
                    if r.kind == mod["kind"]
                ]
                reading = next(r for r in rolled.readings if not CJK.search(r.text))
                match = matcher.match(reading.text, mod_type=rolled.kind)
                roll = to_filter(rolled, reading, match)
                assert roll.percent == percent, (name, line)
                condition = roll.condition(0.1)
                assert condition.get("min", roll.value) <= roll.value, (name, line)
                assert condition.get("max", roll.value) >= roll.value, (name, line)
                # 上下界的方向必須朝向較差的一端
                assert ("min" in condition) == (roll.best > roll.worst), (name, line)
    assert len(checked) > 60


@pytest.mark.parametrize(
    "line", ["{}% reduced Ignite Duration on you", "減少{}%你身上的點燃持續時間"]
)
def test_cloak_of_flame_prefers_the_larger_reduction(line):
    matcher = official_matcher()
    found = {}
    for value in (50, 30):
        [rolled] = find_rolled_mods(
            [parse_mod(line.format(value))], load_unique_rolls().definitions("Cloak of Flame")
        )
        reading = next(r for r in rolled.readings if not CJK.search(r.text))
        roll = to_filter(rolled, reading, matcher.match(reading.text, mod_type=rolled.kind))
        found[value] = (roll.percent, select_filters([roll])[0][1])
    # 官方詞綴為 increased，因此減少 50% 是 -50，條件為「不高於」
    assert found == {50: (100, {"max": -48}), 30: (0, {"max": -30})}


def test_annotated_range_overrides_the_database():
    data = [{"en": "+(10-20) to Dexterity"}]
    [roll] = filters_for(data, "+45(30-50) to Dexterity")
    assert roll.describe() == "45 (30–50, 75% Roll)"
    [roll] = filters_for([], "18(10-20)% increased Attack Speed")  # 資料庫未收錄
    assert roll.describe() == "18 (10–20, 80% Roll)"


def test_socketed_mods_and_other_duplicates_are_ignored():
    data = [{"en": "+(60-90) to maximum Life"}, {"en": "+(10-20) to maximum Life",
                                                 "kind": "implicit"}]  # fmt: skip
    lines = ["+80 to maximum Life (rune)", "+15 to maximum Life (implicit)", "+75 to maximum Life"]
    found = filters_for(data, *lines)
    assert [(roll.text, roll.stat_ids[0]) for roll in found] == [
        ("+15 to maximum Life (implicit)", "implicit.life"),
        ("+75 to maximum Life", "explicit.life"),
    ]


@pytest.mark.parametrize("tag", ["implicit", "enchant", "rune", "crafted", "固定", "附魔", "unknown"])
def test_conflicting_mod_type_is_never_matched(tag):
    data = [{"en": "+(10-20) to Dexterity"}]
    assert filters_for(data, f"+19 to Dexterity ({tag})") == []
    assert filters_for(data, f"+19(10-20) to Dexterity ({tag})") == []
    assert len(filters_for(data, "+19 to Dexterity")) == 1
    assert len(filters_for(data, "+19 to Dexterity (explicit)")) == 1


def test_same_stat_is_summed_and_indistinguishable_stats_use_count():
    data = [{"en": "+(10-20) to Dexterity"}, {"en": "+(30-40) to Dexterity"}]
    [merged] = merge_filters(filters_for(data, "+18 to Dexterity", "+38 to Dexterity"))
    assert (merged.value, merged.worst, merged.best) == (56, 40, 60)

    es = [{"en": "(40-60)% increased Evasion and Energy Shield"}]
    chosen = select_filters(filters_for(es, "60% increased Evasion and Energy Shield"))
    [group] = build_stat_groups(chosen)
    assert (group["type"], group["value"]) == ("count", {"min": 1})
    assert {f["id"] for f in group["filters"]} == {
        "explicit.evasion_es", "explicit.evasion_es_global",
    }  # fmt: skip


# --- 完整流程 ---


async def test_fixed_mods_never_reach_the_search(appraise, world):
    result = await appraise(QUILL.format(dex=19, arrow=95))
    [query] = world.searches()
    assert (query["name"], query["type"]) == ("Quill Rain", "Shortbow")
    assert conditions(query) == {"explicit.dex": {"min": 17}, "explicit.arrow": {"min": 86}}
    assert result.selected_mods == ["+19 to Dexterity", "95% increased Arrow Speed"]
    assert "19 (10–20, 90% Roll)" in result.note
    assert result.trade_url.endswith("/Qid")


async def test_high_and_low_rolls_search_differently(appraise, world):
    high = await appraise(QUILL.format(dex=20, arrow=55))
    low = await appraise(QUILL.format(dex=11, arrow=55))
    first, second = map(conditions, world.searches())
    assert first == {"explicit.dex": {"min": 19}}
    assert second == {"explicit.dex": {"min": 10}}  # 全部偏低時不限縮
    assert high.selected_mods == ["+20 to Dexterity"]
    assert low.selected_mods == ["+11 to Dexterity"]
    assert "另有 1 條變動詞綴未列入條件" in high.note


async def test_advanced_copy_format_is_searched(appraise, world):
    await appraise(QUILL.format(dex="19(10-20)", arrow="95(50-100)"))
    assert conditions(world.searches()[0]) == {
        "explicit.dex": {"min": 17}, "explicit.arrow": {"min": 86},
    }  # fmt: skip


@pytest.mark.parametrize("tag", ["implicit", "enchant", "rune"])
async def test_tagged_mod_does_not_reach_the_search(appraise, world, tag):
    result = await appraise(QUILL.split("100%")[0] + f"+19 to Dexterity ({tag})")
    [query] = world.searches()
    assert "stats" not in query
    assert result.selected_mods == []


HEADHUNTER = "Rarity: Unique\nHeadhunter\nHeavy Belt\n--------\nItem Level: 80\n--------\n"


@pytest.mark.parametrize("line", ["+52(40-60) to maximum Life", "+52(40-60)最大生命"])
@pytest.mark.parametrize(
    ("mods", "matched"),
    [
        ("{} (implicit)", False),
        ("{}", True),
        ("{} (explicit)", True),
        ("+59(40-60) to maximum Life (implicit)\n--------\n{}", True),
    ],
)
async def test_annotated_mod_of_another_type_is_skipped(appraise, world, line, mods, matched):
    """市集同時有 implicit.life 與 explicit.life，但 Headhunter 的生命只有隨機屬性。"""
    result = await appraise(HEADHUNTER + mods.format(line))
    [query] = world.searches()
    assert conditions(query) == ({"explicit.life": {"min": 48}} if matched else {})
    assert len(result.selected_mods) == matched
    assert all("+52" in text for text in result.selected_mods)


async def test_annotated_mod_missing_from_the_database_is_still_used(appraise, world):
    await appraise(HEADHUNTER + "19(10-20)% increased Cast Speed")
    assert conditions(world.searches()[0]) == {"explicit.cast": {"min": 18}}


def test_dash_between_two_annotated_numbers():
    [roll] = filters_for([], "10(5-15)-20(18-22) Cold Damage", stats=[("explicit.r", "# to # Cold Damage")])
    assert roll.shown == (15, 11.5, 18.5)


@pytest.mark.parametrize("mark", ["+19(10 - 20)", "+(19)(10-20)", "+19 ( 10 – 20 )", "+19(10−20)"])
async def test_spaced_annotations_use_their_own_range(appraise, world, mark):
    result = await appraise(QUILL.split("100%")[0] + f"{mark} to Dexterity")
    assert conditions(world.searches()[0]) == {"explicit.dex": {"min": 18}}
    assert "19 (10–20, 90% Roll)" in result.note
    # 與資料庫不同的區間必須優先
    result = await appraise(QUILL.split("100%")[0] + "+45(30 - 50) to Dexterity")
    assert "45 (30–50, 75% Roll)" in result.note


async def test_cloak_of_flame_end_to_end(appraise, world):
    text = (
        "Rarity: Unique\nCloak of Flame\nSilk Robe\n--------\nItem Level: 80\n--------\n"
        "{}% reduced Ignite Duration on you"
    )
    assert "50 (30–50, 100% Roll)" in (await appraise(text.format(50))).note
    assert "30 (30–50, 0% Roll)" in (await appraise(text.format(30))).note
    assert [conditions(query)["explicit.ignite"] for query in world.searches()] == [
        {"max": -48}, {"max": -30},
    ]  # fmt: skip


@pytest.mark.parametrize(
    ("base", "english"), [("華麗護手", "Death Articulated"), ("枝條法器", "Deathrattle")]
)
async def test_tw_uniques_sharing_a_name_are_split_by_base(appraise, world, base, english):
    """「死亡之聲」是兩件傳奇：各自的詞綴只在正確的基底上視為變動詞綴。"""
    table = load_unique_rolls()
    names = ["Death Articulated", "Deathrattle"]
    own = {d.template: d for d in table.definitions(english) if CJK.search(d.text)}
    [other] = [name for name in names if name != english]
    foreign = {d.template: d for d in table.definitions(other) if CJK.search(d.text)}

    def line(definitions, excluded):
        definition = next(d for t, d in definitions.items() if t not in excluded)
        tag = "" if definition.kind == "explicit" else " (固定)"
        return RANGE.sub(r"\1", definition.text).split("\n")[0] + tag

    text = "稀有度: 傳奇\n死亡之聲\n{}\n--------\n物品等級: 80\n--------\n{}"
    result = await appraise(text.format(base, line(foreign, own)), "tw")
    assert "未辨識到變動詞綴" in result.note
    result = await appraise(text.format(base, line(own, foreign)), "tw")
    assert "未辨識到變動詞綴" not in result.note


@pytest.mark.parametrize("realm", ["intl", "tw"])
async def test_chinese_unique_uses_the_right_stats(appraise, world, realm):
    result = await appraise(DRAGONS.format(es=58, res=11), realm)
    [query] = world.searches()
    assert query["name"] == ("The Three Dragons" if realm == "intl" else "三龍戰紀")
    found = conditions(query)
    assert found.pop("explicit.evasion_es") == {"min": 56}
    # 國際服有兩個同文字的詞綴；台服測試資料只有一個
    assert found == ({"explicit.evasion_es_global": {"min": 56}} if realm == "intl" else {})
    assert result.selected_mods == ["增加58%閃避和能量護盾"]
    assert "58 (40–60, 90% Roll)" in result.note
    # 資料庫已有兩種語言，不需要向另一個伺服器取得詞綴表
    assert world.to(TW if realm == "intl" else INTL) == []


@pytest.mark.parametrize(("count", "searches"), [(0, 2), (2, 2), (3, 1)])
async def test_relaxes_to_name_search_below_three_samples(appraise, world, count, searches):
    def search(request):
        strict = "stats" in json.loads(request.content)["query"]
        ids = [f"id{n}" for n in range(count if strict else 10)]
        return httpx.Response(200, json={"id": f"Q{len(ids)}", "result": ids})

    world.overrides["/search/"] = search
    result = await appraise(QUILL.format(dex=19, arrow=95))
    assert len(world.searches()) == searches
    assert ("已降級為傳奇名稱搜尋" in result.note) == (searches == 2)
    assert bool(result.selected_mods) == (searches == 1)
    assert result.status != "no_data"


async def test_rejected_conditions_are_relaxed_but_outages_are_not_retried(appraise, world):
    def search(request):
        if "stats" in json.loads(request.content)["query"]:
            return httpx.Response(400, json={"error": {"message": "Query is too complex"}})
        return httpx.Response(200, json={"id": "Q", "result": ["a", "b", "c"]})

    world.overrides["/search/"] = search
    result = await appraise(QUILL.format(dex=19, arrow=95))
    assert "不接受變動詞綴條件，已降級" in result.note

    world.requests.clear()
    world.overrides["/search/"] = httpx.Response(500)
    assert (await appraise(QUILL.format(dex=18, arrow=95))).status == "error"
    assert len(world.searches()) == 1


async def test_name_search_when_nothing_can_be_compared(appraise, world):
    fixed = QUILL.replace("Quill Rain", "Fixed Thing").format(dex=19, arrow=95)
    result = await appraise(fixed)
    assert result.selected_mods == []
    result = await appraise(QUILL.split("100%")[0] + "40% less Attack Damage")
    assert "未辨識到變動詞綴" in result.note

    world.overrides["/data/stats"] = httpx.Response(503)
    result = await appraise(QUILL.format(dex=19, arrow=95))
    assert (result.status, result.selected_mods) == ("ok", [])
    assert "僅以名稱搜尋" in result.note
    assert all("stats" not in query for query in world.searches())


# --- 更新腳本 ---


@pytest.fixture(scope="module")
def script():
    path = Path(__file__).parents[1] / "scripts/update_unique_rolls.py"
    spec = importlib.util.spec_from_file_location("update_unique_rolls", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def card(name, *mods):
    lines = "".join(f'<div class="{kind}Mod">{text}</div>' for kind, text in mods)
    return f'<div class="d-flex border-top rounded"><span class="uniqueName">{name}</span>{lines}'


def test_script_pairs_languages_and_corrects_ranges(script):
    dash = '<span class="ndash">—</span>'
    pages = {
        "en": card("Zed", ("implicit", "Has (1—2) Charm Slots"),
                   ("explicit", f'<span class="mod-value">+(20{dash}40)</span> to Dexterity'),
                   ("explicit", "(40—20)% reduced Cast Speed"),
                   ("explicit", "40% less Attack Damage"))
              + card("Abe", ("explicit", "Cannot be Frozen")) + card("Unlisted"),
        "zh": card("澤", ("implicit", "有(1—3)個護符欄位"), ("explicit", "+(20—40)敏捷"),
                   ("explicit", "減少(40—20)%施放速度"), ("explicit", "40%更少攻擊傷害"))
              + card("亞", ("explicit", "無法被冰凍")) + card("未列"),
    }  # fmt: skip
    pob = """[[
Zed
Shortbow
Version: Pre 0.2.0
Version: Current
{version:1}{tags:attribute}+(1-2) to Dexterity
{version:2}{tags:attribute}+(10-20) to Dexterity
{tags:speed}(10-20)% reduced Cast Speed
]]"""
    result = script.build_rolls(pages, {"Zed", "Abe"}, script.parse_pob(pob))
    assert result == {
        "Abe": [],
        "Zed": [
            {"en": "Has (1-2) Charm Slots", "kind": "implicit", "zh": "有(1-2)個護符欄位"},
            {"en": "+(10-20) to Dexterity", "kind": "explicit", "zh": "+(10-20)敏捷"},
            {"en": "(20-10)% reduced Cast Speed", "kind": "explicit", "zh": "減少(20-10)%施放速度"},
        ],
    }
    text = script.serialize(result, {"A": ["x"], "B": ["y"]})
    assert text == script.serialize(dict(reversed(result.items())), {"B": ["y"], "A": ["x"]})
    assert list(json.loads(text)["uniques"]) == ["Abe", "Zed"]


def test_script_reproduces_the_bundled_format(script):
    text = ROLLS_PATH.read_text(encoding="utf-8")
    data = json.loads(text)
    assert script.serialize(data["uniques"], data["bases"]) == text
