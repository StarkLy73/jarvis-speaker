"""Обновление колонки с сервера.

Сервер присылает архив jarvis-speaker-*.zip по уже открытому соединению:
    update_file  {"part", "parts", "sha256", "size", "data": base64}   — куски до 512 КБ
    update_apply {"version", "sha256", "size"}                          — проверить и поставить
    update_cancel {}
Колонка отвечает событиями update {state, version, progress, error}:
    receiving → checking → waiting_idle → installing → (перезапуск) → done | failed | rolled_back

Колонка (служба от своего пользователя) только принимает и проверяет архив:
контрольная сумма, безопасные пути, структура пакета, версия, компиляция и пробный
импорт нового кода. Ставит его помощник от root (install/apply-update.sh, systemd
jarvis-speaker-update.path по файлу update/request.json): копия текущей версии,
копирование новой, перезапуск, ожидание «здоровья» новой версии и откат, если она
не подключилась к серверу за 2 минуты. Помощник не запускает код из архива от root.
"""
from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import zipfile
from pathlib import Path

log = logging.getLogger("update")

HELPER = Path(os.environ.get("JARVIS_UPDATE_HELPER", "/usr/local/lib/jarvis-speaker/apply-update"))
MAX_ZIP = 64 * 1024 * 1024
MAX_UNPACKED = 256 * 1024 * 1024
PREFIX = "jarvis-speaker/"
VERSION_RE = re.compile(r'__version__\s*=\s*["\']([0-9][0-9A-Za-z.\-+]*)["\']')
NEED = ("common/jarvis_proto.py", "speaker/jarvis_speaker/__init__.py",
        "speaker/jarvis_speaker/app.py", "speaker/requirements.txt",
        "speaker/install/apply-update.sh")


class UpdateError(Exception):
    """Ошибка приёма, проверки или постановки обновления."""
    pass


def version_tuple(v: str):
    """Делит строку версии на кортеж из чисел и текстовых кусков."""
    out = []
    for p in re.split(r"[.\-+]", v):
        out.append((0, int(p)) if p.isdigit() else (1, p))
    return tuple(out)


def available() -> bool:
    """Установлен ли помощник обновления (install.sh 0.8.0+)."""
    return HELPER.is_file() and os.access(HELPER, os.X_OK)


def check_archive(zip_path: Path, stage: Path, expect_version: str = "") -> dict:
    """Проверить и распаковать архив в stage/jarvis-speaker. -> {"version", "files"}."""
    try:
        z = zipfile.ZipFile(zip_path)
    except zipfile.BadZipFile:
        raise UpdateError("это не zip-архив")
    with z:
        names = z.namelist()
        total = 0
        for info in z.infolist():
            n = info.filename
            if n.startswith("/") or "\\" in n or ".." in Path(n).parts or not n.startswith(PREFIX):
                raise UpdateError(f"недопустимый путь в архиве: {n!r} (нужна папка jarvis-speaker/)")
            if (info.external_attr >> 16) & 0o170000 == 0o120000:
                raise UpdateError(f"символическая ссылка в архиве: {n}")
            total += info.file_size
        if total > MAX_UNPACKED:
            raise UpdateError("архив слишком большой после распаковки")
        miss = [x for x in NEED if PREFIX + x not in names]
        if miss:
            raise UpdateError("это не архив колонки: нет " + ", ".join(miss))
        init = z.read(PREFIX + "speaker/jarvis_speaker/__init__.py").decode("utf-8", "replace")
        m = VERSION_RE.search(init)
        if not m:
            raise UpdateError("в архиве не найдена версия")
        ver = m.group(1)
        if expect_version and ver != expect_version:
            raise UpdateError(f"в архиве версия {ver}, а сервер прислал {expect_version}")
        shutil.rmtree(stage, ignore_errors=True)
        stage.mkdir(parents=True)
        z.extractall(stage)
    root = stage / "jarvis-speaker"
    for p in root.rglob("*"):                     # права: читать всем, запускать — скрипты
        try:
            os.chmod(p, 0o755 if p.is_dir() or p.suffix == ".sh" else 0o644)
        except OSError:
            pass
    return {"version": ver, "files": len(names)}


def preflight(stage: Path, python: str = sys.executable, timeout: float = 120) -> None:
    """Новый код компилируется и импортируется тем же Python (без запуска колонки)."""
    root = stage / "jarvis-speaker"
    r = subprocess.run([python, "-m", "compileall", "-q", str(root / "speaker" / "jarvis_speaker"),
                        str(root / "common")], capture_output=True, text=True, timeout=timeout)
    if r.returncode != 0:
        raise UpdateError("новый код не компилируется: " + (r.stdout + r.stderr).strip()[-400:])
    code = ("import sys; sys.path[:0] = [sys.argv[1], sys.argv[2]]; "
            "import jarvis_proto, jarvis_speaker, jarvis_speaker.app, jarvis_speaker.config; "
            "print(jarvis_speaker.__version__)")
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
    r = subprocess.run([python, "-I", "-c", code, str(root / "speaker"), str(root / "common")],
                       capture_output=True, text=True, timeout=timeout, env=env, cwd=str(stage))
    if r.returncode != 0:
        err = (r.stderr or r.stdout).strip().splitlines()
        raise UpdateError("новый код не запускается: " + (err[-1] if err else f"код {r.returncode}"))
    # компиляция оставила __pycache__ — помощнику они не нужны
    for d in root.rglob("__pycache__"):
        shutil.rmtree(d, ignore_errors=True)


