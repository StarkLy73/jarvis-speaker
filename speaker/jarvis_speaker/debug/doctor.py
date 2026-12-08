"""Самодиагностика колонки:  python -m jarvis_speaker --doctor
и проверочный прогон светодиодов и тонов:  python -m jarvis_speaker --demo
"""
import os
import re
import socket
import subprocess
import sys
import time

try:
    import grp
except ImportError:  # Windows
    grp = None

from jarvis_speaker import config, __version__
from jarvis_speaker.platform import board, devices
from jarvis_speaker.net.link import discover_broadcast

OK, WARN, FAIL = "  OK ", "WARN ", "FAIL "


def _desktop_on() -> bool:
    """Рабочий стол Linux (lightdm и т. п.) включён или запущен: он держит HDMI, Kodi на GBM не стартует."""
    try:
        dflt = subprocess.run(["systemctl", "get-default"], capture_output=True, text=True, timeout=5).stdout.strip()
        if dflt == "graphical.target":
            return True
        return subprocess.run(["systemctl", "is-active", "--quiet", "display-manager"], timeout=5).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _groups() -> set:
    names = set()
    if grp is None or not hasattr(os, "getgroups"):
        return names
    for gid in os.getgroups() + [os.getgid()]:
        try:
            names.add(grp.getgrgid(gid).gr_name)
        except KeyError:
            pass
    return names


