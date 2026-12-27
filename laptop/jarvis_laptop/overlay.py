"""Оверлей ноутбука: кольцо как на колонке + распознанный текст и ответ.

Окно Tkinter без рамки, поверх всех, не забирает фокус и пропускает клики
(WS_EX_TRANSPARENT). Рисунок собирается Pillow в 2× и уменьшается — кольцо и
текст получаются гладкими, как на экране телевизора.
"""
from __future__ import annotations

import ctypes
import logging
import math
import os
import threading
import time
import tkinter as tk
from ctypes import wintypes

from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont, ImageTk

from jarvis_speaker.ui.ledanim import RingAnim

from .placement import Placement

log = logging.getLogger("laptop.overlay")

KEY = "#010203"
KEY_RGB = (1, 2, 3)
PANEL_TOP = (15, 23, 36)
PANEL_BOTTOM = (8, 12, 21)
BORDER = (42, 86, 122)
BORDER_IDLE = (34, 66, 96)
WHITE = (236, 244, 255)
MUTED = (124, 153, 181)
CYAN = (72, 198, 255)
AMBER = (255, 170, 64)
RED = (255, 92, 92)
DIM = (34, 48, 66)

W_ACTIVE = 480
W_IDLE = 104
H_MIN = 150
H_MAX = 360
SCALE = 2
LANCZOS = getattr(getattr(Image, "Resampling", Image), "LANCZOS")


# ======================================================================
#  Потокобезопасное состояние для UI
# ======================================================================

class Bridge:
    """Состояние, которое фоновый клиент пишет, а окно читает раз в кадр."""

    def __init__(self):
        self._lock = threading.RLock()
        self._d = {
            "ring": "searching_server",
            "status": "Подключаюсь…",
            "heard": "",
            "reply": "",
            "action": "",
            "error": "",
            "active": False,
            "hint": "",
        }
        self._seq = 0
        self.quit = False

    def update(self, **kw) -> None:
        with self._lock:
            changed = False
            for k, v in kw.items():
                if k in self._d and self._d[k] != v:
                    self._d[k] = v
                    changed = True
            if changed:
                self._seq += 1

    def snapshot(self) -> dict:
        with self._lock:
            d = dict(self._d)
            d["_seq"] = self._seq
            return d

    def request_quit(self):
        self.quit = True


# ======================================================================
#  Win32: рабочая область, курсор, окно на переднем плане, стили окна
# ======================================================================

class _RECT(ctypes.Structure):
    _fields_ = [("left", wintypes.LONG), ("top", wintypes.LONG),
                ("right", wintypes.LONG), ("bottom", wintypes.LONG)]


def _win():
    return getattr(ctypes, "windll", None)


def enable_dpi_awareness():
    """Физические пиксели: координаты Win32 и Tk совпадают на HiDPI-экранах."""
    try:
        ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
        return
    except Exception:
        pass
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


def work_area() -> tuple[int, int, int, int]:
    """Рабочий стол без панели задач: (x, y, w, h)."""
    if os.name == "nt":
        r = _RECT()
        if ctypes.windll.user32.SystemParametersInfoW(0x0030, 0, ctypes.byref(r), 0):
            return int(r.left), int(r.top), int(r.right - r.left), int(r.bottom - r.top)
    return 0, 0, 1920, 1080


def cursor_pos():
    if os.name != "nt":
        return None
    p = wintypes.POINT()
    if ctypes.windll.user32.GetCursorPos(ctypes.byref(p)):
        return int(p.x), int(p.y)
    return None


def _class_of(hwnd) -> str:
    buf = ctypes.create_unicode_buffer(128)
    try:
        ctypes.windll.user32.GetClassNameW(hwnd, buf, 128)
    except Exception:
        return ""
    return buf.value


