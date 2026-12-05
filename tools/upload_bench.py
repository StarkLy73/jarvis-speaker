import base64
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from pi_serial import Pi

src = Path(__file__).resolve().parents[1] / "mic-stage1" / "tools" / "bench_oww.py"
payload = base64.b64encode(src.read_bytes()).decode()
pi = Pi()
try:
    pi.login()
    pi.run("rm -f /tmp/bench_oww.b64")
    for i in range(0, len(payload), 700):
        pi.run("printf '%s' '" + payload[i:i + 700] + "' >> /tmp/bench_oww.b64")
    print(pi.run("base64 -d /tmp/bench_oww.b64 > /tmp/bench_oww.py && wc -c /tmp/bench_oww.py"))
    print(pi.run("taskset -c 3 /opt/py64/usr/bin/python3.13 /tmp/bench_oww.py 4", timeout=120))
finally:
    pi.close()
