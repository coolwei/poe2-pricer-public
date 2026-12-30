"""截圖前處理：驗證上傳的圖片，過大時裁切到裝備區並壓縮後才送往 New API。

瀏覽器端（`web/static/image_tools.js`）使用同一套偵測演算法與常數，修改時必須同步；
`tests/test_image_preprocess.py` 會比對兩者的結果。
"""

import struct
from dataclasses import dataclass
from io import BytesIO

from PIL import Image, ImageChops, ImageOps

MAX_PIXELS = 50_000_000  # 足以容納 8K 或三螢幕 4K；再大則可能是解壓縮炸彈
MAX_OUTPUT_BYTES = 4 * 1024 * 1024
MAX_SIDE = 2400

_FORMATS = ("PNG", "JPEG", "WEBP", "GIF", "BMP", "AVIF")
_PASSTHROUGH = {"PNG": "image/png", "JPEG": "image/jpeg", "WEBP": "image/webp"}
_DECODE_ERRORS = (
    OSError, SyntaxError, ValueError, EOFError, IndexError, struct.error,
    Image.DecompressionBombError,
)  # fmt: skip

# --- 偵測常數（與 image_tools.js 相同） ---
# 介面文字大小與畫面高度成比例，因此以短邊決定分析解析度，超寬螢幕的文字才不會糊掉。
ANALYSIS_SHORT_SIDE, ANALYSIS_LONG_SIDE = 900, 4000
CELL = 8
DARK_LUMA = 48
EDGE_DELTA = 40
MIN_EDGE = 0.08  # 文字格：筆畫邊緣比例
MIN_DARK = 0.25  # 文字格：黑底比例
GAP_X, GAP_Y = 3, 4  # 相距幾格以內的文字視為同一區塊
MIN_CROP_SOURCE = 1000  # 長邊小於此值的圖片視為已裁切
MAX_CROP_AREA = 0.7  # 裁切後仍超過此比例就沒有裁切的意義
PADDING = 0.04  # 留白須涵蓋裝備框的名稱標題列，其背景有花紋，不一定被視為文字

Box = tuple[int, int, int, int]


class InvalidImageError(ValueError):
    """圖片無法解碼、格式不支援或解析度過大。"""


@dataclass(frozen=True)
class ProcessedImage:
    content: bytes
    mime_type: str
    size: tuple[int, int]
    crop: Box | None = None


def prepare_image(content: bytes) -> ProcessedImage:
    """驗證圖片；檔案或解析度過大時裁切並壓縮至 `MAX_OUTPUT_BYTES` 以內，否則原樣回傳。

    需要大量 CPU，非同步程式應在執行緒中呼叫。無效的圖片拋出 `InvalidImageError`。
    """
    try:
        with Image.open(BytesIO(content), formats=_FORMATS) as source:
            if source.width * source.height > MAX_PIXELS:
                raise InvalidImageError("解析度過大")
            source.load()  # Image.open 只讀檔頭，完整解碼才能發現損毀
            mime_type = _PASSTHROUGH.get(source.format or "")
            if mime_type and len(content) <= MAX_OUTPUT_BYTES and max(source.size) <= MAX_SIDE:
                return ProcessedImage(content, mime_type, source.size)
            image = _to_rgb(source)  # 可能就是 source 本身，離開 with 只會關閉檔案
    except InvalidImageError:
        raise
    except _DECODE_ERRORS as error:
        raise InvalidImageError("不是有效的圖片或檔案已損毀") from error

    crop = detect_tooltip_area(image)
    if crop:
        cropped = image.crop(crop)
        image.close()
        image = cropped
    data, size = _compress(image)
    return ProcessedImage(data, "image/jpeg", size, crop)


def _to_rgb(source: Image.Image) -> Image.Image:
    """轉為正向的 RGB，透明處填黑；`source` 之後不可再使用。

    5,000 萬像素的影像每份約佔 200 MB，因此就地處理並立即釋放中繼副本。
    """
    ImageOps.exif_transpose(source, in_place=True)
    if source.has_transparency_data:
        rgba = source if source.mode == "RGBA" else _replace(source, source.convert("RGBA"))
        image = Image.new("RGB", rgba.size)
        image.paste(rgba, mask=rgba)
        return _replace(rgba, image)
    return source if source.mode == "RGB" else _replace(source, source.convert("RGB"))


def _replace(old: Image.Image, new: Image.Image) -> Image.Image:
    old.close()
    return new


