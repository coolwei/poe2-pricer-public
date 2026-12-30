"""手動更新 `unique_rolls.json`（傳奇裝備的變動詞綴區間）；應用程式不會執行本腳本。

用法：uv run python scripts/update_unique_rolls.py

- 詞綴文字取自 PoE 2 編年史（poe2db.tw）的英文與繁中傳奇列表頁，兩頁的物品與詞綴順序相同，
  可逐條配對成中英對照。
- 編年史有部分區間與遊戲不符（多為整整兩倍），因此以 Path of Building PoE2（MIT 授權，
  由遊戲檔案匯出）校正；兩者不同時採用後者。中英文頁面的區間不同時以英文為準。

只收錄國際服官方物品表存在的傳奇，以及有 Roll 區間的詞綴。
來源內容相同時輸出必定相同：傳奇依英文名稱排序，詞綴維持遊戲內的順序。
"""

import html
import json
import re
import sys
from collections import defaultdict
from typing import Any

import httpx

from poe2_pricer.appraiser.unique_rolls import ROLLS_PATH, RollDefinition, lower_is_better
from poe2_pricer.appraiser.zh_names import ZhNames, load_zh_names
from poe2_pricer.trade.trade2_client import HOSTS, USER_AGENT

PAGES = {"en": "https://poe2db.tw/us/Unique_item", "zh": "https://poe2db.tw/tw/Unique_item"}
POB = (
    "https://raw.githubusercontent.com/PathOfBuildingCommunity/PathOfBuilding-PoE2/dev"
    "/src/Data/Uniques"
)
SOURCES = ["https://poe2db.tw", "https://github.com/PathOfBuildingCommunity/PathOfBuilding-PoE2"]
POB_FILES = (
    "amulet", "belt", "body", "boots", "bow", "buckler", "crestshield", "crossbow", "dagger",
    "flask", "focus", "gloves", "helmet", "jewel", "mace", "quarterstaff", "quiver", "ring",
    "sceptre", "spear", "staff", "sword", "talisman", "targe", "towershield", "wand",
)  # fmt: skip
MIN_UNIQUES = 400  # 低於此數表示頁面改版或內容不完整

_CARD = '<div class="d-flex border-top rounded">'
_NAME = re.compile(r'<span class="uniqueName">(.*?)</span>', re.S)
_MOD = re.compile(r'<div class="(implicit|explicit)Mod">(.*?)</div>', re.S)
_BREAK = re.compile(r"<br\s*/?>")
_ELEMENT = re.compile(r"<[^>]+>")
_HIDDEN = re.compile(r"^local weapon implicit hidden\b")  # 頁面列出、但遊戲內不顯示的內部詞綴
_RANGE = re.compile(r"-?\([+-]?[\d.,]+-[+-]?[\d.,]+\)")
_SEED = re.compile(r"Passives in radius are Conquered by")  # 數字是天賦種子，沒有高低之分

_POB_ITEM = re.compile(r"\[\[(.*?)\]\]", re.S)
_POB_ALTERNATIVE = re.compile(r"^(Variant|Version): (.*)$")
_POB_TAG = re.compile(r"\{(\w+):([^}]*)\}")

Card = tuple[str, list[tuple[str, str]]]
Slots = list[tuple[float, float]]


def _text(markup: str) -> str:
    text = html.unescape(_ELEMENT.sub("", _BREAK.sub("\n", markup)))
    text = text.translate({0x2013: "-", 0x2014: "-", 0x2212: "-"})
    lines = (" ".join(line.split()) for line in text.splitlines())
    return "\n".join(line for line in lines if line and not _HIDDEN.match(line))


def parse_page(page: str) -> list[Card]:
    """（名稱, [(詞綴類型, 文字)]）；圖片索引等沒有名稱的卡片略過。"""
    return [
        (_text(name[1]), [(kind, _text(mod)) for kind, mod in _MOD.findall(card)])
        for card in page.split(_CARD)[1:]
        if (name := _NAME.search(card))
    ]


