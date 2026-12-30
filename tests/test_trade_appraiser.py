import pytest

from poe2_pricer.appraiser.estimator import build_estimate, estimate_prices
from poe2_pricer.appraiser.stat_matcher import StatMatcher, is_local_mod, normalize_mod_text
from poe2_pricer.llm.new_api_client import relax_stats
from poe2_pricer.parser.text_parser import parse_mod
from poe2_pricer.schemas import ItemMod, ItemSpec
from poe2_pricer.trade.trade2_client import Listing


def item(base_type="Gold Ring", mods=()):
    return ItemSpec(
        source_label="1",
        name="",
        base_type=base_type,
        rarity="Rare",
        item_level=80,
        corrupted=False,
        mods=list(mods),
    )


def listings(*prices):
    return [
        Listing(str(n), amount, currency, "seller", "", "", "Gold Ring")
        for n, (amount, currency) in enumerate(prices)
    ]


# --- 估價 ---


def test_bait_listings_are_removed():
    stats = estimate_prices([1, 1, 10, 12, 13, 14, 15, 16, 20, 25])
    assert stats.filtered_outliers == 2
    assert stats.sample_count == 8
    assert (stats.p25, stats.p75) == (12.75, 17)
    assert (stats.quick_sell, stats.ideal_price) == (12.11, 14.5)


def test_input_order_and_invalid_prices_do_not_matter():
    expected = estimate_prices([1, 10, 11, 12])
    assert estimate_prices([12, 0, 1, float("nan"), 11, -5, 10]) == expected


@pytest.mark.parametrize(("count", "removed"), [(1, 0), (2, 0), (3, 1), (20, 3), (100, 15)])
def test_trimmed_count(count, removed):
    stats = estimate_prices([10.0] * count)
    assert (stats.filtered_outliers, stats.sample_count) == (removed, count - removed)
    assert stats.quick_sell == 10  # 不低於剔除後的最低價


def test_no_prices():
    stats = estimate_prices([])
    assert (stats.p25, stats.quick_sell, stats.sample_count) == (None, None, 0)


def test_estimate_converts_mixed_currencies():
    rates = {"exalted": 1.0, "divine": 400.0}
    offers = listings(
        (1, "exalted"), (400, "exalted"), (1, "divine"), (2, "divine"), (2, "divine"),
        (800, "exalted"), (3, "divine"), (5, "mystery"),
    )  # fmt: skip
    result = build_estimate(item(), offers, trade_url="https://x", rates=rates)
    assert result.currency == "divine"
    assert (result.filtered_outliers, result.sample_count) == (2, 5)
    assert result.ideal_price == 2
    assert result.status == "ok"
    assert "1 筆報價因缺少匯率未計入" in result.note


def test_estimate_without_rates_uses_most_common_currency():
    offers = listings((5, "chaos"), (6, "chaos"), (1, "divine"))
    result = build_estimate(item(), offers, trade_url="https://x")
    assert (result.currency, result.sample_count) == ("chaos", 2)
    assert result.status == "low_confidence"


def test_estimate_without_listings():
    result = build_estimate(item(), [], trade_url="https://x")
    assert (result.status, result.p25) == ("no_data", None)


# --- 詞綴比對 ---


def group(stat_type, *entries):
    return {
        "id": stat_type,
        "entries": [{"id": f"{stat_type}.{key}", "text": text} for key, text in entries],
    }


@pytest.fixture(scope="module")
def english():
    return StatMatcher(
        [
            group("pseudo", ("life", "+# total maximum Life")),
            group(
                "explicit",
                ("life", "# to maximum Life"),
                ("mana", "# to maximum Mana"),
                ("fire", "#% to Fire Resistance"),
                ("cold", "#% to Cold Resistance"),
                ("adds_fire", "Adds # to # Fire Damage"),
                ("move", "#% increased Movement Speed"),
                ("as", "#% increased Attack Speed"),
                ("as_local", "#% increased Attack Speed (Local)"),
                ("as_dex10", "#% increased Attack Speed per 10 Dexterity"),
                ("as_dex20", "#% increased Attack Speed per 20 Dexterity"),
                ("dmg_str10", "Per 10 Strength, #% increased Damage"),
                ("es", "# to maximum Energy Shield"),
                ("es_local", "# to maximum Energy Shield (Local)"),
            ),
            group("implicit", ("life", "# to maximum Life"), ("rarity", "#% increased Rarity")),
        ]
    )


