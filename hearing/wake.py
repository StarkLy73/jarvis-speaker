"""Кодовое слово.

Боевой детектор — openWakeWord на onnxruntime: 16 кГц, шаг 80 мс.
Рядом отладочный детектор по громкости луча: им проверяют кольцо и слежение,
пока файлов модели ещё нет на плате. В обычном запуске он выключен.
"""
from __future__ import annotations

import logging
import os
import time
from pathlib import Path

import numpy as np

log = logging.getLogger("hearing.wake")

SR = 16000
STEP = 1280
# Слово 0,4–0,6 с. Кадр модели — 80 мс. Пять подряд — это 0,4 с над порогом:
# короткий всплеск гаснет раньше и словом не считается.
STREAK = 5
MEL_CONTEXT = 160 * 3
MEL_MAX = 10 * 97
FEAT_MAX = 120
WARMUP_STEPS = 5
MEL_HOP = 160
MEL_WIN = 76
EMB_STRIDE = 8


def model_window_samples(n_embeddings: int) -> int:
    """Сколько отсчётов 16 кГц нужно, чтобы набрать столько кадров признаков."""
    n = max(1, int(n_embeddings))
    return (MEL_WIN + (n - 1) * EMB_STRIDE) * MEL_HOP


def model_dirs(explicit: str | os.PathLike | None = None) -> list[Path]:
    """Собирает каталоги моделей: заданный путь, переменная окружения и обычные места."""
    dirs = []
    if explicit:
        dirs.append(Path(explicit))
    env = os.environ.get("HEARING_WAKE_DIR")
    if env:
        dirs.append(Path(env))
    here = Path(__file__).resolve().parent
    dirs.append(here / "models")
    dirs.append(Path("/etc/jarvis/wake"))
    dirs.append(Path("models"))
    return dirs


def _find(name: str, dirs: list[Path]) -> Path | None:
    for d in dirs:
        p = d / name
        if p.is_file():
            return p
    return None


def _find_phrase(ref: str, dirs: list[Path]) -> Path | None:
    p = Path(os.path.expanduser(ref))
    if p.suffix == ".onnx" and p.is_file():
        return p
    stem = p.stem if p.suffix == ".onnx" else ref
    for d in dirs:
        exact = d / f"{stem}.onnx"
        if exact.is_file():
            return exact
        cands = sorted(d.glob(f"{stem}_v*.onnx"))
        if cands:
            return cands[-1]
    return None


class OwwEngine:
    """Потоковые оценки. Тот же порядок, что у openWakeWord: мел → эмбеддинг → фраза."""

    def __init__(self, models: dict[str, Path], melspec: Path, embedding: Path):
        import onnxruntime as ort

        opts = ort.SessionOptions()
        opts.inter_op_num_threads = 1
        opts.intra_op_num_threads = 1
        opts.log_severity_level = 3
        prov = ["CPUExecutionProvider"]
        self._mel = ort.InferenceSession(str(melspec), sess_options=opts, providers=prov)
        self._emb = ort.InferenceSession(str(embedding), sess_options=opts, providers=prov)
        self._mel_in = self._mel.get_inputs()[0].name
        self._emb_in = self._emb.get_inputs()[0].name
        self.models = {}
        for name, path in models.items():
            session = ort.InferenceSession(str(path), sess_options=opts, providers=prov)
            inp = session.get_inputs()[0]
            n_in = inp.shape[1] if isinstance(inp.shape[1], int) else 16
            self.models[name] = (session, inp.name, n_in)
        rng = np.random.default_rng(0)
        noise = rng.integers(-1000, 1000, SR * 4).astype(np.int16)
        self._feat_init = self._embed_clip(noise)
        self.reset()

    def _melspec(self, pcm):
        x = pcm.astype(np.float32)[None, :]
        spec = np.squeeze(self._mel.run(None, {self._mel_in: x})[0])
        return spec / 10 + 2

    def _embed(self, windows):
        batch = np.asarray(windows, dtype=np.float32)[..., None]
        return self._emb.run(None, {self._emb_in: batch})[0].reshape(len(windows), -1)

    def _embed_clip(self, pcm):
        spec = self._melspec(pcm)
        wins = [spec[i:i + 76] for i in range(0, spec.shape[0], 8) if spec[i:i + 76].shape[0] == 76]
        if not wins:
            return np.zeros((1, 96), np.float32)
        return self._embed(wins)

    def reset(self):
        """Сбрасывает накопленный звук, спектр и признаки к начальному прогреву."""
        self._raw = np.zeros(0, dtype=np.int16)
        self._mel_buf = np.ones((76, 32), dtype=np.float32)
        self._feat = self._feat_init.copy()

    def process(self, chunk) -> dict[str, float]:
        """Дописывает кадр в модель и возвращает оценку каждой фразы."""
        self._raw = np.concatenate((self._raw, chunk))[-(STEP + MEL_CONTEXT):]
        self._mel_buf = np.vstack((self._mel_buf, self._melspec(self._raw)))[-MEL_MAX:]
        win = self._mel_buf[-76:]
        self._feat = np.vstack((self._feat, self._embed([win])))[-FEAT_MAX:]
        scores = {}
        for name, (session, inp, n_in) in self.models.items():
            x = self._feat[-n_in:][None, :, :].astype(np.float32)
            scores[name] = float(np.asarray(session.run(None, {inp: x})[0]).reshape(-1)[0])
        return scores

    def score_clip(self, pcm) -> dict:
        """Считает оценки по целому куску и возвращает поток в прежнее состояние."""
        saved = (self._raw.copy(), self._mel_buf.copy(), self._feat.copy())
        try:
            self.reset()
            pcm = np.asarray(pcm, dtype=np.int16).reshape(-1)
            last = {name: 0.0 for name in self.models}
            i = 0
            while i + STEP <= len(pcm):
                last = self.process(pcm[i:i + STEP])
                i += STEP
            return last
        finally:
            self._raw, self._mel_buf, self._feat = saved


