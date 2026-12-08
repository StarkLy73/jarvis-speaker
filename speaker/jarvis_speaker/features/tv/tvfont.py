"""Свой шрифт для подписей ассистента на экране телевизора.

Kodi не даёт дополнению свои шрифты: шрифты задаёт только оформление (skin) в Font.xml.
Поэтому колонка делает лёгкую копию стандартного оформления Estuary в ~/.kodi/addons:
всё — ссылки на системные файлы, кроме Font.xml (в него добавлены шрифты jarvis_*)
и самого файла шрифта. Kodi берёт оформление из домашней папки вместо системного,
выглядит всё как раньше, только подписи ассистента — выбранным шрифтом.

* Файл шрифта: [tv] font (путь), по умолчанию первый *.ttf/*.otf в speaker/install/tv/fonts
  или /etc/jarvis/fonts. font = "off" — без своего шрифта (копия оформления удаляется).
* Своя копия Estuary без нашей метки .jarvis-font не трогается никогда.
* Обновился Kodi (другая версия Estuary) или шрифт — копия собирается заново.
* В шрифте может не быть «ёлочек», тире, многоточия, %: рядом кладётся список знаков,
  которые в нём есть (jarvis-text.chars) — дополнение заменяет остальные похожими.
"""
import hashlib
import json
import logging
import os
import shutil
import struct
from pathlib import Path

log = logging.getLogger("tv")

SKIN = "skin.estuary"
SYSTEM_ADDONS = ("/usr/share/kodi/addons", "/usr/lib/kodi/addons", "/usr/local/share/kodi/addons")
MARKER = ".jarvis-font"
FONT_FILE = "jarvis-text.ttf"          # Kodi ищет шрифты в нижнем регистре и только .ttf
CHARS_FILE = "jarvis-text.chars"
FONTS = {"jarvis_heard": 40, "jarvis_reply": 46}
LAYOUT_V = 1


def package_fonts_dir() -> Path:
    """Возвращает каталог шрифтов пакета speaker/install/tv/fonts."""
    return Path(__file__).resolve().parents[3] / "install" / "tv" / "fonts"


def find_font(setting, dirs=None):
    """[tv] font -> путь к файлу шрифта или None."""
    s = str(setting if setting is not None else "auto").strip()
    if s.lower() in ("", "off", "no", "false", "none", "0"):
        return None
    if s.lower() != "auto":
        p = Path(os.path.expanduser(s))
        return p if p.is_file() else None
    for d in dirs or (package_fonts_dir(), Path("/etc/jarvis/fonts")):
        try:
            for p in sorted(Path(d).iterdir()):
                if p.suffix.lower() in (".ttf", ".otf") and p.is_file():
                    return p
        except OSError:
            continue
    return None


def font_chars(data: bytes) -> set:
    """Коды символов, которые есть в шрифте (таблица cmap, форматы 4 и 12)."""
    out = set()
    try:
        num = struct.unpack(">H", data[4:6])[0]
        cmap = None
        for i in range(num):
            tag, _, off, _ = struct.unpack(">4sIII", data[12 + 16 * i: 28 + 16 * i])
            if tag == b"cmap":
                cmap = off
        if cmap is None:
            return out
        n = struct.unpack(">H", data[cmap + 2: cmap + 4])[0]
        subs = []
        for i in range(n):
            pid, eid, off = struct.unpack(">HHI", data[cmap + 4 + 8 * i: cmap + 12 + 8 * i])
            subs.append((pid, eid, cmap + off))
        for pid, eid, off in subs:
            fmt = struct.unpack(">H", data[off: off + 2])[0]
            if fmt == 4 and (pid, eid) in ((3, 1), (0, 3), (0, 4), (0, 1), (0, 0), (3, 10)):
                segx2 = struct.unpack(">H", data[off + 6: off + 8])[0]
                seg = segx2 // 2
                ends = struct.unpack(f">{seg}H", data[off + 14: off + 14 + segx2])
                p = off + 16 + segx2
                starts = struct.unpack(f">{seg}H", data[p: p + segx2])
                deltas = struct.unpack(f">{seg}h", data[p + segx2: p + 2 * segx2])
                ro_pos = p + 2 * segx2
                ros = struct.unpack(f">{seg}H", data[ro_pos: ro_pos + segx2])
                for k in range(seg):
                    for c in range(starts[k], ends[k] + 1):
                        if c == 0xFFFF:
                            continue
                        if ros[k] == 0:
                            g = (c + deltas[k]) & 0xFFFF
                        else:
                            gp = ro_pos + 2 * k + ros[k] + 2 * (c - starts[k])
                            g = struct.unpack(">H", data[gp: gp + 2])[0]
                            if g:
                                g = (g + deltas[k]) & 0xFFFF
                        if g:
                            out.add(c)
            elif fmt == 12:
                ngroups = struct.unpack(">I", data[off + 12: off + 16])[0]
                for k in range(ngroups):
                    a, b, g = struct.unpack(">III", data[off + 16 + 12 * k: off + 28 + 12 * k])
                    for c in range(a, b + 1):
                        if g + (c - a):
                            out.add(c)
    except (struct.error, IndexError):
        pass
    return out