@pytest.fixture(scope="module")
def chinese():
    return StatMatcher(
        [
            group(
                "explicit",
                ("life", "#最大生命"),
                ("regen_pct", "每秒回復#%生命"),
                ("fire", "#%火焰抗性"),
                ("cold", "#%冰冷抗性"),
                ("str", "#點力量"),
                ("move", "增加#%移動速度"),
                ("phys", "附加#至#物理傷害"),
                ("es", "#最大能量護盾"),
                ("es_local", "#最大能量護盾 (部分)"),
                ("thorns", "獲得等同於最大生命#%-#%的物理荊棘傷害"),
                ("dmg_str10", "每10點力量增加#%傷害"),
                ("adds_str10", "每10點力量附加#至#物理傷害"),
                ("fixed", "每10點力量獲得猛攻"),
                ("as_dex10", "每10點敏捷，增加#%攻擊速度"),
                ("as_dex20", "每20點敏捷，增加#%攻擊速度"),
            ),
            group("implicit", ("rarity", "增加#%找到的物品稀有度")),
        ]
    )


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("+84(80-99) to Maximum Life", "# to maximum life"),
        ("+12% to [Resistances|Cold Resistance]", "#% to cold resistance"),
        ("Adds 5–10 Fire Damage", "adds # to # fire damage"),
        ("(30-50)% increased Rarity (implicit)", "#% increased rarity"),
        ("增加 １２％ 移動速度", "增加#%移動速度"),
        ("12% 增加移動速度", "增加#%移動速度"),
    ],
)
def test_normalize_mod_text(text, expected):
    assert normalize_mod_text(text) == expected


@pytest.mark.parametrize(
    ("text", "stat_id", "value"),
    [
        ("+84 to maximum Life", "explicit.life", 84),
        ("+84 to maximum Life (implicit)", "implicit.life", 84),
        ("15% increased Rarity", "implicit.rarity", 15),
        ("Adds 5 to 10 Fire Damage", "explicit.adds_fire", 7.5),
        ("12% increased Movment Speed", "explicit.move", 12),
        ("+45% to Fire Resistence", "explicit.fire", 45),
        ("2% increased Attack Speed per 20 Dexterity", "explicit.as_dex20", 2),
        ("10% increased Attack Speed per 20 Dexterity", "explicit.as_dex20", 10),
        ("20% increased Attack Speed per 10 Dexterity", "explicit.as_dex10", 20),
        ("10% increased Attack Speed per 10 Dexterity", "explicit.as_dex10", 10),
        ("10% increased Attack Speed pr 20 Dexterity", "explicit.as_dex20", 10),
        ("10% reduced Attack Speed per 20 Dexterity", "explicit.as_dex20", -10),
        ("15% reduced Attack Speed", "explicit.as", -15),
    ],
)
def test_match_english(english, text, stat_id, value):
    match = english.match(text)
    assert (match.stat_id, match.value) == (stat_id, value)


@pytest.mark.parametrize(
    ("text", "stat_id", "value"),
    [
        ("+84 最大生命", "explicit.life", 84),
        ("+12 力量", "explicit.str", 12),
        ("+45% 火焰抗牲", "explicit.fire", 45),
        ("附加 5 到 10 物理傷害", "explicit.phys", 7.5),
        ("減少 10% 移動速度", "explicit.move", -10),
        ("獲得等同於最大生命 10%-20% 的物理荊棘傷害", "explicit.thorns", 15),
        ("每 20 點敏捷，增加 10% 攻擊速度", "explicit.as_dex20", 10),
        ("每 10 點敏捷，20% 增加攻擊速度", "explicit.as_dex10", 20),
        ("增加 15% 找到的物品稀有度（固定）", "implicit.rarity", 15),
    ],
)
def test_match_chinese(chinese, text, stat_id, value):
    match = chinese.match(text)
    assert (match.stat_id, match.value) == (stat_id, value)


