import time

import pytest

from poe2_pricer.parser.text_parser import (
    MAX_ITEMS,
    MAX_LINE_CHARS,
    MAX_TEXT_CHARS,
    TextLimitError,
    parse_items,
    parse_mod,
)

EN_RING = """\
Item Class: Rings
Rarity: Rare
Dread Loop
Sapphire Ring
--------
Requires: Level 40
--------
Item Level: 75
--------
+28% to Cold Resistance (implicit)
--------
Adds 10 to 21 Cold Damage to Attacks
+92 to maximum Life
12.5 Life Regeneration per second
--------
Corrupted"""

ZH_BOOTS = """\
物品種類: 鞋子
稀有度: 稀有
恐懼 足跡
精良的 皮革長靴
--------
品質: +20% (augmented)
閃避值: 120 (augmented)
--------
需求:
等級: 33
--------
物品等級: 68
--------
增加 30% 移動速度
+45 最大生命
附加 5 至 10 物理傷害
--------
已汙染"""

EN_UNIQUE = """\
Item Class: Belts
Rarity: Unique
Headhunter
Heavy Belt
--------
Item Level: 80
--------
{ Implicit Modifier }
25% increased Stun Threshold (implicit)
--------
{ Unique Modifier — Life }
+52(40-60) to maximum Life
(Reminder text with 99 numbers)
When you kill a Rare monster, you gain its Modifiers
--------
"A man's soul rules from a cavern of bone."
--------
Note: ~price 100 divine"""


def _mods(item):
    return [(mod.text, mod.value) for mod in item.mods]


def test_single_english_item():
    [item] = parse_items(EN_RING)
    assert item.source_label == "文字 #1"
    assert (item.name, item.base_type) == ("Dread Loop", "Sapphire Ring")
    assert (item.rarity, item.item_level, item.corrupted) == ("Rare", 75, True)
    assert _mods(item) == [
        ("+28% to Cold Resistance (implicit)", 28),
        ("Adds 10 to 21 Cold Damage to Attacks", 15.5),
        ("+92 to maximum Life", 92),
        ("12.5 Life Regeneration per second", 12.5),
    ]


@pytest.mark.parametrize("text", [ZH_BOOTS, ZH_BOOTS.replace(": ", "："), ZH_BOOTS.replace("\n", "\r\n")])
def test_single_chinese_item(text):
    [item] = parse_items(text)
    assert (item.name, item.base_type) == ("恐懼 足跡", "皮革長靴")
    assert (item.rarity, item.item_level, item.corrupted) == ("Rare", 68, True)
    assert _mods(item) == [
        ("增加 30% 移動速度", 30),
        ("+45 最大生命", 45),
        ("附加 5 至 10 物理傷害", 7.5),
    ]


@pytest.mark.parametrize("joiner", ["\n", "\n\n", "\r\n", ""])
@pytest.mark.parametrize("pair", [(EN_RING, ZH_BOOTS), (ZH_BOOTS, EN_RING), (EN_RING, EN_RING)])
def test_two_adjacent_items(pair, joiner):
    items = parse_items(joiner.join(pair))
    assert [item.source_label for item in items] == ["文字 #1", "文字 #2"]
    for item, text in zip(items, pair, strict=True):
        [alone] = parse_items(text)
        assert item.model_dump(exclude={"source_label"}) == alone.model_dump(
            exclude={"source_label"}
        )


def test_three_items_do_not_leak_state():
    items = parse_items("\n".join([EN_RING, EN_UNIQUE, ZH_BOOTS]))
    assert [item.source_label for item in items] == ["文字 #1", "文字 #2", "文字 #3"]
    assert [item.corrupted for item in items] == [True, False, True]


def test_unique_advanced_format_drops_metadata_and_flavour():
    [item] = parse_items(EN_UNIQUE)
    assert item.rarity == "Unique"
    assert _mods(item) == [
        ("25% increased Stun Threshold (implicit)", 25),
        ("+52 to maximum Life", 52),
        ("When you kill a Rare monster, you gain its Modifiers", None),
    ]


def test_items_without_class_line_split_on_rarity():
    text = "\n".join(t.split("\n", 1)[1] for t in (EN_RING, ZH_BOOTS))
    assert [item.name for item in parse_items(text)] == ["Dread Loop", "恐懼 足跡"]


def test_normal_item_without_item_level():
    text = "Item Class: Bows\nRarity: Normal\nSuperior Crude Bow\n--------\nPhysical Damage: 6-9\nAttacks per Second: 1.20"
    [item] = parse_items(text)
    assert (item.name, item.base_type) == ("Superior Crude Bow", "Crude Bow")
    assert (item.item_level, item.corrupted, item.mods) == (None, False, [])


def test_unusable_notice_does_not_become_name():
    text = EN_RING.replace(
        "Rarity: Rare\n",
        "Rarity: Rare\nYou cannot use this item. Its stats will be ignored\n--------\n",
    )
    assert parse_items(text) == parse_items(EN_RING)


@pytest.mark.parametrize("text", ["", "  \n ", "這不是裝備文字", "--------"])
def test_non_item_text_returns_empty(text):
    assert parse_items(text) == []


