"""Колонка 0.8.0: обновление с сервера (update.py и install/apply-update.sh)."""
import base64
import hashlib
import io
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import zipfile
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
PKG = HERE.parent                                     # .../jarvis-speaker
sys.path.insert(0, str(PKG / "speaker"))

from jarvis_speaker import update as U  # noqa: E402

HELPER_SH = PKG / "speaker" / "install" / "apply-update.sh"


def make_zip(version="9.9.9", mutate=None, extra=None) -> bytes:
    """Настоящий архив колонки из этого пакета, с другой версией."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for p in sorted(PKG.rglob("*")):
            rel = p.relative_to(PKG)
            if p.is_dir() or "__pycache__" in rel.parts or rel.parts[0] in ("tests", ".pytest_cache"):
                continue
            data = p.read_bytes()
            if rel.as_posix() == "speaker/jarvis_speaker/__init__.py":
                data = re.sub(rb'__version__ = "[^"]+"', f'__version__ = "{version}"'.encode(), data)
            if mutate:
                data = mutate(rel.as_posix(), data)
            if data is not None:
                z.writestr("jarvis-speaker/" + rel.as_posix(), data)
        for name, data in (extra or {}).items():
            z.writestr(name, data)
    return buf.getvalue()


# ---------------------------------------------------------------- проверка архива
def test_check_archive_good_and_bad(tmp_path):
    zp = tmp_path / "u.zip"
    zp.write_bytes(make_zip())
    info = U.check_archive(zp, tmp_path / "stage", "9.9.9")
    assert info["version"] == "9.9.9" and (tmp_path / "stage/jarvis-speaker/common/jarvis_proto.py").exists()
    with pytest.raises(U.UpdateError, match="версия 9.9.9"):
        U.check_archive(zp, tmp_path / "stage", "1.0.0")
    zp.write_bytes(make_zip(extra={"jarvis-speaker/../../evil.py": "x"}))
    with pytest.raises(U.UpdateError, match="недопустимый путь"):
        U.check_archive(zp, tmp_path / "stage")
    zp.write_bytes(make_zip(mutate=lambda r, d: None if r == "speaker/jarvis_speaker/app.py" else d))
    with pytest.raises(U.UpdateError, match="не архив колонки"):
        U.check_archive(zp, tmp_path / "stage")
    zp.write_bytes(b"not a zip")
    with pytest.raises(U.UpdateError, match="не zip"):
        U.check_archive(zp, tmp_path / "stage")
    # серверный архив вместо колонки
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("jarvis-server/server/jarvis_server/__init__.py", "__version__ = '1'")
    zp.write_bytes(buf.getvalue())
    with pytest.raises(U.UpdateError):
        U.check_archive(zp, tmp_path / "stage")


def test_preflight_catches_broken_code(tmp_path):
    zp = tmp_path / "u.zip"
    zp.write_bytes(make_zip())
    U.check_archive(zp, tmp_path / "s1")
    U.preflight(tmp_path / "s1")
    assert not list((tmp_path / "s1").rglob("__pycache__"))
    zp.write_bytes(make_zip(mutate=lambda r, d: d + b"\ndef (:\n" if r == "speaker/jarvis_speaker/mic.py" else d))
    U.check_archive(zp, tmp_path / "s2")
    with pytest.raises(U.UpdateError, match="не компилируется"):
        U.preflight(tmp_path / "s2")
    zp.write_bytes(make_zip(mutate=lambda r, d: b"import no_such_module_xyz\n" + d
                            if r == "speaker/jarvis_speaker/app.py" else d))
    U.check_archive(zp, tmp_path / "s3")
    with pytest.raises(U.UpdateError, match="не запускается.*no_such_module_xyz"):
        U.preflight(tmp_path / "s3")


# ---------------------------------------------------------------- приём на колонке
def send_zip(upd, data, chunk=200_000, sha=None):
    parts = [data[i:i + chunk] for i in range(0, len(data), chunk)]
    for i, p in enumerate(parts):
        upd.on_file({"part": i, "parts": len(parts), "sha256": sha or hashlib.sha256(data).hexdigest(),
                     "size": len(data), "data": base64.b64encode(p).decode()})
    return len(parts)


def wait_state(events, states, t=60):
    end = time.time() + t
    while time.time() < end:
        if events and events[-1]["state"] in states:
            return events[-1]
        time.sleep(0.05)
    raise AssertionError(f"нет {states}: {events[-3:]}")


@pytest.fixture
def helper(tmp_path, monkeypatch):
    h = tmp_path / "helper"
    h.write_text("#!/bin/sh\n")
    h.chmod(0o755)
    monkeypatch.setattr(U, "HELPER", h)
    return h


def test_updater_receives_checks_waits_idle_and_requests(tmp_path, helper):
    ev, idle = [], {"v": False}
    up = U.Updater(tmp_path, "0.8.0", ev.append, lambda: idle["v"])
    data = make_zip("0.8.1")
    send_zip(up, data)
    assert ev[0]["state"] == "receiving" and ev[-1]["progress"] == 1.0
    up.apply({"version": "0.8.1", "sha256": hashlib.sha256(data).hexdigest(), "size": len(data)})
    wait_state(ev, ("waiting_idle",))                 # колонка занята — ждёт
    assert not (tmp_path / "update/request.json").exists()
    idle["v"] = True
    wait_state(ev, ("installing",))
    time.sleep(0.5)
    req = json.loads((tmp_path / "update/request.json").read_text())
    assert req["version"] == "0.8.1" and req["from"] == "0.8.0"
    assert (tmp_path / "update/stage/jarvis-speaker/speaker/jarvis_speaker/app.py").exists()


def test_updater_rejects_bad_transfer_same_version_and_no_helper(tmp_path, helper, monkeypatch):
    ev = []
    up = U.Updater(tmp_path, "0.8.0", ev.append, lambda: True)
    data = make_zip("0.8.1")
    send_zip(up, data, sha="0" * 64)
    up.apply({"version": "0.8.1"})
    assert "контрольная сумма" in wait_state(ev, ("failed",))["error"]
    # куски не по порядку
    with pytest.raises(U.UpdateError, match="не по порядку"):
        up.on_file({"part": 1, "parts": 3, "data": ""})
    # та же версия
    data = make_zip("0.8.0")
    send_zip(up, data)
    up.apply({"version": "0.8.0", "sha256": hashlib.sha256(data).hexdigest()})
    assert "уже 0.8.0" in wait_state(ev, ("failed",))["error"]
    # нет помощника (колонку ни разу не обновляли через install.sh 0.8.0)
    monkeypatch.setattr(U, "HELPER", tmp_path / "nope")
    send_zip(up, make_zip("0.8.2"))
    up.apply({"version": "0.8.2"})
    assert "install.sh" in wait_state(ev, ("failed",))["error"]
    assert not (tmp_path / "update/request.json").exists()


def test_report_result_after_restart(tmp_path):
    ev = []
    up = U.Updater(tmp_path, "0.8.1", ev.append, lambda: True)
    (tmp_path / "update").mkdir()
    (tmp_path / "update/result.json").write_text(json.dumps(
        {"ok": True, "rolled_back": False, "version": "0.8.1", "from": "0.8.0", "error": ""}))
    assert up.report_result() == "done" and ev[-1]["version"] == "0.8.1"
    assert up.report_result() is None                 # второй раз не сообщает
    up.healthy()
    assert (tmp_path / "update/health").read_text().strip() == "0.8.1"


# ---------------------------------------------------------------- помощник от root
def fake_install(tmp_path, version="0.8.0"):
    """Установленная колонка в tmp: /opt/jarvis-speaker, /var/lib/jarvis, команда."""
    app = tmp_path / "opt"
    (app / "speaker").mkdir(parents=True)
    shutil.copytree(PKG / "common", app / "common")
    for n in ("jarvis_speaker", "models", "install"):
        shutil.copytree(PKG / "speaker" / n, app / "speaker" / n, ignore=shutil.ignore_patterns("__pycache__"))
    for n in ("requirements.txt", "requirements-wake.txt"):
        shutil.copy(PKG / "speaker" / n, app / "speaker" / n)
    ini = app / "speaker/jarvis_speaker/__init__.py"      # «установлена» именно эта версия
    ini.write_text(re.sub(r'__version__ = "[^"]+"', f'__version__ = "{version}"', ini.read_text("utf-8")), "utf-8")
    state = tmp_path / "state"
    (state / "update").mkdir(parents=True)
    ctl = tmp_path / "ctl"
    ctl.write_text("old ctl\n")
    return app, state, ctl


def run_helper(tmp_path, app, state, ctl, healthy_version=None, timeout=3, pip_ok=True):
    sysctl = tmp_path / "systemctl"
    # «перезапуск службы»: новая версия пишет health сама (как колонка после подключения)
    body = "#!/bin/sh\necho \"$@\" >> " + str(tmp_path / "sysctl.log") + "\n"
    if healthy_version:
        body += f"grep -q '__version__ = \"{healthy_version}\"' {app}/speaker/jarvis_speaker/__init__.py && " \
                f"echo {healthy_version} > {state}/update/health\n"
    sysctl.write_text(body)
    sysctl.chmod(0o755)
    pip = tmp_path / "pip"
    pip.write_text("#!/bin/sh\necho pip \"$@\" >> " + str(tmp_path / "pip.log") + f"\nexit {0 if pip_ok else 1}\n")
    pip.chmod(0o755)
    env = dict(os.environ, JARVIS_APP_DIR=str(app), JARVIS_STATE_DIR=str(state), JARVIS_CTL=str(ctl),
               JARVIS_SYSTEMCTL=str(sysctl), JARVIS_HEALTH_TIMEOUT=str(timeout), JARVIS_PIP=str(pip))
    r = subprocess.run(["bash", str(HELPER_SH)], env=env, timeout=60)
    return r.returncode, json.loads((state / "update/result.json").read_text())


def stage_update(state, version, mutate=None):
    zp = state / "update" / "update.zip"
    zp.write_bytes(make_zip(version, mutate))
    U.check_archive(zp, state / "update" / "stage", version)
    (state / "update/request.json").write_text(json.dumps({"version": version, "from": "0.8.0"}))


def ver(app):
    return U.VERSION_RE.search((app / "speaker/jarvis_speaker/__init__.py").read_text()).group(1)


def test_helper_installs_and_keeps_backup(tmp_path):
    app, state, ctl = fake_install(tmp_path)
    stage_update(state, "0.8.1")
    rc, res = run_helper(tmp_path, app, state, ctl, healthy_version="0.8.1")
    assert rc == 0 and res["ok"] and res["version"] == "0.8.1" and ver(app) == "0.8.1"
    assert ver(app / ".prev") == "0.8.0"                         # копия прежней версии
    assert "restart jarvis-speaker" in (tmp_path / "sysctl.log").read_text()
    assert ctl.read_text().startswith("#!/usr/bin/env bash")      # новая команда jarvis-speaker
    assert not (state / "update/request.json").exists() and not (state / "update/stage").exists()
    assert not (tmp_path / "pip.log").exists()                    # пакеты те же — pip не нужен
    assert "итог: ok" in (state / "update/apply.log").read_text()


def test_helper_rolls_back_when_new_version_is_not_healthy(tmp_path):
    app, state, ctl = fake_install(tmp_path)
    stage_update(state, "0.8.1")
    rc, res = run_helper(tmp_path, app, state, ctl, healthy_version=None, timeout=2)
    assert rc == 1 and not res["ok"] and res["rolled_back"] and "не подключилась" in res["error"]
    assert ver(app) == "0.8.0" and ctl.read_text() == "old ctl\n"
    log = (tmp_path / "sysctl.log").read_text()
    assert log.count("restart jarvis-speaker") == 2 and log.count("reset-failed") == 2


def test_helper_new_requirements_and_pip_failure(tmp_path):
    app, state, ctl = fake_install(tmp_path)
    stage_update(state, "0.8.1", mutate=lambda r, d: d + b"newpkg==1.0\n" if r == "speaker/requirements.txt" else d)
    rc, res = run_helper(tmp_path, app, state, ctl, pip_ok=False)
    assert rc == 1 and "пакеты" in res["error"] and ver(app) == "0.8.0"      # ничего не тронуто
    assert "--only-binary :all:" in (tmp_path / "pip.log").read_text()
    assert not (tmp_path / "sysctl.log").exists()
    stage_update(state, "0.8.1", mutate=lambda r, d: d + b"newpkg==1.0\n" if r == "speaker/requirements.txt" else d)
    rc, res = run_helper(tmp_path, app, state, ctl, healthy_version="0.8.1")
    assert rc == 0 and res["ok"] and "newpkg" in (app / "speaker/requirements.txt").read_text()


def test_helper_ignores_missing_or_forged_request(tmp_path):
    app, state, ctl = fake_install(tmp_path)
    env = dict(os.environ, JARVIS_APP_DIR=str(app), JARVIS_STATE_DIR=str(state))
    assert subprocess.run(["bash", str(HELPER_SH)], env=env).returncode == 0      # нет запроса
    stage_update(state, "0.8.1")
    (state / "update/request.json").write_text(json.dumps({"version": "6.6.6", "from": "0.8.0"}))
    rc, res = run_helper(tmp_path, app, state, ctl)
    assert rc == 1 and "не совпала" in res["error"] and ver(app) == "0.8.0"
