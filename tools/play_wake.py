"""Loop the wake-word file on the laptop speakers."""
import sys
import time
import winsound

path = sys.argv[1]
seconds = float(sys.argv[2])
delay = float(sys.argv[3]) if len(sys.argv) > 3 else 0.0
time.sleep(delay)
winsound.PlaySound(path, winsound.SND_FILENAME | winsound.SND_ASYNC | winsound.SND_LOOP)
time.sleep(seconds)
winsound.PlaySound(None, winsound.SND_PURGE)
print("PLAY_DONE")
