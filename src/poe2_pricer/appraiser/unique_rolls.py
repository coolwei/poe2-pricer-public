"""傳奇裝備的變動詞綴：查詢 Roll 區間，並換算成合理的市集篩選值。

`unique_rolls.json` 由 `scripts/update_unique_rolls.py` 手動產生並隨套件打包，查詢時不連網。
只收錄有 Roll 區間的詞綴；完全固定的傳奇以空清單表示，與「尚未收錄」區分。

好壞方向不能由區間的書寫順序判斷，來源同時有 `(50-30)% reduced` 與 `(30-50)% reduced`。
一律換成「增加」方向比較（減少 50% 即 -50）：預設愈大愈好，`lower` 標記愈小愈好的詞綴，
例如自己身上的點燃持續時間，減少 50% 優於減少 30%。
"""

import json
import re
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from functools import cache
from math import isfinite
from pathlib import Path
from typing import Any

from poe2_pricer.appraiser.stat_matcher import (
    StatMatch,
    mod_numbers,
    mod_type_of,
    normalize_mod_text,
    positive_form,
)
from poe2_pricer.parser.roll_ranges import RANGE
from poe2_pricer.schemas import ItemMod

ROLLS_PATH = Path(__file__).with_name("unique_rolls.json")

Slot = tuple[float, float]  # 區間的（前端, 後端）

MAX_ROLL_FILTERS = 3  # 條件愈多，同時符合的掛單愈少
MIN_SELECTED_ROLL = 0.6  # 低於此比例的詞綴不影響售價，列入只會減少樣本

_DASHES = {0x2013: "-", 0x2014: "-", 0x2212: "-"}
_OWN_TYPES = {"implicit", "explicit"}  # 其餘類型都是後天附加，不屬於傳奇本身

_LOWER_IS_BETTER = re.compile(
    r"(?:duration|effect of \w+|magnitude of \w+|duration of \w+) on you\b"
    r"|life loss from corrupted blood|charges per use|charges used|seconds to cooldown"
    r"|detonation time|every (?:\(|#)|at least (?:\(|#)|minions revive .* slower|\bcosts? .*tribute"
    r"|increased cost of skills|you take .* damage|as physical damage$(?<=skills as physical damage)"
    r"|^enemies in your presence gain|^hits against you|bypasses energy shield"
    r"|deliriousness to players|^ice crystals have .* maximum life",
    re.IGNORECASE,
)


def lower_is_better(english: str) -> bool:
    """換成「增加」方向後，數值愈小對玩家愈有利的詞綴；只認得英文，供更新腳本標記資料。"""
    return bool(_LOWER_IS_BETTER.search(english.translate(_DASHES)))


@dataclass(frozen=True)
class RollDefinition:
    """一條變動詞綴；`slots` 依序對應文字中的每個數字，固定數字的兩端相同。"""

    text: str
    kind: str
    template: str
    negated: bool
    slots: tuple[Slot, ...]
    larger_is_better: bool  # 以本文的寫法而言，數字愈大愈好；兩種語言相同
    translation: "RollDefinition | None" = None

    @classmethod
    def parse(cls, text: str, kind: str, lower: bool = False) -> "RollDefinition":
        text = text.translate(_DASHES)
        template, negated = _template_key(RANGE.sub("0", text))
        slots = tuple(
            zip(mod_numbers(_at_end(text, 2)), mod_numbers(_at_end(text, 3)), strict=True)
        )
        return cls(text, kind, template, negated, slots, larger_is_better=lower == negated)

    @property
    def varies(self) -> bool:
        return any(first != last for first, last in self.slots)

    @property
    def lines(self) -> int:
        return self.text.count("\n") + 1

    def read(
        self, numbers: tuple[float, ...], slots: tuple[Slot, ...]
    ) -> tuple["Reading", ...]:
        """本身與另一種語言的寫法。

        兩者語序可能不同，因此以相同的區間對應數字；固定數字則各自沿用，
        例如英文的 "eight seconds" 沒有數字，中文則是「8秒」。
        """
        readings = [Reading(_at_end(self.text, 2), numbers, slots)]
        if self.translation is None:
            return tuple(readings)
        varying = [i for i, (first, last) in enumerate(self.slots) if first != last]
        pairs = []
        for slot in self.translation.slots:
            if slot[0] == slot[1]:
                pairs.append((slot[0], slot))
                continue
            index = next((i for i in varying if self.slots[i] == slot), None)
            if index is None:
                return tuple(readings)
            varying.remove(index)
            pairs.append((numbers[index], slots[index]))
        if not varying:
            text = _at_end(self.translation.text, 2)
            readings.append(Reading(text, *map(tuple, zip(*pairs))))  # type: ignore[arg-type]
        return tuple(readings)


