"""Графика ТВ-режима: логотип загрузки, заставка Kodi, оверлей ассистента,
цифры часов и встроенные пейзажи. Запуск из корня пакета:

    python3 tools/make_tv_assets.py

Нужны numpy и Pillow (с libraqm — для моноширинных цифр). Готовые файлы уже лежат
в пакете; скрипт нужен только чтобы поменять картинки.
"""
import json
import math
import os
import random
import sys
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFilter, ImageFont

ROOT = Path(__file__).resolve().parent.parent / "speaker" / "install" / "tv"
KODI = ROOT / "kodi"
SVC = KODI / "addons" / "service.jarvis"
SAV = KODI / "addons" / "screensaver.jarvis"
PLY = ROOT / "plymouth" / "jarvis"

FONT_DIRS = ["/usr/share/fonts/opentype/inter", "/usr/share/fonts/truetype/inter"]
CYAN = (63, 208, 255)
NAVY = (13, 27, 42)


def font(name, size):
    for d in FONT_DIRS:
        p = Path(d) / name
        if p.exists():
            return ImageFont.truetype(str(p), size)
    sys.exit(f"нет шрифта {name} (пакет fonts-inter)")


def out(path: Path, img: Image.Image, **kw):
    path.parent.mkdir(parents=True, exist_ok=True)
    img.save(path, **kw)
    print(f"{path.relative_to(ROOT.parent.parent.parent)}  {img.size[0]}x{img.size[1]}  "
          f"{path.stat().st_size // 1024} КБ")


def glow(img: Image.Image, radius: float, gain: float = 1.0) -> Image.Image:
    """Свечение: размытая копия под оригиналом (RGBA)."""
    g = img.filter(ImageFilter.GaussianBlur(radius))
    if gain != 1.0:
        a = np.asarray(g).astype(np.float32)
        a[..., 3] = np.clip(a[..., 3] * gain, 0, 255)
        g = Image.fromarray(a.astype(np.uint8), "RGBA")
    return Image.alpha_composite(g, img)


# ------------------------------------------------------------------ логотип

