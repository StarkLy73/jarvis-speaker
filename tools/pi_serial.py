"""Commands over the Pi USB serial console."""
from __future__ import annotations

import sys
import time

import serial

PORT = "COM5"


class Pi:
    def __init__(self):
        self.sp = serial.Serial(PORT, 115200, timeout=0.05)
        self.sp.dtr = True
        self.sp.rts = True
        time.sleep(0.15)

    def close(self):
        self.sp.close()

    def read_until(self, needles, timeout=6.0) -> str:
        buf = b""
        t0 = time.time()
        while time.time() - t0 < timeout:
            chunk = self.sp.read(8192)
            if chunk:
                buf += chunk
                text = buf.decode("utf-8", "replace")
                if any(n in text for n in needles):
                    return text
            time.sleep(0.03)
        return buf.decode("utf-8", "replace")

    def login(self) -> None:
        self.sp.write(b"\x03\n")
        banner = self.read_until(["login:", "jarvis@"], 3)
        if "jarvis@" in banner and "login:" not in banner[-80:]:
            self.sp.write(b"\n")
            time.sleep(0.2)
            self.sp.reset_input_buffer()
            return
        self.sp.write(b"jarvis\n")
        self.read_until(["assword"], 5)
        self.sp.write(b"jarvis08\n")
        shell = self.read_until(["jarvis@"], 6)
        if "jarvis@" not in shell:
            raise SystemExit("login failed: " + shell[-300:])
        self.sp.write(b"stty -echo\n")
        time.sleep(0.25)
        self.sp.reset_input_buffer()

    def run(self, cmd: str, timeout: float = 60.0) -> str:
        marker = "___END___"
        self.sp.reset_input_buffer()
        self.sp.write((cmd + "; echo " + marker + "\n").encode())
        buf = b""
        t0 = time.time()
        while time.time() - t0 < timeout:
            chunk = self.sp.read(16384)
            if chunk:
                buf += chunk
                if marker.encode() in buf:
                    break
            time.sleep(0.02)
        text = buf.decode("utf-8", "replace").replace("\r", "")
        lines = []
        for line in text.split("\n"):
            if marker in line:
                break
            if line.strip() == cmd.strip():
                continue
            lines.append(line)
        return "\n".join(lines).strip()


def main(argv: list[str]) -> None:
    pi = Pi()
    try:
        pi.login()
        timeout = 60.0
        if argv and argv[0] == "--timeout":
            timeout = float(argv[1])
            argv = argv[2:]
        if argv and argv[0] == "--file":
            cmd = open(argv[1], encoding="utf-8").read().strip()
        else:
            cmd = " ".join(argv)
        print(pi.run(cmd, timeout=timeout))
    finally:
        pi.close()


if __name__ == "__main__":
    main(sys.argv[1:])