def parse_pob(source: str) -> dict[str, list[RollDefinition]]:
    """傳奇名稱 → 目前版本的變動詞綴；標示為舊版（Pre x.y.z）的詞綴略過。"""
    found: dict[str, list[RollDefinition]] = {}
    for block in _POB_ITEM.findall(source):
        name, *lines = block.strip().splitlines()
        labels: dict[str, list[str]] = {"variant": [], "version": []}
        for line in lines:
            if match := _POB_ALTERNATIVE.match(line):
                labels[match[1].lower()].append(match[2])
        current = {
            key: {str(i) for i, label in enumerate(names, 1) if "Pre " not in label}
            for key, names in labels.items()
        }
        definitions = found.setdefault(name, [])
        for line in lines:
            tags = dict(_POB_TAG.findall(line))
            if any(key in tags and not current[key] & set(tags[key].split(",")) for key in current):
                continue
            definition = RollDefinition.parse(_POB_TAG.sub("", line).strip(), "explicit")
            if definition.varies:
                definitions.append(definition)
    return found


def _ordered(definition: RollDefinition) -> Slots:
    """以「增加」方向表示、由小到大的區間，供不同寫法互相比較。"""
    sign = -1 if definition.negated else 1
    return [(min(a * sign, b * sign), max(a * sign, b * sign)) for a, b in definition.slots]


def corrected_ranges(name: str, english: str, reference: list[RollDefinition]) -> list[str]:
    """詞綴中各區間的正確寫法；PoB 沒有同一條詞綴時沿用原文。"""
    ranges = _RANGE.findall(english)
    definition = RollDefinition.parse(english, "explicit")
    own = _ordered(definition)
    options = [
        _ordered(other)
        for other in reference
        if other.template == definition.template and len(other.slots) == len(own)
    ]
    if not options or own in options:
        return ranges
    if any(option != options[0] for option in options):
        print(f"PoB 有多種區間，沿用編年史：{name}：{english!r} {options}")
        return ranges
    # 數字依序對應，只取原文為區間的位置，並沿用原文的正負與先後方向。
    varying = [i for i, (first, last) in enumerate(definition.slots) if first != last]
    if len(varying) != len(ranges):
        print(f"無法校正，沿用編年史：{name}：{english!r} {options[0]}")
        return ranges
    sign = -1 if definition.negated else 1
    fixed = []
    for index in varying:
        ends = sorted(end * sign for end in options[0][index])
        first, last = definition.slots[index]
        low, high = ends if first < last else reversed(ends)
        fixed.append(f"({low:.10g}-{high:.10g})")
    print(f"依 PoB 校正：{name}：{english!r} → {fixed}")
    return fixed


def _replace_ranges(text: str, old: list[str], new: list[str]) -> str:
    """將 `old` 的各區間換成 `new`；兩種語言的語序可能不同，因此依內容而非位置對應。"""
    pending = list(zip(old, new, strict=True))

    def swap(match: re.Match[str]) -> str:
        pair = next(pair for pair in pending if pair[0] == match[0])
        pending.remove(pair)
        return pair[1]

    return _RANGE.sub(swap, text)