@dataclass(frozen=True)
class Reading:
    """詞綴在某一種語言的寫法；`text` 的變動數字以區間前端代入，只用來比對 `stat_id`。"""

    text: str
    numbers: tuple[float, ...]
    slots: tuple[Slot, ...]


def _template_key(text: str) -> tuple[str, bool]:
    """（比對用樣板, 是否為「減少」類）；忽略複數，因為「1 Charm Slot」與「2 Charm Slots」相同。"""
    template, negated = positive_form(normalize_mod_text(text))
    return re.sub(r"s\b", "", template), negated


def _at_end(text: str, group: int) -> str:
    """將每個區間換成前端（2）或後端（3）的數值；`-(15-10)` 的負號套用到兩端。"""

    def end(match: re.Match[str]) -> str:
        value = float(match[group].translate(_DASHES).replace(",", "")) * (-1 if match[1] == "-" else 1)
        return f"{value:+.10g}"

    return RANGE.sub(end, text)


@dataclass(frozen=True)
class RolledMod:
    """裝備上的一條變動詞綴；`readings` 第一個為裝備原文的語言。"""

    text: str
    kind: str
    larger_is_better: bool
    indexes: tuple[int, ...]  # 對應 `ItemSpec.mods` 的位置，跨行詞綴會有多個
    readings: tuple[Reading, ...]


@dataclass(frozen=True)
class RollFilter:
    """已對應 `stat_id` 的變動詞綴；數值皆以官方詞綴的正負方向表示。"""

    stat_ids: tuple[str, ...]  # 超過一個表示文字相同而無法區分，符合任一個即可
    text: str
    value: float
    worst: float
    best: float
    integral: bool
    shown: tuple[float, float, float]  # 裝備原文的（數值, 區間前端, 區間後端）

    @property
    def quality(self) -> float:
        """0 為最差、1 為最好；汙染或品質可能讓數值超出區間，因此不限制範圍。"""
        return (self.value - self.worst) / (self.best - self.worst)

    @property
    def percent(self) -> int:
        return round(min(max(self.quality, 0), 1) * 100)

    def describe(self) -> str:
        value, first, last = (f"{number:.4g}" if abs(number) < 1000 else f"{number:.0f}"
                              for number in self.shown)  # fmt: skip
        joiner = " ~ " if "-" in first + last else "–"
        return f"{value} ({first}{joiner}{last}, {self.percent}% Roll)"

    def condition(self, slack: float) -> dict[str, float]:
        """容許比實際數值差 `slack` 個區間寬度，但不放寬到區間之外，也不比實際數值嚴格。"""
        quality = min(self.quality, max(0.0, self.quality - slack))
        limit = self.worst + quality * (self.best - self.worst)
        limit = round(limit) if self.integral else round(limit, 2)
        if self.best > self.worst:
            return {"min": _compact(min(limit, self.value))}
        return {"max": _compact(max(limit, self.value))}


def _compact(number: float) -> float:
    return int(number) if number == int(number) else number


