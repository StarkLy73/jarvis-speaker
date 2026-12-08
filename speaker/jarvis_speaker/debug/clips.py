"""Записи для отладки: последние секунды микрофона и фрагменты вокруг срабатываний.

  /var/lib/jarvis/clips/20261020-150301_fire_hey_jarvis_0.93.wav   сработало
  /var/lib/jarvis/clips/20261020-150455_near_hey_jarvis_0.41.wav   почти сработало
  /var/lib/jarvis/clips/20261020-150600_snap.wav                   «сохранить последние 10 с»

По ним видно, на что колонка просыпается ночью и что слышит, когда не просыпается.
Такие записи пригодятся и при обучении своей фразы (примеры и антипримеры).
"""
import collections
import logging
import threading
from pathlib import Path

from jarvis_speaker.audio.levels import stamp, write_wav

log = logging.getLogger("clips")

MODES = ("off", "detections", "all")


class ClipStore:
    """Держит последние кадры микрофона и пишет из них отладочные wav."""
    def __init__(self, directory: Path, mode="detections", keep=100,
                 ring_s=12.0, event_s=3.0, frame_s=0.04, on_saved=None):
        self.on_saved = on_saved
        self.dir = Path(directory)
        self.mode = mode if mode in MODES else "detections"
        self.keep = max(1, int(keep))
        self.event_frames = int(event_s / frame_s)
        self._ring = collections.deque(maxlen=int(ring_s / frame_s))
        self._lock = threading.Lock()

    # вызывается из потока микрофона на каждый кадр
    def add_frame(self, frame: bytes) -> None:
        """Кладёт кадр в кольцевой буфер."""
        self._ring.append(frame)

    def last(self, seconds: float) -> bytes:
        """Склеивает хвост буфера за указанное число секунд при кадре 40 мс."""
        n = int(seconds / 0.04)
        frames = list(self._ring)[-n:]
        return b"".join(frames)

    # события детектора: ("fire" | "near", {"word", "score", "threshold"})
    def on_event(self, kind: str, data: dict) -> None:
        """По режиму записи сохраняет клип срабатывания или почти-срабатывания."""
        if kind == "fire" and self.mode in ("detections", "all"):
            self.save(f"fire_{data['word']}_{data['score']:.2f}", self.event_frames * 0.04)
        elif kind == "near" and self.mode == "all":
            self.save(f"near_{data['word']}_{data['score']:.2f}", self.event_frames * 0.04)

    def save(self, label: str, seconds: float) -> str | None:
        """Пишет wav из буфера и удаляет старые файлы сверх лимита."""
        pcm = self.last(seconds)
        if not pcm:
            return None
        name = f"{stamp()}_{label}.wav"
        try:
            with self._lock:
                self.dir.mkdir(parents=True, exist_ok=True)
                path = self.dir / name
                i = 1
                while path.exists():
                    path = self.dir / f"{name[:-4]}-{i}.wav"
                    i += 1
                write_wav(path, pcm)
                self._trim()
            log.info("Запись сохранена: %s", path.name)
            if self.on_saved:
                self.on_saved(path.name)
            return path.name
        except OSError as e:
            log.warning("Не удалось сохранить запись: %s", e)
            return None

    def _trim(self):
        files = sorted(self.dir.glob("*.wav"))
        for f in files[:-self.keep]:
            try:
                f.unlink()
            except OSError:
                pass

    def list(self) -> list[dict]:
        """Возвращает имена и размеры wav в папке, сначала новые."""
        try:
            files = sorted(self.dir.glob("*.wav"), reverse=True)
        except OSError:
            return []
        return [{"name": f.name, "size": f.stat().st_size} for f in files]

    def path(self, name: str) -> Path | None:
        """Только файлы из папки записей (без ../)."""
        if "/" in name or "\\" in name or not name.endswith(".wav"):
            return None
        p = self.dir / name
        return p if p.is_file() else None
