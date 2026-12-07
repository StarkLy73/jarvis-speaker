"""Связь с сервером JARVIS (WebSocket + discovery)."""
from .link import Link, Reject, discover_broadcast

__all__ = ["Link", "Reject", "discover_broadcast"]
