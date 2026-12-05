import base64
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from pi_serial import Pi

src = Path(__file__).resolve().parents[1] / "mic-stage1" / "tools" / "pi_energy.py"
payload = base64.b64encode(src.read_bytes()).decode()
pi = Pi()
try:
    pi.login()
    pi.run("rm -f /tmp/pi_energy.b64")
    for i in range(0, len(payload), 700):
        pi.run("printf '%s' '" + payload[i:i + 700] + "' >> /tmp/pi_energy.b64")
    print(pi.run("base64 -d /tmp/pi_energy.b64 > /tmp/pi_energy.py && /opt/py64/usr/bin/python3.13 /tmp/pi_energy.py", timeout=30))
finally:
    pi.close()
