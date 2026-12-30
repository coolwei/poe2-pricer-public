"""解析遊戲內複製（Ctrl+C / Ctrl+Alt+C）的 PoE 2 物品文字，支援英文與繁體中文。"""

import re

from poe2_pricer.parser.roll_ranges import NUMBER, split_rolls
from poe2_pricer.schemas import ItemMod, ItemSpec

MAX_TEXT_CHARS = 100_000
MAX_LINE_CHARS = 1_000  # 遊戲內最長的敘述約 300 字元
MAX_ITEMS = 20

_COLON = r"\s*[:：]\s*"
_CLASS_KEY = rf"(?:Item Class|物品種類){_COLON}"
_CLASS_ANYWHERE = re.compile(_CLASS_KEY, re.I)
_CLASS_LINE = re.compile(rf"^{_CLASS_KEY}", re.I)
_RARITY_LINE = re.compile(rf"^(?:Rarity|稀有度){_COLON}(.*)$", re.I)
_ITEM_LEVEL_LINE = re.compile(rf"^(?:Item Level|物品等級){_COLON}(\d{{1,3}})\b", re.I)
_SEPARATOR = re.compile(r"^-{4,}$")

_CORRUPTED_LINE = re.compile(r"^(?:(?:Twice )?Corrupted|(?:已|二次|雙重)?[汙污]染)$", re.I)
_STATUS_LINE = re.compile(
    r"^(?:Mirrored|Split|Unidentified|Sanctified|Fractured Item|Desecrated Item"
    r"|已?複製|已?鏡像|已?分裂|未鑑定|已?聖化)$",
    re.I,
)
_UNUSABLE_LINE = re.compile(r"^(?:You cannot use this item|你無法使用這)", re.I)
_NOTE_LINE = re.compile(rf"^(?:Note|備註|註記){_COLON}", re.I)
_PROPERTY_LINE = re.compile(r"^[^:：]{1,30}[:：](?:\s|$)")
_MOD_WITH_COLON = re.compile(rf"^(?:Grants Skill|Bonded|賦予技能|給予技能){_COLON}", re.I)
_SUPERIOR = re.compile(r"^(?:Superior\s+|精良的\s*)", re.I)

# 進階複製格式附加的資訊：「{ Prefix Modifier ... }」、「92(85-99)」、「— Unscalable Value」
_ADVANCED_HEADER = re.compile(r"^\{.*\}$")
_REMINDER_LINE = re.compile(r"^\(.*\)$")
_UNSCALABLE = re.compile(r"\s+[—–-]\s+(?:Unscalable Value|無法縮放的數值|無法變動的值)$", re.I)
_MOD_KIND_SUFFIX = re.compile(r"\s*\((?:implicit|rune|enchant|固定|符文|附魔)\)$", re.I)

_SIGNED_NUMBER = re.compile(rf"[+\-−]?{NUMBER}")  # 含 Unicode 負號 U+2212
_DAMAGE_RANGE = re.compile(
    rf"(?<!\d)(?<!\d,)({_SIGNED_NUMBER.pattern})\s*+(?:to|至|到|[-–~])\s*({_SIGNED_NUMBER.pattern})",
    re.I,
)

_RARITIES = {
    "普通": "Normal",
    "一般": "Normal",
    "魔法": "Magic",
    "稀有": "Rare",
    "傳奇": "Unique",
    "通貨": "Currency",
    "寶石": "Gem",
}
_ENGLISH_RARITIES = {name.lower(): name for name in _RARITIES.values()}


class TextLimitError(ValueError):
    """文字超過處理上限；訊息可直接顯示給使用者，不含輸入內容。"""


def normalize_rarity(raw: str) -> str:
    """統一成英文稀有度（例如 `稀有` → `Rare`）；不認得的值原樣保留。"""
    raw = raw.strip()
    return _RARITIES.get(raw) or _ENGLISH_RARITIES.get(raw.lower(), raw)


def parse_mod(line: str) -> ItemMod:
    """由一行詞綴建立 `ItemMod`。

    `value` 為詞綴的第一個數值；「附加 10 至 20 傷害」這類範圍取平均（與官方交易站
    的比對方式相同）；沒有數值則為 None。`(implicit)`、`(rune)` 等標記保留在 `text`
    供後續比對詞綴類型；進階複製格式附加的數值區間則移到 `roll_text`。
    """
    text, roll_text = split_rolls(_UNSCALABLE.sub("", line.strip()))
    if match := _DAMAGE_RANGE.search(text):
        low, high = map(_to_float, match.groups())
        value = (low + high) / 2
    elif match := _SIGNED_NUMBER.search(text):
        value = _to_float(match.group())
    else:
        value = None
    return ItemMod(text=text, value=value, roll_text=roll_text)


def _to_float(number: str) -> float:
    return float(number.replace(",", "").replace("−", "-"))


