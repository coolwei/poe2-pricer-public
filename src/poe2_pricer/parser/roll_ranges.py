"""Roll 區間的共用語法，例如 `+45(30-50)` 的 `(30-50)`；解析文字與查詢資料庫都以此為準。"""

import re

_DASH = r"[-–—−]"
_SIGN = r"[+\-−]"
_LEADING_SIGN = rf"(?:(?<![\d)]){_SIGN})?"  # 緊接在數字或區間後的 `-` 是「至」，不是負號
# 不回溯，長串數字才不會耗費平方時間。
NUMBER = r"\d++(?:,\d++)*+(?:\.\d++)?+"
# 遊戲數值的合理長度；限制長度也讓換算後的數值不會以科學記號表示。
_BOUND = r"(?:\d{1,9}|\d{1,3}(?:,\d{3}){1,2})(?:\.\d{1,4})?"
_RANGE = rf"\(\s*+({_SIGN}?{_BOUND})\s*+{_DASH}\s*+({_SIGN}?{_BOUND})\s*+\)"

RANGE = re.compile(rf"({_LEADING_SIGN}){_RANGE}")
"""資料庫與 `ItemMod.roll_text` 的寫法：（前方正負號, 前端, 後端）。"""

# 開頭的限制讓每串數字只嘗試一次。
_ROLLED = re.compile(
    rf"(?<!\d)(?<!\d,)(?:({_LEADING_SIGN}{NUMBER})|({_LEADING_SIGN})\(({_SIGN}?{NUMBER})\))\s*+{_RANGE}"
)


def split_rolls(line: str) -> tuple[str, str | None]:
    """拆開進階複製格式的數值與區間，回傳（只有數值的文字, 只有區間的文字）。

    `+45(30 - 50) to Dexterity` 與 `+(45)(30-50) to Dexterity` 都得到
    `+45 to Dexterity` 與 `(30-50) to Dexterity`；沒有區間時後者為 None。
    """

    def value(match: re.Match[str]) -> str:
        return match[1] or match[2] + match[3]

    def bounds(match: re.Match[str]) -> str:
        return f"({match[4]}-{match[5]})".replace("−", "-")

    text, count = _ROLLED.subn(value, line)
    return text, _ROLLED.sub(bounds, line) if count else None
