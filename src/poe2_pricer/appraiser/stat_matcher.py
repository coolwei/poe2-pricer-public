"""將物品詞綴文字對應到官方 trade2 的 stat_id（英文與繁體中文）。"""

import re
import unicodedata
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, replace
from difflib import SequenceMatcher
from typing import Any

from poe2_pricer.schemas import ItemMod, ItemSpec

FUZZY_CUTOFF = 0.85
FUZZY_CUTOFF_CJK = 0.8  # 中文詞綴短，錯一個字的影響較大
SEARCH_CUTOFF = 0.6  # 關鍵字搜尋由使用者自行判斷結果，門檻較寬

_TYPE_ORDER = (
    "explicit", "implicit", "fractured", "crafted", "desecrated",
    "enchant", "rune", "skill", "sanctum", "pseudo",
)  # fmt: skip
_TYPE_TAGS = {
    "implicit": "implicit", "固定": "implicit", "固性": "implicit",
    "explicit": "explicit", "隨機": "explicit",
    "fractured": "fractured", "破裂": "fractured",
    "crafted": "crafted", "工藝": "crafted", "已工藝": "crafted",
    "enchant": "enchant", "附魔": "enchant",
    "rune": "rune", "augment": "rune", "符文": "rune", "增幅": "rune",
    "desecrated": "desecrated", "褻瀆": "desecrated",
}  # fmt: skip

_NUMBER = r"\d+(?:,\d{3})*(?:\.\d+)?"
_MARKUP = re.compile(r"\[(?:[^\[\]|]*\|)?([^\[\]|]*)\]")
_TAG = re.compile(r"\s*\(([^()\d]+)\)\s*$")
_ROLL_RANGE = re.compile(rf"(?<=\d)\(-?{_NUMBER}-{_NUMBER}\)")
_BARE_RANGE = re.compile(rf"[+-]?\((-?{_NUMBER})-({_NUMBER})\)")
_SIGNED = re.compile(rf"(?<![\d#%])[+-]?(?:{_NUMBER}|#)|{_NUMBER}")
_CJK = re.compile(r"[\u3400-\u9fff]")

# 模糊比對時兩邊必須完全一致的關鍵字，避免把火抗對到冰抗。
_KEYWORDS = re.compile(
    r"fire|cold|lightning|chaos|physical|elemental|life|mana|spirit|energy shield"
    r"|armour|evasion|accuracy|strength|dexterity|intelligence|attributes"
    r"|increased|reduced|more|less|maximum|minimum|regeneration|leech|recoup"
    r"|attacks?|spells?|minions?|allies|critical|damage|speed|chance|duration"
    r"|rarity|quantity|stun|freeze|shock|ignite|poison|bleeding"
    r"|melee|projectiles?|bows?|crossbows?|spears?|maces?|quarterstaff|not|cannot"
    r"|火焰|冰冷|閃電|混沌|物理|元素|生命|魔力|精魂|能量護盾|護甲|閃避|命中"
    r"|力量|敏捷|智慧|能力值|增加|減少|更多|更少|最大|最小|回復|再生|偷取"
    r"|攻擊|法術|召喚|友軍|暴擊|傷害|速度|機率|持續時間|稀有度|數量"
    r"|暈眩|冰凍|感電|點燃|中毒|流血|近戰|投射物|弓|弩|長矛|錘|無法|不"
)
_OPPOSITES = (
    ("reduced", "increased"), ("less", "more"), ("減少", "增加"), ("更少", "更多"),
)  # fmt: skip

_ACCESSORY = re.compile(
    r"\b(?:ring|amulet|belt|quiver|jewel|charm|flask|emerald|ruby|sapphire|diamond)\b"
    r"|戒指|之戒|項鍊|護身符|腰帶|箭袋|珠寶|護符|藥劑|翡翠|紅寶石|藍寶石|鑽石",
    re.IGNORECASE,
)
_WEAPON = re.compile(
    r"bow\b|\b(?:spear|mace|hammer|maul|club|greatclub|staff|quarterstaff|wand"
    r"|sceptre|sword|axe|dagger|claw|flail|talisman)\b"
    r"|弓|弩|長矛|戰矛|錘|杖|法杖|魔杖|權杖|劍|斧|匕首|爪|連枷|魔符",
    re.IGNORECASE,
)
_DEFENCE = re.compile(r"armour|evasion|energy shield|block|護甲|閃避|能量護盾|格擋", re.IGNORECASE)