def parse_items(text: str) -> list[ItemSpec]:
    """將貼上的文字拆成一或多件物品，依序標記 `文字 #1`、`文字 #2`…。

    找不到任何物品標頭（`Item Class:` / `Rarity:` 或其中文）時回傳空串列。
    總長度、單行長度或件數超過上限時，在解析詞綴之前就拋出 `TextLimitError`。
    """
    if len(text) > MAX_TEXT_CHARS:
        raise TextLimitError(f"裝備文字不可超過 {MAX_TEXT_CHARS:,} 字元")
    if any(len(line) > MAX_LINE_CHARS for line in text.splitlines()):
        raise TextLimitError(f"裝備文字的單行不可超過 {MAX_LINE_CHARS:,} 字元")
    blocks = _split_items(text)
    if len(blocks) > MAX_ITEMS:
        raise TextLimitError(f"一次最多鑑價 {MAX_ITEMS} 件裝備，請分批處理")
    return [_parse_item(block, f"文字 #{index}") for index, block in enumerate(blocks, start=1)]


def _split_items(text: str) -> list[list[str]]:
    # 連續貼上時前一件的結尾可能與下一件的標頭黏在同一行，先強制換行。
    text = _CLASS_ANYWHERE.sub(lambda m: "\n" + m.group(), text.replace("\ufeff", ""))

    blocks: list[list[str]] = []
    has_rarity = False
    for line in filter(None, map(str.strip, text.splitlines())):
        is_rarity = bool(_RARITY_LINE.match(line))
        # 缺少物品種類的物品，以重複出現的稀有度作為分界。
        if _CLASS_LINE.match(line) or (is_rarity and (has_rarity or not blocks)):
            blocks.append([])
            has_rarity = False
        if blocks:  # 第一個標頭之前的內容不屬於任何物品
            blocks[-1].append(line)
            has_rarity = has_rarity or is_rarity
    return blocks


def _parse_item(lines: list[str], source_label: str) -> ItemSpec:
    rarity = ""
    item_level: int | None = None
    corrupted = False
    level_section: int | None = None
    sections: list[list[str]] = [[]]

    for line in lines:
        if _CLASS_LINE.match(line) or _UNUSABLE_LINE.match(line):
            continue
        if _SEPARATOR.match(line):
            sections.append([])
        elif match := _RARITY_LINE.match(line):
            rarity = normalize_rarity(match.group(1))
        elif match := _ITEM_LEVEL_LINE.match(line):
            item_level = int(match.group(1))
            sections.append([])
            level_section = len(sections) - 1
        elif _CORRUPTED_LINE.match(line):
            corrupted = True
        elif not _STATUS_LINE.match(line):
            sections[-1].append(line)

    # 「無法使用此物品」提示會讓名稱落到下一個區段，因此取第一個非空區段。
    header_index = next((i for i, section in enumerate(sections) if section), 0)
    name, base_type = _parse_names(sections[header_index], rarity)

    if level_section is None:
        mod_sections = [
            [
                line
                for line in section
                if _MOD_WITH_COLON.match(line) or not _PROPERTY_LINE.match(line)
            ]
            for section in sections[header_index + 1 :]
        ]
    else:
        # 物品等級之前只有名稱、屬性與需求，詞綴都在其後。
        mod_sections = sections[max(level_section, header_index + 1) :]

    return ItemSpec(
        source_label=source_label,
        name=name,
        base_type=base_type,
        rarity=rarity,
        item_level=item_level,
        corrupted=corrupted,
        mods=_parse_mods(mod_sections),
    )


def _parse_names(header: list[str], rarity: str) -> tuple[str, str]:
    """回傳（名稱, 基底）。

    只有一行時（普通、魔法、未鑑定）兩者相同；魔法物品的前後綴名稱需要基底清單
    才能拆開，這裡不猜測。
    """
    if not header:
        return "", ""
    name = header[0]
    has_base_line = len(header) > 1 and rarity not in {"Normal", "Magic"}
    base_type = _SUPERIOR.sub("", header[1] if has_base_line else name)
    return name, base_type


def _parse_mods(sections: list[list[str]]) -> list[ItemMod]:
    mods: list[ItemMod] = []
    seen_explicit = False
    for section in sections:
        section_mods = [
            parse_mod(line)
            for line in section
            if not (
                _NOTE_LINE.match(line)
                or _ADVANCED_HEADER.match(line)
                or _REMINDER_LINE.match(line)
            )
        ]
        # 一般詞綴之後、完全沒有數值的區段是傳奇敘述或使用說明，不是詞綴。
        if seen_explicit and all(mod.value is None for mod in section_mods):
            continue
        mods += section_mods
        seen_explicit = seen_explicit or any(
            not _MOD_KIND_SUFFIX.search(mod.text) and not _MOD_WITH_COLON.match(mod.text)
            for mod in section_mods
        )
    return mods
