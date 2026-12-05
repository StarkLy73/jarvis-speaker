"""Клиент колонки JARVIS (Raspberry Pi и другие Linux-платы)."""
import os
import sys

__version__ = "0.13.21"

try:
    import jarvis_proto  # noqa: F401
except ImportError:  # запуск из репозитория: common/ лежит рядом
    sys.path.insert(
        0, os.path.join(os.path.dirname(os.path.abspath(__file__)),
                        "..", "..", "common"))
    import jarvis_proto  # noqa: F401