@pytest.mark.parametrize(
    ("line", "value"),
    [
        ("-13% to Fire Resistance", -13),
        ("+1,234 to Accuracy Rating", 1234),
        ("Adds 5(4-6) to 11(10-12) Fire Damage", 8),
        ("Adds -10 to 20 Cold Damage", 5),
        ("Adds 10 to -20 Cold Damage", -5),
        ("-10 to -5 Physical Damage taken", -7.5),
        ("Adds −10 to −5 Cold Damage", -7.5),
        ("-10--5 Cold Damage", -7.5),
        ("10-20 Cold Damage", 15),
        ("Adds -10(-15--5) to 20(15-25) Cold Damage", 5),
        ("Adds −10(−15-−5) to 20(15-25) Cold Damage", 5),
        ("附加 -10 至 20 冰冷傷害", 5),
        ("附加 -10 至 -5 冰冷傷害", -7.5),
        ("附加 -10 到 +20 冰冷傷害", 5),
        ("Grants Skill: Level 12 Discipline", 12),
        ("Cannot be Frozen", None),
    ],
)
def test_mod_values(line, value):
    assert parse_mod(line).value == value


@pytest.mark.parametrize(
    ("line", "text", "value", "roll_text"),
    [
        ("18(10-20)% increased Attack Speed", "18% increased Attack Speed", 18,
         "(10-20)% increased Attack Speed"),
        ("+(45)(30-50) to maximum Life", "+45 to maximum Life", 45, "(30-50) to maximum Life"),
        ("+45(30–50) to maximum Life", "+45 to maximum Life", 45, "(30-50) to maximum Life"),
        ("+45(30 - 50) to Dexterity", "+45 to Dexterity", 45, "(30-50) to Dexterity"),
        ("+45 ( 30 – 50 ) to Dexterity", "+45 to Dexterity", 45, "(30-50) to Dexterity"),
        ("−15(−20 − −10)% to Fire Resistance", "−15% to Fire Resistance", -15,
         "(-20--10)% to Fire Resistance"),
        ("+1,234(1,000-1,500) to Armour", "+1,234 to Armour", 1234, "(1,000-1,500) to Armour"),
        ("10(5-15)-20(18-22) Cold Damage", "10-20 Cold Damage", 15, "(5-15)-(18-22) Cold Damage"),
        ("10(5-15)–20(18-22) Cold Damage", "10–20 Cold Damage", 15, "(5-15)–(18-22) Cold Damage"),
        ("-10(-15--5)-20(18-22) Cold Damage", "-10-20 Cold Damage", 5,
         "(-15--5)-(18-22) Cold Damage"),
        ("10-20(15-25) Cold Damage", "10-20 Cold Damage", 15, "10-(15-25) Cold Damage"),
        ("-15(-20--10)% to Fire Resistance", "-15% to Fire Resistance", -15,
         "(-20--10)% to Fire Resistance"),
        ("Adds 5(4-6) to 11(10-12) Fire Damage", "Adds 5 to 11 Fire Damage", 8,
         "Adds (4-6) to (10-12) Fire Damage"),
        ("增加18(10-20)%攻擊速度", "增加18%攻擊速度", 18, "增加(10-20)%攻擊速度"),
        ("+28% to Cold Resistance (implicit)", "+28% to Cold Resistance (implicit)", 28, None),
        ("Adds 10-20 Cold Damage", "Adds 10-20 Cold Damage", 15, None),
    ],
)  # fmt: skip
def test_advanced_roll_ranges_are_kept_separately(line, text, value, roll_text):
    mod = parse_mod(line)
    assert (mod.text, mod.value, mod.roll_text) == (text, value, roll_text)


def test_limits_are_enforced_before_parsing():
    block = "Rarity: Currency\nDivine Orb\n"
    assert len(parse_items(block * MAX_ITEMS)) == MAX_ITEMS
    for text in (
        block * (MAX_ITEMS + 1),
        "x" * (MAX_LINE_CHARS + 1),
        "x\n" * (MAX_TEXT_CHARS // 2 + 1),
    ):
        with pytest.raises(TextLimitError):
            parse_items(text)


@pytest.mark.parametrize(
    "line",
    ["9" * 800, "9" * 800 + "(1-", "1," * 400, "(1" * 400, "1(" * 400, "(" + "1" * 800 + ")",
     "1.1" * 260, "1" + " " * 800, "1(" + " " * 800, "+" * 800, "1(1-" * 200],
)  # fmt: skip
def test_roll_annotation_parsing_is_linear(line):
    """單行解析須為毫秒級；平方回溯時 800 位數字約需數十毫秒。"""
    started = time.perf_counter()
    for _ in range(20):
        parse_mod(line)
    assert (time.perf_counter() - started) / 20 < 0.003


def test_roll_annotation_after_a_very_long_number():
    mod = parse_mod("9" * 800 + "(10-20) to Dexterity")
    assert mod.text == "9" * 800 + " to Dexterity"
    assert mod.roll_text == "(10-20) to Dexterity"


@pytest.mark.parametrize("filler", ["1", "1,", "1.", "1 ", "(1-", "+", "a:"])
def test_worst_case_text_within_limits_is_parsed_quickly(filler):
    line = (filler * MAX_LINE_CHARS)[:MAX_LINE_CHARS]
    text = "Rarity: Rare\nA\nB\n--------\nItem Level: 1\n--------\n" + f"{line}\n" * 99
    started = time.perf_counter()
    parse_items(text)
    assert time.perf_counter() - started < 0.5