class WakeWord:
    """Кадры int16 16 кГц. Срабатывание — несколько шагов подряд выше порога."""

    def __init__(self, model_dir=None, names=None, threshold: float = 0.5, patience: int = 1):
        dirs = model_dirs(model_dir)
        names = list(names or ["jarvis"])
        mel = _find("melspectrogram.onnx", dirs)
        emb = _find("embedding_model.onnx", dirs)
        paths = {}
        for ref in names:
            found = _find_phrase(ref, dirs)
            if found is not None:
                stem = found.stem
                cut = stem.rfind("_v")
                if cut > 0 and stem[cut + 2:cut + 3].isdigit():
                    stem = stem[:cut]
                paths[stem] = found
        self.ready = bool(paths) and mel is not None and emb is not None
        self.engine = None
        if self.ready:
            try:
                self.engine = OwwEngine(paths, mel, emb)
            except ImportError:
                self.ready = False
                log.exception("onnxruntime не установлен, кодовое слово выключено")
        self.words = list(paths)
        self.thresholds = {n: float(threshold) for n in paths}
        self.patience = max(STREAK, int(patience))
        self.word = self.words[0] if self.words else ""
        self.score = 0.0
        self.hit_scores = ()
        self._buf = np.zeros(0, np.int16)
        self._open = {n: [] for n in paths}
        self._steps = 0
        self._block = 0
        self._floor = None
        self.live = 0.0
        self.live_at = 0.0
        self.streak = 0
        self.hit_t0 = 0.0
        self.hit_at = 0.0
        self._open_at = {n: 0.0 for n in paths}
        if self.ready:
            log.info("Кодовое слово: %s, кадров подряд %d", ", ".join(self.words), self.patience)
        elif paths and mel is not None and emb is not None:
            log.info("Файлы кодового слова есть, расчёт не запущен")
        else:
            log.info("Моделей кодового слова нет (искал в %s)", ", ".join(str(d) for d in dirs))

    def model_window_samples(self) -> int:
        """Длина окна в отсчётах по самой длинной загруженной модели."""
        n = 16
        if self.engine is not None:
            n = max(int(item[2]) for item in self.engine.models.values())
        return model_window_samples(n)

    def threshold(self, name: str | None = None) -> float:
        """Порог названного слова, а если его нет в списке — 0,5."""
        name = name or self.word
        return float(self.thresholds.get(name, 0.5))

    def reset(self):
        """Очищает буфер, серию кадров и состояние модели."""
        self._buf = np.zeros(0, np.int16)
        self._steps = 0
        self.streak = 0
        for n in self._open:
            self._open[n] = []
        for n in self._open_at:
            self._open_at[n] = 0.0
        if self.engine is not None:
            self.engine.reset()

    def feed(self, pcm: np.ndarray, floor: float | None = None) -> bool:
        """floor — порог слабого слова во время музыки. Без него остаётся обычный порог."""
        if not self.ready:
            return False
        self._floor = None if floor is None else float(floor)
        pcm = np.asarray(pcm, np.int16).reshape(-1)
        self._buf = np.concatenate((self._buf, pcm))
        fired = False
        while self._buf.shape[0] >= STEP:
            chunk, self._buf = self._buf[:STEP], self._buf[STEP:]
            if self._block > 0:
                self._block -= 1
                scores = self.engine.process(chunk)
                if scores:
                    self.live = float(max(scores.values()))
                    self.live_at = time.monotonic()
                continue
            if self._step(chunk):
                fired = True
                weak = self._floor is not None and self.score < self.threshold(self.word)
                self._block = 25 if weak else 19   # слабое: 2 с, обычное: 1,5 с
        return fired

    def peak_score(self, pcm: np.ndarray) -> float:
        """Лучшая оценка по целому куску, не только по последнему шагу."""
        if self.engine is None:
            return self.score_pcm(pcm)
        name = self.word if self.word in self.engine.models else ""
        saved = (self.engine._raw.copy(), self.engine._mel_buf.copy(), self.engine._feat.copy())
        try:
            self.engine.reset()
            pcm = np.asarray(pcm, np.int16).reshape(-1)
            best = 0.0
            i = 0
            while i + STEP <= len(pcm):
                scores = self.engine.process(pcm[i:i + STEP])
                if name:
                    sc = float(scores.get(name, 0.0))
                elif scores:
                    sc = float(max(scores.values()))
                else:
                    sc = 0.0
                if sc > best:
                    best = sc
                i += STEP
            return best
        finally:
            self.engine._raw, self.engine._mel_buf, self.engine._feat = saved

    def _step(self, chunk) -> bool:
        scores = self.engine.process(chunk)
        self._steps += 1
        now = time.monotonic()
        if scores:
            self.live = float(max(scores.values()))
            self.live_at = now
        if self._steps <= WARMUP_STEPS:
            return False
        best = None
        for name, sc in scores.items():
            thr = self._floor if self._floor is not None else self.threshold(name)
            if sc >= thr:
                if not self._open[name]:
                    self._open_at[name] = now
                self._open[name].append(float(sc))
                if len(self._open[name]) >= self.patience and (best is None or sc > best[1]):
                    best = (name, sc)
            else:
                self._open[name] = []
                self._open_at[name] = 0.0
        self.streak = max((len(v) for v in self._open.values()), default=0)
        if best is None:
            return False
        self.word, self.score = best[0], float(best[1])
        self.hit_t0 = float(self._open_at.get(self.word) or now)
        self.hit_at = now
        self.hit_scores = tuple(self._open[self.word][-self.patience:])
        self._open[self.word] = []
        self._open_at[self.word] = 0.0
        self.streak = 0
        weak = self._floor is not None and self.score < self.threshold(self.word)
        kind = "Слабое слово" if weak else "Кодовое слово"
        shown = ", ".join(f"{s:.2f}" for s in self.hit_scores) or f"{self.score:.2f}"
        log.info("%s «%s»: %d кадра подряд (%s)", kind, self.word, len(self.hit_scores) or 1, shown)
        return True

    def score_pcm(self, pcm: np.ndarray) -> float:
        """Оценка текущего слова по целому куску; ноль, если модель не запущена."""
        if self.engine is None:
            return 0.0
        scores = self.engine.score_clip(pcm)
        if not scores:
            return 0.0
        name = self.word if self.word in scores else max(scores, key=scores.get)
        return float(scores.get(name, 0.0))


