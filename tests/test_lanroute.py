"""Маршрут подсети через роутер: без зашитого адреса сервера и без зашитой сети."""
import os
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "speaker" / "install" / "lan-via-router.sh"


def shell() -> str:
    for name in ("bash", "sh"):
        found = shutil.which(name)
        if found:
            return found
    git = Path(r"C:\Program Files\Git\bin\bash.exe")
    if git.exists():
        return str(git)
    pytest.skip("нужен bash или sh")

DIRECT = """\
default via 192.168.1.1 dev wlan0 proto dhcp src 192.168.1.110 metric 600
192.168.1.0/24 dev wlan0 proto kernel scope link src 192.168.1.110 metric 600
10.0.0.0/24 dev eth1 proto kernel scope link src 10.0.0.5 metric 600
"""

ALREADY = DIRECT + "192.168.1.0/24 via 192.168.1.1 dev wlan0 metric 50 onlink\n"
NO_DEFAULT = "192.168.1.0/24 dev wlan0 proto kernel scope link src 192.168.1.110 metric 600\n"


def run(tmp_path, routes: str):
    table = tmp_path / "routes"
    table.write_text(routes, encoding="utf-8", newline="\n")
    log = tmp_path / "ip.log"
    exe = tmp_path / "ip"
    exe.write_text(
        "#!/bin/sh\n"
        f"TABLE={table.as_posix()}\n"
        f"LOG={log.as_posix()}\n"
        "if [ \"$1\" = -4 ]; then cat \"$TABLE\"; exit 0; fi\n"
        "printf '%s\\n' \"$*\" >> \"$LOG\"\n"
        "if [ \"$1\" = route ] && [ \"$2\" = show ]; then\n"
        "  grep -F \"$3\" \"$TABLE\" || true\n"
        "  exit 0\n"
        "fi\n"
        "exit 0\n",
        encoding="utf-8", newline="\n")
    exe.chmod(0o755)
    r = subprocess.run([shell(), str(SCRIPT)], env=dict(os.environ, JARVIS_IP=exe.as_posix()),
                       capture_output=True, text=True, timeout=10)
    called = log.read_text(encoding="utf-8") if log.exists() else ""
    return r.returncode, r.stdout, r.stderr, called


def test_route_follows_current_gateway_not_a_fixed_address(tmp_path):
    rc, out, err, called = run(tmp_path, DIRECT)
    assert rc == 0, err
    assert "192.168.1.0/24 via 192.168.1.1 dev wlan0" in out
    assert "route replace 192.168.1.0/24 via 192.168.1.1 dev wlan0 onlink metric 50" in called
    assert "10.0.0.0/24" not in called


def test_already_routed_via_gateway_is_left_alone(tmp_path):
    rc, out, err, called = run(tmp_path, ALREADY)
    assert rc == 0, err
    assert out.strip() == ""
    assert "route replace" not in called


def test_no_default_gateway_does_nothing(tmp_path):
    rc, out, err, called = run(tmp_path, NO_DEFAULT)
    assert rc == 0, err
    assert out.strip() == "" and "route replace" not in called
