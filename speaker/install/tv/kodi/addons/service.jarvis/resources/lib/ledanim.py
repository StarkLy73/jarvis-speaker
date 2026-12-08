"""Анимации кольца светодиодов без железа: кадр — список n цветов (r, g, b).

Одна и та же анимация у настоящего кольца APA102 (leds.Ring) и у «виртуальных
светодиодов» ассистента на экране телевизора (дополнение Kodi service.jarvis,
копия этого файла в resources/lib/ledanim.py — тест сверяет, что они одинаковые).
Зависит только от math и time: работает и в Python внутри Kodi.
"""
import math
import threading
import time

WHITE = (255, 255, 255)
CYAN = (0, 190, 255)
AMBER = (255, 110, 0)
GREEN = (0, 255, 110)
RED = (255, 0, 0)
BLUE = (0, 90, 255)
VIOLET = (150, 60, 255)

# Длительность перехода (сек) в зависимости от целевого состояния
DEFAULT_FADE = {
    "boot": 0.45, "no_network": 0.45, "searching_server": 0.55,
    "pending_approval": 0.55, "ready": 0.55, "off": 0.55,
    "wake": 0.4, "listen": 0.6, "think": 0.55, "speak": 0.55,
    "error": 0.4, "muted": 0.45, "training": 0.6, "dance": 0.45,
    "scout": 0.25,
}


def scale(color, k):
    """Умножает каналы цвета на коэффициент от 0 до 1."""
    k = max(0.0, min(1.0, k))
    return (int(color[0] * k), int(color[1] * k), int(color[2] * k))


def mix(c1, c2, k):
    """Смешивает два цвета: при k 0 остаётся первый, при k 1 берётся второй."""
    k = max(0.0, min(1.0, k))
    return tuple(int(a + (b - a) * k) for a, b in zip(c1, c2))


def hsv(h, s, v):
    """Цвет 0..1 -> (r, g, b) 0..255. h — доля круга, 0 красный, 1/3 зелёный."""
    h = h % 1.0
    i = int(h * 6.0)
    f = h * 6.0 - i
    p = v * (1.0 - s)
    q = v * (1.0 - s * f)
    t = v * (1.0 - s * (1.0 - f))
    r, g, b = ((v, t, p), (q, v, p), (p, v, t), (p, q, v), (t, p, v), (v, p, q))[i % 6]
    return (int(r * 255), int(g * 255), int(b * 255))


def smoothstep(x):
    """Сглаживает долю от 0 до 1 полиномом x²(3−2x)."""
    x = max(0.0, min(1.0, x))
    return x * x * (3 - 2 * x)


def smootherstep(x):
    """Мягче smoothstep: дольше стоит у краёв, без рывка в середине."""
    x = max(0.0, min(1.0, x))
    return x * x * x * (x * (x * 6.0 - 15.0) + 10.0)