def mark(size: int, ring=CYAN, bars=(255, 255, 255)) -> Image.Image:
    """Знак: голубое кольцо (как кольцо светодиодов колонки) и три полоски голоса —
    тот же рисунок, что значок панели сервера."""
    s = 4                                            # рисуем крупнее и уменьшаем: ровные края
    W = size * s
    im = Image.new("RGBA", (W, W), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    c = W / 2
    r = W * 0.36
    w = W * 0.055
    d.ellipse([c - r, c - r, c + r, c + r], outline=ring + (255,), width=int(w))
    bw = W * 0.075
    for dx, hh in ((-0.17, 0.155), (0.0, 0.29), (0.17, 0.155)):
        x = c + dx * W
        h = hh * W
        d.rounded_rectangle([x - bw / 2, c - h / 2, x + bw / 2, c + h / 2], radius=bw / 2,
                            fill=bars + (255,))
    im = im.resize((size, size), Image.LANCZOS)
    return glow(im, size * 0.05, 0.9)


def wordmark(height: int, color=(235, 244, 250)) -> Image.Image:
    f = font("InterDisplay-Light.otf", int(height * 1.32))
    text = "JARVIS"
    track = height * 0.55
    widths = [f.getbbox(ch)[2] - f.getbbox(ch)[0] for ch in text]
    W = int(sum(widths) + track * (len(text) - 1) + height)
    H = int(height * 2)
    im = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    x = height / 2
    for ch, wch in zip(text, widths):
        bb = f.getbbox(ch)
        d.text((x - bb[0], (H - height) / 2 - bb[1]), ch, font=f, fill=color + (255,))
        x += wch + track
    return im.crop(im.getbbox())


def logo(height: int) -> Image.Image:
    """Знак над надписью; height — высота всего логотипа."""
    m = mark(int(height * 0.62))
    wm = wordmark(int(height * 0.13))
    gap = int(height * 0.12)
    W = max(m.width, wm.width) + 40
    H = m.height + gap + wm.height + 40
    im = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    im.alpha_composite(m, ((W - m.width) // 2, 20))
    im.alpha_composite(wm, ((W - wm.width) // 2, 20 + m.height + gap))
    return im


def boot_assets():
    lg = logo(520)
    out(PLY / "logo.png", lg)
    # мягкий ореол под кольцом: plymouth плавно меняет его прозрачность («дышит»)
    g = Image.new("RGBA", (lg.width, lg.width), (0, 0, 0, 0))
    d = ImageDraw.Draw(g)
    c, r = g.width / 2, g.width * 0.26
    d.ellipse([c - r, c - r, c + r, c + r], outline=CYAN + (200,), width=int(g.width * 0.05))
    out(PLY / "halo.png", g.filter(ImageFilter.GaussianBlur(g.width * 0.04)))
    # заставка Kodi: тот же логотип на том же месте, что и у plymouth (центр, 520 из 1080)
    sp = Image.new("RGBA", (1920, 1080), (0, 0, 0, 255))
    sp.alpha_composite(lg, ((1920 - lg.width) // 2, (1080 - lg.height) // 2))
    out(KODI / "splash.jpg", sp.convert("RGB"), quality=93)
    out(KODI / "splash.png", sp.convert("RGB"), optimize=True)   # для README и проверки


# ------------------------------------------------------------------ оверлей

def overlay_assets():
    med = SVC / "resources" / "skins" / "Default" / "media"
    S = 256
    # ореол «слушаю»
    g = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    y, x = np.mgrid[0:S, 0:S]
    rr = np.hypot(x - S / 2 + 0.5, y - S / 2 + 0.5) / (S / 2)
    a = np.clip(1 - rr, 0, 1) ** 2.2
    arr = np.zeros((S, S, 4), np.uint8)
    arr[..., 0], arr[..., 1], arr[..., 2] = CYAN
    arr[..., 3] = (a * 230).astype(np.uint8)
    out(med / "jarvis_glow.png", Image.fromarray(arr, "RGBA"))
    # кольцо из 12 точек — как светодиоды колонки
    s = 4
    im = Image.new("RGBA", (S * s, S * s), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    c, r, dot = S * s / 2, S * s * 0.38, S * s * 0.045
    for i in range(12):
        ang = -math.pi / 2 + i * math.tau / 12
        px, py = c + r * math.cos(ang), c + r * math.sin(ang)
        d.ellipse([px - dot, py - dot, px + dot, py + dot], fill=(255, 255, 255, 255))
    ring = glow(im.resize((S, S), Image.LANCZOS), 4, 0.8)
    out(med / "jarvis_dots.png", ring)
    # дуга «думаю»: светлый хвост, вращается
    im = Image.new("RGBA", (S * s, S * s), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    rr_ = S * s * 0.38
    for k in range(60):
        a0 = -90 + k * 2
        alpha = int(255 * (k / 60) ** 1.6)
        d.arc([c - rr_, c - rr_, c + rr_, c + rr_], a0, a0 + 2.5, fill=(255, 255, 255, alpha),
              width=int(S * s * 0.05))
    out(med / "jarvis_arc.png", glow(im.resize((S, S), Image.LANCZOS), 5, 0.8))
    # сердцевина: тёмный круг с голубым кантом
    im = Image.new("RGBA", (S * s, S * s), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    rc = S * s * 0.27
    d.ellipse([c - rc, c - rc, c + rc, c + rc], fill=NAVY + (235,), outline=CYAN + (255,),
              width=int(S * s * 0.02))
    bw = S * s * 0.05
    for dx, hh in ((-0.11, 0.1), (0.0, 0.19), (0.11, 0.1)):
        xx, h = c + dx * S * s, hh * S * s
        d.rounded_rectangle([xx - bw / 2, c - h / 2, xx + bw / 2, c + h / 2], radius=bw / 2,
                            fill=(255, 255, 255, 255))
    out(med / "jarvis_core.png", im.resize((S, S), Image.LANCZOS))
    # затемнение снизу экрана (растягивается на всю ширину)
    H = 512
    t = np.linspace(0, 1, H)[:, None]
    a = (np.clip(t * 1.6, 0, 1) ** 1.3 * 228).astype(np.uint8)      # к середине уже плотно
    # широкая текстура: узкую (8 px) Kodi растягивает с размытым краем справа и слева
    arr = np.zeros((H, 960, 4), np.uint8)
    arr[..., 3] = a
    out(med / "jarvis_scrim.png", Image.fromarray(arr, "RGBA"))
    # подложка списка: скруглённый прямоугольник (белый, цвет — в XML)
    im = Image.new("RGBA", (96, 96), (0, 0, 0, 0))
    ImageDraw.Draw(im).rounded_rectangle([0, 0, 95, 95], radius=24, fill=(255, 255, 255, 255))
    out(med / "jarvis_panel.png", im)
    # номер в списке: кружок
    im = Image.new("RGBA", (64 * s, 64 * s), (0, 0, 0, 0))
    ImageDraw.Draw(im).ellipse([0, 0, 64 * s - 1, 64 * s - 1], fill=(255, 255, 255, 255))
    out(med / "jarvis_badge.png", im.resize((64, 64), Image.LANCZOS))
    ic = Image.new("RGBA", (512, 512), NAVY + (255,))
    ic.alpha_composite(mark(400), (56, 56))
    out(SVC / "icon.png", ic.convert("RGB"))


# ------------------------------------------------------------------ часы заставки

def clock_assets():
    med = SAV / "resources" / "skins" / "Default" / "media"
    f = font("InterDisplay-Thin.otf", 230)
    chars = "0123456789"
    boxes = [f.getbbox(ch, features=["tnum"]) for ch in chars]
    cw = max(b[2] - b[0] for b in boxes) + 8
    asc, desc = f.getmetrics()
    H = asc + desc
    for ch in chars:
        im = Image.new("RGBA", (cw, H), (0, 0, 0, 0))
        d = ImageDraw.Draw(im)
        w = d.textlength(ch, font=f, features=["tnum"])
        d.text(((cw - w) / 2, 0), ch, font=f, fill=(255, 255, 255, 255), features=["tnum"])
        out(med / f"jarvis_d{ch}.png", im)
    im = Image.new("RGBA", (70, H), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    w = d.textlength(":", font=f)
    d.text(((70 - w) / 2, -12), ":", font=f, fill=(255, 255, 255, 255))
    out(med / "jarvis_colon.png", im)
    meta = {"digit_w": cw, "colon_w": 70, "h": H}
    (med / "clock.json").write_text(json.dumps(meta))
    print("клетка цифры", meta)
    # затемнение снизу и сверху
    Hs = 640
    t = np.linspace(0, 1, Hs)[:, None]
    arr = np.zeros((Hs, 960, 4), np.uint8)
    arr[..., 3] = (t ** 1.8 * 200).astype(np.uint8)
    out(med / "jarvis_ss_scrim.png", Image.fromarray(arr, "RGBA"))
    out(med / "jarvis_white.png", Image.new("RGBA", (256, 256), (255, 255, 255, 255)))
    # маска обложки: скруглённые углы
    im = Image.new("L", (512, 512), 0)
    ImageDraw.Draw(im).rounded_rectangle([0, 0, 511, 511], radius=36, fill=255)
    out(med / "jarvis_cover_mask.png", Image.merge("RGBA", [im, im, im, im]))
    cv = Image.new("RGBA", (512, 512), NAVY + (255,))
    cv.alpha_composite(mark(300), (106, 106))
    out(med / "jarvis_cover.png", cv)                 # нет обложки у трека
    ic = Image.new("RGBA", (512, 512), NAVY + (255,))
    land = landscape(PALETTES[0], 512, 512, seed=3)
    ic = Image.blend(ic.convert("RGB"), land.convert("RGB"), 0.85).convert("RGBA")
    ic.alpha_composite(mark(200), (156, 120))
    out(SAV / "icon.png", ic.convert("RGB"))


# ------------------------------------------------------------------ пейзажи

def ridge(w, rough, seed, base, amp):
    """Линия хребта: смещение средней точки (1D-фрактал)."""
    rnd = random.Random(seed)
    n = 1
    while n < w:
        n *= 2
    pts = np.zeros(n + 1)
    pts[0], pts[-1] = rnd.uniform(-1, 1), rnd.uniform(-1, 1)
    step, scale = n, 1.0
    while step > 1:
        half = step // 2
        for i in range(half, n, step):
            pts[i] = (pts[i - half] + pts[i + half]) / 2 + rnd.uniform(-1, 1) * scale
        step = half
        scale *= rough
    pts = pts[:w]
    pts = (pts - pts.min()) / max(1e-6, pts.max() - pts.min())
    return base - pts * amp


def lerp(a, b, t):
    return tuple(a[i] + (b[i] - a[i]) * t for i in range(3))


def hexc(h):
    h = h.lstrip("#")
    return tuple(int(h[i:i + 2], 16) for i in (0, 2, 4))


PALETTES = [
    {"name": "Рассвет в горах", "sky": ["#2b2f5c", "#c86b85", "#f6b58c"], "sun": ("#ffe2b8", 0.62, 0.70, 0.05),
     "far": "#a8789b", "near": "#1d1b33", "haze": "#f2b39a", "layers": 5, "stars": False},
    {"name": "Полдень над озером", "sky": ["#3d7bc7", "#8fc0e8", "#d6ecf6"], "sun": ("#ffffff", 0.22, 0.22, 0.035),
     "far": "#8fb3cc", "near": "#1f3b3a", "haze": "#d9eef5", "layers": 5, "stars": False, "lake": True},
    {"name": "Закат", "sky": ["#2a1d4a", "#d2536b", "#ffb36b"], "sun": ("#fff1c9", 0.5, 0.74, 0.07),
     "far": "#b85c6e", "near": "#1a1026", "haze": "#ff9d6e", "layers": 6, "stars": False},
    {"name": "Синие сумерки", "sky": ["#0b1230", "#2a3a78", "#6f7fb8"], "sun": None,
     "far": "#4a5a96", "near": "#0b0f22", "haze": "#7f8fc8", "layers": 5, "stars": True},
    {"name": "Лунная ночь", "sky": ["#05070f", "#0e1a35", "#1d3157"], "sun": ("#f2f5ff", 0.74, 0.25, 0.04),
     "far": "#2a3d63", "near": "#04060c", "haze": "#3b5280", "layers": 4, "stars": True, "lake": True},
    {"name": "Туманное утро", "sky": ["#8a9bb0", "#c3ccd6", "#e6e8ea"], "sun": ("#fffaf0", 0.3, 0.42, 0.04),
     "far": "#b9c3cf", "near": "#3c4a57", "haze": "#eef0f2", "layers": 7, "stars": False, "trees": True},
    {"name": "Зимний перевал", "sky": ["#6f8fb6", "#b9d0e6", "#eef4fa"], "sun": ("#ffffff", 0.8, 0.3, 0.03),
     "far": "#cfdceb", "near": "#5a6f8a", "haze": "#f4f8fc", "layers": 5, "stars": False, "snow": True},
    {"name": "Осенний лес", "sky": ["#41577d", "#c98b6a", "#f3cf9a"], "sun": ("#fff0cc", 0.18, 0.66, 0.05),
     "far": "#b07a5a", "near": "#2a160f", "haze": "#f0c08e", "layers": 5, "stars": False, "trees": True},
]


def landscape(p, W=1920, H=1080, seed=0) -> Image.Image:
    rnd = random.Random(seed)
    y = np.linspace(0, 1, H)[:, None]
    stops = [hexc(c) for c in p["sky"]]
    sky = np.zeros((H, W, 3), np.float32)
    for k in range(3):
        top, mid, bot = stops[0][k], stops[1][k], stops[2][k]
        col = np.where(y < 0.55, top + (mid - top) * (y / 0.55), mid + (bot - mid) * ((y - 0.55) / 0.45))
        sky[..., k] = np.clip(col, 0, 255)
    if p.get("stars"):
        n = int(W * H / 2500)
        for _ in range(n):
            sx, sy = rnd.randrange(W), rnd.randrange(int(H * 0.6))
            b = rnd.random() ** 3
            sky[sy, sx] = np.clip(sky[sy, sx] + 255 * b, 0, 255)
    if p.get("sun"):
        col, sxr, syr, rr = p["sun"]
        cx, cy, R = sxr * W, syr * H, rr * W
        yy, xx = np.mgrid[0:H, 0:W]
        dist = np.hypot(xx - cx, yy - cy)
        halo = np.exp(-(dist / (R * 6)) ** 2)[..., None] * 0.55
        disk = np.clip((R - dist) / 2.0, 0, 1)[..., None]
        c = np.array(hexc(col), np.float32)
        sky = sky * (1 - halo) + c * halo
        sky = sky * (1 - disk) + c * disk
    img = sky
    far, near, haze = hexc(p["far"]), hexc(p["near"]), hexc(p["haze"])
    nl = p["layers"]
    horizon = 0.55 if not p.get("lake") else 0.5
    lake_y = int(H * 0.74) if p.get("lake") else H
    for i in range(nl):
        t = i / max(1, nl - 1)
        base = H * (horizon + 0.08 + t * (0.30 if not p.get("lake") else 0.16))
        amp = H * (0.09 + 0.11 * (1 - t) * rnd.uniform(0.7, 1.2))
        line = ridge(W, 0.52 + 0.06 * t, seed * 97 + i, base, amp)
        line = np.convolve(line, np.ones(5) / 5, mode="same")
        line[:3], line[-3:] = line[3], line[-4]
        col = np.array(lerp(far, near, t ** 0.85), np.float32)
        yy = np.arange(H)[:, None]
        mask = (yy >= line[None, :]).astype(np.float32)
        if p.get("trees") and i >= nl - 2:
            # ёлки на ближних хребтах
            tm = np.zeros((H, W), np.float32)
            x = 0
            while x < W:
                w_ = rnd.randint(14, 34) * (1 + i - (nl - 2))
                h_ = w_ * rnd.uniform(2.0, 3.2)
                x0 = int(x)
                yb = line[min(W - 1, x0)]
                for xx_ in range(max(0, x0 - w_), min(W, x0 + w_)):
                    k_ = 1 - abs(xx_ - x0) / w_
                    top = int(yb - h_ * k_)
                    tm[max(0, top):int(yb) + 2, xx_] = 1
                x += w_ * rnd.uniform(0.6, 1.4)
            mask = np.maximum(mask, tm)
        # туман у подножия слоя: по сглаженной линии, иначе вертикальные полосы
        k_ = 301
        soft = np.convolve(np.pad(line, k_ // 2, mode="edge"), np.ones(k_) / k_, mode="valid")
        fog = np.clip((yy - soft[None, :]) / (H * 0.25), 0, 1)
        layer = col[None, None, :] * np.ones((H, W, 1), np.float32)
        hz = np.array(haze, np.float32)
        layer = layer * (1 - (1 - fog[..., None]) * 0.35 * (1 - t)) + hz * (1 - fog[..., None]) * 0.35 * (1 - t)
        if p.get("snow") and i < nl - 1:
            thr = np.percentile(line, 30)            # снег только на самых высоких местах
            peak = np.clip((thr - line) / (H * 0.03), 0, 1)[None, :]
            depth = np.clip(1 - (yy - line[None, :]) / (H * 0.05), 0, 1)
            cap = depth * peak * 0.85
            layer = layer * (1 - cap[..., None]) + np.array([248, 251, 255], np.float32) * cap[..., None]
        m = mask[..., None]
        img = img * (1 - m) + layer * m
    if p.get("lake"):
        refl = img[lake_y - (H - lake_y):lake_y][::-1].copy()
        refl = refl[:H - lake_y]
        water = np.array(lerp(hexc(p["sky"][1]), near, 0.55), np.float32)
        k = np.linspace(0.55, 0.85, H - lake_y)[:, None, None]
        refl = refl * (1 - k) + water * k
        rr_ = np.random.default_rng(seed)
        for row in range(refl.shape[0]):
            shift = int(rr_.normal(0, 1 + row * 0.02))
            refl[row] = np.roll(refl[row], shift, axis=0)
        img[lake_y:] = refl
        img[lake_y:lake_y + 2] = img[lake_y:lake_y + 2] * 0.7 + 255 * 0.3 * 0.4
    # зерно против полос в JPEG
    noise = np.random.default_rng(seed + 7).normal(0, 1.4, img.shape[:2])[..., None]
    img = np.clip(img + noise, 0, 255).astype(np.uint8)
    return Image.fromarray(img, "RGB")


def landscapes():
    d = SAV / "resources" / "landscapes"
    d.mkdir(parents=True, exist_ok=True)
    caps = {}
    for i, p in enumerate(PALETTES, 1):
        im = landscape(p, seed=i * 11)
        name = f"jarvis_{i:02d}.jpg"
        out(d / name, im, quality=86, optimize=True, progressive=True)
        caps[name] = p["name"]
    (d / "index.json").write_text(json.dumps(
        [{"file": k, "caption": v, "source": "JARVIS"} for k, v in caps.items()],
        ensure_ascii=False, indent=1), encoding="utf-8")


if __name__ == "__main__":
    os.chdir(Path(__file__).resolve().parent.parent)
    what = set(sys.argv[1:]) or {"boot", "overlay", "clock", "landscapes"}
    if "boot" in what:
        boot_assets()
    if "overlay" in what:
        overlay_assets()
    if "clock" in what:
        clock_assets()
    if "landscapes" in what:
        landscapes()
