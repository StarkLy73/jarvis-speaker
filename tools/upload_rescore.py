import base64
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from pi_serial import Pi

src = Path(__file__).resolve().parents[1] / "mic-stage1" / "tools" / "pi_timeline.py"
payload = base64.b64encode(src.read_bytes()).decode()
pi = Pi()
try:
    pi.login()
    pi.run("rm -f /tmp/pi_rescore.b64")
    for i in range(0, len(payload), 700):
        pi.run("printf '%s' '" + payload[i:i + 700] + "' >> /tmp/pi_rescore.b64")
    print(pi.run("base64 -d /tmp/pi_rescore.b64 > /tmp/pi_timeline.py && wc -c /tmp/pi_timeline.py"))
    print(pi.run("taskset -c 2 /opt/py64/usr/bin/python3.13 /tmp/pi_timeline.py", timeout=180))
finally:
    pi.close()