def test_uncertain_mods_are_not_matched(english, chinese):
    assert english.match("+30% to Lightning Resistance") is None
    assert english.match("2% increased Attack Speed per 30 Dexterity") is None
    assert english.match("10% increased Attack Speed per 30 Dexterity") is None
    assert english.match("") is None
    assert chinese.match("每秒回復 10 生命") is None  # 只有百分比版本


def test_match_item_fills_stat_id_and_value(english):
    mods = [
        ItemMod(text="+50 to maximum Energy Shield", value=None),
        ItemMod(text="15% reduced Attack Speed", value=15),
        ItemMod(text="something unknown", value=1),
        ItemMod(text="+1 to maximum Life", value=1, stat_id="kept"),
    ]
    ring = english.match_item(item("Gold Ring", mods))
    assert [m.stat_id for m in ring] == ["explicit.es", "explicit.as", None, "kept"]
    assert [m.value for m in ring] == [50, -15, 1, 1]
    assert mods[0].stat_id is None  # 不修改輸入
    robe = english.match_item(item("Silk Robe", mods))
    assert [m.stat_id for m in robe][:2] == ["explicit.es_local", "explicit.as"]


@pytest.mark.parametrize("given_id", [False, True])
@pytest.mark.parametrize(
    ("text", "stat_id", "value", "minimum"),
    [
        ("每 10 點力量增加 3% 傷害", "explicit.dmg_str10", 3, 2.55),
        ("每 10 點力量減少 3% 傷害", "explicit.dmg_str10", -3, -3.45),
        ("每 10 點力量附加 4 至 8 物理傷害", "explicit.adds_str10", 6, 5.1),
        ("每 20 點敏捷，增加 10% 攻擊速度", "explicit.as_dex20", 10, 8.5),
        ("-10% 火焰抗性", "explicit.fire", -10, -11.5),
        ("\N{MINUS SIGN}10% 火焰抗性", "explicit.fire", -10, -11.5),
        ("每 10 點力量獲得猛攻", "explicit.fixed", None, None),
        ("Per 10 Strength, 3% increased Damage", "explicit.dmg_str10", 3, 2.55),
        ("Per 10 Strength, 3% reduced Damage", "explicit.dmg_str10", -3, -3.45),
        ("Adds 5 to 10 Fire Damage", "explicit.adds_fire", 7.5, 6.375),
        ("15% reduced Attack Speed", "explicit.as", -15, -17.25),
    ],
)
def test_parsed_mods_use_the_rolled_value(
    english, chinese, text, stat_id, value, minimum, given_id
):
    mod = parse_mod(text)
    if given_id:
        mod.stat_id = stat_id
    ring = item("Gold Ring", [mod])
    [matched] = (english if text.isascii() else chinese).match_item(ring)
    assert (matched.stat_id, matched.value) == (stat_id, value)
    [stat] = relax_stats(ring, [{"id": stat_id, "text": text, "value": matched.value}])
    if value is not None:
        assert stat["min"] == minimum


def test_value_missing_from_text_is_kept(english):
    mods = [ItemMod(text="#% increased Attack Speed", value=12),
            ItemMod(text="#% reduced Attack Speed", value=12)]  # fmt: skip
    assert [mod.value for mod in english.match_item(item(mods=mods))] == [12, -12]


@pytest.mark.parametrize(
    ("base_type", "text", "expected"),
    [
        ("Recurve Bow", "increased Attack Speed", True),
        ("Suede Gloves", "increased Attack Speed", False),
        ("Suede Gloves", "to Evasion Rating", True),
        ("Gold Ring", "to Evasion Rating", False),
        ("Rawhide Belt", "to Armour", False),
        ("黃金戒指", "最大能量護盾", False),
        ("潛能之戒", "閃避值", False),
        ("絲綢長袍", "最大能量護盾", True),
    ],
)
def test_is_local_mod(base_type, text, expected):
    assert is_local_mod(base_type, text) is expected
