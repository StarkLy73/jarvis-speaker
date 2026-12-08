"""Кодовое слово на моделях openWakeWord (https://github.com/dscripka/openWakeWord).

Свой лёгкий исполнитель вместо pip-пакета openwakeword: тот тянет tflite-runtime
(нет колёс под Python 3.13 на ARM), scipy и scikit-learn. Здесь только numpy и
onnxruntime, а конвейер повторяет оригинальный потоковый режим один в один:

  звук 16 кГц ─► melspectrogram.onnx ─► окна 76×32 с шагом 8 ─► embedding_model.onnx
             ─► последние N эмбеддингов (обычно 16 = 1,28 с) ─► модель фразы ─► оценка 0..1

Шаг расчёта 80 мс (1280 отсчётов): кадры по 40 мс копятся по два. Модели фраз —
любые ONNX-модели openWakeWord: готовые (hey_jarvis) и обученные самостоятельно
(блокнот automatic_model_training из репозитория openWakeWord даёт .onnx).
"""
import logging
import os
import time
from pathlib import Path

from .base import WakeWordDetector

log = logging.getLogger("wake.oww")

SR = 16000
STEP = 1280                 # 80 мс: один расчёт
MEL_CONTEXT = 160 * 3       # оригинал берёт ещё 3 кадра по 10 мс слева
MEL_MAX = 10 * 97           # ~10 с мел-спектрограммы
FEAT_MAX = 120              # ~10 с эмбеддингов
WARMUP_STEPS = 5            # после сброса первые 5 оценок считаются нулём (как в оригинале)
# звук до срабатывания для классификатора интонации: столько покрывает окно 16 эмбеддингов
# (+ края мел-фильтра), как в стенде обучения (CONTEXT_SAMPLES)
STYLE_TAIL = 33120
MEL_HOP = 160
MEL_WIN = 76
EMB_STRIDE = 8


def model_window_samples(n_embeddings: int) -> int:
    """Сколько отсчётов 16 кГц реально видит текущая модель, без файла 2,07 с.

    Окно эмбеддинга — 76 мел-кадров, новый эмбеддинг каждые 8 кадров.
    Срабатывание стоит в конце этого окна, а не в центре фиксированного клипа.
    """
    n = max(1, int(n_embeddings))
    return (MEL_WIN + (n - 1) * EMB_STRIDE) * MEL_HOP

PKG_MODELS = Path(__file__).resolve().parent.parent.parent / "models"
MELSPEC = "melspectrogram.onnx"
EMBEDDING = "embedding_model.onnx"


# ======================================================================
#   Поиск файлов моделей
# ======================================================================

def model_dirs(cfg_wake: dict, state_dir=None) -> list[Path]:
    """Где искать модели: явный model_dir, /etc/jarvis/wake, <состояние>/wake, пакет."""
    dirs = []
    if cfg_wake.get("model_dir"):
        dirs.append(Path(cfg_wake["model_dir"]))
    dirs.append(Path("/etc/jarvis/wake"))
    if state_dir:
        dirs.append(Path(state_dir) / "wake")
    dirs.append(PKG_MODELS)
    return dirs


def find_model(ref: str, dirs: list[Path]) -> Path:
    """'hey_jarvis' -> .../hey_jarvis_v0.1.onnx; путь к файлу возвращается как есть."""
    p = Path(os.path.expanduser(ref))
    if p.suffix and (p.is_absolute() or os.sep in ref):
        if p.is_file():
            return p
        raise FileNotFoundError(f"нет файла модели {p}")
    if p.suffix == ".tflite":
        raise ValueError(f"{ref}: нужна ONNX-модель (.onnx), tflite не поддерживается")
    stem = p.stem if p.suffix == ".onnx" else ref
    for d in dirs:
        exact = d / f"{stem}.onnx"
        if exact.is_file():
            return exact
        cands = sorted(d.glob(f"{stem}_v*.onnx"))   # hey_jarvis -> hey_jarvis_v0.1.onnx
        if cands:
            return cands[-1]
    raise FileNotFoundError(
        f"модель «{ref}» не найдена (искал {stem}.onnx в: {', '.join(str(d) for d in dirs)})")


def find_feature_model(name: str, dirs: list[Path]) -> Path:
    """Найти файл признаков name в переданных каталогах моделей."""
    for d in dirs:
        if (d / name).is_file():
            return d / name
    raise FileNotFoundError(f"нет {name} (искал в: {', '.join(str(d) for d in dirs)})")