def system_skin():
    """Ищет системное оформление Estuary, в котором есть addon.xml и Font.xml."""
    for d in SYSTEM_ADDONS:
        p = Path(d) / SKIN
        if (p / "addon.xml").is_file() and (p / "xml" / "Font.xml").is_file():
            return p
    return None


def _version(skin_dir: Path) -> str:
    import re
    try:
        m = re.search(r'<addon\b[^>]*\bversion="([^"]+)"', (skin_dir / "addon.xml").read_text("utf-8"))
        return m.group(1) if m else ""
    except OSError:
        return ""


def patch_font_xml(text: str) -> str:
    """Шрифты jarvis_* — в каждый набор шрифтов (fontset) оформления."""
    add = "".join(f"\t\t<font>\n\t\t\t<name>{n}</name>\n\t\t\t<filename>{FONT_FILE}</filename>\n"
                  f"\t\t\t<size>{s}</size>\n\t\t</font>\n" for n, s in FONTS.items())
    return text.replace("</fontset>", add + "\t</fontset>")


def sync_skin(kodi_home: Path, font, sys_skin=None) -> bool:
    """Собрать/обновить/убрать копию Estuary со шрифтом. -> True, если что-то изменилось."""
    home = Path(kodi_home) / "addons" / SKIN
    marker = home / MARKER
    ours = marker.is_file()
    if home.exists() and not ours:
        log.info("ТВ: в %s своя копия оформления — шрифт подписей не ставлю", home)
        return False
    if font is None:
        if ours:
            shutil.rmtree(home, ignore_errors=True)
            log.info("ТВ: свой шрифт подписей выключен — оформление Kodi снова системное")
            return True
        return False
    src = Path(sys_skin) if sys_skin else system_skin()
    if src is None:
        log.info("ТВ: системное оформление Estuary не найдено — шрифт подписей не ставлю")
        return False
    try:
        data = Path(font).read_bytes()
    except OSError as e:
        log.warning("ТВ: шрифт %s не читается: %s", font, e)
        return False
    want = {"v": LAYOUT_V, "skin": _version(src), "src": str(src),
            "font": hashlib.sha1(data).hexdigest()[:16], "sizes": FONTS}
    if ours:
        try:
            if json.loads(marker.read_text("utf-8")) == want:
                return False
        except (OSError, ValueError):
            pass
    tmp = home.parent / f".{SKIN}.jarvis-new"
    shutil.rmtree(tmp, ignore_errors=True)
    try:
        (tmp / "xml").mkdir(parents=True)
        (tmp / "fonts").mkdir()
        shutil.copy2(src / "addon.xml", tmp / "addon.xml")
        for p in src.iterdir():
            if p.name not in ("xml", "fonts", "addon.xml"):
                os.symlink(p, tmp / p.name)
        for p in (src / "xml").iterdir():
            if p.name != "Font.xml":
                os.symlink(p, tmp / "xml" / p.name)
        (tmp / "xml" / "Font.xml").write_text(patch_font_xml((src / "xml" / "Font.xml").read_text("utf-8")),
                                              "utf-8")
        if (src / "fonts").is_dir():
            for p in (src / "fonts").iterdir():
                os.symlink(p, tmp / "fonts" / p.name)
        (tmp / "fonts" / FONT_FILE).write_bytes(data)            # файл как есть, без изменений
        chars = sorted(font_chars(data))
        (tmp / "fonts" / CHARS_FILE).write_text("".join(chr(c) for c in chars), "utf-8")
        (tmp / MARKER).write_text(json.dumps(want, ensure_ascii=False), "utf-8")
        shutil.rmtree(home, ignore_errors=True)
        tmp.rename(home)
    except OSError as e:
        log.warning("ТВ: оформление со шрифтом не собрано: %s", e)
        shutil.rmtree(tmp, ignore_errors=True)
        return False
    log.info("ТВ: шрифт подписей ассистента — %s (знаков в шрифте: %d)", Path(font).name, len(chars))
    return True