def build_rolls(
    pages: dict[str, str], official: set[str], reference: dict[str, list[RollDefinition]]
) -> dict[str, list[dict[str, Any]]]:
    english, chinese = (parse_page(pages[language]) for language in ("en", "zh"))
    if len(english) != len(chinese):
        raise ValueError("中英文頁面的傳奇數量不同")
    uniques: dict[str, list[dict[str, Any]]] = {}
    for (name, mods), (_, translated) in zip(english, chinese):
        if name not in official:
            print(f"官方物品表查無，略過：{name}")
            continue
        if name in uniques:
            raise ValueError(f"傳奇名稱重複：{name}")
        if [kind for kind, _ in mods] != [kind for kind, _ in translated]:
            raise ValueError(f"中英文詞綴無法配對：{name}")
        uniques[name] = []
        for (kind, en), (_, zh) in zip(mods, translated):
            ranges, zh_ranges = _RANGE.findall(en), _RANGE.findall(zh)
            if not ranges or _SEED.search(en):
                continue
            if sorted(ranges) != sorted(zh_ranges):
                if not len(ranges) == len(zh_ranges) == 1:
                    raise ValueError(f"中英文區間無法配對：{name}：{en}／{zh}")
                print(f"中英文區間不同，以英文為準：{name}：{en}／{zh}")
                zh, zh_ranges = zh.replace(zh_ranges[0], ranges[0]), ranges
            fixed = corrected_ranges(name, en, reference.get(name, []))
            mod = {
                "en": _replace_ranges(en, ranges, fixed),
                "kind": kind,
                "zh": _replace_ranges(zh, ranges, fixed),
            }
            if not RollDefinition.parse(mod["en"], kind).varies:
                continue
            if lower_is_better(en):
                mod["lower"] = True
            uniques[name].append(mod)
    return uniques


def ambiguous_bases(groups: list[dict[str, Any]], names: ZhNames) -> dict[str, list[str]]:
    """繁中譯名相同的傳奇各自的英文基底。"""
    bases: dict[str, set[str]] = defaultdict(set)
    for group in groups:
        for entry in group["entries"]:
            if name := entry.get("name"):
                bases[name].add(entry["type"])
    return {name: sorted(bases[name]) for name in names.shared_uniques() if name in bases}


def serialize(
    uniques: dict[str, list[dict[str, Any]]], bases: dict[str, list[str]]
) -> str:
    """每件傳奇一行，檔案精簡且版本差異容易閱讀。"""
    rows = ",\n".join(
        f"  {json.dumps(name, ensure_ascii=False)}: "
        + json.dumps(uniques[name], ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        for name in sorted(uniques)
    )
    sources = json.dumps(SOURCES)
    shared = json.dumps(bases, ensure_ascii=False, sort_keys=True)
    return f'{{\n "sources": {sources},\n "bases": {shared},\n "uniques": {{\n{rows}\n }}\n}}\n'


def main() -> None:
    with httpx.Client(
        headers={"User-Agent": USER_AGENT}, timeout=60, follow_redirects=True
    ) as http:
        pages = {key: http.get(url).raise_for_status().text for key, url in PAGES.items()}
        pob = "".join(
            http.get(f"{POB}/{kind}.lua").raise_for_status().text for kind in POB_FILES
        )
        groups = http.get(f"{HOSTS['intl']}/api/trade2/data/items").raise_for_status().json()
    official = {
        entry["name"]
        for group in groups["result"]
        for entry in group["entries"]
        if entry.get("name")
    }
    uniques = build_rolls(pages, official, parse_pob(pob))
    if len(uniques) < MIN_UNIQUES:
        sys.exit(f"只解析到 {len(uniques)} 件傳奇，來源可能已改版，未寫入")
    bases = ambiguous_bases(groups["result"], load_zh_names())
    print(f"繁中同名，以基底區分：{bases}")
    ROLLS_PATH.write_text(serialize(uniques, bases), encoding="utf-8")

    rolled = [mod for mods in uniques.values() for mod in mods]
    print(f"收錄 {len(uniques)} 件傳奇，其中 {sum(map(bool, uniques.values()))} 件含變動詞綴，"
          f"共 {len(rolled)} 條")  # fmt: skip
    for text in sorted({mod["en"] for mod in rolled if mod.get("lower")}):
        print(f"數值愈低愈好：{text!r}")
    missing = sorted(official - uniques.keys())
    print(f"來源未收錄 {len(missing)} 件：{missing}")


if __name__ == "__main__":
    main()
