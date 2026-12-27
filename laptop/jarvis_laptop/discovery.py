"""Поиск сервера JARVIS UDP-широковещанием (то же «JARVIS?» на 8766, что у колонки)."""
from __future__ import annotations

import json
import logging
import socket

import jarvis_proto as proto

from .config import normalize_ws_url

log = logging.getLogger("laptop.discover")


def discover_broadcast(timeout: float = 1.2) -> str:
    """-> ws://host:port/ws или пустая строка."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        s.settimeout(timeout)
        s.sendto(proto.DISCOVERY_QUERY, ("255.255.255.255", proto.DISCOVERY_PORT))
        data, addr = s.recvfrom(1024)
        info = json.loads(data.decode("utf-8", "replace"))
        port = int(info.get("port", proto.DEFAULT_PORT))
        url = normalize_ws_url(f"ws://{addr[0]}:{port}/ws")
        log.info("Сервер найден широковещанием: %s", url)
        return url
    except (OSError, ValueError) as e:
        log.debug("Широковещательный поиск сервера: %s", e)
        return ""
    finally:
        s.close()
