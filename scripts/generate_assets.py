#!/usr/bin/env python3
"""Generate crisp app icons, sample 500x500 WebP thumbnails, and starter site/recipes.json."""

from __future__ import annotations

import hashlib
import io
import math
from pathlib import Path
import sys

from PIL import Image, ImageDraw, ImageFilter

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from ingest import Recipe, atomic_write_json, compile_catalog  # noqa: E402

DATA_DIR = ROOT / "data"
SITE_DIR = ROOT / "site"
ICONS_DIR = SITE_DIR / "icons"
IMG_DIR = SITE_DIR / "img"
MAX_WEBP_BYTES = 60 * 1024


def save_webp_under_limit(img: Image.Image, path: Path, max_bytes: int = MAX_WEBP_BYTES) -> int:
    path.parent.mkdir(parents=True, exist_ok=True)
    for quality in (86, 80, 74, 68, 60):
        buf = io.BytesIO()
        img.convert("RGB").save(buf, format="WEBP", quality=quality, method=6)
        data = buf.getvalue()
        if len(data) <= max_bytes:
            path.write_bytes(data)
            return len(data)
    raise RuntimeError(f"Could not save {path.name} under {max_bytes} bytes")


def draw_gradient(size: tuple[int, int], top_rgb: tuple[int, int, int], bottom_rgb: tuple[int, int, int]) -> Image.Image:
    w, h = size
    img = Image.new("RGB", size)
    draw = ImageDraw.Draw(img)
    for y in range(h):
        t = y / max(1, h - 1)
        r = int(top_rgb[0] + (bottom_rgb[0] - top_rgb[0]) * t)
        g = int(top_rgb[1] + (bottom_rgb[1] - top_rgb[1]) * t)
        b = int(top_rgb[2] + (bottom_rgb[2] - top_rgb[2]) * t)
        draw.line([(0, y), (w, y)], fill=(r, g, b))
    return img


