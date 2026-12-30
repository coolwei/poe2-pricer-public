import json
import shutil
import subprocess
from io import BytesIO
from pathlib import Path

import pytest
from PIL import Image

from poe2_pricer.parser import image_preprocess
from poe2_pricer.parser.image_preprocess import (
    MAX_OUTPUT_BYTES,
    MAX_SIDE,
    InvalidImageError,
    detect_tooltip_area,
    prepare_image,
)
from tests.screenshots import ITEM_LINES, draw_tooltip, encode, scene


def contains(outer, inner):
    return (
        outer[0] <= inner[0] and outer[1] <= inner[1]
        and outer[2] >= inner[2] and outer[3] >= inner[3]
    )  # fmt: skip


def area(box):
    return (box[2] - box[0]) * (box[3] - box[1])


def shrink(box, margin):
    return (box[0] + margin, box[1] + margin, box[2] - margin, box[3] - margin)


@pytest.mark.parametrize(
    ("size", "font_size"),
    [((1920, 1080), 14), ((2560, 1440), 19), ((3840, 2160), 28), ((5120, 1440), 19)],
)
@pytest.mark.parametrize("brightness", [40, 200])
def test_detects_single_tooltip(size, font_size, brightness):
    image = scene(*size, brightness=brightness)
    tooltip = draw_tooltip(image, size[0] // 2, size[1] // 4, font_size * 24, font_size)
    crop = detect_tooltip_area(image)
    assert crop and contains(crop, shrink(tooltip, 16))
    assert area(crop) < 0.35 * size[0] * size[1]


def test_union_covers_every_tooltip():
    image = scene(3840, 2160)
    boxes = [
        draw_tooltip(image, 1500, 500, 680, 28),
        draw_tooltip(image, 2200, 560, 680, 28, ITEM_LINES[:7]),
        draw_tooltip(image, 1500, 1100, 680, 28),
    ]
    crop = detect_tooltip_area(image)
    assert crop
    assert all(contains(crop, shrink(box, 16)) for box in boxes)


def test_long_name_wider_than_mods_is_kept():
    image = scene(3840, 2160, brightness=200)
    lines = ["Extraordinarily Long Unique Name Of Doom", "Ring", "+28 to Strength", "+30 to maximum Mana",
             "+17 to Dexterity", "+18% to Fire Resistance", "+9% to Cold Resistance"]  # fmt: skip
    tooltip = draw_tooltip(image, 1500, 600, 640, 28, lines)
    crop = detect_tooltip_area(image)
    assert crop and crop[0] <= 1540 and crop[2] >= 2100
    assert crop[1] <= tooltip[1] and crop[3] >= tooltip[3]


@pytest.mark.parametrize("brightness", [0, 40, 120, 255])
def test_scene_without_tooltip_is_not_cropped(brightness):
    assert detect_tooltip_area(scene(2560, 1440, brightness=brightness)) is None


@pytest.mark.parametrize("color", ["black", "white"])
def test_blank_images_are_not_cropped(color):
    assert detect_tooltip_area(Image.new("RGB", (2560, 1440), color)) is None


def test_pure_noise_is_not_cropped():
    assert detect_tooltip_area(scene(1920, 1080, brightness=0, noise=256)) is None


def test_tight_tooltip_is_not_cropped():
    small = Image.new("RGB", (720, 460))
    draw_tooltip(small, 0, 0, 720, 28)
    assert detect_tooltip_area(small) is None
    large = Image.new("RGB", (1500, 1000))
    draw_tooltip(large, 0, 0, 1499, 70)
    assert detect_tooltip_area(large) is None


def test_large_screenshot_is_cropped_and_compressed():
    image = scene(3840, 2160)
    tooltip = draw_tooltip(image, 1900, 500, 680, 28)
    original = encode(image)
    assert len(original) > 10 * 1024 * 1024

    result = prepare_image(original)
    assert result.crop and contains(result.crop, shrink(tooltip, 16))
    assert result.mime_type == "image/jpeg"
    assert len(result.content) < 1024 * 1024
    with Image.open(BytesIO(result.content)) as output:
        assert output.format == "JPEG"
        # 裁切後不需縮小，文字維持原始解析度
        assert output.size == result.size
        assert output.size == (
            result.crop[2] - result.crop[0], result.crop[3] - result.crop[1],
        )  # fmt: skip


def test_large_scene_without_tooltip_is_only_compressed():
    result = prepare_image(encode(scene(3840, 2160)))
    assert result.crop is None
    assert result.size == (MAX_SIDE, 1350)
    assert len(result.content) <= MAX_OUTPUT_BYTES


def test_incompressible_image_shrinks_until_it_fits(monkeypatch):
    monkeypatch.setattr(image_preprocess, "MAX_OUTPUT_BYTES", 200_000)
    result = prepare_image(encode(scene(1600, 900, brightness=0, noise=256)))
    assert len(result.content) <= 200_000
    assert max(result.size) < 1600


@pytest.mark.parametrize("image_format", ["PNG", "JPEG", "WEBP"])
def test_small_images_are_unchanged(image_format):
    original = encode(Image.new("RGB", (640, 480), "navy"), image_format)
    result = prepare_image(original)
    assert result.content is original
    assert result.mime_type == f"image/{image_format.lower()}"


def test_unusual_formats_and_transparency_become_jpeg():
    assert prepare_image(encode(Image.new("RGB", (64, 64)), "BMP")).mime_type == "image/jpeg"
    transparent = Image.new("RGBA", (3000, 100), (255, 255, 255, 0))
    result = prepare_image(encode(transparent))
    with Image.open(BytesIO(result.content)) as output:
        assert max(output.getpixel((10, 10))) < 8  # 透明處為黑底而非白底


@pytest.mark.parametrize(
    "content",
    [b"", b"not an image", b"\x89PNG\r\n\x1a\n" + b"\0" * 64, b"<svg xmlns='x'/>",
     encode(scene(400, 400))[:-5000], encode(scene(400, 400), "JPEG")[:2000]],
    ids=["empty", "text", "bad-header", "svg", "truncated-png", "truncated-jpeg"],
)  # fmt: skip
def test_invalid_images_are_rejected(content):
    with pytest.raises(InvalidImageError, match="損毀"):
        prepare_image(content)


@pytest.mark.parametrize("size", [(8000, 7000), (15000, 15000)])
def test_excessive_resolution_is_rejected(size):
    with pytest.raises(InvalidImageError):
        prepare_image(encode(Image.new("1", size), compress_level=9))


@pytest.mark.skipif(not shutil.which("node"), reason="需要 Node.js")
@pytest.mark.parametrize("size", [(1920, 1080), (3840, 2160), (5120, 1440), (1300, 2000)])
@pytest.mark.parametrize("tooltips", [0, 1, 2])
def test_browser_detection_matches_backend(tmp_path, size, tooltips):
    image = scene(*size)
    font_size = min(size) // 77
    for index in range(tooltips):
        draw_tooltip(image, 100 + index * font_size * 25, size[1] // 4, font_size * 24, font_size)
    scale = min(1, 900 / min(size))
    analysis = image.resize(
        (round(size[0] * scale), round(size[1] * scale)), Image.Resampling.BOX
    )
    raw = tmp_path / "pixels.rgba"
    raw.write_bytes(analysis.convert("RGBA").tobytes())
    script = Path(__file__).with_name("image_tools_detect.mjs")
    output = subprocess.run(
        ["node", script, *map(str, size), raw], capture_output=True, text=True, timeout=30
    )
    assert output.returncode == 0, output.stderr
    browser = json.loads(output.stdout)
    backend = detect_tooltip_area(image)
    assert (backend is not None) == (tooltips > 0)
    if backend:
        x, y, width, height = (browser[key] for key in ("x", "y", "width", "height"))
        assert (x, y, x + width, y + height) == pytest.approx(backend, abs=2)
    else:
        assert browser is None


@pytest.mark.skipif(not shutil.which("node"), reason="需要 Node.js")
def test_browser_reads_size_before_decoding_and_releases_canvases(tmp_path):
    image = scene(320, 200)
    variants = [("PNG", {}), ("GIF", {}), ("BMP", {}), ("JPEG", {"exif": b"Exif\0\0" + b"x" * 9000}),
                ("JPEG", {"progressive": True}), ("WEBP", {}), ("WEBP", {"lossless": True}),
                ("WEBP", {"exif": b"Exif\0\0x"})]  # fmt: skip
    paths = []
    for index, (image_format, options) in enumerate(variants):
        paths.append(tmp_path / f"{index}")
        image.save(paths[-1], image_format, **options)
    (tmp_path / "unknown").write_bytes(b"not an image" * 10)
    script = Path(__file__).with_name("image_tools_process.mjs")
    output = subprocess.run(
        ["node", script, *paths, tmp_path / "unknown"], capture_output=True, text=True, timeout=30
    )
    assert output.returncode == 0, output.stderr
    assert json.loads(output.stdout) == [[320, 200]] * len(variants) + [None]


@pytest.mark.parametrize("mode", ["RGB", "RGBA", "P", "L"])
def test_intermediate_images_are_released(monkeypatch, mode):
    closed = []
    close = Image.Image.close
    monkeypatch.setattr(Image.Image, "close", lambda self: (closed.append(self.size), close(self)))
    result = prepare_image(encode(Image.new(mode, (3000, 2000))))
    assert result.size == (MAX_SIDE, 1600)
    # 不需轉換的 RGB 沒有副本；其他模式轉換後立即釋放原始影像
    assert closed.count((3000, 2000)) == (0 if mode == "RGB" else 1)
    assert closed[-1] == (MAX_SIDE, 1600)


def test_exif_orientation_is_applied():
    image = Image.new("RGB", (3000, 1000), "navy")
    exif = Image.Exif()
    exif[0x0112] = 6
    buffer = BytesIO()
    image.save(buffer, "JPEG", exif=exif)
    assert prepare_image(buffer.getvalue()).size == (800, MAX_SIDE)
