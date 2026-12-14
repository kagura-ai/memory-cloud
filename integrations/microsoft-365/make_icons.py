"""Generate the Microsoft 365 app icons from the brand mark (#3167).

Writes, next to this file:

- ``color.png``: 192x192, full bleed (no transparency, no rounded corners, no
  border), white background, the mark centred inside the 120x120 safe area.
- ``outline.png``: 32x32, white on transparent: every pixel is pure white and
  only the alpha channel carries the shape (the mark's silhouette, 2 px padding).

Source: ``source/kagura-logo-512-transparent.png``. Run with the backend venv
(Pillow), then commit both PNGs; ``build.py`` checks their size and colours.

    backend/.venv/bin/python integrations/microsoft-365/make_icons.py
"""

from __future__ import annotations

from pathlib import Path

from PIL import Image

HERE = Path(__file__).resolve().parent
SOURCE = HERE / "source" / "kagura-logo-512-transparent.png"

COLOR_SIZE = 192
COLOR_SAFE_AREA = 120
COLOR_BACKGROUND = (255, 255, 255, 255)
OUTLINE_SIZE = 32
OUTLINE_PADDING = 2


def _mark() -> Image.Image:
    """The source mark cropped to its visible pixels."""
    image = Image.open(SOURCE).convert("RGBA")
    bbox = image.getchannel("A").getbbox()
    if bbox is None:
        raise SystemExit(f"{SOURCE} has no visible pixels")
    return image.crop(bbox)


def _fit(image: Image.Image, box: int) -> Image.Image:
    """``image`` scaled to fit a ``box`` x ``box`` square, aspect kept."""
    scale = box / max(image.size)
    size = (max(1, round(image.width * scale)), max(1, round(image.height * scale)))
    # Pillow resizes RGBA with premultiplied alpha, so edges do not darken.
    return image.resize(size, Image.Resampling.LANCZOS)


def _centred(canvas: Image.Image, image: Image.Image) -> Image.Image:
    offset = ((canvas.width - image.width) // 2, (canvas.height - image.height) // 2)
    canvas.alpha_composite(image, offset)
    return canvas


def color_icon() -> Image.Image:
    canvas = Image.new("RGBA", (COLOR_SIZE, COLOR_SIZE), COLOR_BACKGROUND)
    return _centred(canvas, _fit(_mark(), COLOR_SAFE_AREA)).convert("RGB")


def outline_icon() -> Image.Image:
    alpha = _fit(_mark(), OUTLINE_SIZE - 2 * OUTLINE_PADDING).getchannel("A")
    mask = Image.new("L", (OUTLINE_SIZE, OUTLINE_SIZE), 0)
    mask.paste(
        alpha, ((OUTLINE_SIZE - alpha.width) // 2, (OUTLINE_SIZE - alpha.height) // 2)
    )
    # White everywhere, including the fully transparent pixels: the icon has
    # one colour and the alpha channel alone draws it.
    icon = Image.new("RGBA", (OUTLINE_SIZE, OUTLINE_SIZE), (255, 255, 255, 0))
    icon.putalpha(mask)
    return icon


def main() -> None:
    color_icon().save(HERE / "color.png", optimize=True)
    outline_icon().save(HERE / "outline.png", optimize=True)
    print(f"wrote {HERE / 'color.png'} and {HERE / 'outline.png'}")


if __name__ == "__main__":
    main()