class RingAnim:
    """Состояние кольца с плавными переходами. frame() — текущий кадр."""

    def __init__(self, count=12, idle="off"):
        self.n = count
        self.idle = idle                  # "off" | "heartbeat"
        self.level = 0.0                  # громкость голоса или музыки 0..1 (необязательно)
        self.scout = 0.0                  # оценка слабого слова 0..1, яркость «scout»
        self.level_fn = None              # () -> float, опрос перед кадром «dance»
        self._flash_at = 0.0
        self._flash_decay = 0.38
        self._flash_color = WHITE
        self._vol_target = None
        self._vol_shown = 0.0
        self._vol_at = 0.0               # время прошлого кадра шкалы
        self._vol_t0 = 0.0
        self._vol_until = 0.0            # до этого момента шкала держится
        self._vol_cover = 0.0            # насколько шкала закрыла прежнюю картинку, 0..1
        self._lock = threading.RLock()
        self._last = [(0, 0, 0)] * self.n
        self.state = "boot"
        # Фаза бегущей точки — от time.monotonic(), как в bootanim.py:
        # после передачи кольца точка продолжает бежать с того же места.
        self._t0 = time.time() - (time.monotonic() % (self.n / 3.0))
        self._from_state = None
        self._from_t0 = 0.0
        self._from_frame = None
        self._fade_start = 0.0
        self._fade_dur = 0.0

    def set_state(self, state, fade=None):
        """Начинает плавный переход кольца в указанное состояние."""
        if fade is None:
            fade = DEFAULT_FADE.get(state, 0.5)
        with self._lock:
            now = time.time()
            in_fade = (self._fade_dur > 0 and
                       now - self._fade_start < self._fade_dur)
            if state == self.state and not in_fade:
                return
            if in_fade:
                # переход ещё идёт: замораживаем текущий кадр как старт
                self._from_frame = list(self._last)
                self._from_state = None
            else:
                self._from_frame = None
                self._from_state = self.state
                self._from_t0 = self._t0
            self.state = state
            self._t0 = now
            self._fade_start = now
            self._fade_dur = fade
        self._on_state(state)

    def _on_state(self, state):
        pass

    # ---------- анимации: каждая возвращает список из n цветов ----------

    def _dist(self, a, b):
        d = abs(a - b) % self.n
        return min(d, self.n - d)

    def _blank(self):
        return [(0, 0, 0)] * self.n

    def _off(self, t):
        return self._blank()

    def _boot(self, t):
        """Тусклая белая точка бежит по кругу."""
        head = (t * 3) % self.n
        return [scale(WHITE, max(0.0, 1.0 - self._dist(i, head) / 2.0) * 0.25)
                for i in range(self.n)]

    def _no_network(self, t):
        """Красный: два нижних светодиода мигают раз в секунду."""
        on = (t % 1.0) < 0.5
        low = {self.n // 2 - 1, self.n // 2}
        return [scale(RED, 0.5) if on and i in low else (0, 0, 0)
                for i in range(self.n)]

    def _searching_server(self, t):
        """Синее медленное «дыхание» всего кольца."""
        k = 0.12 + 0.38 * (0.5 + 0.5 * math.sin(t * 2 * math.pi / 2.5
                                                 - math.pi / 2))
        return [scale(BLUE, k)] * self.n

    def _pending_approval(self, t):
        """Фиолетовый: три светодиода бегают по кругу."""
        head = (t * 2) % self.n
        px = []
        for i in range(self.n):
            d = min(self._dist(i, head + j * self.n / 3) for j in range(3))
            px.append(scale(VIOLET, max(0.0, 1.0 - d / 1.5) * 0.7 + 0.03))
        return px

    def _ready(self, t):
        """Выключено; в режиме heartbeat верхний светодиод слабо мигает."""
        px = self._blank()
        if self.idle == "heartbeat":
            phase = t % 5.0
            px[0] = scale(CYAN, 0.25 * max(0.0, 1.0 - phase / 0.35))
        return px

    def _wake(self, t):
        """Волна от верхнего светодиода к нижнему, белая -> голубая."""
        fade = 1.0 - t / 0.9
        radius = t / 0.5 * (self.n / 2)
        px = []
        for i in range(self.n):
            d = self._dist(i, 0)
            k = math.exp(-((d - radius) ** 2) / 2.0) * fade
            px.append(scale(mix(WHITE, CYAN, t / 0.5), k))
        return px

    def _scout(self, t):
        """Слабое слово поверх музыки: 6 из 12 белым, яркость 1…15% по оценке.

        Чётные светодиоды, через один. Пока идёт перепроверка, картинка не дышит:
        яркость и есть уверенность. Ноль — 1%, единица — 15%.
        """
        score = max(0.0, min(1.0, float(self.scout or 0.0)))
        color = scale(WHITE, 0.01 + 0.14 * score)
        px = self._blank()
        for i in range(0, self.n, 2):
            px[i] = color
        return px

    def _listen(self, t):
        """Дыхание + медленный блик по кругу + реакция на громкость."""
        breath = 0.18 + 0.10 * math.sin(t * 2.0)
        head = (t * 1.5) % self.n
        px = []
        for i in range(self.n):
            d = self._dist(i, head)
            glow = max(0.0, 1.0 - d / 2.5) * 0.5
            px.append(scale(CYAN, breath + glow + self.level * 0.6))
        return px

    def _think(self, t):
        """Янтарная комета с хвостом."""
        head = (t * 10) % self.n
        px = []
        for i in range(self.n):
            behind = (head - i) % self.n
            k = max(0.0, 1.0 - behind / 5.0)
            px.append(scale(AMBER, k * k + 0.03))
        return px

    def _speak(self, t):
        """Зелёная бегущая пульсация."""
        px = []
        for i in range(self.n):
            wave = 0.5 + 0.5 * math.sin(t * 7 + i * 0.8)
            mod = 0.6 + 0.4 * math.sin(t * 3.1)
            px.append(scale(GREEN, 0.12 + 0.88 * wave * mod))
        return px

    def _error(self, t):
        """Красная тройная вспышка 1,5 с."""
        on = t < 1.5 and (t % 0.5) < 0.25
        return [scale(RED, 0.8) if on else (0, 0, 0)] * self.n

    def _muted(self, t):
        """Тусклый постоянный красный."""
        return [scale(RED, 0.1)] * self.n

    def flash(self, color, decay=0.38):
        """Удар: яркость резко вверх и медленнее назад, в цвет радуги."""
        with self._lock:
            if isinstance(color, (list, tuple)) and len(color) >= 3:
                self._flash_color = tuple(max(0, min(255, int(x))) for x in color[:3])
            else:
                self._flash_color = WHITE
            self._flash_decay = max(0.12, float(decay))
            self._flash_at = time.time()

    def show_volume(self, value, previous=None):
        """Шкала громкости. Уровень догоняет цель плавно, а не прыгает
        по светодиодам; появление и уход смешиваются с текущей картинкой."""
        try:
            value = max(0.0, min(1.0, float(value)))
        except (TypeError, ValueError):
            return
        with self._lock:
            now = time.time()
            visible = self._vol_target is not None and (
                self._vol_until > now or self._vol_cover > 0.04)
            if not visible:
                if previous is not None:
                    try:
                        start = max(0.0, min(1.0, float(previous)))
                    except (TypeError, ValueError):
                        start = value
                elif self._vol_target is not None:
                    start = self._vol_target
                else:
                    start = value
                self._vol_shown = start
                self._vol_at = now
                self._vol_t0 = now
                self._vol_cover = 1.0
            self._vol_target = value
            self._vol_until = now + 2.6

    def _rainbow(self, t, i):
        hue = (i / max(1, self.n) + t * 0.07) % 1.0
        return hsv(hue, 0.88, 0.42)

    def _dance(self, t):
        """Радуга по кругу и вспышка на удар: быстро вспыхнула, медленнее погасла в фон."""
        age = time.time() - self._flash_at
        attack, decay = 0.04, self._flash_decay
        if age < 0:
            k = 0.0
        elif age < attack:
            k = age / attack
        elif age < attack + decay:
            k = (1.0 - (age - attack) / decay) ** 1.35
        else:
            k = 0.0
        peak = mix(self._flash_color, WHITE, 0.72)
        px = []
        for i in range(self.n):
            base = self._rainbow(t, i)
            px.append(base if k <= 0 else mix(base, peak, k))
        return px

    def _volume_bar(self, level):
        """Круговая шкала: два зелёных — минимум, дальше к красному до полного круга.

        Передний край размазан на пару светодиодов, поэтому шаг громкости
        не вспыхивает одним диодом."""
        level = max(0.0, min(1.0, float(level)))
        n = self.n
        lit = 2.0 + (n - 2) * level if n > 2 else n * level
        span = 2.0
        px = []
        for i in range(n):
            hue = (1.0 / 3.0) * (1.0 - i / max(1, n - 1))
            color = hsv(hue, 1.0, 1.0)
            raw = (lit - i) / span
            if raw <= 0.0:
                px.append((0, 0, 0))
            elif raw >= 1.0:
                px.append(color)
            else:
                px.append(scale(color, smootherstep(raw)))
        return px

    def _training(self, t):
        """Режим обучения: фиолетовое дыхание и одна яркая точка по кругу
        («идёт запись на стенд»)."""
        breath = 0.06 + 0.10 * (0.5 + 0.5 * math.sin(t * 2 * math.pi / 3.0))
        head = (t * 0.8) % self.n
        px = []
        for i in range(self.n):
            d = self._dist(i, head)
            px.append(scale(VIOLET, breath + max(0.0, 1.0 - d / 1.2) * 0.6))
        return px

    # ----------------------------------------------------------------

    def _frame_of(self, state, t):
        return getattr(self, "_" + str(state), self._off)(t)

    def frame(self, now=None):
        """Кадр на момент now (time.time()), с учётом перехода из прошлого состояния."""
        with self._lock:
            now = time.time() if now is None else now
            frame = self._frame_of(self.state, now - self._t0)
            if self._fade_dur > 0:
                k = (now - self._fade_start) / self._fade_dur
                if k < 1.0:
                    if self._from_frame is not None:
                        old = self._from_frame
                    else:
                        old = self._frame_of(self._from_state, now - self._from_t0)
                    k = smootherstep(k)
                    frame = [mix(a, b, k) for a, b in zip(old, frame)]
            if self._vol_target is not None and (
                    now < self._vol_until or self._vol_cover > 0.01):
                dt = 0.0 if self._vol_at <= 0 else now - self._vol_at
                self._vol_at = now
                if dt >= 0.9:
                    self._vol_shown = self._vol_target
                    self._vol_cover = 1.0 if now < self._vol_until else 0.0
                elif dt > 0:
                    follow = 1.0 - math.exp(-dt / 0.32)
                    self._vol_shown += (self._vol_target - self._vol_shown) * follow
                    cover = 1.0 - math.exp(-dt / 0.4)
                    want = 1.0 if now < self._vol_until else 0.0
                    self._vol_cover += (want - self._vol_cover) * cover
                bar = self._volume_bar(self._vol_shown)
                if self._vol_cover >= 0.999:
                    frame = bar
                elif self._vol_cover > 0.01:
                    frame = [mix(a, b, self._vol_cover) for a, b in zip(frame, bar)]
            self._last = frame
            return frame