class Updater:
    """Состояние обновления колонки. send(state, **data) — событие серверу."""

    def __init__(self, state_dir, version: str, send, is_idle, python: str = sys.executable):
        self.dir = Path(state_dir) / "update"
        self.version = version
        self.send = send
        self.is_idle = is_idle
        self.python = python
        self.lock = threading.Lock()
        self._parts = None
        self._job = None
        self.state = {"state": "idle"}

    # --- события --------------------------------------------------------------
    def _emit(self, state: str, **kw):
        self.state = {"state": state, **kw, "at": int(time.time())}
        try:
            self.send(self.state)
        except Exception:
            log.exception("событие update")

    def report_result(self):
        """После перезапуска: что сказал помощник (result.json) — серверу; и «здоров»."""
        p = self.dir / "result.json"
        try:
            r = json.loads(p.read_text())
        except (OSError, ValueError):
            return None
        state = "done" if r.get("ok") else ("rolled_back" if r.get("rolled_back") else "failed")
        log.info("Обновление: %s (%s → %s)%s", state, r.get("from"), r.get("version"),
                 f": {r.get('error')}" if r.get("error") else "")
        self._emit(state, version=r.get("version"), previous=r.get("from"), error=r.get("error", ""))
        try:
            p.rename(self.dir / "result.reported.json")
        except OSError:
            pass
        return state

    def healthy(self):
        """Новая версия подключилась к серверу: помощник перестаёт ждать и не откатывает."""
        try:
            self.dir.mkdir(parents=True, exist_ok=True)
            (self.dir / "health").write_text(self.version + "\n")
        except OSError as e:
            log.warning("Обновление: не записал health: %s", e)

    # --- приём ----------------------------------------------------------------
    def on_file(self, m: dict):
        """Проверяет номер куска и дописывает его байты в incoming.part."""
        with self.lock:
            part, parts = int(m.get("part", 0)), int(m.get("parts", 1))
            if not 0 <= part < parts <= 256:
                raise UpdateError("неверный номер куска")
            if part == 0:
                self.dir.mkdir(parents=True, exist_ok=True)
                self._parts = {"parts": parts, "got": 0, "sha256": str(m.get("sha256", "")),
                               "size": int(m.get("size", 0)), "f": open(self.dir / "incoming.part", "wb")}
            p = self._parts
            if p is None or p["parts"] != parts or part != p["got"]:
                raise UpdateError("куски архива пришли не по порядку — начните заново")
            data = base64.b64decode(m.get("data", ""), validate=True)
            p["f"].write(data)
            p["got"] += 1
            if p["f"].tell() > MAX_ZIP:
                self._abort()
                raise UpdateError("архив больше 64 МБ")
            if p["got"] == 1 or p["got"] == parts or p["got"] % 2 == 0:
                self._emit("receiving", progress=round(p["got"] / parts, 3))
            if p["got"] == parts:
                p["f"].close()

    def _abort(self):
        p, self._parts = self._parts, None
        if p and not p["f"].closed:
            p["f"].close()
        (self.dir / "incoming.part").unlink(missing_ok=True)

    def cancel(self):
        """Удаляет недокачанный архив и сообщает серверу состояние idle."""
        with self.lock:
            self._abort()
            self._job = None
        self._emit("idle")

    def apply(self, m: dict):
        """Проверить архив и поставить в очередь установки (в фоне)."""
        with self.lock:
            p = self._parts
            if p is None or p["got"] != p["parts"]:
                raise UpdateError("архив получен не полностью")
            self._parts = None
        threading.Thread(target=self._run, args=(dict(m), p), daemon=True, name="update").start()

    def _run(self, m, p):
        try:
            if not available():
                raise UpdateError("на колонке нет помощника обновления: один раз обновите её вручную "
                                  "(sudo bash install/install.sh из архива 0.8.0+)")
            inc = self.dir / "incoming.part"
            self._emit("checking", version=m.get("version"))
            h = hashlib.sha256()
            size = 0
            with open(inc, "rb") as f:
                for b in iter(lambda: f.read(1 << 20), b""):
                    h.update(b)
                    size += len(b)
            want = str(m.get("sha256") or p["sha256"])
            if want and h.hexdigest() != want:
                raise UpdateError("контрольная сумма архива не совпала (передача испорчена)")
            if m.get("size") and int(m["size"]) != size:
                raise UpdateError("размер архива не совпал")
            zip_path = self.dir / "update.zip"
            os.replace(inc, zip_path)
            info = check_archive(zip_path, self.dir / "stage", str(m.get("version") or ""))
            if version_tuple(info["version"]) == version_tuple(self.version) and not m.get("force"):
                raise UpdateError(f"на колонке уже {self.version}")
            preflight(self.dir / "stage", self.python)
            # ставить — только когда колонка свободна (не разговор, не звонок, не звук)
            waited = 0.0
            while not self.is_idle():
                if waited == 0:
                    self._emit("waiting_idle", version=info["version"])
                time.sleep(1)
                waited += 1
                if waited > 600:
                    raise UpdateError("колонка 10 минут была занята — повторите обновление позже")
            req = {"version": info["version"], "from": self.version, "at": int(time.time()),
                   "stage": str(self.dir / "stage" / "jarvis-speaker")}
            (self.dir / "health").unlink(missing_ok=True)
            (self.dir / "result.json").unlink(missing_ok=True)
            tmp = self.dir / "request.tmp"
            tmp.write_text(json.dumps(req))
            self._emit("installing", version=info["version"])
            time.sleep(0.3)                           # событие успеет уйти до перезапуска
            os.replace(tmp, self.dir / "request.json")
            log.info("Обновление %s → %s: передано помощнику установки", self.version, info["version"])
        except (UpdateError, OSError, subprocess.SubprocessError) as e:
            log.error("Обновление не поставлено: %s", e)
            self._emit("failed", version=m.get("version"), error=str(e))
            shutil.rmtree(self.dir / "stage", ignore_errors=True)
            (self.dir / "update.zip").unlink(missing_ok=True)
