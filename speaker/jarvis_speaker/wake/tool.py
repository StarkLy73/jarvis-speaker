"""Проверка кодового слова без сервера.

  python -m jarvis_speaker --wake-test            живые оценки с микрофона (службу остановить)
  python -m jarvis_speaker --wake-file a.wav ...  прогнать записи и показать пики оценок

Нужно, чтобы подобрать порог и проверить свою модель до включения в колонку.
"""
import subprocess
import sys
import time
import wave

from jarvis_speaker import config
from jarvis_speaker.platform import devices
from jarvis_speaker.audio.levels import NoiseMeter, apply_gain

BAR = 40


def _detector(cfg):
    from . import load_detector
    wc = dict(cfg["wake"], manual_trigger=False, log_scores_above=0)
    return load_detector({"wake": wc}, config.state_dir(), fallback=False)


def _bar(score, thr):
    n = int(round(score * BAR))
    mark = int(round(thr * BAR))
    cells = ["█" if i < n else ("|" if i == mark else "·") for i in range(BAR)]
    return "".join(cells)


def run_live(cfg) -> int:
    """Печатать живые оценки с микрофона, пока поток не оборвётся или ввод не прервут."""
    try:
        det = _detector(cfg)
    except Exception as e:
        print(f"Детектор не загрузился: {e}")
        return 1
    mic, _ = devices.resolve(cfg["audio"])
    if not mic:
        print("Микрофон не найден (arecord -l)")
        return 1
    eng = det.engine
    rate, chunk = 16000, 1280
    cmd = ["arecord", "-q", "-D", mic, "-t", "raw", "-f", "S16_LE", "-r", str(rate), "-c", "1", "-"]
    print(f"Микрофон {mic}. Модели: {det.describe()}. Говорите; Ctrl+C - выход.")
    print("Строка печатается, когда оценка выше 0,05; | на шкале - порог.")
    print("Внизу уровень микрофона и фон: речь у колонки обычно на 15-30 дБ выше фона.\n")
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    np = det.np
    gain = 10 ** (float(cfg["audio"].get("gain_db", 0)) / 20)
    meter = NoiseMeter(frame_s=0.08)
    tty = sys.stdout.isatty()
    steps, t_sum, best = 0, 0.0, {}
    try:
        while True:
            raw = proc.stdout.read(chunk * 2)
            if len(raw) < chunk * 2:
                print("Поток микрофона оборвался (микрофон занят службой? jarvis-speaker stop)")
                return 1
            raw = apply_gain(raw, gain)
            meter.add(raw)
            if tty and steps % 3 == 0:
                fl = "—" if meter.floor_db is None else f"{meter.floor_db:4.0f}"
                lv = max(0, min(30, int((meter.level_db + 90) / 3)))
                sys.stdout.write(f"\r  уровень {meter.level_db:4.0f} дБ  фон {fl} дБ  "
                                 f"{'▮' * lv}{'·' * (30 - lv)}   ")
                sys.stdout.flush()
            t0 = time.perf_counter()
            scores = eng.process(np.frombuffer(raw, dtype=np.int16))
            t_sum += time.perf_counter() - t0
            steps += 1
            if steps <= 5:
                continue
            for n, sc in scores.items():
                best[n] = max(best.get(n, 0.0), sc)
                if sc >= 0.05:
                    thr = det.thresholds[n]
                    flag = "  <-- СРАБОТАЛО" if sc >= thr else ""
                    print(f"{chr(13) if tty else ''}{time.strftime('%H:%M:%S')} {n:18s} {sc:4.2f} "
                          f"{_bar(sc, thr)}{flag}" + " " * 10)
    except KeyboardInterrupt:
        pass
    finally:
        proc.kill()
        if steps:
            print(f"\nРасчёт: {1000 * t_sum / steps:.1f} мс на шаг 80 мс "
                  f"(загрузка одного ядра ~{100 * t_sum / steps / 0.08:.0f}%)")
            for n, b in best.items():
                print(f"Максимум «{n}» за сеанс: {b:.2f}")
    return 0


def load_wav(path, np):
    """Прочитать WAV 16 бит и вернуть моно int16 16 кГц."""
    with wave.open(path, "rb") as w:
        sr, ch, sw = w.getframerate(), w.getnchannels(), w.getsampwidth()
        data = w.readframes(w.getnframes())
    if sw != 2:
        raise ValueError(f"{path}: нужен WAV 16 бит (сейчас {8 * sw} бит)")
    x = np.frombuffer(data, dtype=np.int16).astype(np.float32)
    if ch > 1:
        x = x.reshape(-1, ch).mean(axis=1)
    if sr != 16000:
        n = int(len(x) * 16000 / sr)
        x = np.interp(np.linspace(0, len(x) - 1, n), np.arange(len(x)), x)
    return x.astype(np.int16)


def run_files(cfg, paths) -> int:
    """Прогнать записи через движок и напечатать пик оценки каждой модели."""
    try:
        det = _detector(cfg)
    except Exception as e:
        print(f"Детектор не загрузился: {e}")
        return 1
    np = det.np
    pad = np.zeros(16000, dtype=np.int16)
    print(f"Модели: {det.describe()}\n")
    hits = 0
    for p in paths:
        try:
            x = np.concatenate((pad, load_wav(p, np), pad))
        except (OSError, ValueError, wave.Error) as e:
            print(f"{p}: {e}")
            continue
        det.engine.reset()
        peaks = {n: (0.0, 0.0) for n in det.words}
        for i, k in enumerate(range(0, len(x) - 1279, 1280)):
            sc = det.engine.process(x[k:k + 1280])
            if i < 5:
                continue
            for n, v in sc.items():
                if v > peaks[n][0]:
                    peaks[n] = (v, (k + 1280) / 16000 - 1.0)
        parts = []
        fired = False
        for n, (v, t) in peaks.items():
            ok = v >= det.thresholds[n]
            fired |= ok
            parts.append(f"{n} {v:.2f}{' ДА' if ok else ''}" + (f" @{t:.2f}с" if v > 0.05 else ""))
        hits += fired
        print(f"{p}: " + "; ".join(parts))
    print(f"\nСработало на {hits} из {len(paths)}")
    return 0


def main(cfg, files=None) -> int:
    """Проверить порог по списку файлов или с живого микрофона."""
    if files:
        return run_files(cfg, files)
    if not sys.stdout.isatty():
        print("Подсказка: запускайте в терминале (jarvis-speaker wake-test)")
    return run_live(cfg)