class UniqueRolls:
    """`bases` 只列出繁中譯名相同的傳奇（例如「死亡之聲」），用來以基底區分。"""

    def __init__(
        self,
        data: Mapping[str, Sequence[Mapping[str, Any]]],
        bases: Mapping[str, Sequence[str]] | None = None,
    ) -> None:
        self._mods = {name.casefold(): mods for name, mods in data.items()}
        self._bases = bases or {}

    def __contains__(self, name: str) -> bool:
        return name.casefold() in self._mods

    def on_base(self, names: Sequence[str], bases: Iterable[str]) -> str | None:
        """同名傳奇中基底相符的一個；無法確定時為 None。"""
        wanted = set(bases)
        found = [name for name in names if wanted & set(self._bases.get(name, ()))]
        return found[0] if len(found) == 1 else None

    def definitions(self, name: str) -> list[RollDefinition]:
        """中英文各一份，貼上的文字為何種語言都能比對；未收錄或全部固定時為空。"""
        found = []
        for mod in self._mods.get(name.casefold(), ()):
            english = RollDefinition.parse(mod["en"], mod["kind"], mod.get("lower", False))
            # 方向以英文判斷：中文的「減少」用法不一定與英文對應，例如 slower 譯為減少速度。
            chinese = replace(
                RollDefinition.parse(mod["zh"], mod["kind"]),
                larger_is_better=english.larger_is_better,
            )
            found += [replace(english, translation=chinese), replace(chinese, translation=english)]
        return found


@cache
def load_unique_rolls() -> UniqueRolls:
    data = json.loads(ROLLS_PATH.read_text(encoding="utf-8"))
    return UniqueRolls(data["uniques"], data["bases"])


def find_rolled_mods(
    mods: Sequence[ItemMod], definitions: Iterable[RollDefinition]
) -> list[RolledMod]:
    """找出裝備上的變動詞綴；區間以進階複製格式自帶者優先，其次才是資料庫。"""
    by_template: dict[str, list[RollDefinition]] = defaultdict(list)
    for definition in definitions:
        by_template[definition.template].append(definition)
    longest = max((d.lines for found in by_template.values() for d in found), default=1)

    pairs = []
    for start in range(len(mods)):
        for count in range(1, min(longest, len(mods) - start) + 1):
            window = mods[start : start + count]
            kinds = {kind for mod in window if (kind := mod_type_of(mod.text))}
            if len(kinds) > 1 or not kinds <= _OWN_TYPES:
                continue
            kind = next(iter(kinds), None)
            text = " ".join(mod.text for mod in window)
            template, negated = _template_key(text)
            numbers = mod_numbers(text)
            # 有標示類型時必須相同：固定屬性與隨機屬性可能同文，但屬於不同的 stat。
            known = [
                d
                for d in by_template.get(template, ())
                if len(d.slots) == len(numbers) and kind in (None, d.kind)
            ]
            annotated = None
            if count == 1 and window[0].roll_text:
                annotated = RollDefinition.parse(window[0].roll_text, kind or "explicit")
                if len(annotated.slots) != len(numbers):
                    annotated = None
                elif template not in by_template:
                    # 只有資料庫完全沒有這條詞綴時才單憑自帶的區間；有但類型不符者不採用。
                    lower = lower_is_better(text)
                    known = [replace(annotated, larger_is_better=lower == annotated.negated)]
            for definition in known:
                # 橫跨 0 的區間，裝備文字可能與資料庫一正一反，統一成資料庫的寫法。
                sign = -1 if negated != definition.negated else 1
                slots = definition.slots
                if annotated:
                    slots = tuple((sign * first, sign * last) for first, last in annotated.slots)
                if all(first == last for first, last in slots):
                    continue
                aligned = tuple(sign * number for number in numbers)
                outside = sum(
                    not min(slot) <= number <= max(slot) for number, slot in zip(aligned, slots)
                )
                # 同樣板的詞綴以數值落在區間內者優先；沒有標示類型時先視為隨機屬性。
                rank = (outside, definition.kind != "explicit", -count, start)
                rolled = RolledMod(
                    text, definition.kind, definition.larger_is_better,
                    tuple(range(start, start + count)), definition.read(aligned, slots),
                )  # fmt: skip
                pairs.append((rank, definition, rolled))

    found: list[RolledMod] = []
    used_mods: set[int] = set()
    used_definitions: set[int] = set()
    for _, definition, rolled in sorted(pairs, key=lambda pair: pair[0]):
        if id(definition) in used_definitions or used_mods & set(rolled.indexes):
            continue
        used_definitions.add(id(definition))
        used_mods.update(rolled.indexes)
        found.append(rolled)
    return sorted(found, key=lambda rolled: rolled.indexes)