@dataclass(frozen=True)
class StatMatch:
    """`negated` 表示官方詞綴方向相反（例如 reduced 對到 increased）。"""

    stat_id: str
    text: str
    score: float
    negated: bool = False
    value: float | None = None
    rolled: tuple[int, ...] = ()  # 文字中第幾個數字對應官方樣板的 `#`，其餘為固定數字
    same_text: tuple[str, ...] = ()  # 同類型中文字相同、無法區分的其他 stat_id（含 Local 版本）


@dataclass(frozen=True)
class _Stat:
    id: str
    text: str
    slots: tuple[float | None, ...]  # 依序對應樣板的每個 `#`；None 為變動值，其餘為固定數字
    is_local: bool

    def fits(self, numbers: tuple[float | None, ...]) -> bool:
        return len(self.slots) == len(numbers) and all(
            slot is None or (number is not None and abs(slot) == abs(number))
            for slot, number in zip(self.slots, numbers)
        )


def _clean(text: str) -> str:
    """統一字形、移除 GGG 標記與詞綴數值範圍，並轉為小寫。"""
    text = unicodedata.normalize("NFKC", text).translate({0x2013: "-", 0x2014: "-", 0x2212: "-"})
    text = _MARKUP.sub(r"\1", text)
    text = _ROLL_RANGE.sub("", text)
    return " ".join(text.split()).casefold()


def _split_tag(text: str) -> tuple[str, str | None]:
    """拆出結尾的括號標籤，例如 `(implicit)`、`(local)`。"""
    if match := _TAG.search(text):
        return text[: match.start()], match.group(1).strip()
    return text, None


def _numbers(text: str) -> tuple[float | None, ...]:
    """依出現順序列出所有數值；`#` 佔位符為 None。"""
    found = _SIGNED.findall(_BARE_RANGE.sub(r"\1", text))
    return tuple(
        None if number[-1] == "#" else float(number.replace(",", "")) for number in found
    )


def _template(text: str) -> str:
    text = _BARE_RANGE.sub("#", text)
    text = _SIGNED.sub("#", text)
    text = re.sub(r"#\s*(?:-|~|到|至|to)\s*#", "# to #", text)
    if _CJK.search(text):
        text = re.sub(r"[\s,.、。:]", "", text).replace("#點", "#")
        text = re.sub(r"#%(增加|減少)", r"\1#%", text)
    return text


def normalize_mod_text(text: str) -> str:
    """詞綴文字的比對用樣板：數值換成 `#`，移除標籤與排版差異。"""
    return _template(_split_tag(_clean(text))[0])


def positive_form(template: str) -> tuple[str, bool]:
    """將「減少」類樣板改寫為「增加」；回傳（樣板, 是否改寫），改寫後數值的正負相反。"""
    for source, target in _OPPOSITES:
        if source in template:
            return template.replace(source, target), True
    return template, False


def mod_numbers(text: str) -> tuple[float, ...]:
    """依出現順序列出詞綴文字中的所有數值，不含標籤。"""
    return tuple(n for n in _numbers(_split_tag(_clean(text))[0]) if n is not None)


def mod_type_of(text: str) -> str | None:
    """由結尾標籤判斷的詞綴類型，例如 `(implicit)`；沒有標籤時為 None，不認得的標籤原樣回傳。"""
    tag = _split_tag(_clean(text))[1]
    return None if tag in (None, "local", "部分") else _TYPE_TAGS.get(tag, tag)


def _keywords(template: str) -> frozenset[str]:
    return frozenset(word.rstrip("s") for word in _KEYWORDS.findall(template))


def _shape(template: str) -> tuple[int, int]:
    return template.count("#"), template.count("%")