def _compress(image: Image.Image) -> tuple[bytes, tuple[int, int]]:
    """長邊縮至 `MAX_SIDE`，仍過大時先降品質，再逐步縮小；`image` 會被就地修改並釋放。"""
    image.thumbnail((MAX_SIDE, MAX_SIDE), Image.Resampling.LANCZOS)
    data = _encode(image, 90)
    for quality in (82, 74):
        if len(data) > MAX_OUTPUT_BYTES:
            data = _encode(image, quality)
    while len(data) > MAX_OUTPUT_BYTES:
        image = _replace(image, image.resize([max(1, side * 4 // 5) for side in image.size]))
        data = _encode(image, 74)
    size = image.size
    image.close()
    return data, size


def _encode(image: Image.Image, quality: int) -> bytes:
    buffer = BytesIO()
    # 4:4:4 取樣：保留深色背景上藍、橘色小字的清晰度。
    image.save(buffer, "JPEG", quality=quality, subsampling=0)
    return buffer.getvalue()


# --- 裝備框偵測 ---


def detect_tooltip_area(image: Image.Image) -> Box | None:
    """找出所有裝備框（深黑底、多行亮色文字）的聯集範圍並加上留白。

    沒有高信心的裝備框，或裁切後省不了多少面積時回傳 `None`。
    """
    if max(image.size) < MIN_CROP_SOURCE:
        return None
    scale = min(
        1.0, ANALYSIS_SHORT_SIDE / min(image.size), ANALYSIS_LONG_SIDE / max(image.size)
    )
    width, height = (max(1, round(side * scale)) for side in image.size)
    cols, rows = width // CELL, height // CELL
    if not cols or not rows:
        return None
    luma = image.resize((width, height), Image.Resampling.BOX).convert("L")
    dark = luma.point([255 if value < DARK_LUMA else 0 for value in range(256)])
    shifted = luma.copy()
    shifted.paste(luma, (1, 0))
    edges = ImageChops.difference(luma, shifted).point(
        [255 if value > EDGE_DELTA else 0 for value in range(256)]
    )

    area = (0, 0, cols * CELL, rows * CELL)
    dark_cells = dark.crop(area).reduce(CELL).tobytes()
    edge_cells = edges.crop(area).reduce(CELL).tobytes()
    text_cells = {
        index
        for index in range(cols * rows)
        if edge_cells[index] >= MIN_EDGE * 255 and dark_cells[index] >= MIN_DARK * 255
    }

    confident = False
    blocks: list[Box] = []
    for left, top, right, bottom in _group_cells(text_cells, cols, rows):
        block_cols, block_rows = right - left, bottom - top
        if block_cols < 10 or block_rows < 3:
            continue
        darkness = sum(
            sum(dark_cells[row * cols + left : row * cols + right]) for row in range(top, bottom)
        ) / (255 * block_cols * block_rows)
        lines = _count_lines(edges, (left * CELL, top * CELL, right * CELL, bottom * CELL))
        # 較弱的文字區塊也併入範圍：寧可多留，不可切掉沒把握的裝備框。
        if darkness >= 0.45 and lines >= 3:
            left, right = _extend_panel(dark_cells, cols, (left, top, right, bottom))
            blocks.append((left, top, right, bottom))
            confident |= block_cols >= 12 and block_rows >= 8 and darkness >= 0.55 and lines >= 4
    if not confident:
        return None

    padding = PADDING * max(image.size)
    to_source = CELL / scale
    box = (
        max(0, int(min(block[0] for block in blocks) * to_source - padding)),
        max(0, int(min(block[1] for block in blocks) * to_source - padding)),
        min(image.width, int(max(block[2] for block in blocks) * to_source + padding)),
        min(image.height, int(max(block[3] for block in blocks) * to_source + padding)),
    )
    cropped_area = (box[2] - box[0]) * (box[3] - box[1])
    return box if cropped_area <= MAX_CROP_AREA * image.width * image.height else None


def _group_cells(cells: set[int], cols: int, rows: int) -> list[Box]:
    """把鄰近的文字格合併成區塊，回傳各區塊的格座標範圍。"""
    remaining = set(cells)
    groups: list[Box] = []
    while remaining:
        stack = [remaining.pop()]
        left, top, right, bottom = cols, rows, 0, 0
        while stack:
            row, col = divmod(stack.pop(), cols)
            left, right = min(left, col), max(right, col + 1)
            top, bottom = min(top, row), max(bottom, row + 1)
            for near_row in range(max(0, row - GAP_Y), min(rows, row + GAP_Y + 1)):
                for near_col in range(max(0, col - GAP_X), min(cols, col + GAP_X + 1)):
                    near = near_row * cols + near_col
                    if near in remaining:
                        remaining.remove(near)
                        stack.append(near)
        groups.append((left, top, right, bottom))
    return groups


def _extend_panel(dark_cells: bytes, cols: int, block: Box) -> tuple[int, int]:
    """沿黑底把左右邊界延伸到裝備框邊緣，每側最多延伸文字寬度的一半。

    物品名稱可能比詞綴更寬，又因標題列有花紋而未被視為文字。
    """
    left, top, right, bottom = block
    limit = (right - left) // 2

    def is_dark(col: int) -> bool:
        column = dark_cells[top * cols + col : bottom * cols : cols]
        return sum(column) >= 0.7 * 255 * (bottom - top)

    start, end = left, right
    while start > max(0, left - limit) and is_dark(start - 1):
        start -= 1
    while end < min(cols, right + limit) and is_dark(end):
        end += 1
    return start, end


def _count_lines(edges: Image.Image, box: Box) -> int:
    """計算文字行數：分成 4 個直欄各自計算，取最大值，避免並排裝備框的行距互相填滿。"""
    left, top, right, bottom = box
    strip = (right - left) // 4
    best = 0
    for index in range(4):
        x = left + index * strip
        column = edges.crop((x, top, x + strip, bottom))
        lines = height = 0
        for ink in (*column.resize((1, bottom - top), Image.Resampling.BOX).tobytes(), 0):
            if ink >= MIN_EDGE * 255:
                height += 1
                continue
            if 4 <= height <= 40:
                lines += 1
            height = 0
        best = max(best, lines)
    return best