_SKIP_CLASSES = {"Progman", "WorkerW", "Shell_TrayWnd", "Shell_SecondaryTrayWnd",
                 "Windows.UI.Core.CoreWindow", "ApplicationManager_DesktopShellWindow",
                 "SysShadow", "tooltips_class32", "TaskListThumbnailWnd"}


def foreground_rect(exclude_hwnd=None):
    """Прямоугольник обычного окна на переднем плане или None для рабочего стола."""
    if os.name != "nt":
        return None
    u = ctypes.windll.user32
    hwnd = u.GetForegroundWindow()
    if not hwnd or (exclude_hwnd and int(hwnd) == int(exclude_hwnd)):
        return None
    if _class_of(hwnd) in _SKIP_CLASSES:
        return None
    if u.IsIconic(hwnd) or not u.IsWindowVisible(hwnd):
        return None
    r = _RECT()
    ok = False
    try:
        # видимая рамка без невидимой тени Windows 10/11
        ok = ctypes.windll.dwmapi.DwmGetWindowAttribute(
            wintypes.HWND(hwnd), 9, ctypes.byref(r), ctypes.sizeof(r)) == 0
    except Exception:
        ok = False
    if not ok:
        ok = bool(u.GetWindowRect(hwnd, ctypes.byref(r)))
    if not ok:
        return None
    w, h = int(r.right - r.left), int(r.bottom - r.top)
    if w <= 0 or h <= 0:
        return None
    return int(r.left), int(r.top), w, h


# ======================================================================
#  Шрифты и перенос текста
# ======================================================================

_FONT_DIR = os.path.join(os.environ.get("WINDIR", r"C:\Windows"), "Fonts")
_FONT_FILES = {
    "regular": ("segoeui.ttf", "arial.ttf"),
    "semibold": ("seguisb.ttf", "segoeuib.ttf", "arialbd.ttf"),
    "bold": ("segoeuib.ttf", "arialbd.ttf"),
}


class _Fonts:
    def __init__(self):
        self._cache = {}

    def get(self, kind: str, size: int):
        key = (kind, size)
        f = self._cache.get(key)
        if f is not None:
            return f
        for name in _FONT_FILES.get(kind, _FONT_FILES["regular"]):
            path = os.path.join(_FONT_DIR, name)
            if os.path.isfile(path):
                try:
                    f = ImageFont.truetype(path, size * SCALE)
                    break
                except Exception:
                    pass
        if f is None:
            f = ImageFont.load_default()
        self._cache[key] = f
        return f


def wrap_text(draw, text: str, font, max_width: float, max_lines: int) -> list[str]:
    """Перенос по словам; лишние строки отбрасываются, последняя получает …"""
    text = " ".join(str(text or "").split())
    if not text:
        return []
    max_w = max(10.0, float(max_width)) * SCALE
    lines: list[str] = []
    cur = ""
    words = text.split(" ")
    i = 0
    while i < len(words):
        w = words[i]
        cand = (cur + " " + w).strip()
        if draw.textlength(cand, font=font) <= max_w or not cur:
            if draw.textlength(cand, font=font) > max_w and not cur:
                # одно длинное слово — режем по символам
                piece = ""
                for ch in w:
                    if piece and draw.textlength(piece + ch, font=font) > max_w:
                        lines.append(piece)
                        piece = ch
                    else:
                        piece += ch
                cur = piece
            else:
                cur = cand
            i += 1
        else:
            lines.append(cur)
            cur = ""
    if cur:
        lines.append(cur)
    if len(lines) > max_lines:
        lines = lines[:max_lines]
        last = lines[-1]
        while last and draw.textlength(last + "…", font=font) > max_w:
            last = last[:-1]
        lines[-1] = last.rstrip() + "…"
    return lines


def _tracked(draw, xy, text: str, font, fill, tracking: float = 1.5) -> float:
    """Нарисовать строку с разрядкой; вернуть ширину."""
    x, y = xy
    for ch in text:
        draw.text((x, y), ch, font=font, fill=fill)
        x += draw.textlength(ch, font=font) + tracking * SCALE
    return x - xy[0]