class StatMatcher:
    """以 `Trade2Client.get_stats()` 的分組清單建立索引。"""

    def __init__(self, groups: Iterable[dict[str, Any]]) -> None:
        self._index: dict[str, dict[str, list[_Stat]]] = {}
        self._by_id: dict[str, list[tuple[str, _Stat]]] = defaultdict(list)
        for group in groups:
            for entry in group.get("entries", ()):
                stat_type = entry["id"].partition(".")[0]
                text, tag = _split_tag(_clean(entry["text"]))
                if tag and tag not in ("local", "部分"):
                    text = f"{text} ({tag})"
                stat = _Stat(
                    id=entry["id"],
                    text=entry["text"],
                    slots=_numbers(text),
                    is_local=tag in ("local", "部分"),
                )
                templates = self._index.setdefault(stat_type, defaultdict(list))
                template = _template(text)
                templates[template].append(stat)
                self._by_id[stat.id].append((template, stat))
        self._keywords = {
            template: _keywords(template)
            for templates in self._index.values()
            for template in templates
        }

    def match(
        self, text: str, *, mod_type: str | None = None, prefer_local: bool = False
    ) -> StatMatch | None:
        """找出最符合的詞綴；沒有把握時回傳 None。

        `mod_type` 為 `explicit`、`implicit` 等，未指定時依文字標籤判斷，
        否則以 explicit 優先。`prefer_local` 決定同文詞綴是否選「(Local)」版本。
        """
        cleaned, tag = _split_tag(_clean(text))
        if tag in ("local", "部分"):
            prefer_local = True
        elif tag and tag not in _TYPE_TAGS:
            cleaned = f"{cleaned} ({tag})"
        preferred = mod_type or _TYPE_TAGS.get(tag or "")
        types = sorted(
            self._index,
            key=lambda t: (t != preferred, _TYPE_ORDER.index(t) if t in _TYPE_ORDER else 99),
        )
        template = _template(cleaned)
        if not template:
            return None
        numbers = _numbers(cleaned)

        variants = [(template, False)]
        for source, target in _OPPOSITES:
            if source in template:
                variants.append((template.replace(source, target), True))
        for candidate, negated in variants:
            for stat_type in types:
                stat = self._pick(
                    self._index[stat_type].get(candidate, ()), numbers, prefer_local
                )
                if stat:
                    same_text = tuple(
                        other.id
                        for other in self._index[stat_type][candidate]
                        if other.id != stat.id and other.slots == stat.slots
                    )
                    return replace(
                        self._result(stat, 1.0, negated, numbers), same_text=same_text
                    )
        for candidate, negated in variants:
            if match := self._fuzzy(candidate, types, numbers, prefer_local, negated):
                return match
        return None

    @staticmethod
    def _pick(
        stats: Iterable[_Stat], numbers: tuple[float | None, ...], prefer_local: bool
    ) -> _Stat | None:
        """詞綴的固定數字（如「per 10 Strength」）必須與物品文字同位置的數字相同。"""

        return max(
            (stat for stat in stats if stat.fits(numbers)),
            key=lambda stat: (
                len(stat.slots) - stat.slots.count(None),
                stat.is_local == prefer_local,
            ),
            default=None,
        )

    def _fuzzy(
        self,
        template: str,
        types: list[str],
        numbers: tuple[float | None, ...],
        prefer_local: bool,
        negated: bool,
    ) -> StatMatch | None:
        keywords = _keywords(template)
        shape = _shape(template)
        cutoff = FUZZY_CUTOFF_CJK if _CJK.search(template) else FUZZY_CUTOFF
        matcher = SequenceMatcher(None, "", template, autojunk=False)
        for stat_type in types:
            scored = []
            for candidate, stats in self._index[stat_type].items():
                if _shape(candidate) != shape or self._keywords[candidate] != keywords:
                    continue
                matcher.set_seq1(candidate)
                if (
                    matcher.real_quick_ratio() >= cutoff
                    and matcher.quick_ratio() >= cutoff
                    and (score := matcher.ratio()) >= cutoff
                    and (stat := self._pick(stats, numbers, prefer_local))
                ):
                    scored.append((score, stat))
            scored.sort(key=lambda pair: pair[0], reverse=True)
            if scored and (len(scored) == 1 or scored[0][0] > scored[1][0]):
                return self._result(scored[0][1], scored[0][0], negated, numbers)
        return None

    @staticmethod
    def _result(
        stat: _Stat, score: float, negated: bool, numbers: tuple[float | None, ...]
    ) -> StatMatch:
        """數值取各 `#` 位置的平均，與官方對「# to #」詞綴的篩選方式一致。"""
        positions = tuple(
            index
            for index, (slot, number) in enumerate(zip(stat.slots, numbers))
            if slot is None and number is not None
        )
        value = sum(numbers[i] for i in positions) / len(positions) if positions else None
        if negated and value is not None:
            value = -value
        return StatMatch(stat.id, stat.text, round(score, 3), negated, value, positions)

    def _match_id(self, stat_id: str, text: str) -> StatMatch | None:
        """以指定的詞綴解讀文字中的數值；文字與該詞綴的樣板不符時回傳 None。"""
        cleaned = _split_tag(_clean(text))[0]
        template, numbers = _template(cleaned), _numbers(cleaned)
        variants = {template: False} | {
            template.replace(source, target): True
            for source, target in _OPPOSITES
            if source in template
        }
        for candidate, stat in self._by_id.get(stat_id, ()):
            if candidate in variants and self._pick([stat], numbers, False):
                return self._result(stat, 1.0, variants[candidate], numbers)
        return None

    def match_item(self, item: ItemSpec) -> list[ItemMod]:
        """回傳填好 `stat_id` 的詞綴；對不到的維持 None，已有的 `stat_id` 不變更。

        數值以官方樣板 `#` 位置的數字為準，因為 `ItemMod.value` 只是文字中的第一個數字，
        可能是「每 10 點力量」這類固定值；官方詞綴方向相反時轉為負數。
        Local 與否依基底名稱推測，因 `ItemSpec` 沒有物品類別。
        """
        mods = []
        for mod in item.mods:
            if mod.stat_id:
                match = self._match_id(mod.stat_id, mod.text)
            else:
                match = self.match(
                    mod.text, prefer_local=is_local_mod(item.base_type, mod.text)
                )
            if match is None:
                mods.append(mod.model_copy())
                continue
            value = match.value
            if value is None and "#" in match.text and mod.value is not None:
                # 文字沒有寫出數值，由呼叫端另外提供。
                value = -abs(mod.value) if match.negated else mod.value
            mods.append(mod.model_copy(update={"stat_id": match.stat_id, "value": value}))
        return mods


