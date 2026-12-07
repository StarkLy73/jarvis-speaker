"""Маршрут локальной сети через роутер.

Прямой ARP до других устройств дома иногда не проходит: точка доступа
принимает станцию, пускает её в интернет и молча не отдаёт кадры соседям
по подсети. Подробности и граница этого обхода — в install/lan-via-router.sh.
"""
import logging
import os
import subprocess

log = logging.getLogger("link")

SCRIPT = os.environ.get("JARVIS_LAN_ROUTE", "/usr/local/lib/jarvis-speaker/lan-via-router")


def ensure_lan_via_router() -> str:
    """Поставить маршрут, если скрипт установлен. Пустая строка — нечего сообщать.

    Без root вызывается через sudo -n. Нет скрипта или нет права — связь
    пробуем как раньше, ошибку наружу не бросаем.
    """
    if not os.path.isfile(SCRIPT):
        return ""
    cmd = [SCRIPT] if os.geteuid() == 0 else ["sudo", "-n", SCRIPT]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.TimeoutExpired) as e:
        log.info("Маршрут локальной сети не поставлен: %s", e)
        return ""
    note = (r.stdout or "").strip()
    if r.returncode != 0:
        err = (r.stderr or r.stdout or "").strip()
        log.info("Маршрут локальной сети не поставлен: %s", err or f"код {r.returncode}")
        return ""
    return note
