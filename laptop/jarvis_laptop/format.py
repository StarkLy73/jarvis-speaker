"""Человекочитаемая строка действия для оверлея."""
from __future__ import annotations


def format_action(action: dict | None) -> str:
    """Команда/инструмент -> короткая строка: «Тише · 20%», «Включить фильм · Интерстеллар»."""
    if not isinstance(action, dict):
        return ""
    kind = action.get("kind")
    if kind == "command":
        title = str(action.get("title") or "Команда").strip()
        slots = action.get("slots") or {}
        vals = []
        for v in slots.values():
            s = str(v or "").strip()
            if s and s.lower() not in title.lower() and s not in vals:
                vals.append(s)
        text = title + (" · " + ", ".join(vals[:3]) if vals else "")
        err = str(action.get("error") or "").strip()
        if err:
            text += " — ошибка: " + err
        return text
    if kind == "tool":
        parts = []
        for c in (action.get("calls") or []):
            title = str(c.get("title") or c.get("id") or "Действие").strip()
            args = str(c.get("args") or "").strip()
            if args and args.lower() not in title.lower():
                title += " · " + args
            parts.append(title)
        return "; ".join(parts[:4])
    return ""