def search_stats(
    groups: Iterable[dict[str, Any]], keyword: str, limit: int
) -> list[dict[str, str]]:
    """以關鍵字模糊搜尋詞綴，最相關的在前，每筆只含 `id` 與 `text`。

    優先回傳包含整段關鍵字者，其次是包含每個單字者，都沒有時才採用相似度比對。
    """
    phrase = normalize_mod_text(keyword)
    words = [normalize_mod_text(word) for word in keyword.split()]
    if not phrase or limit < 1:
        return []

    entries = [
        (normalize_mod_text(entry["text"]), entry)
        for group in groups
        for entry in group.get("entries", ())
    ]
    ranked = [
        ((phrase not in template, len(template)), entry)
        for template, entry in entries
        if phrase in template or all(word in template for word in words)
    ]
    if not ranked:
        matcher = SequenceMatcher(None, "", phrase, autojunk=False)
        for template, entry in entries:
            matcher.set_seq1(template)
            if (
                matcher.real_quick_ratio() >= SEARCH_CUTOFF
                and matcher.quick_ratio() >= SEARCH_CUTOFF
                and (score := matcher.ratio()) >= SEARCH_CUTOFF
            ):
                ranked.append(((-score, len(template)), entry))
    ranked.sort(key=lambda pair: pair[0])
    return [
        {"id": entry["id"], "text": _MARKUP.sub(r"\1", entry["text"])}
        for _, entry in ranked[:limit]
    ]


def is_local_mod(base_type: str, text: str) -> bool:
    """防禦詞綴在防具上、攻速與命中在武器上屬於 Local。"""
    if _ACCESSORY.search(base_type):
        return False
    return bool(_DEFENCE.search(text) or _WEAPON.search(base_type))
