"""Пакет одного модуля с сервера. Слух и воспроизведение этот файл не импортируют.

Сервер шлёт zip одного модуля кусками. Здесь проверяются сумма, пути и контракт.
Слот переключает ядро. Каталоги соседних модулей не открываются.
"""
from __future__ import annotations

import base64
import hashlib
import io
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

from runtime.layout import MODULES, home
from runtime.slots import UpdateError, find_package, update_module

MAX_ZIP = 64 * 1024 * 1024
MAX_UNPACKED = 256 * 1024 * 1024
MAX_PART = 512 * 1024
MAX_PARTS = 256


class Inbox:
    def __init__(self, busy, root: Path | None = None):
        self.busy = busy
        self.root = root or (home() / "inbox")
        self._job: dict | None = None

    def begin(self, msg: dict) -> dict:
        name = str(msg.get("name") or "")
        if name not in MODULES:
            return _status(name, "failed", error=f"неизвестный модуль {name}")
        if self.busy():
            return _status(name, "busy", error="колонка занята ходом или звуком")
        self._abort()
        self.root.mkdir(parents=True, exist_ok=True)
        path = self.root / f"{name}.part"
        self._job = {
            "name": name,
            "parts": None,
            "got": 0,
            "sha256": str(msg.get("sha256") or ""),
            "version": str(msg.get("version") or ""),
            "file": path.open("wb"),
            "path": path,
        }
        return _status(name, "receiving", progress=0)

    def part(self, msg: dict) -> dict | None:
        job = self._job
        name = str(msg.get("name") or "")
        if job is None or job["name"] != name:
            return _status(name, "failed", error="кусок без начала приёма")
        try:
            index = int(msg.get("part", -1))
            parts = int(msg.get("parts", 0))
        except (TypeError, ValueError):
            self._abort()
            return _status(name, "failed", error="неверный номер куска")
        if not 0 <= index < parts <= MAX_PARTS:
            self._abort()
            return _status(name, "failed", error="неверный номер куска")
        if job["parts"] is None:
            job["parts"] = parts
        if parts != job["parts"] or index != job["got"]:
            self._abort()
            return _status(name, "failed", error="куски пришли не по порядку")
        try:
            data = base64.b64decode(msg.get("data") or "", validate=True)
        except (ValueError, TypeError):
            self._abort()
            return _status(name, "failed", error="кусок не base64")
        if len(data) > MAX_PART:
            self._abort()
            return _status(name, "failed", error="кусок больше 512 КБ")
        job["file"].write(data)
        job["got"] += 1
        if job["path"].stat().st_size > MAX_ZIP:
            self._abort()
            return _status(name, "failed", error="архив больше 64 МБ")
        if job["got"] == parts:
            job["file"].close()
        return _status(name, "receiving", progress=round(job["got"] / parts, 3))

    def apply(self, msg: dict) -> dict:
        name = str(msg.get("name") or "")
        job = self._job
        if job is None or job["name"] != name or job["parts"] is None or job["got"] != job["parts"]:
            return _status(name, "failed", error="архив получен не полностью")
        if self.busy():
            return _status(name, "busy", error="колонка занята ходом или звуком")
        self._job = None
        try:
            blob = job["path"].read_bytes()
            digest = hashlib.sha256(blob).hexdigest()
            if job["sha256"] and digest != job["sha256"]:
                raise UpdateError("контрольная сумма архива не совпала")
            stage = self.root / name
            if stage.exists():
                shutil.rmtree(stage)
            _unpack(blob, stage)
            package = find_package(stage, name)
            fresh_version = _manifest_version(package)
            if job["version"] and fresh_version != job["version"]:
                raise UpdateError(
                    f"в архиве версия {fresh_version}, сервер прислал {job['version']}"
                )
            _compile(package)
            slot = update_module(name, package)
        except UpdateError as exc:
            return _status(name, "failed", error=str(exc))
        finally:
            job["path"].unlink(missing_ok=True)
        return _status(name, "staged", version=fresh_version, slot=slot)

    def cancel(self, msg: dict) -> dict:
        name = str(msg.get("name") or "")
        self._abort()
        return _status(name, "idle")

    def _abort(self) -> None:
        job = self._job
        self._job = None
        if job is None:
            return
        file = job["file"]
        if not file.closed:
            file.close()
        job["path"].unlink(missing_ok=True)


def _status(name: str, state: str, **fields) -> dict:
    body = {"type": "module_status", "name": name, "state": state}
    body.update(fields)
    return body


def _manifest_version(package: Path) -> str:
    import json

    data = json.loads((package / "manifest.json").read_text(encoding="utf-8"))
    return str(data.get("version") or "")


def _compile(package: Path) -> None:
    run = subprocess.run(
        [sys.executable, "-m", "compileall", "-q", str(package)],
        capture_output=True,
        text=True,
        timeout=120,
    )
    if run.returncode != 0:
        detail = (run.stdout + run.stderr).strip()[-400:]
        raise UpdateError("новый код не компилируется: " + detail)
    for cache in package.rglob("__pycache__"):
        shutil.rmtree(cache, ignore_errors=True)


def _unpack(blob: bytes, dest: Path) -> None:
    try:
        archive = zipfile.ZipFile(io.BytesIO(blob))
    except zipfile.BadZipFile as exc:
        raise UpdateError("это не zip-архив") from exc
    total = 0
    with archive:
        for info in archive.infolist():
            name = info.filename
            parts = Path(name).parts
            if name.startswith("/") or "\\" in name or ".." in parts:
                raise UpdateError(f"недопустимый путь в архиве: {name}")
            if (info.external_attr >> 16) & 0o170000 == 0o120000:
                raise UpdateError(f"символическая ссылка в архиве: {name}")
            total += info.file_size
            if total > MAX_UNPACKED:
                raise UpdateError("архив слишком большой после распаковки")
        dest.mkdir(parents=True, exist_ok=True)
        archive.extractall(dest)
