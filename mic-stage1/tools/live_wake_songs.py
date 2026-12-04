"""Десять живых прогонов: песня с середины, стоп по кодовому слову или по 10 с.

Детектор считается на этой машине по лучу, который колонка пишет по ходу
воспроизведения. Срабатывание останавливает музыку, затем пауза 3 секунды.
"""
from __future__ import annotations

import subprocess
import sys
import threading
import time
import wave
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(Path(__file__).resolve().parent))
import eval_wake as ev  # noqa: E402

HOST = "jarvis@192.168.1.110"
PIPE = "/home/jarvis/mic-stage1/build/steer_pipeline"
CAPTURE = "hw:0,0"
PLAYBACK = "plughw:Headphones"
GAIN_CAP = 11.9
HIT = 0.5
PLAY_SECONDS = 10
SKIP_SCORE_S = 0.8
SSH = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5", HOST]


def ssh(command: str, timeout: float = 20) -> subprocess.CompletedProcess:
    return subprocess.run(SSH + [command], capture_output=True, timeout=timeout)


def pull(path: str, start: int = 1) -> bytes:
    result = ssh(f"tail -c +{start} {path}", timeout=15)
    if result.returncode != 0:
        return b""
    return result.stdout


def shout_gain(y: np.ndarray) -> float:
    """Громкий голос не клипует, тихий остаток музыки не раздувается сверх прошлого теста."""
    if len(y) < 1600:
        return GAIN_CAP
    peak = float(np.percentile(np.abs(y), 99.5))
    return min(GAIN_CAP, 0.40 / (peak + 1e-4))