def run_doctor(cfg: dict, used_path) -> int:
    """Печатает проверки колонки и возвращает 1, если был хотя бы один FAIL."""
    fails = 0

    def line(level, text, hint=""):
        nonlocal fails
        if level == FAIL:
            fails += 1
        print(f"[{level}] {text}")
        if hint and level != OK:
            print(f"         -> {hint}")

    print(f"JARVIS колонка {__version__}: диагностика\n")

    # --- окружение ---
    if sys.version_info >= (3, 11):
        line(OK, f"Python {sys.version.split()[0]}")
    else:
        line(FAIL, f"Python {sys.version.split()[0]}", "нужен Python 3.11 или новее")
    line(OK if used_path else WARN, f"Конфиг: {used_path or 'не найден, значения по умолчанию'}",
         "создайте /etc/jarvis/speaker.toml (шаблон: speaker.example.toml)")
    try:
        import websockets
        ver = tuple(int(x) for x in re.findall(r"\d+", websockets.__version__)[:2])
        if ver >= (13, 0):
            line(OK, f"websockets {websockets.__version__}")
        else:
            line(FAIL, f"websockets {websockets.__version__} слишком старая",
                 "pip install -U 'websockets>=13' в окружении колонки")
    except ImportError:
        line(FAIL, "websockets не установлена", "pip install 'websockets>=13'")
    try:
        sd = config.state_dir()
        line(OK, f"Каталог состояния: {sd} (токен {'есть' if (sd / 'token').exists() else 'ещё не выдан'})")
    except RuntimeError as e:
        line(FAIL, str(e), "sudo mkdir -p /var/lib/jarvis && sudo chown $USER /var/lib/jarvis")

    # --- звук ---
    mic, spk = devices.resolve(cfg["audio"])
    line(OK if mic else FAIL, f"Микрофон: {mic or 'не найден'}",
         "arecord -l не показывает карту. Драйвер AC108 установлен? (install.sh --install-ac108)")
    line(OK if spk else FAIL, f"Динамик: {spk or 'не найден'}", "aplay -l не показывает карту")
    groups = _groups()
    if "audio" not in groups and hasattr(os, "getuid") and os.getuid() != 0:
        line(WARN, "Пользователь не в группе audio", "sudo usermod -aG audio $USER и перезайти")
    if mic:
        from jarvis_speaker.audio.mic import AlsaMixer, card_channels, card_of
        card = card_of(mic)
        mx = AlsaMixer(card)
        ch = cfg["audio"].get("mic_channels", "auto")
        ch = card_channels(card) if str(ch) == "auto" else ch
        st = mx.describe()
        parts = [f"{'усиление (PGA)' if k == 'pga' else 'цифровое AC108'} {v['db']:g} {v['unit']} "
                 f"(от {v['min_db']:g} до {v['max_db']:g})" for k, v in st.items() if v["db"] is not None]
        line(OK if st else WARN, f"Микрофоны: каналов {ch}; " + ("; ".join(parts) or "регуляторов нет"),
             mx.error or "чувствительность: панель сервера → колонка → Микрофоны, или jarvis-speaker mic")

    # --- метеостанция (датчики I2C) ---
    mc = cfg.get("meteo", {})
    from jarvis_speaker.features.meteo import PARAMS, stub_params
    stub = stub_params(mc.get("stub", False))
    if mc.get("enabled", True) and stub:
        line(WARN, "Метеостанция: заглушка для " + ", ".join(stub) + " — показания не настоящие",
             "когда датчики припаяны: [meteo] stub = false в speaker.toml и перезапуск")
    if mc.get("enabled", True) and set(stub) != set(PARAMS):
        i2c = f"/dev/i2c-{int(mc.get('bus', 1))}"
        if not os.path.exists(i2c):
            line(WARN, f"Метеостанция: нет {i2c}",
                 "включите I2C: sudo raspi-config nonint do_i2c 0 и перезагрузите (или [meteo] enabled = false)")
        elif not os.access(i2c, os.R_OK | os.W_OK):
            line(WARN, f"Метеостанция: нет прав на {i2c}", "sudo usermod -aG i2c ПОЛЬЗОВАТЕЛЬ_СЛУЖБЫ и перезапуск")
        else:
            line(OK, f"Метеостанция: шина {i2c} (какие датчики нашлись: jarvis-speaker meteo)")

    # --- светодиоды ---
    if cfg["leds"]["enabled"]:
        name, profile = board.select_profile(cfg)
        bus, dev = board.spi_ids(profile, cfg)
        spidev_path = f"/dev/spidev{bus}.{dev}"
        if os.path.exists(spidev_path):
            line(OK, f"SPI: {spidev_path}")
        else:
            line(FAIL, f"Нет {spidev_path}", "включите SPI: sudo raspi-config nonint do_spi 0 и перезагрузите")
        try:
            import spidev  # noqa: F401
            line(OK, "Модуль spidev")
        except ImportError:
            line(FAIL, "Модуль spidev не найден", "sudo apt install python3-spidev (окружение с --system-site-packages)")
        if profile.get("gpio", {}).get("backend") == "gpiozero":
            try:
                import gpiozero  # noqa: F401
                line(OK, "Модуль gpiozero")
            except ImportError:
                line(FAIL, "Модуль gpiozero не найден", "sudo apt install python3-gpiozero python3-lgpio")
        if grp is not None:
            for g in ("spi", "gpio"):
                try:
                    grp.getgrnam(g)
                except KeyError:
                    continue
                if g not in groups and hasattr(os, "getuid") and os.getuid() != 0:
                    line(WARN, f"Пользователь не в группе {g}", f"sudo usermod -aG {g} $USER и перезайти")
    else:
        line(OK, "Светодиоды отключены в конфиге")

    # --- громкость ---
    try:
        from jarvis_speaker.audio.volume import Volume
        vol = Volume(config.state_dir() / "volume.json", default=cfg["audio"].get("volume", 0.5))
        line(OK, f"Громкость колонки {round(vol.value * 100)}% "
                 f"({'сохранённая' if vol.source == 'saved' else 'из конфига, ещё не менялась'})")
        from jarvis_speaker.audio.outmixer import HwVolume, split_text
        spk = cfg["audio"]["speaker"]
        if spk == "auto":
            from jarvis_speaker.platform.devices import find_speaker
            spk = find_speaker()
        hw = HwVolume(spk, mode=str(vol.saved.get("hw_mode") or cfg["audio"].get("volume_control", "auto")),
                      ceiling_db=float(vol.saved.get("hw_ceiling_db", cfg["audio"].get("hw_max_db", 0.0))))
        d = hw.describe()
        if d["kind"] == "hw":
            line(OK, f"Громкость аппаратная: «{d['control']}» карты {d['card']} "
                     f"({d['min_db']:g}…{d['max_db']:g} дБ, потолок {d['ceiling_db']:g} дБ); "
                     + split_text(hw, vol.value))
        else:
            line(WARN, f"Громкость только программная: {d['reason']}",
                 "это нормально для джека без микшера и I2S-усилителя; список регуляторов: "
                 f"amixer -c {d['card'] or 'N'} scontrols")
    except RuntimeError:
        pass

    # --- эхоподавление ---
    try:
        import numpy  # noqa: F401
        ac = cfg.get("aec") or {}
        prof = sorted((config.state_dir() / "aec").glob("*.npz"))
        if not ac.get("enabled", True):
            line(WARN, "Эхоподавление выключено", "jarvis-speaker aec on или панель сервера")
        elif prof:
            line(OK, "Эхоподавление: профили " + ", ".join(p.stem for p in prof))
        else:
            line(OK, "Эхоподавление включено, профиля ещё нет: выучит по музыке или "
                     "jarvis-speaker aec calibrate")
    except ImportError:
        line(WARN, "Эхоподавления нет: не установлен numpy", "pip install numpy в окружение колонки")
    except RuntimeError:
        pass

    # --- кодовое слово ---
    wc = cfg["wake"]
    try:
        from jarvis_speaker.wake.deploy import effective_wake_cfg
        sd = config.state_dir()
        wc = effective_wake_cfg(cfg["wake"], sd)
        if wc.get("deployed"):
            dep = wc["deployed"]
            line(OK, f"Модели кодового слова с сервера: набор {dep.get('label') or '?'} "
                     f"({dep.get('mode') or '?'}), {', '.join(wc.get('models') or [])}",
                 "вернуть модели из speaker.toml: панель → колонка → «Модели из конфига колонки»")
        if (sd / "training.json").exists():
            line(WARN, "Включён режим обучения: кодовое слово не срабатывает",
                 "выключить: панель сервера или jarvis-speaker training off")
    except RuntimeError:
        pass
    if wc["engine"] == "openwakeword":
        try:
            import numpy  # noqa: F401
            import onnxruntime
            line(OK, f"onnxruntime {onnxruntime.__version__}")
            try:
                from jarvis_speaker.wake.oww import OpenWakeWordDetector
                det = OpenWakeWordDetector(dict(wc, manual_trigger=False), config.state_dir())
                import numpy as np
                t0 = time.perf_counter()
                for _ in range(25):
                    det.engine.process(np.zeros(1280, dtype=np.int16))
                ms = 1000 * (time.perf_counter() - t0) / 25
                line(OK if ms < 40 else WARN,
                     f"Кодовое слово openWakeWord: {det.describe()}; {ms:.1f} мс на шаг 80 мс",
                     "процессор не успевает: уберите лишние модели или увеличьте threads")
            except Exception as e:
                line(FAIL, f"Модель кодового слова не загрузилась: {e}",
                     "проверьте [wake].models; свои модели кладите в /etc/jarvis/wake/ как ИМЯ.onnx")
        except ImportError as e:
            line(FAIL, f"Для openWakeWord нет модуля: {e.name}",
                 "/opt/jarvis-speaker/venv/bin/pip install -r /opt/jarvis-speaker/speaker/requirements-wake.txt"
                 " (нужна 64-битная ОС). Пока работает заглушка: jarvis-speaker wake")
    else:
        line(OK, f"Кодовое слово: {wc['engine']} (заглушка: jarvis-speaker wake)")

    # --- телевизор (Kodi на этой Pi) ---
    tc = cfg.get("tv", {}) or {}
    if str(tc.get("enabled", "auto")).lower() in ("false", "0", "no", "off"):
        line(OK, "Телевизор выключен в конфиге ([tv] enabled = false)")
    else:
        import shutil
        from jarvis_speaker.features.tv import display_status, package_addons_dir
        unit = os.path.exists("/etc/systemd/system/jarvis-tv.service")
        kodi = bool(shutil.which("kodi"))
        disp = display_status(tc.get("drm_dir") or "/sys/class/drm")
        if not unit:
            line(OK, "Телевизор не установлен (поставить: install.sh --tv)")
        else:
            line(OK if kodi else FAIL, "Kodi " + ("установлен" if kodi else "не найден"),
                 "sudo apt install kodi, затем install.sh --tv")
            line(OK, "Монитор по HDMI: " + {True: "подключён — Kodi работает",
                                            False: "нет — Kodi не запускается, колонка работает без него",
                                            None: "не определить (нет /sys/class/drm)"}[disp])
            if disp and _desktop_on():
                line(WARN, "Экран занят рабочим столом Linux — Kodi не запускается",
                     "jarvis-speaker tv desktop off (экран отдать Kodi, и после перезагрузки)")
            try:
                socket.create_connection(("127.0.0.1", int(tc.get("kodi_port", 9090))), 1).close()
                line(OK, "Kodi отвечает на 127.0.0.1:9090 (JSON-RPC)")
            except OSError:
                if disp:
                    line(WARN, "Kodi не отвечает на 127.0.0.1:9090", "jarvis-speaker tv status; журнал: jarvis-speaker tv logs")
            if not package_addons_dir().is_dir():
                line(WARN, "В пакете нет дополнений Kodi", "переустановите колонку: install.sh --tv")
            desc = next((d for dev, d in devices._list("aplay") if dev == spk), str(spk or ""))
            if spk and "hdmi" in desc.lower():
                line(WARN, f"Динамик колонки — HDMI ({spk}): с Kodi ответы колонки не будут слышны",
                     "подключите USB-звуковую карту или задайте [audio] speaker (aplay -l)")

    # --- сеть и сервер ---
    from jarvis_speaker.core.app import net_up
    if net_up():
        line(OK, "Сеть: есть маршрут")
    else:
        line(FAIL, "Сеть: нет маршрута", "проверьте Wi-Fi: nmcli device status")
    host, port = cfg["server"]["host"], cfg["server"]["port"]
    if host:
        try:
            socket.create_connection((host, port), 3).close()
            line(OK, f"Сервер {host}:{port} отвечает")
        except OSError as e:
            hint = "сервер запущен? Порт 8765 открыт в брандмауэре Windows (частная сеть)?"
            if getattr(e, "errno", None) in (101, 113):
                hint = ("точка Wi-Fi не отдаёт прямые пакеты в локальную сеть. "
                        "Маршрут через роутер: sudo /usr/local/lib/jarvis-speaker/lan-via-router")
            line(FAIL, f"Сервер {host}:{port} недоступен ({e})", hint)
    else:
        found = discover_broadcast(2.0)
        if found:
            line(OK, f"Сервер найден автоматически: {found[0]}:{found[1]}")
        else:
            line(WARN, "Сервер не найден автопоиском",
                 "запущен ли сервер? Или укажите адрес: server.host в /etc/jarvis/speaker.toml")

    print()
    print("Итог:", "всё в порядке" if not fails else f"проблем: {fails}")
    return 1 if fails else 0


