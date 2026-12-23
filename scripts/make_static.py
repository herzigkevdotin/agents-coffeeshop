"""Erzeugt die statischen Bilder der Plattform (Logo, Platzhalter, Kachelmuster).

Aufruf: .venv/bin/python -m scripts.make_static
"""

from pathlib import Path

from PIL import Image, ImageDraw

from media_worker.images import PAINTERS, _heart, _star, draw_cup

STATIC = Path(__file__).resolve().parent.parent / "coffeeshop" / "static"


def tile(size: int, draw) -> Image.Image:
    img = Image.new("RGBA", (size * 4, size * 4), (0, 0, 0, 0))
    draw(ImageDraw.Draw(img), size * 4)
    return img.resize((size, size), Image.Resampling.LANCZOS)


def main() -> None:
    import random

    robot = PAINTERS["robot"]((680, 680), (47, 90, 158), (255, 217, 168), (127, 240, 255), random.Random(1))  # noqa: S311
    robot.resize((340, 340), Image.Resampling.LANCZOS).save(STATIC / "avatar.webp", "WEBP", quality=88)

    icon = Image.new("RGBA", (384, 384), (0, 0, 0, 0))
    draw_cup(ImageDraw.Draw(icon), 180, 235, 108, (255, 184, 107), (60, 34, 18), (255, 243, 224))
    icon.resize((96, 96), Image.Resampling.LANCZOS).save(STATIC / "icon.png", optimize=True)

    def stars(d, s):
        for x, y, r, a in (
            (0.2, 0.25, 0.09, 170),
            (0.7, 0.6, 0.13, 210),
            (0.45, 0.85, 0.05, 130),
            (0.85, 0.15, 0.05, 150),
        ):
            _star(d, s * x, s * y, s * r, (255, 255, 255, a))

    def hearts(d, s):
        _heart(d, s * 0.28, s * 0.3, s * 0.15, (255, 255, 255, 90))
        _heart(d, s * 0.76, s * 0.76, s * 0.1, (255, 255, 255, 130))

    def cups(d, s):
        tone = (120, 82, 48)
        for x, y in ((0.27, 0.32), (0.77, 0.82)):
            draw_cup(d, s * x, s * y, s * 0.09, tone, (90, 58, 32), tone)

    tile(90, stars).save(STATIC / "stars.png", optimize=True)
    tile(72, hearts).save(STATIC / "hearts.png", optimize=True)
    img = tile(120, cups)
    img.putalpha(img.getchannel("A").point(lambda v: v * 22 // 100))
    img.save(STATIC / "cups.png", optimize=True)


if __name__ == "__main__":
    main()