class ByteStream:
    """Один долгий ssh: tail пишет новые байты луча, без повторного скачивания файла."""

    def __init__(self, remote: str):
        self.proc = subprocess.Popen(
            SSH + [remote],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        self._buf = bytearray()
        self._lock = threading.Lock()
        self._thread = threading.Thread(target=self._pump, daemon=True)
        self._thread.start()

    def _pump(self) -> None:
        assert self.proc.stdout is not None
        while True:
            chunk = self.proc.stdout.read(8192)
            if not chunk:
                break
            with self._lock:
                self._buf.extend(chunk)

    def snapshot(self) -> bytes:
        with self._lock:
            return bytes(self._buf)

    def close(self) -> None:
        self.proc.kill()


def open_streams() -> tuple[ByteStream, ByteStream]:
    beam = ByteStream("stdbuf -o0 tail -n +1 -F -c +45 /tmp/live/beam.wav")
    ref = ByteStream("stdbuf -o0 tail -n +1 -F /tmp/live/aligned_ref.s16")
    return beam, ref


def score_live(beam_raw: bytes, ref_raw: bytes, engine: ev.OwwEngine) -> tuple[float, float]:
    """Оценка по последним 3 с потока. Смотрим только свежие кадры детектора."""
    beam_raw = beam_raw[: len(beam_raw) // 4 * 4]
    ref_raw = ref_raw[: len(ref_raw) // 2 * 2]
    n48 = min(len(beam_raw) // 4, len(ref_raw) // 2)
    heard = n48 / 48000.0
    if n48 < int(0.7 * 48000):
        return 0.0, heard
    keep = min(n48, 3 * 48000)
    beam = np.frombuffer(beam_raw[(n48 - keep) * 4:n48 * 4], dtype="<i4").astype(np.float32) / 2147483648.0
    ref = np.frombuffer(ref_raw[(n48 - keep) * 2:n48 * 2], dtype="<i2").astype(np.float32) / 32768.0
    beam16 = ev.decimate_48_to_16(beam)
    ref16 = ev.decimate_48_to_16(ref)
    n = min(len(beam16), len(ref16))
    ref16, _, _ = ev.align_reference(beam16[:n], ref16[:n])
    cleaned = ev.classical_res(beam16[:n], ref16)
    scores = ev.scores_of(ev.to_pcm(cleaned, shout_gain(cleaned)), engine)
    if len(scores) < 4:
        return 0.0, heard
    return float(scores[-6:].max()), heard


def stop_music() -> None:
    ssh("killall -TERM steer_pipeline", timeout=4)


def detector_score(engine: ev.OwwEngine) -> tuple[float, float]:
    beam_raw = pull("/tmp/live/beam.wav", 45)
    ref_raw = pull("/tmp/live/aligned_ref.s16", 1)
    beam_raw = beam_raw[: len(beam_raw) // 4 * 4]
    ref_raw = ref_raw[: len(ref_raw) // 2 * 2]
    if len(beam_raw) < 48000 * 4 or len(ref_raw) < 48000 * 2:
        return 0.0, len(beam_raw) / (48000 * 4)
    beam = np.frombuffer(beam_raw, dtype="<i4").astype(np.float32) / 2147483648.0
    ref = np.frombuffer(ref_raw, dtype="<i2").astype(np.float32) / 32768.0
    beam16 = ev.decimate_48_to_16(beam)
    ref16 = ev.decimate_48_to_16(ref)
    n = min(len(beam16), len(ref16))
    ref16, _, _ = ev.align_reference(beam16[:n], ref16[:n])
    cleaned = ev.classical_res(beam16[:n], ref16)
    scores = ev.scores_of(ev.to_pcm(cleaned, shout_gain(cleaned)), engine)
    skip = int(SKIP_SCORE_S * 16000 / ev.STEP)
    if len(scores) <= skip:
        return 0.0, n / 16000
    return float(scores[skip:].max()), n / 16000


def beam_direction() -> tuple[float, str]:
    """Куда смотрел луч в последнюю долю секунды. Если луч ещё не встал — сырая оценка."""
    raw = ssh("cat /tmp/live/doa.csv", timeout=8).stdout.decode("utf-8", "replace")
    rows = []
    for line in raw.splitlines()[1:]:
        parts = line.split(",")
        if len(parts) < 6:
            continue
        try:
            rows.append((float(parts[0]), int(parts[1]), float(parts[3]), float(parts[4]), float(parts[5])))
        except ValueError:
            continue
    if not rows:
        return 0.0, "нет оценки"
    latest = rows[-1][0]
    recent = [row for row in rows if row[0] >= latest - 0.6] or rows[-8:]
    voiced = [row for row in recent if row[1] == 1]
    if voiced:
        return voiced[-1][2], "луч"
    best = max(recent, key=lambda row: row[4])
    if best[4] >= 0.25 and best[3] >= 0.0:
        return best[3], "оценка"
    return rows[-1][2], "удержанный"


def save_voice(index: int, folder: Path) -> None:
    """Итоговый сигнал детектора: луч 16 кГц после классического фильтра, с тем же усилением."""
    for _ in range(25):
        alive = ssh("ps -C steer_pipeline >/dev/null && echo RUN || echo STOP", timeout=5)
        if b"STOP" in alive.stdout:
            break
        time.sleep(0.1)
    beam_raw = pull("/tmp/live/beam.wav", 45)
    ref_raw = pull("/tmp/live/aligned_ref.s16", 1)
    beam_raw = beam_raw[: len(beam_raw) // 4 * 4]
    ref_raw = ref_raw[: len(ref_raw) // 2 * 2]
    if len(beam_raw) < 48000 * 4 or len(ref_raw) < 48000 * 2:
        print(f"запись {index:02d}: луч пустой", flush=True)
        return
    beam = np.frombuffer(beam_raw, dtype="<i4").astype(np.float32) / 2147483648.0
    ref = np.frombuffer(ref_raw, dtype="<i2").astype(np.float32) / 32768.0
    beam16 = ev.decimate_48_to_16(beam)
    ref16 = ev.decimate_48_to_16(ref)
    n = min(len(beam16), len(ref16))
    ref16, _, _ = ev.align_reference(beam16[:n], ref16[:n])
    cleaned = ev.classical_res(beam16[:n], ref16)
    gain = shout_gain(cleaned)
    pcm = ev.to_pcm(cleaned, gain)
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{index:02d}-voice.wav"
    with wave.open(str(path), "w") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(16000)
        handle.writeframes(pcm.astype("<i2").tobytes())
    print(f"сохранён {path.name}  {n / 16000:.1f} с  gain {gain:.2f}", flush=True)


def show_led(degrees: float | None) -> None:
    arg = "off" if degrees is None else f"{degrees:.1f}"
    done = ssh(f"python3 /tmp/led_azimuth.py {arg}", timeout=8)
    if done.returncode != 0:
        err = done.stderr.decode("utf-8", "replace").strip()
        print(f"светодиоды: {err or done.returncode}", flush=True)


def prepare_hardware() -> None:
    """Микрофон ищется по имени карты: после перезагрузки номер hw меняется."""
    global CAPTURE
    listing = ssh("arecord -l", timeout=8).stdout.decode("utf-8", "replace")
    for line in listing.splitlines():
        if "seeed" not in line:
            continue
        card = line.split(":", 1)[0].replace("card", "").strip()
        if card.isdigit():
            CAPTURE = f"hw:{card},0"
            break
    else:
        raise SystemExit("микрофон seeed не найден")
    for index in range(1, 5):
        done = ssh(
            f"amixer -q -c seeed4micvoicec cset name='ADC{index} PGA gain' 24",
            timeout=8,
        )
        if done.returncode != 0:
            raise SystemExit(done.stderr.decode("utf-8", "replace").strip() or "PGA не поставился")
    print(f"захват {CAPTURE}  воспроизведение {PLAYBACK}  PGA 24", flush=True)


def main() -> int:
    prepare_hardware()
    plan = ssh("cat /tmp/clips/plan.txt").stdout.decode("utf-8", "replace").splitlines()
    runs = []
    for line in plan:
        parts = line.split("\t")
        if len(parts) == 3:
            runs.append(parts)
    if len(runs) < 10:
        print(f"клипов {len(runs)}, нужно 10", flush=True)
        return 1
    engine = ev.OwwEngine(
        {"jarvis": ev.MODEL_DIR / "jarvis.onnx"},
        ev.MODEL_DIR / "melspectrogram.onnx",
        ev.MODEL_DIR / "embedding_model.onnx",
    )
    out = ROOT / "recordings" / "live-shout"
    out.mkdir(parents=True, exist_ok=True)
    print("Кричите Jarvis на каждую песню. Первая через 8 секунд.", flush=True)
    time.sleep(8)
    results = []
    for index, (name, sec, title) in enumerate(runs, 1):
        show_led(None)
        ssh("killall -TERM steer_pipeline 2>/dev/null; rm -rf /tmp/live; mkdir -p /tmp/live")
        print(f"\nRUN {index}/10  +{sec}s  {title}", flush=True)
        remote = (
            "mkdir -p /tmp/live && cd /home/jarvis/mic-stage1 && "
            f"{PIPE} {CAPTURE} {PLAYBACK} /tmp/clips/{name} {PLAY_SECONDS} /tmp/live "
            "</dev/null >/tmp/live/run.log 2>&1"
        )
        subprocess.Popen(
            ["ssh", "-n", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5", HOST, remote],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        playing = False
        for _ in range(20):
            alive = ssh("ps -C steer_pipeline >/dev/null && echo RUN || echo STOP", timeout=5)
            if b"RUN" in alive.stdout:
                playing = True
                break
            time.sleep(0.15)
        if not playing:
            print("проигрыватель не запустился", flush=True)
            return 1
        beam_stream, ref_stream = open_streams()
        t0 = time.time()
        hit_score = 0.0
        hit = False
        heard = 0.0
        try:
            while time.time() - t0 < PLAY_SECONDS + 0.4:
                hit_score, heard = score_live(beam_stream.snapshot(), ref_stream.snapshot(), engine)
                if hit_score >= HIT and heard >= SKIP_SCORE_S:
                    stop_music()
                    hit = True
                    break
                if heard >= PLAY_SECONDS - 0.15:
                    stop_music()
                    break
                time.sleep(0.04)
        finally:
            beam_stream.close()
            ref_stream.close()
        elapsed = time.time() - t0
        if not hit:
            stop_music()
        if hit:
            time.sleep(0.25)
            degrees, kind = beam_direction()
            show_led(degrees)
            print(
                f"HIT  t={elapsed:.1f}s  score={hit_score:.3f}  {kind} {degrees:.0f}°",
                flush=True,
            )
            print("пауза 3 с", flush=True)
            paused = time.time()
            save_voice(index, out)
            left = 3.0 - (time.time() - paused)
            if left > 0:
                time.sleep(left)
            show_led(None)
        else:
            print(f"MISS  t={elapsed:.1f}s  score={hit_score:.3f}", flush=True)
            save_voice(index, out)
            time.sleep(0.4)
        results.append((index, title, sec, "HIT" if hit else "MISS", round(elapsed, 1), round(hit_score, 3)))
    hits = sum(1 for row in results if row[3] == "HIT")
    print(f"\nИТОГО {hits}/10", flush=True)
    for row in results:
        print(f"{row[0]:2d}  {row[3]:4s}  t={row[4]:4.1f}s  score={row[5]:.3f}  +{row[2]}s  {row[1]}", flush=True)
    (out / "results.txt").write_text(
        "\n".join(
            f"{i}\t{label}\t{t}\t{score}\t+{sec}s\t{title}"
            for i, title, sec, label, t, score in results
        )
        + f"\nTOTAL {hits}/10\n",
        encoding="utf-8",
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
