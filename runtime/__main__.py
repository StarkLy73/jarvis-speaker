"""Ядро: проверка контрактов, запуск, обновление и откат одного модуля.

    python -m runtime check
    python -m runtime run
    python -m runtime status
    python -m runtime update link путь/к/пакету
    python -m runtime rollback link
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

from .slots import UpdateError, problems, installed, rollback, status_lines, update_module
from .supervise import Supervisor


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Ядро колонки")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("check", help="сойдутся ли контракты установленных копий")
    sub.add_parser("status", help="какая копия каждого модуля сейчас работает")
    sub.add_parser("run", help="запустить слух, связь и воспроизведение")
    sub.add_parser("selftest", help="проверить тракт и откат без платы")
    updating = sub.add_parser("update", help="включить новую копию одного модуля")
    updating.add_argument("name", choices=("hearing", "link", "playback"))
    updating.add_argument("src", type=Path)
    rolling = sub.add_parser("rollback", help="вернуть предыдущую копию одного модуля")
    rolling.add_argument("name", choices=("hearing", "link", "playback"))
    args = parser.parse_args(argv)

    if args.cmd == "check":
        bad = problems(installed())
        if bad:
            print("\n".join(bad))
            return 1
        print("контракты сходятся")
        return 0
    if args.cmd == "status":
        print("\n".join(status_lines()))
        return 0
    if args.cmd == "selftest":
        from .selftest import main as run_selftest
        return run_selftest()
    if args.cmd == "update":
        try:
            slot = update_module(args.name, args.src)
        except UpdateError as exc:
            print(exc)
            return 1
        print(f"{args.name}: включён слот {slot}. Если копия не поднимется, вернётся предыдущая.")
        return 0
    if args.cmd == "rollback":
        try:
            where = rollback(args.name)
        except UpdateError as exc:
            print(exc)
            return 1
        print(f"{args.name}: возврат к {where}")
        return 0

    sup = Supervisor()
    try:
        sup.serve()
    except KeyboardInterrupt:
        print("стоп")
    finally:
        sup.shutdown()
    return 0


if __name__ == "__main__":
    sys.exit(main())