_DEMO = [  # (состояние, тон при входе, секунд)
    ("boot", "boot", 2.5), ("no_network", "net_lost", 3.0),
    ("searching_server", "link_lost", 3.0), ("pending_approval", "pairing", 3.0),
    ("ready", "connected", 1.5), ("wake", "ack", 1.0), ("listen", None, 2.5),
    ("think", None, 2.5), ("speak", None, 2.5), ("error", "error", 2.2),
    ("muted", "muted", 2.0), ("ready", None, 0.5),
]


def run_demo(cfg: dict, simulate=False) -> int:
    """Показывает все состояния светодиодов и тоны. Службу колонки надо остановить."""
    from jarvis_speaker.ui.leds import NullRing, Ring
    from jarvis_speaker.audio.sounds import SoundPlayer

    if simulate:
        mic = spk = "sim"
        profile = {}
    else:
        mic, spk = devices.resolve(cfg["audio"])
        _, profile = board.select_profile(cfg)
    lc, sc = cfg["leds"], cfg["sounds"]
    if lc["enabled"]:
        power, spi = None, (0, 1)
        if not simulate:
            try:
                power = board.make_power_pin(profile, cfg)
            except Exception as e:
                print("Пин питания колец недоступен:", e)
            spi = board.spi_ids(profile, cfg)
        ring = Ring(lc["count"], lc["brightness"], lc["idle"], spi=spi,
                    power=power, simulate=simulate)
    else:
        ring = NullRing()
    from jarvis_speaker.audio.volume import Volume
    vol = Volume(config.state_dir() / "volume.json",
                 default=sc["volume"] if "volume" in sc else cfg["audio"].get("volume", 0.5))
    print(f"Громкость колонки {round(vol.value * 100)}% (jarvis-speaker volume ...)")
    sounds = SoundPlayer(spk, vol.gain, True, simulate)
    try:
        for state, tone, secs in _DEMO:
            print(f"  {state}")
            ring.set_state(state)
            if tone:
                sounds.play(tone)
            time.sleep(secs)
    finally:
        ring.close()
    print("Готово. Если свет и звук соответствовали названиям, железо настроено верно.")
    return 0