# ======================================================================
#  Окно
# ======================================================================

class Overlay:
    def __init__(self, bridge: Bridge, cfg: dict):
        self.bridge = bridge
        self.cfg = cfg
        self.ov_cfg = cfg.get("overlay") or {}
        self.show_idle = bool(self.ov_cfg.get("show_idle", True))
        self.opacity = float(self.ov_cfg.get("opacity", 0.96) or 0.96)
        self.linger_s = float(self.ov_cfg.get("linger_s", 4.0) or 4.0)
        self.fonts = _Fonts()

        enable_dpi_awareness()
        self.wa = work_area()
        self.placement = Placement(self.wa, active_size=(W_ACTIVE, 320),
                                   margin=int(self.ov_cfg.get("margin", 20) or 20))
        self.placement.tick(cursor_pos(), None)

        self.root = tk.Tk()
        self.root.withdraw()
        self.root.overrideredirect(True)
        self.root.configure(bg=KEY)
        self.root.attributes("-topmost", True)
        try:
            self.root.attributes("-transparentcolor", KEY)
        except tk.TclError:
            pass
        try:
            self.root.attributes("-alpha", max(0.35, min(1.0, self.opacity)))
        except tk.TclError:
            pass
        self.label = tk.Label(self.root, bd=0, highlightthickness=0, bg=KEY, padx=0, pady=0)
        self.label.pack(fill="both", expand=True)
        self.root.update_idletasks()
        self._make_clickthrough()

        self.ring = RingAnim(count=12, idle="heartbeat")
        self.ring_state = None
        self.photo = None
        self.img_size = (0, 0)
        self.active = False
        self.anchor = self.placement.best()
        self.last_seq = -1
        self.layout = None
        self.tick_n = 0
        self.last_place_tick = 0.0
        self.last_draw = 0.0
        self.visible = True
        self._closed = False
        self.root.protocol("WM_DELETE_WINDOW", self.close)

    # ---------- Win32 ----------

    def _hwnd(self):
        try:
            u = ctypes.windll.user32
            child = self.root.winfo_id()
            parent = u.GetParent(child)
            return int(parent or child)
        except Exception:
            return None

    def _make_clickthrough(self):
        if os.name != "nt":
            return
        try:
            u = ctypes.windll.user32
            hwnd = self._hwnd()
            if not hwnd:
                return
            get = u.GetWindowLongPtrW
            set_ = u.SetWindowLongPtrW
            get.restype = ctypes.c_void_p
            get.argtypes = [wintypes.HWND, ctypes.c_int]
            set_.restype = ctypes.c_void_p
            set_.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_void_p]
            GWL_EXSTYLE = -20
            WS_EX_LAYERED = 0x80000
            WS_EX_TRANSPARENT = 0x20
            WS_EX_NOACTIVATE = 0x08000000
            WS_EX_TOOLWINDOW = 0x80
            ex = int(get(hwnd, GWL_EXSTYLE) or 0)
            ex |= WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW
            set_(hwnd, GWL_EXSTYLE, ctypes.c_void_p(ex))
            self.hwnd = hwnd
        except Exception as e:  # noqa: BLE001
            log.debug("Стили оверлея не применены: %s", e)
            self.hwnd = None

    # ---------- жизненный цикл ----------

    def _check_quit(self):
        if self.bridge.quit and not self._closed:
            self.close()
            return
        self.root.after(150, self._check_quit)

    def run(self):
        self.root.deiconify()
        self.root.after(30, self._tick)
        self.root.after(150, self._check_quit)
        try:
            self.root.mainloop()
        finally:
            self._closed = True

    def close(self):
        if self._closed:
            return
        self._closed = True
        try:
            self.root.quit()
            self.root.destroy()
        except Exception:
            pass

    # ---------- размещение ----------

    def _tick_placement(self, now: float):
        if now - self.last_place_tick < 1.0:
            return
        self.last_place_tick = now
        prev = self.placement.best()
        best = self.placement.tick(cursor_pos(), foreground_rect(getattr(self, "hwnd", None)),
                                   time.monotonic())
        if not self.active and (best != prev or self.anchor != best):
            self.anchor = best
            self._apply_geometry(*self.img_size if self.img_size[0] else (W_IDLE, W_IDLE))

    def _apply_geometry(self, w: int, h: int):
        if w <= 0 or h <= 0:
            return
        x, y, _, _ = self.placement.rect(self.anchor, (w, h))
        try:
            self.root.geometry(f"{w}x{h}+{x}+{y}")
        except tk.TclError:
            pass

    # ---------- содержимое ----------

    def _build_layout(self, snap: dict):
        """Посчитать строки и высоту окна для текущего состояния."""
        probe = ImageDraw.Draw(Image.new("RGB", (16, 16)))
        heard = str(snap.get("heard") or "").strip()
        reply = str(snap.get("reply") or "").strip()
        action = str(snap.get("action") or "").strip()
        error = str(snap.get("error") or "").strip()
        hint = str(snap.get("hint") or "").strip()
        status = str(snap.get("status") or "").strip()
        ring = str(snap.get("ring") or "")

        f_text = self.fonts.get("regular", 15)
        f_label = self.fonts.get("semibold", 10)
        f_hint = self.fonts.get("regular", 12)
        tx = 158
        tw = W_ACTIVE - tx - 24
        blocks = []   # (kind, label, lines, color, gap_before)
        y = 26
        # Если в покое и ничего нет — не рисуем текстовую колонку
        has_text = bool(heard or reply or action or error or hint or (snap.get("active") and status))
        if has_text:
            y = 52
            if not heard and ring in ("wake", "listen") and not error:
                heard = "Слушаю…"
            if heard:
                lines = wrap_text(probe, heard, f_text, tw, 3)
                blocks.append(("heard", "ВЫ", lines, WHITE))
                y += 18 + len(lines) * 21 + 8
            if error:
                lines = wrap_text(probe, error, f_text, tw, 3)
                blocks.append(("error", "ОШИБКА", lines, RED))
                y += 18 + len(lines) * 21 + 8
            if reply:
                lines = wrap_text(probe, reply, f_text, tw, 6)
                blocks.append(("reply", "JARVIS", lines, WHITE))
                y += 18 + len(lines) * 21 + 8
            if action:
                lines = wrap_text(probe, action, f_text, tw, 3)
                blocks.append(("action", "ДЕЙСТВИЕ", lines, AMBER))
                y += 18 + len(lines) * 21 + 8
            if not (heard or error or reply or action or hint):
                lines = wrap_text(probe, status or "Слушаю…", f_text, tw, 2)
                blocks.append(("status", "", lines, MUTED))
                y += len(lines) * 21 + 6
            if hint:
                lines = wrap_text(probe, hint, f_hint, tw, 4)
                blocks.append(("hint", "", lines, (160, 186, 210)))
                y += len(lines) * 17 + 4
        height = max(H_MIN, min(H_MAX, y + 16))
        return {"blocks": blocks, "height": height, "header": has_text,
                "status": status, "ring": ring}

    # ---------- рисование ----------

    def _colors(self, frame_colors, cx, cy, radius, led_r, glow_r, size):
        base = Image.new("RGB", size, KEY_RGB)
        # панель с лёгким градиентом
        grad = Image.new("RGB", size, PANEL_BOTTOM)
        gd = ImageDraw.Draw(grad)
        for yy in range(size[1]):
            k = yy / max(1, size[1] - 1)
            col = tuple(int(PANEL_TOP[i] + (PANEL_BOTTOM[i] - PANEL_TOP[i]) * k) for i in range(3))
            gd.line([(0, yy), (size[0], yy)], fill=col)
        mask = Image.new("L", size, 0)
        md = ImageDraw.Draw(mask)
        if self.active:
            md.rounded_rectangle((0, 0, size[0] - 1, size[1] - 1), radius=26 * SCALE, fill=255)
        else:
            md.rounded_rectangle((0, 0, size[0] - 1, size[1] - 1), radius=52 * SCALE, fill=255)
        base.paste(grad, (0, 0), mask)

        glow = Image.new("RGB", size, (0, 0, 0))
        gdr = ImageDraw.Draw(glow)
        for i, col in enumerate(frame_colors):
            r, g, b = [int(max(0, min(255, c))) for c in col[:3]]
            a = max(r, g, b) / 255.0
            ang = -math.pi / 2 + i * (2 * math.pi / 12)
            x = cx + radius * math.cos(ang)
            y = cy + radius * math.sin(ang)
            if a > 0.03:
                gdr.ellipse((x - glow_r, y - glow_r, x + glow_r, y + glow_r),
                            fill=(int(r * 0.95), int(g * 0.95), int(b * 0.95)))
        glow = glow.filter(ImageFilter.GaussianBlur(8 * SCALE))
        base = ImageChops.add(base, glow)
        d = ImageDraw.Draw(base)
        for i, col in enumerate(frame_colors):
            r, g, b = [int(max(0, min(255, c))) for c in col[:3]]
            ang = -math.pi / 2 + i * (2 * math.pi / 12)
            x = cx + radius * math.cos(ang)
            y = cy + radius * math.sin(ang)
            if max(r, g, b) < 12:
                d.ellipse((x - led_r, y - led_r, x + led_r, y + led_r), fill=DIM)
            else:
                d.ellipse((x - led_r, y - led_r, x + led_r, y + led_r), fill=(r, g, b))
                hi = (min(255, r + int((255 - r) * 0.55)), min(255, g + int((255 - g) * 0.55)),
                      min(255, b + int((255 - b) * 0.55)))
                hr = led_r * 0.42
                d.ellipse((x - hr - 0.5, y - hr - 0.5, x + hr - 0.5, y + hr - 0.5), fill=hi)
        return base, mask

    def _renderidle(self, frame_colors):
        size = (W_IDLE * SCALE, W_IDLE * SCALE)
        cx = cy = (W_IDLE / 2) * SCALE
        radius = 31 * SCALE
        base, mask = self._colors(frame_colors, cx, cy, radius, 5.1 * SCALE, 13 * SCALE, size)
        d = ImageDraw.Draw(base)
        # обводка круглой панели
        d.rounded_rectangle((1, 1, size[0] - 2, size[1] - 2), radius=52 * SCALE,
                            outline=BORDER_IDLE, width=max(1, int(1.2 * SCALE)))
        img = base.resize((W_IDLE, W_IDLE), LANCZOS)
        return img

    def _render_active(self, frame_colors, lay: dict):
        h = lay["height"]
        size = (W_ACTIVE * SCALE, h * SCALE)
        cx, cy = 82 * SCALE, 86 * SCALE
        radius = 39 * SCALE
        base, mask = self._colors(frame_colors, cx, cy, radius, 5.4 * SCALE, 15 * SCALE, size)
        d = ImageDraw.Draw(base)
        d.rounded_rectangle((1, 1, size[0] - 2, size[1] - 2), radius=26 * SCALE,
                            outline=BORDER, width=max(1, int(1.2 * SCALE)))
        # тонкая акцентная линия сверху
        d.line((38 * SCALE, 2 * SCALE, 118 * SCALE, 2 * SCALE), fill=(40, 148, 210), width=2 * SCALE)

        f_head = self.fonts.get("bold", 11)
        f_label = self.fonts.get("semibold", 9)
        f_text = self.fonts.get("regular", 15)
        f_status = self.fonts.get("semibold", 10)
        tx = 158 * SCALE
        tw = (W_ACTIVE - 158 - 24) * SCALE

        # Заголовок и статус
        _tracked(d, (tx, 22 * SCALE), "JARVIS", f_head, CYAN, tracking=1.4)
        status = lay.get("status") or ""
        if status:
            sw = d.textlength(status, font=f_status)
            st_col = CYAN if lay.get("ring") in ("wake", "listen") else (
                AMBER if lay.get("ring") in ("think", "wake") else MUTED)
            if lay.get("ring") == "speak":
                st_col = (90, 240, 160)
            if lay.get("ring") == "error":
                st_col = RED
            d.text((tx + tw - sw, 23 * SCALE), status, font=f_status, fill=st_col)

        y = 52 * SCALE
        label_col = {"heard": MUTED, "reply": CYAN, "action": AMBER, "error": RED,
                     "status": MUTED}
        for kind, label, lines, color in lay["blocks"]:
            if label:
                if kind == "action":
                    # маленькая галочка в кружке перед подписью
                    r = 6 * SCALE
                    bx, by = tx + r, y + 6 * SCALE
                    d.ellipse((bx - r, by - r, bx + r, by + r), outline=AMBER, width=max(1, int(1.1 * SCALE)))
                    d.line((bx - r * 0.45, by, bx - r * 0.05, by + r * 0.4, bx + r * 0.5, by - r * 0.4),
                           fill=AMBER, width=max(1, int(1.4 * SCALE)))
                    lx = tx + 18 * SCALE
                else:
                    lx = tx
                _tracked(d, (lx, y), label, f_label, label_col.get(kind, MUTED), tracking=1.0)
                y += 17 * SCALE
            if kind == "hint":
                for ln in lines:
                    d.text((tx, y), ln, font=self.fonts.get("regular", 12), fill=color)
                    y += 17 * SCALE
            else:
                for ln in lines:
                    d.text((tx, y), ln, font=f_text, fill=color)
                    y += 21 * SCALE
            y += 7 * SCALE
        img = base.resize((W_ACTIVE, h), LANCZOS)
        return img

    # ---------- кадр ----------

    def _tick(self):
        if self._closed or self.bridge.quit:
            return
        try:
            self._frame()
        except Exception as e:  # noqa: BLE001
            log.exception("Кадр оверлея: %s", e)
            # не крутим ошибку 30 раз в секунду
            self.root.after(500, self._tick)
            return
        delay = 45 if not self.active else 33
        self.root.after(delay, self._tick)

    def _frame(self):
        now = time.monotonic()
        self._tick_placement(now)
        snap = self.bridge.snapshot()
        ring_name = str(snap.get("ring") or "ready")
        active = bool(snap.get("active"))
        if self.last_seq != snap["_seq"] or active != self.active or self.layout is None:
            self.last_seq = snap["_seq"]
            if active != self.active:
                self.active = active
                self.anchor = self.placement.best()
                self.root.update_idletasks()
            lay = self._build_layout(snap)
            self.layout = lay
            self.active = active
            w, h = (W_ACTIVE, lay["height"]) if active else (W_IDLE, W_IDLE)
            self.img_size = (w, h)
            self._apply_geometry(w, h)
        if ring_name != self.ring_state:
            self.ring_state = ring_name
            try:
                self.ring.set_state(ring_name)
            except Exception:
                self.ring.set_state("ready")

        if not active and not self.show_idle:
            if self.visible:
                self.root.withdraw()
                self.visible = False
            return
        if not self.visible:
            self.root.deiconify()
            self.root.attributes("-topmost", True)
            self.visible = True
            self.root.update_idletasks()
            self._make_clickthrough()

        colors = self.ring.frame()
        if active:
            img = self._render_active(colors, self.layout)
        else:
            img = self._renderidle(colors)
        self.photo = ImageTk.PhotoImage(img)
        self.label.configure(image=self.photo)
        self.root.attributes("-topmost", True)
