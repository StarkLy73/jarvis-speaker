"""Две копии модуля. Текущая работает, предыдущая ждёт отката.

Исходный код репозитория — это нулевая копия. Первое обновление кладёт
новую копию в слот и оставляет исходный код предыдущим.
"""
from __future__ import annotations

import json
import shutil
from pathlib import Path

from .contract import BUS
from .layout import MODULES, home, slots_dir, state_path, tree


class UpdateError(Exception):
    pass


def _blank() -> dict:
    return {
        "current": None,
        "previous": None,
        "failed": None,
        "probation": False,
        "version": None,
    }


def load() -> dict:
    path = state_path()
    if not path.exists():
        return {name: _blank() for name in MODULES}
    data = json.loads(path.read_text(encoding="utf-8"))
    for name in MODULES:
        base = _blank()
        base.update(data.get(name) or {})
        data[name] = base
    return data


def save(state: dict) -> None:
    path = state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def module_root(name: str) -> Path:
    current = load()[name]["current"]
    if current:
        return slots_dir() / name / str(current)
    return tree()


def manifest_path(name: str) -> Path:
    root = module_root(name)
    direct = root / name / "manifest.json"
    if direct.exists():
        return direct
    return root / "manifest.json"


def load_manifest(name: str) -> dict:
    path = manifest_path(name)
    if not path.exists():
        raise UpdateError(f"нет манифеста {name}: {path}")
    data = json.loads(path.read_text(encoding="utf-8"))
    if data.get("name") != name:
        raise UpdateError(f"манифест {path} собран не для {name}")
    for key in ("version", "provides", "requires"):
        if key not in data:
            raise UpdateError(f"{path} без поля {key}")
    return data


def installed() -> dict[str, dict]:
    return {name: load_manifest(name) for name in MODULES}


def problems(manifests: dict[str, dict]) -> list[str]:
    """Требование, которого никто не объявляет, запрещает включение обновления."""
    provided = {BUS}
    for manifest in manifests.values():
        provided.update(manifest.get("provides") or [])
    errors = []
    for name, manifest in manifests.items():
        for req in manifest.get("requires") or []:
            if req not in provided:
                errors.append(f"{name} требует {req}, его никто не даёт")
    return errors


def find_package(src: Path, name: str) -> Path:
    src = src.resolve()
    if (src / "manifest.json").exists() and (src / "__main__.py").exists():
        return src
    inner = src / name
    if (inner / "manifest.json").exists() and (inner / "__main__.py").exists():
        return inner
    raise UpdateError(f"в {src} нет модуля {name} с манифестом и __main__.py")


def _inactive(name: str) -> str:
    current = load()[name]["current"]
    return "b" if current == "a" else "a"


def stage(name: str, package: Path, slot: str) -> Path:
    dest_root = slots_dir() / name / slot
    if dest_root.exists():
        shutil.rmtree(dest_root)
    dest_root.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(
        package,
        dest_root / name,
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
    )
    return dest_root


def update_module(name: str, src: Path) -> str:
    if name not in MODULES:
        raise UpdateError(f"неизвестный модуль {name}")
    package = find_package(Path(src), name)
    fresh = json.loads((package / "manifest.json").read_text(encoding="utf-8"))
    if fresh.get("name") != name:
        raise UpdateError("имя в манифесте не совпадает с модулем")
    proposed = installed()
    proposed[name] = fresh
    bad = problems(proposed)
    if bad:
        raise UpdateError("; ".join(bad))
    slot = _inactive(name)
    stage(name, package, slot)
    state = load()
    cur = state[name]
    cur["previous"] = cur["current"]
    cur["current"] = slot
    cur["probation"] = True
    cur["failed"] = None
    cur["version"] = fresh.get("version")
    save(state)
    _request_reload(name)
    return slot


def retreat(name: str) -> str:
    """Сразу после неудачной проверки: предыдущая копия, иначе исходный код."""
    state = load()
    cur = state[name]
    failed = cur["current"]
    cur["failed"] = failed
    if cur["previous"] is not None:
        cur["current"] = cur["previous"]
        cur["previous"] = None
        cur["probation"] = False
        where = "previous"
    elif cur["current"] is not None:
        cur["current"] = None
        cur["previous"] = None
        cur["probation"] = False
        where = "tree"
    else:
        cur["probation"] = False
        where = "stop"
    save(state)
    return where


def rollback(name: str) -> str:
    if name not in MODULES:
        raise UpdateError(f"неизвестный модуль {name}")
    state = load()
    cur = state[name]
    if cur["current"] is None and cur["previous"] is None:
        raise UpdateError("откатывать нечего: работает исходный код")
    failed = cur["current"]
    if cur["previous"] is not None:
        cur["current"] = cur["previous"]
        where = "previous"
    else:
        cur["current"] = None
        where = "tree"
    cur["previous"] = None
    cur["failed"] = failed
    cur["probation"] = False
    save(state)
    _request_reload(name)
    return where


def clear_probation(name: str) -> None:
    state = load()
    if not state[name]["probation"]:
        return
    state[name]["probation"] = False
    save(state)


def request_reload(name: str) -> None:
    _request_reload(name)


def _request_reload(name: str) -> None:
    path = home() / "control.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"op": "reload", "name": name}), encoding="utf-8")


def take_control() -> dict | None:
    path = home() / "control.json"
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        data = None
    path.unlink(missing_ok=True)
    return data


def launch_env(name: str) -> dict:
    import os
    import sys

    env = os.environ.copy()
    # Каталог модуля — текущий каталог процесса, он идёт в sys.path раньше PYTHONPATH.
    parts = [str(tree())]
    if env.get("PYTHONPATH"):
        parts.append(env["PYTHONPATH"])
    env["PYTHONPATH"] = os.pathsep.join(parts)
    env["PYTHONUNBUFFERED"] = "1"
    env.setdefault("PYTHONIOENCODING", "utf-8")
    # чтобы дочерний процесс видел тот же интерпретатор
    env["JARVIS_PY"] = sys.executable
    return env


def status_lines() -> list[str]:
    state = load()
    lines = []
    for name in MODULES:
        cur = state[name]
        try:
            manifest = load_manifest(name)
            version = manifest["version"]
            provides = ", ".join(manifest["provides"])
        except UpdateError as exc:
            version = "?"
            provides = str(exc)
        where = "исходный код" if cur["current"] is None else f"слот {cur['current']}"
        prev = "нет" if cur["previous"] is None else str(cur["previous"])
        mark = ", на проверке" if cur["probation"] else ""
        lines.append(f"{name} {version} — {where}{mark}, предыдущий: {prev}, даёт: {provides}")
    return lines