def word_name(path: Path) -> str:
    """hey_jarvis_v0.1.onnx -> hey_jarvis"""
    stem = path.stem
    i = stem.rfind("_v")
    if i > 0 and stem[i + 2:i + 3].isdigit():
        stem = stem[:i]
    return stem


# ======================================================================
#   Движок: только расчёт оценок, без логики срабатывания
# ======================================================================

class OwwEngine:
    """Потоковый расчёт оценок для нескольких моделей фраз на общих признаках."""

    def __init__(self, models: dict[str, Path], melspec: Path, embedding: Path,
                 threads: int = 1):
        import numpy as np
        import onnxruntime as ort
        self.np = np
        opts = ort.SessionOptions()
        opts.inter_op_num_threads = threads
        opts.intra_op_num_threads = threads
        opts.log_severity_level = 3
        prov = ["CPUExecutionProvider"]
        self._mel = ort.InferenceSession(str(melspec), sess_options=opts, providers=prov)
        self._emb = ort.InferenceSession(str(embedding), sess_options=opts, providers=prov)
        self._mel_in = self._mel.get_inputs()[0].name
        self._emb_in = self._emb.get_inputs()[0].name

        self.models = {}            # имя -> (сессия, имя входа, число эмбеддингов на входе)
        for name, path in models.items():
            s = ort.InferenceSession(str(path), sess_options=opts, providers=prov)
            inp = s.get_inputs()[0]
            n_in = inp.shape[1] if isinstance(inp.shape[1], int) else 16
            outs = s.get_outputs()[0].shape
            if len(outs) > 1 and isinstance(outs[1], int) and outs[1] != 1:
                raise ValueError(f"{path.name}: модель с {outs[1]} классами не поддерживается, "
                                 "нужна модель одной фразы")
            self.models[name] = (s, inp.name, n_in)

        # Начальный буфер эмбеддингов: как в оригинале, от 4 с случайного шума.
        # Считается один раз; сброс просто копирует его.
        rng = np.random.default_rng(0)
        noise = rng.integers(-1000, 1000, SR * 4).astype(np.int16)
        self._feat_init = self._embed_clip(noise)
        self.reset()

    # --- признаки ---
    def _melspec(self, pcm):
        np = self.np
        x = pcm.astype(np.float32)[None, :]
        spec = np.squeeze(self._mel.run(None, {self._mel_in: x})[0])
        return spec / 10 + 2          # та же поправка, что в openWakeWord

    def _embed(self, windows):
        np = self.np
        batch = np.asarray(windows, dtype=np.float32)[..., None]
        return self._emb.run(None, {self._emb_in: batch})[0].reshape(len(windows), -1)

    def _embed_clip(self, pcm):
        spec = self._melspec(pcm)
        wins = [spec[i:i + 76] for i in range(0, spec.shape[0], 8) if spec[i:i + 76].shape[0] == 76]
        return self._embed(wins)

    def reset(self):
        """Очистить сырой звук и мел и вернуть начальный буфер эмбеддингов."""
        np = self.np
        self._raw = np.zeros(0, dtype=np.int16)
        self._mel_buf = np.ones((76, 32), dtype=np.float32)
        self._feat = self._feat_init.copy()

    def last_window(self, n: int = 16):
        """Последние n эмбеддингов — то, что видела модель фразы на этом шаге."""
        return self._feat[-n:].astype(self.np.float32)

    def process(self, chunk) -> dict[str, float]:
        """Ровно 1280 отсчётов int16 -> {модель: оценка}."""
        np = self.np
        self._raw = np.concatenate((self._raw, chunk))[-(STEP + MEL_CONTEXT):]
        self._mel_buf = np.vstack((self._mel_buf, self._melspec(self._raw)))[-MEL_MAX:]
        win = self._mel_buf[-76:]
        self._feat = np.vstack((self._feat, self._embed([win])))[-FEAT_MAX:]
        scores = {}
        for name, (s, inp, n_in) in self.models.items():
            x = self._feat[-n_in:][None, :, :].astype(np.float32)
            scores[name] = float(np.asarray(s.run(None, {inp: x})[0]).reshape(-1)[0])
        return scores

    def score_clip(self, pcm) -> dict:
        """Оценка конца фрагмента. Потоковое состояние после этого возвращается."""
        np = self.np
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


# ======================================================================
#   Детектор для колонки
# ======================================================================