class LoudWake:
    """Отладка без модели: луч громче порога доли секунды считается кодовым словом."""

    def __init__(self, rms: float = 0.02, hold_s: float = 0.28, rate: int = SR):
        self.rms = float(rms)
        self.rate = int(rate)
        self.need = int(self.rate * hold_s)
        self.run = 0
        self.cool = 0
        self.word = "debug"
        self.score = 1.0
        self.ready = True
        self.words = ["debug"]

    def model_window_samples(self) -> int:
        """Окно в 0,6 с на частоте этого детектора."""
        return int(0.6 * self.rate)

    def threshold(self, name: str | None = None) -> float:
        """Всегда возвращает 0,5."""
        return 0.5

    def reset(self):
        """Обнуляет счётчик громких отсчётов."""
        self.run = 0

    def feed(self, pcm: np.ndarray, floor: float | None = None) -> bool:
        """Срабатывает, когда луч держит заданную громкость достаточно долго, и затем секунду молчит."""
        x = np.asarray(pcm).reshape(-1)
        if np.issubdtype(x.dtype, np.integer):
            x = x.astype(np.float32) / 32768.0
        else:
            x = x.astype(np.float32)
            if len(x) and float(np.max(np.abs(x))) > 2.0:
                x = x / 32768.0
        n = len(x)
        if self.cool > 0:
            self.cool = max(0, self.cool - n)
            return False
        power = float(np.dot(x, x)) / max(1, n)
        if power ** 0.5 >= self.rms:
            self.run += n
        else:
            self.run = 0
        if self.run >= self.need:
            now = time.monotonic()
            self.run = 0
            self.cool = self.rate
            self.score = 1.0
            self.live = 1.0
            self.live_at = now
            self.hit_t0 = now - self.need / self.rate
            self.hit_at = now
            log.info("Отладочное кодовое слово по громкости луча")
            return True
        return False

    def peak_score(self, pcm: np.ndarray) -> float:
        """Оценка всего куска тем же правилом, что и у одного прохода."""
        return self.score_pcm(pcm)

    def score_pcm(self, pcm: np.ndarray) -> float:
        """Единица, если кусок длиннее десятой секунды и громкость не ниже 0,45 порога, иначе ноль."""
        x = np.asarray(pcm, np.float32).reshape(-1)
        if np.max(np.abs(x)) > 2.0:
            x = x / 32768.0
        n = len(x)
        if n < self.rate // 10:
            return 0.0
        power = float(np.dot(x, x)) / n
        return 1.0 if power ** 0.5 >= self.rms * 0.45 else 0.0