def make_app_icon(size: int) -> Image.Image:
    # Draw at 4x for silky anti-aliasing
    scale = 4
    s = size * scale
    bg = draw_gradient((s, s), (212, 97, 56), (168, 63, 30)).convert("RGBA")

    # Subtle radial warm highlight
    glow = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    gd = ImageDraw.Draw(glow)
    gd.ellipse((int(s * 0.1), int(-s * 0.15), int(s * 0.9), int(s * 0.65)), fill=(255, 210, 175, 42))
    bg = Image.alpha_composite(bg, glow.filter(ImageFilter.GaussianBlur(radius=int(s * 0.08))))

    draw = ImageDraw.Draw(bg)

    # Open cookbook centered well within 70% maskable safe zone
    cx, cy = s // 2, int(s * 0.52)
    book_w = int(s * 0.56)
    book_h = int(s * 0.38)
    half_w = book_w // 2
    top_y = cy - book_h // 2
    bot_y = cy + book_h // 2
    arch = int(s * 0.038)
    cream = (250, 246, 239, 255)
    cream_shadow = (232, 222, 208, 255)
    spine = (145, 52, 23, 255)
    sage = (74, 128, 96, 255)
    ink = (182, 162, 144, 255)

    # Drop shadow under book
    shadow = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    sd = ImageDraw.Draw(shadow)
    sd.rounded_rectangle(
        (cx - half_w - int(s * 0.015), top_y + int(s * 0.025), cx + half_w + int(s * 0.015), bot_y + int(s * 0.045)),
        radius=int(s * 0.04),
        fill=(70, 20, 8, 95),
    )
    bg = Image.alpha_composite(bg, shadow.filter(ImageFilter.GaussianBlur(radius=int(s * 0.025))))
    draw = ImageDraw.Draw(bg)

    # Book cover base
    pad = int(s * 0.018)
    draw.rounded_rectangle(
        (cx - half_w - pad, top_y + pad, cx + half_w + pad, bot_y + pad + int(s * 0.015)),
        radius=int(s * 0.03),
        fill=(242, 233, 220, 255),
    )

    # Left page polygon with gentle curve
    left_pts = [
        (cx - half_w, top_y),
        (cx - int(half_w * 0.35), top_y - int(arch * 0.55)),
        (cx, top_y + int(arch * 0.35)),
        (cx, bot_y + int(arch * 0.35)),
        (cx - int(half_w * 0.35), bot_y - int(arch * 0.3)),
        (cx - half_w, bot_y),
    ]
    right_pts = [
        (cx + half_w, top_y),
        (cx + int(half_w * 0.35), top_y - int(arch * 0.55)),
        (cx, top_y + int(arch * 0.35)),
        (cx, bot_y + int(arch * 0.35)),
        (cx + int(half_w * 0.35), bot_y - int(arch * 0.3)),
        (cx + half_w, bot_y),
    ]
    draw.polygon(left_pts, fill=cream)
    draw.polygon(right_pts, fill=cream_shadow)

    # Subtle page lines
    line_w = max(2, int(s * 0.012))
    for i in range(4):
        ly = top_y + int(book_h * (0.28 + i * 0.16))
        draw.line(
            [(cx - half_w + int(s * 0.055), ly), (cx - int(s * 0.055), ly)],
            fill=ink,
            width=line_w,
        )
        if i > 0:
            draw.line(
                [(cx + int(s * 0.055), ly), (cx + half_w - int(s * 0.055), ly)],
                fill=ink,
                width=line_w,
            )

    # Spine crease
    draw.line([(cx, top_y + int(arch * 0.3)), (cx, bot_y + int(arch * 0.38))], fill=spine, width=max(2, int(s * 0.012)))

    # Little ribbon bookmark
    bm_x = cx + int(s * 0.095)
    bm_w = int(s * 0.042)
    bm_top = top_y - int(arch * 0.52)
    bm_bot = top_y + int(book_h * 0.44)
    draw.polygon(
        [
            (bm_x, bm_top),
            (bm_x + bm_w, bm_top),
            (bm_x + bm_w, bm_bot),
            (bm_x + bm_w // 2, bm_bot - int(s * 0.025)),
            (bm_x, bm_bot),
        ],
        fill=(194, 83, 43, 255),
    )

    # Stylized herb sprig rising gracefully above the spine
    stem_bot = (cx, top_y - int(s * 0.025))
    stem_top = (cx - int(s * 0.01), top_y - int(s * 0.14))
    draw.line([stem_bot, stem_top], fill=(250, 246, 239, 255), width=max(2, int(s * 0.013)))
    # Two leaves
    draw.ellipse(
        (cx - int(s * 0.088), top_y - int(s * 0.135), cx - int(s * 0.008), top_y - int(s * 0.06)),
        fill=cream,
        outline=sage,
        width=max(2, int(s * 0.008)),
    )
    draw.ellipse(
        (cx + int(s * 0.005), top_y - int(s * 0.15), cx + int(s * 0.085), top_y - int(s * 0.075)),
        fill=cream,
        outline=sage,
        width=max(2, int(s * 0.008)),
    )

    return bg.resize((size, size), Image.Resampling.LANCZOS).convert("RGB")


def make_cookies_thumbnail(size: int = 500) -> Image.Image:
    s = size * 2
    bg = draw_gradient((s, s), (239, 224, 200), (214, 184, 146)).convert("RGBA")

    # Warm parchment plate shadow
    shadow = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    sd = ImageDraw.Draw(shadow)
    sd.ellipse((115, 135, 915, 925), fill=(95, 62, 32, 70))
    bg = Image.alpha_composite(bg, shadow.filter(ImageFilter.GaussianBlur(radius=28)))

    draw = ImageDraw.Draw(bg)
    # Ceramic plate
    draw.ellipse((100, 100, 900, 900), fill=(248, 244, 236, 255), outline=(225, 214, 198, 255), width=8)
    draw.ellipse((145, 145, 855, 855), outline=(233, 224, 210, 255), width=4)

    # Subtle napkin corner
    draw.polygon([(0, 740), (290, 1000), (0, 1000)], fill=(198, 121, 88, 220))
    draw.polygon([(0, 775), (255, 1000), (0, 1000)], fill=(184, 106, 74, 220))

    def draw_cookie(cx: int, cy: int, r: int, seed_angle: float) -> None:
        cs = Image.new("RGBA", (s, s), (0, 0, 0, 0))
        cd = ImageDraw.Draw(cs)
        cd.ellipse((cx - r + 8, cy - r + 18, cx + r + 8, cy + r + 18), fill=(82, 48, 20, 90))
        bg_local = Image.alpha_composite(bg, cs.filter(ImageFilter.GaussianBlur(radius=16)))
        bg.paste(bg_local)

        d = ImageDraw.Draw(bg)
        # Wavy cookie silhouette
        pts = []
        for i in range(36):
            ang = 2 * math.pi * i / 36
            wobble = 1.0 + 0.045 * math.sin(ang * 5 + seed_angle) + 0.025 * math.cos(ang * 8 - seed_angle)
            pts.append((cx + r * wobble * math.cos(ang), cy + r * wobble * math.sin(ang)))
        d.polygon(pts, fill=(188, 126, 68, 255))
        # Golden baked center
        inner_r = int(r * 0.82)
        d.ellipse((cx - inner_r, cy - inner_r, cx + inner_r, cy + inner_r), fill=(210, 152, 88, 255))
        # Warm edge highlight ring
        d.arc((cx - r + 14, cy - r + 14, cx + r - 14, cy + r - 14), 205, 325, fill=(235, 188, 128, 175), width=8)

        # Chocolate chunks
        chip_offsets = [
            (-0.42, -0.32, 0.16),
            (0.18, -0.45, 0.14),
            (0.42, -0.05, 0.17),
            (-0.12, 0.04, 0.19),
            (-0.44, 0.28, 0.15),
            (0.16, 0.36, 0.16),
            (0.02, -0.22, 0.11),
            (0.32, 0.24, 0.12),
        ]
        for ox, oy, cr in chip_offsets:
            px = cx + int(r * ox)
            py = cy + int(r * oy)
            rad = int(r * cr)
            d.ellipse((px - rad, py - int(rad * 0.82), px + rad, py + int(rad * 0.82)), fill=(62, 36, 22, 255))
            d.ellipse(
                (px - int(rad * 0.45), py - int(rad * 0.45), px + int(rad * 0.1), py - int(rad * 0.05)),
                fill=(108, 68, 44, 180),
            )

        # Flaky sea salt crystals
        for ox, oy in [(-0.22, -0.1), (0.28, -0.26), (-0.18, 0.32), (0.08, 0.16)]:
            sx = cx + int(r * ox)
            sy = cy + int(r * oy)
            d.polygon([(sx, sy - 6), (sx + 7, sy), (sx, sy + 6), (sx - 7, sy)], fill=(252, 249, 242, 235))

    draw_cookie(395, 395, 195, 0.4)
    draw_cookie(635, 485, 185, 1.7)
    draw_cookie(465, 655, 190, 2.9)

    return bg.resize((size, size), Image.Resampling.LANCZOS).convert("RGB")


def make_paprikas_thumbnail(size: int = 500) -> Image.Image:
    s = size * 2
    bg = draw_gradient((s, s), (92, 58, 42), (58, 34, 24)).convert("RGBA")

    # Warm wooden table plank lines
    td = ImageDraw.Draw(bg)
    for y in (190, 410, 640, 860):
        td.line([(0, y), (s, y)], fill=(46, 26, 18, 95), width=4)

    # Subtle woven placemat arc
    td.ellipse((70, 70, 930, 930), fill=(198, 168, 128, 38), outline=(224, 198, 162, 65), width=4)

    # Bowl shadow
    shadow = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    sd = ImageDraw.Draw(shadow)
    sd.ellipse((125, 150, 915, 930), fill=(24, 10, 4, 145))
    bg = Image.alpha_composite(bg, shadow.filter(ImageFilter.GaussianBlur(radius=30)))

    d = ImageDraw.Draw(bg)
    # Rustic cream ceramic bowl rim
    d.ellipse((100, 100, 900, 900), fill=(244, 237, 224, 255))
    d.ellipse((118, 118, 882, 882), fill=(228, 214, 192, 255))
    # Rich paprika sauce
    d.ellipse((148, 148, 852, 852), fill=(198, 78, 38, 255))
    d.ellipse((178, 178, 822, 822), fill=(214, 98, 48, 255))

    # Creamy sauce swirl
    for radius, color, ox, oy in [
        (255, (226, 118, 60, 210), -18, -14),
        (195, (236, 146, 86, 175), 22, 18),
    ]:
        d.ellipse((500 - radius + ox, 500 - radius + oy, 500 + radius + ox, 500 + radius + oy), fill=color)

    # Nokedli / spaetzle dumplings nestled on one side
    nokedli_pts = [
        (275, 520, 48, 30, 0.3),
        (340, 585, 52, 32, -0.4),
        (295, 625, 44, 28, 0.5),
        (395, 650, 50, 30, 0.1),
        (365, 520, 44, 26, -0.6),
        (455, 615, 46, 28, 0.7),
        (255, 455, 42, 26, -0.2),
        (485, 685, 48, 29, -0.3),
    ]
    for nx, ny, rx, ry, _ in nokedli_pts:
        d.ellipse((nx - rx, ny - ry + 6, nx + rx, ny + ry + 6), fill=(142, 54, 24, 150))
        d.ellipse((nx - rx, ny - ry, nx + rx, ny + ry), fill=(242, 224, 168, 255))
        d.ellipse((nx - rx + 12, ny - ry + 6, nx + rx - 14, ny), fill=(252, 242, 206, 200))

    # Braised chicken pieces coated in velvety paprika sauce
    for cx, cy, rx, ry in [(565, 405, 138, 108), (430, 350, 105, 86), (620, 565, 112, 92)]:
        d.ellipse((cx - rx, cy - ry + 12, cx + rx, cy + ry + 12), fill=(148, 46, 20, 165))
        d.ellipse((cx - rx, cy - ry, cx + rx, cy + ry), fill=(192, 68, 30, 255))
        d.ellipse((cx - int(rx * 0.75), cy - int(ry * 0.72), cx + int(rx * 0.55), cy + int(ry * 0.35)), fill=(218, 96, 46, 220))
        # Gloss highlight
        d.arc((cx - rx + 26, cy - ry + 20, cx + rx - 26, cy + ry - 20), 205, 310, fill=(250, 198, 154, 175), width=8)

    # Dollop of tejföl (sour cream) in the center
    d.ellipse((430, 418, 560, 536), fill=(248, 245, 238, 255))
    d.ellipse((448, 434, 542, 514), fill=(255, 253, 248, 255))
    d.arc((455, 440, 538, 510), 25, 210, fill=(230, 224, 212, 200), width=5)

    # Chopped parsley & paprika oil flecks
    for px, py, r in [
        (488, 462, 12),
        (518, 488, 10),
        (465, 490, 9),
        (585, 355, 11),
        (640, 515, 10),
        (360, 420, 11),
        (395, 570, 9),
    ]:
        d.ellipse((px - r, py - int(r * 0.7), px + r, py + int(r * 0.7)), fill=(62, 118, 58, 245))
    for ox, oy, r in [(475, 472, 6), (508, 452, 5), (532, 474, 4)]:
        d.ellipse((ox - r, oy - r, ox + r, oy + r), fill=(182, 42, 22, 230))

    return bg.resize((size, size), Image.Resampling.LANCZOS).convert("RGB")


def make_soup_thumbnail(size: int = 500) -> Image.Image:
    s = size * 2
    bg = draw_gradient((s, s), (232, 236, 226), (196, 208, 188)).convert("RGBA")

    # Linen cloth diagonal accent
    d_bg = ImageDraw.Draw(bg)
    d_bg.polygon([(660, 0), (1000, 0), (1000, 390)], fill=(214, 198, 174, 190))

    # Shadow under bowl
    shadow = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    sd = ImageDraw.Draw(shadow)
    sd.ellipse((120, 145, 910, 920), fill=(52, 64, 46, 95))
    bg = Image.alpha_composite(bg, shadow.filter(ImageFilter.GaussianBlur(radius=28)))

    d = ImageDraw.Draw(bg)
    # Stoneware bowl
    d.ellipse((100, 100, 900, 900), fill=(246, 243, 236, 255), outline=(212, 206, 192, 255), width=8)
    # Bright roasted tomato soup
    d.ellipse((150, 150, 850, 850), fill=(198, 56, 36, 255))
    d.ellipse((182, 182, 818, 818), fill=(218, 72, 42, 255))

    # Olive oil drizzle ribbons
    oil_pts = [
        (330, 360),
        (430, 315),
        (560, 350),
        (650, 440),
        (630, 565),
        (515, 645),
        (385, 610),
        (330, 500),
    ]
    d.line(oil_pts, fill=(238, 198, 78, 225), width=14, joint="curve")
    # Cream swirl arc
    d.arc((270, 270, 730, 730), 210, 355, fill=(252, 244, 228, 215), width=18)
    d.arc((335, 335, 665, 665), 40, 170, fill=(252, 244, 228, 190), width=12)

    # Golden toasted croutons
    for cx, cy, w in [(375, 430, 52), (595, 395, 48), (470, 575, 56), (345, 540, 44)]:
        d.rounded_rectangle((cx - w, cy - w // 2 + 8, cx + w, cy + w // 2 + 8), radius=10, fill=(138, 36, 20, 130))
        d.rounded_rectangle((cx - w, cy - w // 2, cx + w, cy + w // 2), radius=10, fill=(224, 178, 108, 255))
        d.rounded_rectangle((cx - w + 10, cy - w // 2 + 8, cx + w - 12, cy + 4), radius=6, fill=(242, 208, 146, 200))

    # Fresh basil leaves in the center
    def draw_leaf(cx: int, cy: int, rx: int, ry: int, angle_deg: float) -> None:
        layer = Image.new("RGBA", (s, s), (0, 0, 0, 0))
        ld = ImageDraw.Draw(layer)
        ld.ellipse((cx - rx, cy - ry, cx + rx, cy + ry), fill=(52, 128, 62, 255))
        ld.line([(cx - rx + 10, cy), (cx + rx - 10, cy)], fill=(96, 176, 98, 220), width=5)
        rotated = layer.rotate(angle_deg, center=(cx, cy), resample=Image.Resampling.BICUBIC)
        bg.paste(Image.alpha_composite(bg, rotated))

    draw_leaf(475, 455, 68, 36, -32)
    draw_leaf(535, 485, 62, 34, 28)
    draw_leaf(490, 515, 46, 26, 78)

    # Freshly cracked black pepper flecks
    for px, py in [
        (430, 390),
        (560, 550),
        (640, 495),
        (390, 620),
        (515, 340),
        (320, 470),
        (615, 345),
    ]:
        d = ImageDraw.Draw(bg)
        d.ellipse((px - 4, py - 4, px + 4, py + 4), fill=(48, 28, 22, 210))

    return bg.resize((size, size), Image.Resampling.LANCZOS).convert("RGB")


def det_hash(label: str) -> str:
    return hashlib.sha256(f"recipebook-starter:{label}".encode("utf-8")).hexdigest()


def build_sample_recipes() -> list[dict]:
    samples = [
        Recipe(
            id="brown-butter-chocolate-chip-cookies",
            title="Brown Butter Chocolate Chip Cookies",
            categories=["Wypieki", "Desery"],
            servings=24,
            prepMinutes=20,
            cookMinutes=12,
            thumbnail="img/brown-butter-chocolate-chip-cookies.webp",
            sourceHash=det_hash("brown-butter-chocolate-chip-cookies"),
            addedAt="2026-12-20T18:30:00Z",
            ingredients=[
                {
                    "amount": 225,
                    "unit": "g",
                    "item": "unsalted butter",
                    "notes": "cut into pieces",
                    "originalAmount": 1,
                    "originalUnit": "cup",
                },
                {
                    "amount": 200,
                    "unit": "g",
                    "item": "dark brown sugar",
                    "notes": "packed",
                    "originalAmount": 1,
                    "originalUnit": "cup",
                },
                {
                    "amount": 100,
                    "unit": "g",
                    "item": "granulated sugar",
                    "notes": None,
                    "originalAmount": 0.5,
                    "originalUnit": "cup",
                },
                {
                    "amount": 2,
                    "unit": "",
                    "item": "large eggs",
                    "notes": "room temperature",
                    "originalAmount": None,
                    "originalUnit": None,
                },
                {
                    "amount": 10,
                    "unit": "ml",
                    "item": "vanilla extract",
                    "notes": None,
                    "originalAmount": 2,
                    "originalUnit": "tsp",
                },
                {
                    "amount": 280,
                    "unit": "g",
                    "item": "all-purpose flour",
                    "notes": "spooned and leveled",
                    "originalAmount": 2.25,
                    "originalUnit": "cup",
                },
                {
                    "amount": 5,
                    "unit": "g",
                    "item": "baking soda",
                    "notes": None,
                    "originalAmount": 1,
                    "originalUnit": "tsp",
                },
                {
                    "amount": 4,
                    "unit": "g",
                    "item": "kosher salt",
                    "notes": "plus flaky salt for topping",
                    "originalAmount": 0.75,
                    "originalUnit": "tsp",
                },
                {
                    "amount": 285,
                    "unit": "g",
                    "item": "dark chocolate chunks",
                    "notes": "roughly chopped, 60-70% cacao",
                    "originalAmount": 10,
                    "originalUnit": "oz",
                },
            ],
            steps=[
                {
                    "text": "Melt the butter in a light-colored saucepan over medium heat, swirling occasionally, until it foams and smells nutty with deep amber milk solids.",
                },
                {
                    "text": "Transfer the brown butter to a large heatproof bowl and let it cool slightly until warm rather than hot.",
                },
                {
                    "text": "Whisk in the brown sugar and granulated sugar until glossy, then whisk in the eggs one at a time followed by the vanilla extract.",
                },
                {
                    "text": "Fold in the flour, baking soda, and salt until a few streaks remain, then fold in the chocolate chunks. Chill the dough if you prefer thicker cookies.",
                },
                {
                    "text": "Preheat the oven to 175°C (350°F) and line two baking sheets with parchment paper. Scoop 3-tablespoon mounds spaced 5 cm apart.",
                },
                {
                    "text": "Bake until the edges are crisp and golden brown while the centers look slightly soft. Finish immediately with flaky sea salt.",
                },
            ],
        ),
        Recipe(
            id="kurczak-paprykowy",
            title="Kurczak paprykowy z kluskami",
            categories=["Obiad i kolacja"],
            servings=4,
            prepMinutes=15,
            cookMinutes=45,
            thumbnail="img/kurczak-paprykowy.webp",
            sourceHash=det_hash("kurczak-paprykowy"),
            addedAt="2026-12-18T12:15:00Z",
            ingredients=[
                {
                    "amount": 1,
                    "unit": "kg",
                    "item": "udek z kurczaka",
                    "notes": "ze skórą i kością, posolonych",
                    "group": "Kurczak i baza",
                },
                {
                    "amount": 2,
                    "unit": "szt.",
                    "item": "cebule",
                    "notes": "drobno posiekane",
                    "group": "Kurczak i baza",
                },
                {
                    "amount": 2,
                    "unit": "ząbki",
                    "item": "czosnku",
                    "notes": "przeciśnięte przez praskę",
                    "group": "Kurczak i baza",
                },
                {
                    "amount": 30,
                    "unit": "g",
                    "item": "masła klarowanego lub oleju",
                    "notes": None,
                    "group": "Kurczak i baza",
                },
                {
                    "amount": 20,
                    "unit": "g",
                    "item": "słodkiej papryki mielonej",
                    "notes": "najlepiej węgierskiej",
                    "group": "Kurczak i baza",
                },
                {
                    "amount": 1,
                    "unit": "szt.",
                    "item": "papryka czerwona",
                    "notes": "pokrojona w kostkę",
                    "group": "Kurczak i baza",
                },
                {
                    "amount": 1,
                    "unit": "szt.",
                    "item": "pomidor",
                    "notes": "sparzony, obrany i pokrojony w kostkę",
                    "group": "Kurczak i baza",
                },
                {
                    "amount": 250,
                    "unit": "ml",
                    "item": "bulionu drobiowego",
                    "notes": None,
                    "group": "Kurczak i baza",
                },
                {
                    "amount": 200,
                    "unit": "g",
                    "item": "śmietany 18%",
                    "notes": "w temperaturze pokojowej",
                    "group": "Zagęszczenie i podanie",
                },
                {
                    "amount": 20,
                    "unit": "g",
                    "item": "mąki pszennej",
                    "notes": "do zagęszczenia sosu",
                    "group": "Zagęszczenie i podanie",
                },
                {
                    "amount": 1,
                    "unit": "pęczek",
                    "item": "natki pietruszki",
                    "notes": "do podania",
                    "group": "Zagęszczenie i podanie",
                },
            ],
            steps=[
                {
                    "text": "W szerokim garnku rozgrzej tłuszcz i na małym ogniu zeszklij drobno posiekaną cebulę ze szczyptą soli, często mieszając.",
                    "group": "Baza i duszenie",
                },
                {
                    "text": "Dodaj czosnek, pokrojoną paprykę i pomidora. Duś razem, aż warzywa zmiękną i utworzą gęstą bazę.",
                    "group": "Baza i duszenie",
                },
                {
                    "text": "Zdejmij garnek z ognia, wsyp słodką paprykę i dokładnie wymieszaj, żeby się nie przypaliła. Natychmiast wlej część bulionu.",
                    "group": "Baza i duszenie",
                },
                {
                    "text": "Włóż posolone udka kurczaka, dolej resztę bulionu, przykryj i duś na małym ogniu do pełnej miękkości mięsa.",
                    "group": "Baza i duszenie",
                },
                {
                    "text": "Wyjmij mięso na talerz. Śmietanę wymieszaj z mąką na gładko, zahartuj kilkoma łyżkami gorącego sosu, wlej do garnka i zagotuj, aż sos zgęstnieje.",
                    "group": "Zagęszczenie i podanie",
                },
                {
                    "text": "Włóż kurczaka z powrotem do sosu, posyp świeżą natką pietruszki i podawaj na gorąco z kluskami kładzionymi.",
                    "group": "Zagęszczenie i podanie",
                },
            ],
        ),
        Recipe(
            id="krem-z-pieczonych-pomidorow",
            title="Krem z pieczonych pomidorów z bazylią",
            categories=["Zupy", "Wegetariańskie", "Szybkie"],
            servings=4,
            prepMinutes=10,
            cookMinutes=25,
            thumbnail="img/krem-z-pieczonych-pomidorow.webp",
            sourceHash=det_hash("krem-z-pieczonych-pomidorow"),
            addedAt="2026-12-15T19:00:00Z",
            ingredients=[
                {
                    "amount": 900,
                    "unit": "g",
                    "item": "pomidorów śliwkowych",
                    "notes": "przekrojonych na pół",
                    "originalAmount": 2,
                    "originalUnit": "lb",
                },
                {
                    "amount": 1,
                    "unit": "szt.",
                    "item": "średnia cebula żółta",
                    "notes": "pokrojona w ćwiartki",
                    "originalAmount": None,
                    "originalUnit": None,
                },
                {
                    "amount": 4,
                    "unit": "ząbki",
                    "item": "czosnku",
                    "notes": "w łupinach",
                    "originalAmount": None,
                    "originalUnit": None,
                },
                {
                    "amount": 45,
                    "unit": "ml",
                    "item": "oliwy z oliwek extra virgin",
                    "notes": "plus trochę do skropienia",
                    "originalAmount": 3,
                    "originalUnit": "tbsp",
                },
                {
                    "amount": 480,
                    "unit": "ml",
                    "item": "bulionu warzywnego",
                    "notes": None,
                    "originalAmount": 2,
                    "originalUnit": "cup",
                },
                {
                    "amount": 15,
                    "unit": "g",
                    "item": "świeżych liści bazylii",
                    "notes": "luźno ułożonych",
                    "originalAmount": 0.5,
                    "originalUnit": "cup",
                },
                {
                    "amount": 60,
                    "unit": "ml",
                    "item": "śmietanki 30%",
                    "notes": "opcjonalnie do podania",
                    "originalAmount": 0.25,
                    "originalUnit": "cup",
                },
                {
                    "amount": 5,
                    "unit": "g",
                    "item": "soli morskiej",
                    "notes": "oraz świeżo mielony czarny pieprz",
                    "originalAmount": 1,
                    "originalUnit": "tsp",
                },
            ],
            steps=[
                {
                    "text": "Rozgrzej piekarnik do 200°C (400°F). Na blasze wymieszaj połówki pomidorów, ćwiartki cebuli i ząbki czosnku z oliwą, solą i pieprzem.",
                },
                {
                    "text": "Piecz, aż brzegi pomidorów lekko się skarmelizują, a cebula będzie miękka.",
                },
                {
                    "text": "Wyciśnij upieczony czosnek z łupin i przełóż wszystkie warzywa razem z sokiem z blachy do blendera. Dodaj bulion warzywny oraz świeżą bazylię.",
                },
                {
                    "text": "Zblenduj na idealnie gładki krem, a następnie podgrzej delikatnie w garnku i dopraw do smaku.",
                },
                {
                    "text": "Nalej do ciepłych misek, wykończ kleksem śmietanki lub odrobiną oliwy i podawaj z chrupiącymi grzankami.",
                },
            ],
        ),
    ]
    return [r.model_dump(mode="json") for r in samples]


def main() -> None:
    ICONS_DIR.mkdir(parents=True, exist_ok=True)
    IMG_DIR.mkdir(parents=True, exist_ok=True)

    icon_specs = [
        ("apple-touch-icon.png", 180),
        ("icon-192.png", 192),
        ("icon-512.png", 512),
    ]
    for filename, dim in icon_specs:
        icon = make_app_icon(dim)
        out = ICONS_DIR / filename
        icon.save(out, format="PNG", optimize=True)
        print(f"Generated {out.relative_to(ROOT)} ({dim}x{dim}, {out.stat().st_size} bytes)")

    thumb_specs = [
        ("brown-butter-chocolate-chip-cookies.webp", make_cookies_thumbnail),
        ("kurczak-paprykowy.webp", make_paprikas_thumbnail),
        ("krem-z-pieczonych-pomidorow.webp", make_soup_thumbnail),
    ]
    for filename, maker in thumb_specs:
        out = IMG_DIR / filename
        size_bytes = save_webp_under_limit(maker(500), out)
        print(f"Generated {out.relative_to(ROOT)} (500x500, {size_bytes} bytes)")

    recipes = build_sample_recipes()
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    for recipe in recipes:
        recipe_path = DATA_DIR / f"{recipe['id']}.json"
        atomic_write_json(recipe_path, recipe)
        print(f"Wrote {recipe_path.relative_to(ROOT)}")

    recipes_path = SITE_DIR / "recipes.json"
    compiled = compile_catalog(DATA_DIR, recipes_path)
    print(f"Compiled {recipes_path.relative_to(ROOT)} ({len(compiled)} recipes)")


if __name__ == "__main__":
    main()