class OpenWakeWordDetector(WakeWordDetector):
    """Кадры по 40 мс -> срабатывание по порогу, с «терпением» и паузой после срабатывания.

    reset() можно вызывать из любого потока: сброс выполнится в потоке микрофона
    перед следующим кадром, поэтому движок не трогают два потока сразу.
    Ручные триггеры заглушки (`jarvis-speaker wake`, SIGUSR1) продолжают работать.
    """

    def __init__(self, cfg_wake: dict, state_dir=None):
        import numpy as np
        self.np = np
        dirs = model_dirs(cfg_wake, state_dir)
        refs = cfg_wake.get("models") or ["hey_jarvis"]
        if isinstance(refs, str):
            refs = [refs]
        paths = {}
        for ref in refs:
            p = find_model(ref, dirs)
            paths[word_name(p)] = p
        self.engine = OwwEngine(paths, find_feature_model(MELSPEC, dirs),
                                find_feature_model(EMBEDDING, dirs),
                                threads=int(cfg_wake.get("threads", 1)))
        base_thr = float(cfg_wake.get("threshold", 0.5))
        per = cfg_wake.get("thresholds", {}) or {}
        self.thresholds = {n: float(per.get(n, base_thr)) for n in paths}
        self.patience = max(1, int(cfg_wake.get("patience", 1)))
        # строгость поверх модели (колонка 0.11.0): порог не ниже min_threshold и не меньше
        # min_patience шагов подряд — даже если набор со стенда прислал порог 0,5.
        # Задаётся сервером (config_update listen) или [wake] в speaker.toml
        self.min_threshold = float(cfg_wake.get("min_threshold", 0.0) or 0.0)
        self.min_patience = max(1, int(cfg_wake.get("min_patience", 1) or 1))
        self.penalty_fn = None              # -> прибавка к порогу после ложных (задаёт приложение)
        self.cooldown_s = float(cfg_wake.get("cooldown_s", 1.5))
        self.log_min = float(cfg_wake.get("log_scores_above", 0.3))
        self.words = list(paths)
        self.name = "openwakeword"
        self.word = self.words[0]           # что сработало последним (для turn_start)
        self._paths = paths
        # интонация: модель -> интонация (набор «модель на интонацию») или классификатор
        # (набор «одна модель + классификатор»); оба приходят со стенда сервера
        self.style_of = {k: str(v) for k, v in (cfg_wake.get("styles") or {}).items()}
        self.style_models = {}
        for word, fname in (cfg_wake.get("style_models") or {}).items():
            try:
                from .style import StyleModel
                self.style_models[word] = StyleModel(find_feature_model(fname, dirs))
            except Exception as e:
                log.warning("Классификатор интонации для «%s» не загрузился: %s", word, e)
        self.style = None                   # интонация последнего срабатывания
        self.style_p = {}
        self._tail = np.zeros(0, dtype=np.int16)
        self.fire_tail = None                # звук последнего срабатывания (для сервера)

        self._buf = np.zeros(0, dtype=np.int16)
        self._streak = {n: 0 for n in paths}
        self._short_peak = {}               # пик оценки текущей серии над порогом
        self._steps = 0
        self._block_until = 0.0
        self._reset_req = False
        self._dirty = False
        self._peak = None                   # (оценка, модель) текущего «всплеска» для лога
        self._t_sum = 0.0
        self._t_n = 0

        # Порог с поправкой на фон: в шуме выше (меньше ложных), в тишине можно ниже.
        ad = cfg_wake.get("adaptive", {}) or {}
        self.adaptive = bool(ad.get("enabled", False))
        self.ad_quiet_db = float(ad.get("quiet_db", -60))
        self.ad_loud_db = float(ad.get("loud_db", -35))
        self.ad_quiet_delta = float(ad.get("quiet_delta", 0.0))
        self.ad_loud_delta = float(ad.get("loud_delta", 0.2))
        if self.ad_loud_db <= self.ad_quiet_db:
            self.ad_loud_db = self.ad_quiet_db + 1
        self.noise_fn = None                # -> фон в дБ или None (задаёт приложение)
        self.delta = 0.0
        self._logged_delta = 0.0
        self._listeners = []

        self._manual = None
        if cfg_wake.get("manual_trigger", True):
            from .stub import StubDetector
            self._manual = StubDetector(state_dir, quiet=True)

        log.info("openWakeWord: %s", ", ".join(
            f"{n} (порог {self.thresholds[n]:.2f}, {p.name})" for n, p in paths.items()))
        if self.style_of or self.style_models:
            log.info("Интонации: %s", ", ".join(
                [f"{w}={st}" for w, st in self.style_of.items()] +
                [f"{w}: классификатор {', '.join(m.classes)}" for w, m in self.style_models.items()]))
        if self.adaptive:
            log.info("Порог подстраивается под шум: фон %.0f дБ -> %+.2f, %.0f дБ -> %+.2f",
                     self.ad_quiet_db, self.ad_quiet_delta, self.ad_loud_db, self.ad_loud_delta)

    # --- порог и подписчики ---
    def add_listener(self, fn) -> None:
        """Добавить подписчика событий детектора."""
        self._listeners.append(fn)

    def _emit(self, kind, data):
        for fn in self._listeners:
            try:
                fn(kind, data)
            except Exception:
                log.exception("ошибка у подписчика детектора")

    def _update_delta(self):
        floor = self.noise_fn() if (self.adaptive and self.noise_fn) else None
        if floor is None:
            self.delta = 0.0 if not self.adaptive else self.delta
            return
        t = (floor - self.ad_quiet_db) / (self.ad_loud_db - self.ad_quiet_db)
        t = min(1.0, max(0.0, t))
        self.delta = self.ad_quiet_delta + t * (self.ad_loud_delta - self.ad_quiet_delta)
        if abs(self.delta - self._logged_delta) >= 0.05:
            self._logged_delta = self.delta
            log.info("Фон %.0f дБ: порог %s", floor, self.describe())

    def set_strict(self, min_threshold=None, min_patience=None):
        """Строгость с сервера: порог не ниже, шагов подряд не меньше."""
        if min_threshold is not None:
            self.min_threshold = min(0.95, max(0.0, float(min_threshold)))
        if min_patience is not None:
            self.min_patience = max(1, min(6, int(min_patience)))

    def penalty(self) -> float:
        """Прибавка к порогу от штрафной функции; без неё или при ошибке — 0."""
        try:
            return float(self.penalty_fn()) if self.penalty_fn else 0.0
        except Exception:
            return 0.0

    def threshold(self, name) -> float:
        """Порог модели: не ниже минимума, плюс поправка фона и штраф, в пределах 0,05..0,99."""
        base = max(self.thresholds[name], self.min_threshold)
        return min(0.99, max(0.05, base + self.delta + self.penalty()))

    def need_steps(self) -> int:
        """Сколько шагов подряд оценка должна держать порог."""
        return max(self.patience, self.min_patience)

    def model_window_samples(self) -> int:
        """Сколько отсчётов 16 кГц видит модель с самым длинным окном эмбеддингов."""
        n = 16
        try:
            n = max(int(item[2]) for item in self.engine.models.values())
        except Exception:
            n = 16
        return model_window_samples(n)

    def score_pcm(self, pcm) -> float:
        """Оценка конца фрагмента для последнего слова или для самой высокой модели."""
        scores = self.engine.score_clip(pcm)
        if not scores:
            return 0.0
        name = self.word if self.word in scores else max(scores, key=scores.get)
        return float(scores.get(name, 0.0))

    # --- интерфейс WakeWordDetector ---
    def pending(self) -> bool:
        """Ручной триггер заглушки ещё не снят."""
        return bool(self._manual and self._manual.pending())

    def reset(self) -> None:
        """Попросить сброс перед следующим кадром и снять ручной триггер."""
        self._reset_req = True
        if self._manual:
            self._manual.reset()

    def close(self) -> None:
        """Дописать в журнал среднее время шага, если шаги уже были."""
        self._log_timing(force=True)

    def feed(self, frame: bytes) -> bool:
        """Принять кадр и вернуть True, если сработало слово или ручной триггер."""
        if self._reset_req:
            self._do_reset()
        if self._manual and self._manual.feed(frame):
            self.word = "manual"
            self._do_reset()
            return True
        np = self.np
        self._buf = np.concatenate((self._buf, np.frombuffer(frame, dtype=np.int16)))
        fired = False
        while self._buf.shape[0] >= STEP:
            chunk, self._buf = self._buf[:STEP], self._buf[STEP:]
            if self._step(chunk):
                fired = True
        if fired:
            # звук срабатывания (~2 с до него) — до сброса: сброс очищает _tail,
            # а колонка отправляет этот звук серверу для дообучения (app._send_wake_clip)
            self.fire_tail = self._tail.copy()
            self._do_reset()
        return fired

    # --- внутреннее ---
    def _do_reset(self):
        self._reset_req = False
        self._buf = self.np.zeros(0, dtype=self.np.int16)
        self._tail = self.np.zeros(0, dtype=self.np.int16)
        for n in self._streak:
            self._streak[n] = 0
        if self._dirty:                     # не тратим время на сброс уже чистого состояния
            self.engine.reset()
            self._steps = 0
            self._dirty = False
        self._flush_peak()

    def _step(self, chunk) -> bool:
        t0 = time.perf_counter()
        scores = self.engine.process(chunk)
        self._tail = self.np.concatenate((self._tail, chunk))[-STYLE_TAIL:]
        self._t_sum += time.perf_counter() - t0
        self._t_n += 1
        self._log_timing()
        self._dirty = True
        self._steps += 1
        if self._steps <= WARMUP_STEPS:
            return False
        self._update_delta()
        thr = {n: self.threshold(n) for n in scores}
        if self._listeners:
            self._emit("scores", {"scores": scores, "thresholds": thr})
        now = time.monotonic()
        best = None
        for n, sc in scores.items():
            self._track_peak(n, sc)
            if sc >= thr[n]:
                self._streak[n] += 1
                if self._streak[n] >= self.need_steps() and now >= self._block_until:
                    if best is None or sc > best[1]:
                        best = (n, sc)
            else:
                if 0 < self._streak[n] < self.need_steps():
                    # был выше порога, но меньше шагов подряд, чем нужно: в журнал и на панель
                    log.info("Кодовое слово «%s» не дотянуло: %d шаг(а) над порогом %.2f из %d",
                             n, self._streak[n], thr[n], self.need_steps())
                    self._emit("short", {"word": n, "steps": self._streak[n],
                                         "need": self.need_steps(), "threshold": thr[n],
                                         "score": float(self._short_peak.get(n, sc))})
                self._streak[n] = 0
                self._short_peak.pop(n, None)
            if self._streak[n]:
                self._short_peak[n] = max(self._short_peak.get(n, 0.0), sc)
        if best:
            self.word, self.score = best[0], float(best[1])
            self._block_until = now + self.cooldown_s
            self._flush_peak()
            self._classify_style(best[0])
            log.info("Кодовое слово «%s»: оценка %.2f (порог %.2f)%s",
                     best[0], best[1], thr[best[0]],
                     f", интонация «{self.style}»" if self.style else "")
            self._emit("fire", {"word": best[0], "score": best[1], "threshold": thr[best[0]],
                                "style": self.style, "steps": self._streak[best[0]]})
            self._short_peak.clear()
            return True
        return False

    def _classify_style(self, word):
        """Интонация срабатывания: по имени модели или классификатором по окну и звуку."""
        self.style, self.style_p = self.style_of.get(word), {}
        sm = self.style_models.get(word)
        if sm is None or self.style:
            return
        try:
            t0 = time.perf_counter()
            window = self.engine.last_window(16)
            self.style, self.style_p = sm.classify(window, self._tail)
            log.debug("Интонация за %.1f мс: %s %s", 1000 * (time.perf_counter() - t0),
                      self.style, self.style_p)
        except Exception as e:
            log.warning("Классификатор интонации: %s", e)
            self.style, self.style_p = None, {}

    def _track_peak(self, name, score):
        """Пишем в журнал пик каждого всплеска выше log_scores_above, но ниже порога:
        по этим строкам видно, насколько фраза не дотянула, и подбирается порог."""
        if self.log_min <= 0:
            return
        if score >= self.log_min:
            if self._peak is None or score > self._peak[0]:
                self._peak = (score, name)
        elif self._peak and self._peak[1] == name:
            self._flush_peak()

    def _flush_peak(self):
        if self._peak:
            sc, n = self._peak
            self._peak = None
            t = self.threshold(n)
            if sc < t:
                log.info("Почти кодовое слово «%s»: оценка %.2f (порог %.2f)", n, sc, t)
                self._emit("near", {"word": n, "score": sc, "threshold": t})

    def _log_timing(self, force=False):
        if self._t_n and (force or self._t_n >= 750):       # раз в минуту
            log.debug("openWakeWord: %.1f мс на шаг 80 мс (%d шагов)",
                      1000 * self._t_sum / self._t_n, self._t_n)
            self._t_sum, self._t_n = 0.0, 0

    def describe(self) -> str:
        """Текущие пороги моделей одной строкой."""
        return ", ".join(f"{n}={self.threshold(n):.2f}" for n in self.words)