def to_filter(rolled: RolledMod, reading: Reading, match: StatMatch) -> RollFilter | None:
    """換算成官方詞綴的數值；`match` 為 `reading.text` 的比對結果。

    官方視為固定的數字不列入，因此可能沒有可篩選的區間；類型不同的 stat 不採用。
    """
    if not match.rolled or not match.stat_id.startswith(f"{rolled.kind}."):
        return None

    def average(numbers: Sequence[float]) -> float:
        return sum(numbers[i] for i in match.rolled) / len(match.rolled)

    value = average(reading.numbers)
    first, last = (average([slot[end] for slot in reading.slots]) for end in (0, 1))
    if first == last or not isfinite(value):
        return None
    sign = -1 if match.negated else 1
    worst, best = sorted((first, last), reverse=not rolled.larger_is_better)
    return RollFilter(
        stat_ids=(match.stat_id, *match.same_text),
        text=rolled.text,
        value=sign * value,
        worst=sign * worst,
        best=sign * best,
        integral=len(match.rolled) == 1 and all(n == int(n) for n in (value, first, last)),
        shown=(value, first, last),
    )


def merge_filters(filters: Iterable[RollFilter]) -> list[RollFilter]:
    """同一詞綴出現多次時相加，與市集的比對方式一致。"""
    merged: dict[tuple[str, ...], RollFilter] = {}
    for new in filters:
        if (old := merged.get(new.stat_ids)) is None:
            merged[new.stat_ids] = new
        elif (old.best > old.worst) == (new.best > new.worst):
            merged[new.stat_ids] = RollFilter(
                stat_ids=old.stat_ids,
                text=f"{old.text} + {new.text}",
                value=old.value + new.value,
                worst=old.worst + new.worst,
                best=old.best + new.best,
                integral=old.integral and new.integral,
                shown=tuple(a + b for a, b in zip(old.shown, new.shown)),  # type: ignore[arg-type]
            )
    return list(merged.values())


def select_filters(
    filters: Sequence[RollFilter],
) -> list[tuple[RollFilter, dict[str, float]]]:
    """挑出值得篩選的詞綴與其條件，最好的在前。

    只採用 Roll 至少六成的詞綴，避免把低 Roll 也鎖死；全部偏低時只保留最好的一條。
    Roll 愈高容許的落差愈小，才不會被低 Roll 的地板價拉低；條件愈多則放得愈寬。
    """
    # 同分時隨機屬性優先，固定屬性多由基底決定。
    ranked = sorted(filters, key=lambda f: (-f.quality, f.stat_ids[0].startswith("implicit.")))
    chosen = [f for f in ranked if f.quality >= MIN_SELECTED_ROLL][:MAX_ROLL_FILTERS]
    chosen = chosen or ranked[:1]
    widen = 1 + 0.5 * (len(chosen) - 1)
    return [
        (f, f.condition((0.1 + 0.2 * (1 - min(max(f.quality, 0), 1))) * widen)) for f in chosen
    ]


def build_stat_groups(
    chosen: Iterable[tuple[RollFilter, dict[str, float]]],
) -> list[dict[str, Any]]:
    """trade2 的 `stats` 條件；無法區分的 `stat_id` 以「至少符合一個」表示。"""
    exact = []
    groups = []
    for roll, condition in chosen:
        options = [{"id": stat_id, "value": condition} for stat_id in roll.stat_ids]
        if len(options) == 1:
            exact += options
        else:
            groups.append({"type": "count", "value": {"min": 1}, "filters": options})
    return ([{"type": "and", "filters": exact}] if exact else []) + groups
