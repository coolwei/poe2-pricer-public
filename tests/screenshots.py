"""合成遊戲截圖：帶雜訊的場景上疊加深黑底、亮色文字的裝備框。"""

import random
from io import BytesIO

from PIL import Image, ImageChops, ImageDraw, ImageFont

ITEM_LINES = [
    "Dread Loop of Testing", "Sapphire Ring", "Item Level: 75", "+28% to Cold Resistance",
    "+92 to maximum Life", "+40% to Fire Resistance", "+30 to maximum Mana", "Requires Level 60",
]  # fmt: skip


def scene(width, height, brightness=120, noise=24, seed=1):
    """`noise` 決定 PNG 的壓縮難度；3840×2160 搭配 24 約為 15 MB。"""
    rng = random.Random(seed)
    small = (width // 40, height // 40)
    blobs = Image.frombytes("RGB", small, rng.randbytes(small[0] * small[1] * 3))
    blobs = blobs.point([value * brightness // 256 for value in range(256)] * 3)
    grain = Image.frombytes("RGB", (width, height), rng.randbytes(width * height * 3))
    grain = grain.point([value * noise // 256 for value in range(256)] * 3)
    return ImageChops.add(blobs.resize((width, height), Image.Resampling.BICUBIC), grain)


def draw_tooltip(image, x, y, width, font_size, lines=ITEM_LINES):
    """畫上一個裝備框並回傳其範圍；前兩行是有底色的名稱標題列。"""
    draw = ImageDraw.Draw(image)
    font = ImageFont.load_default(font_size)
    line_height = font_size * 3 // 2
    box = (x, y, x + width, y + line_height * (len(lines) + 1))
    draw.rectangle(box, fill=(6, 6, 8))
    draw.rectangle((x, y, x + width, y + 2 * line_height), fill=(70, 50, 20))
    for index, line in enumerate(lines):
        color = (255, 255, 119) if index < 2 else (136, 136, 255)
        center = (x + width // 2, y + line_height * index + line_height * (1 if index > 1 else 0.5))
        draw.text(center, line, font=font, fill=color, anchor="mm")
    return box


def encode(image, image_format="PNG", **options):
    buffer = BytesIO()
    image.save(buffer, image_format, **({"compress_level": 1} | options))
    return buffer.getvalue()
