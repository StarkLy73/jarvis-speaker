#!/usr/bin/env bash
# Установщик колонки JARVIS для Raspberry Pi OS / Debian (Python 3.11+).
#
#   sudo bash install/install.sh                       # вопросы по ходу
#   sudo bash install/install.sh --name kitchen --server 192.168.1.10 --yes
#
# Можно запускать повторно: код обновится, конфиг и токен сохранятся.
set -euo pipefail

SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"     # корень пакета
ROOT="${JARVIS_ROOT:-}"                 # префикс каталогов (для проверки установщика)
TEST_MODE="${JARVIS_INSTALL_TEST:-0}"   # 1 = не трогать систему (apt, systemd, группы)

APP_DIR="$ROOT/opt/jarvis-speaker"
CONF_DIR="$ROOT/etc/jarvis"
CONF="$CONF_DIR/speaker.toml"
STATE_DIR="$ROOT/var/lib/jarvis"
UNIT="$ROOT/etc/systemd/system/jarvis-speaker.service"
BOOT_UNIT="$ROOT/etc/systemd/system/jarvis-bootanim.service"
CTL="$ROOT/usr/local/bin/jarvis-speaker"
UPD_HELPER="$ROOT/usr/local/lib/jarvis-speaker/apply-update"
UPD_PATH="$ROOT/etc/systemd/system/jarvis-speaker-update.path"
UPD_UNIT="$ROOT/etc/systemd/system/jarvis-speaker-update.service"
SERVICE="jarvis-speaker"
BOOT_SERVICE="jarvis-bootanim"

NAME="" ROOM="" SERVER="" SVC_USER=""
ASSUME_YES=0 RECONFIGURE=0 UNINSTALL=0 PURGE=0 WITH_AC108=0 NO_START=0 REBOOT=0 TV=""

say()  { printf '\033[1m==>\033[0m %s\n' "$*"; }
ok()   { printf '  \033[32mOK\033[0m   %s\n' "$*"; }
warn() { printf '  \033[33mWARN\033[0m %s\n' "$*"; }
die()  { printf '\033[31mОШИБКА:\033[0m %s\n' "$*" >&2; exit 1; }

usage() {
  cat <<'USAGE'
Установщик колонки JARVIS.

  sudo bash install/install.sh [параметры]

  --name ИМЯ         имя колонки (kitchen, bedroom...)
  --room КОМНАТА     комната (необязательно)
  --server АДРЕС     IP или IP:порт сервера; без параметра колонка ищет сервер сама
  --user ИМЯ         от чьего имени работает служба (по умолчанию: вызвавший sudo)
  --yes              не задавать вопросов (берутся параметры и значения по умолчанию)
  --reconfigure      перезаписать /etc/jarvis/speaker.toml
  --install-ac108    поставить драйвер микрофонной платы AC108 (экспериментально)
  --tv               телевизор: Kodi на этой Pi, логотип при загрузке, пейзажи, ассистент на экране.
                     Kodi работает, только когда к HDMI подключён монитор; без него колонка как обычно
  --no-tv            убрать телевизор (загрузка снова с текстом; сам Kodi остаётся установлен)
  --no-start         установить, но не запускать службу
  --uninstall        удалить службу и программу (конфиг и токен сохраняются)
  --purge            вместе с --uninstall: удалить и конфиг, и токен
  -h, --help         эта справка
USAGE
}

while [ $# -gt 0 ]; do
  case "$1" in
    --name) NAME="${2:?}"; shift 2 ;;
    --room) ROOM="${2:?}"; shift 2 ;;
    --server) SERVER="${2:?}"; shift 2 ;;
    --user) SVC_USER="${2:?}"; shift 2 ;;
    --yes|-y) ASSUME_YES=1; shift ;;
    --reconfigure) RECONFIGURE=1; shift ;;
    --install-ac108) WITH_AC108=1; shift ;;
    --tv) TV=on; shift ;;
    --no-tv) TV=off; shift ;;
    --no-start) NO_START=1; shift ;;
    --uninstall) UNINSTALL=1; shift ;;
    --purge) PURGE=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) usage; die "неизвестный параметр: $1" ;;
  esac
done

# ---------- права ----------
if [ "$TEST_MODE" != 1 ] && [ "$(id -u)" -ne 0 ]; then
  say "Нужны права администратора, перезапускаю через sudo"
  exec sudo -E bash "$0" "$@"
fi

sysd() { [ "$TEST_MODE" = 1 ] || systemctl "$@"; }

# телевизор (Kodi): функции install_tv / remove_tv
# shellcheck source=tv/tv-install.sh
. "$SRC/speaker/install/tv/tv-install.sh"

# ---------- удаление ----------
if [ "$UNINSTALL" = 1 ]; then
  say "Удаляю колонку JARVIS"
  sysd disable --now "$SERVICE" 2>/dev/null || true
  sysd disable --now "$BOOT_SERVICE" 2>/dev/null || true
  sysd disable --now jarvis-speaker-update.path 2>/dev/null || true
  remove_tv
  rm -f "$UNIT" "$BOOT_UNIT" "$CTL" "$UPD_PATH" "$UPD_UNIT"
  rm -rf "$(dirname "$UPD_HELPER")"
  rm -rf "$APP_DIR"
  sysd daemon-reload || true
  if [ "$PURGE" = 1 ]; then
    rm -rf "$CONF_DIR" "$STATE_DIR"
    ok "Удалено всё, включая конфиг и токен"
  else
    ok "Программа удалена. Конфиг ($CONF) и токен ($STATE_DIR) сохранены; --purge удалит и их"
  fi
  exit 0
fi

# весь вывод установщика ещё и в файл: если что-то пошло не так, лог останется
INSTALL_LOG="${JARVIS_INSTALL_LOG:-/var/log/jarvis-speaker-install.log}"
if [ "$TEST_MODE" != 1 ] && touch "$INSTALL_LOG" 2>/dev/null; then
  exec > >(tee -a "$INSTALL_LOG") 2>&1
  echo "=== $(date '+%F %T') install.sh $*"
fi

# apt без вопросов: конфиги — как есть, занятый менеджер пакетов ждём не дольше 10 минут
# (на образе с рабочим столом его держит фоновое обновление), stdin закрыт — ничто не ждёт ответа
APT_OPTS=(-y -o Dpkg::Options::=--force-confdef -o Dpkg::Options::=--force-confold -o DPkg::Lock::Timeout=600)
apt_install() { apt-get install "${APT_OPTS[@]}" "$@" </dev/null; }

# ---------- проверки ----------
say "Проверяю систему"
[ -d "$SRC/common" ] && [ -d "$SRC/speaker/jarvis_speaker" ] ||
  die "в $SRC нет папок common и speaker: запускайте install.sh из распакованного пакета jarvis-speaker"

python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)' 2>/dev/null ||
  die "нужен Python 3.11 или новее (сейчас: $(python3 --version 2>&1 || echo нет)). Используйте Raspberry Pi OS Bookworm или новее."
ok "Python $(python3 -c 'import sys; print("%d.%d" % sys.version_info[:2])')"

if [ "$TEST_MODE" != 1 ]; then
  command -v apt-get >/dev/null || die "нужна система на основе Debian (apt-get)"
  if [ ! -d "$SRC/wheels" ]; then
    python3 - <<'PY' || die "нет доступа в интернет (pypi.org). Проверьте Wi-Fi: nmcli device status. Подробности: ping -c3 8.8.8.8"
import socket, sys
try:
    socket.create_connection(("pypi.org", 443), 6).close()
except OSError:
    sys.exit(1)
PY
    ok "Интернет доступен"
  else
    ok "Найдена папка wheels: ставлю пакеты без интернета"
  fi
fi

# ---------- пользователь службы ----------
if [ -z "$SVC_USER" ]; then
  if [ -n "${SUDO_USER:-}" ] && [ "$SUDO_USER" != root ]; then SVC_USER="$SUDO_USER"; else SVC_USER=jarvis; fi
fi
if [ "$TEST_MODE" = 1 ]; then
  SVC_USER="$(id -un)"
elif ! id "$SVC_USER" >/dev/null 2>&1; then
  say "Создаю пользователя $SVC_USER"
  useradd --system --create-home --shell /usr/sbin/nologin "$SVC_USER"
fi
ok "Служба будет работать от пользователя $SVC_USER"

# ---------- пакеты apt ----------
if [ "$TEST_MODE" != 1 ]; then
  say "Устанавливаю системные пакеты"
  export DEBIAN_FRONTEND=noninteractive
  echo "  (ход установки: $INSTALL_LOG)"
  apt-get update -qq -o DPkg::Lock::Timeout=600 </dev/null || warn "apt-get update не удался, продолжаю"
  apt_install -qq python3 python3-venv alsa-utils >/dev/null || die "не удалось поставить python3-venv и alsa-utils"
  ok "python3-venv, alsa-utils"
  for pkg in python3-spidev python3-gpiozero python3-lgpio; do
    if apt_install -qq "$pkg" >/dev/null 2>&1; then ok "$pkg"; else warn "$pkg не установился (нужен для светодиодов; проверьте: jarvis-speaker doctor)"; fi
  done
fi

# ---------- железо ----------
enable_spi() {
  local cfg=""
  for f in /boot/firmware/config.txt /boot/config.txt; do [ -f "$f" ] && { cfg="$f"; break; }; done
  [ -n "$cfg" ] || { warn "config.txt не найден: включите SPI вручную (sudo raspi-config)"; return; }
  if grep -Eq '^[[:space:]]*dtparam=spi=on' "$cfg"; then ok "SPI включён"; return; fi
  if grep -Eq '^[[:space:]]*#[[:space:]]*dtparam=spi=on' "$cfg"; then
    sed -i -E 's/^[[:space:]]*#[[:space:]]*dtparam=spi=on/dtparam=spi=on/' "$cfg"
  else
    printf '\ndtparam=spi=on\n' >> "$cfg"
  fi
  REBOOT=1; ok "SPI включён в $cfg (понадобится перезагрузка)"
}

enable_i2c() {
  # метеостанция: датчики SHT40, SCD40, BMP280 на шине I2C
  local cfg=""
  for f in /boot/firmware/config.txt /boot/config.txt; do [ -f "$f" ] && { cfg="$f"; break; }; done
  [ -n "$cfg" ] || { warn "config.txt не найден: включите I2C вручную (sudo raspi-config)"; return; }
  if grep -Eq '^[[:space:]]*dtparam=i2c_arm=on' "$cfg"; then ok "I2C включён"
  elif grep -Eq '^[[:space:]]*#[[:space:]]*dtparam=i2c_arm=on' "$cfg"; then
    sed -i -E 's/^[[:space:]]*#[[:space:]]*dtparam=i2c_arm=on/dtparam=i2c_arm=on/' "$cfg"
    REBOOT=1; ok "I2C включён в $cfg (понадобится перезагрузка)"
  else
    printf '\ndtparam=i2c_arm=on\n' >> "$cfg"
    REBOOT=1; ok "I2C включён в $cfg (понадобится перезагрузка)"
  fi
  if ! grep -Eq '^[[:space:]]*i2c-dev' /etc/modules 2>/dev/null; then
    echo i2c-dev >> /etc/modules
  fi
  modprobe i2c-dev 2>/dev/null || true
}

install_ac108() {
  say "Драйвер AC108 (экспериментально: на вашем ядре может не собраться)"
  local ans="y"
  if [ "$ASSUME_YES" != 1 ] && [ -t 0 ]; then
    read -r -p "Драйвер собирается из исходников (git, dkms, заголовки ядра), займёт несколько минут. Продолжить? [y/N] " ans || true
  fi
  case "$ans" in y|Y|д|Д) ;; *) warn "Пропускаю установку драйвера"; return ;; esac
  apt_install -qq git dkms >/dev/null || { warn "не удалось поставить git/dkms"; return; }
  apt_install -qq raspberrypi-kernel-headers >/dev/null 2>&1 ||
    apt_install -qq "linux-headers-$(uname -r)" >/dev/null 2>&1 ||
    apt_install -qq linux-headers-rpi-v8 >/dev/null 2>&1 ||
    warn "заголовки ядра не найдены, сборка драйвера может не удасться"
  local kver branch src=/opt/seeed-voicecard-src
  kver="$(uname -r | cut -d. -f1,2)"; branch="v$kver"
  rm -rf "$src"
  git clone --depth 1 -b "$branch" https://github.com/HinTak/seeed-voicecard "$src" 2>/dev/null ||
    git clone --depth 1 https://github.com/HinTak/seeed-voicecard "$src" ||
    { warn "не удалось скачать драйвер (нет доступа к github.com?)"; return; }
  ( cd "$src" && bash ./install.sh ) || { warn "установка драйвера завершилась с ошибкой, смотрите вывод выше"; return; }
  REBOOT=1; ok "Драйвер установлен (нужна перезагрузка)"
}

if [ "$TEST_MODE" != 1 ]; then
  say "Настраиваю железо"
  enable_spi
  enable_i2c
  for g in audio spi gpio i2c; do
    if getent group "$g" >/dev/null; then usermod -aG "$g" "$SVC_USER"; fi
  done
  ok "Пользователь $SVC_USER добавлен в группы audio, spi, gpio, i2c"
  if arecord -l 2>/dev/null | grep -Eqi 'ac10|seeed|voicecard|4mic'; then
    ok "Микрофонная плата AC108 найдена"
  elif [ "$WITH_AC108" = 1 ]; then
    install_ac108
  else
    warn "Микрофонная плата AC108 не найдена в arecord -l. Если драйвер не установлен: sudo bash install/install.sh --install-ac108"
  fi
fi

# ---------- программа ----------
say "Копирую программу в $APP_DIR"
mkdir -p "$APP_DIR/speaker"
rm -rf "$APP_DIR/common" "$APP_DIR/speaker/jarvis_speaker"
cp -a "$SRC/common" "$APP_DIR/common"
rm -rf "$APP_DIR/speaker/models"
rm -rf "$APP_DIR/speaker/install"
cp -a "$SRC/speaker/jarvis_speaker" "$SRC/speaker/models" "$SRC/speaker/requirements.txt" \
  "$SRC/speaker/requirements-wake.txt" "$SRC/speaker/speaker.example.toml" "$SRC/speaker/install" \
  "$APP_DIR/speaker/"
mkdir -p "$CONF_DIR/wake"     # сюда кладутся свои модели кодового слова (ИМЯ.onnx)
find "$APP_DIR" -name __pycache__ -prune -exec rm -rf {} + 2>/dev/null || true
ok "Код скопирован"

say "Готовлю окружение Python"
if [ ! -x "$APP_DIR/venv/bin/python" ]; then
  python3 -m venv --system-site-packages "$APP_DIR/venv"
fi
PIP_ARGS=()
[ -d "$SRC/wheels" ] && PIP_ARGS=(--no-index --find-links "$SRC/wheels")
"$APP_DIR/venv/bin/pip" install -q --disable-pip-version-check ${PIP_ARGS[@]+"${PIP_ARGS[@]}"} \
  -r "$APP_DIR/speaker/requirements.txt" || die "pip не смог установить зависимости (интернет?)"
ok "Зависимости установлены"

# Кодовое слово: отдельно, чтобы без onnxruntime колонка всё равно работала (с заглушкой)
ARCH="$(uname -m)"
case "$ARCH" in
  aarch64|arm64|x86_64)
    if "$APP_DIR/venv/bin/pip" install -q --disable-pip-version-check ${PIP_ARGS[@]+"${PIP_ARGS[@]}"} \
        -r "$APP_DIR/speaker/requirements-wake.txt"; then
      ok "Кодовое слово: numpy, onnxruntime (модель hey_jarvis в комплекте)"
    else
      warn "onnxruntime не установился: кодовое слово будет заглушкой (jarvis-speaker wake)"
    fi ;;
  *)
    warn "Архитектура $ARCH: для onnxruntime нет готовых пакетов, нужна 64-битная ОС."
    warn "Кодовое слово будет заглушкой (jarvis-speaker wake)" ;;
esac

# ---------- конфиг ----------
toml_escape() { local s="${1//\\/\\\\}"; printf '%s' "${s//\"/\\\"}"; }

ask() {   # ask ПЕРЕМЕННАЯ "вопрос" "по умолчанию": пропускает, если значение уже задано
  local var="$1" q="$2" def="${3:-}" ans=""
  if [ -n "${!var:-}" ]; then return; fi
  if [ "$ASSUME_YES" = 1 ] || [ ! -t 0 ]; then printf -v "$var" '%s' "$def"; return; fi
  read -r -p "$q [$def]: " ans || true
  printf -v "$var" '%s' "${ans:-$def}"
}

write_config() {
  mkdir -p "$CONF_DIR"
  if [ -f "$CONF" ] && [ "$RECONFIGURE" != 1 ]; then ok "Конфиг уже есть, не трогаю: $CONF"; return; fi
  if [ "$RECONFIGURE" != 1 ]; then
    for f in "$ROOT/boot/firmware/jarvis-speaker.toml" "$ROOT/boot/jarvis-speaker.toml"; do
      if [ -f "$f" ]; then cp "$f" "$CONF"; ok "Конфиг взят из $f"; return; fi
    done
  fi
  say "Настройка колонки"
  ask NAME "Имя колонки (латиницей, например kitchen)" "$(hostname -s 2>/dev/null || echo jarvis)"
  ask ROOM "Комната (необязательно)" ""
  ask SERVER "Адрес сервера, IP или IP:порт (пусто = искать автоматически)" ""
  local host="" port=8765
  if [ -n "$SERVER" ]; then
    host="${SERVER%%:*}"
    [[ "$SERVER" == *:* ]] && port="${SERVER##*:}"
  fi
  {
    echo "# Конфиг колонки JARVIS. Полный список параметров: $APP_DIR/speaker/speaker.example.toml"
    echo "[speaker]"
    echo "name = \"$(toml_escape "$NAME")\""
    echo "room = \"$(toml_escape "$ROOM")\""
    echo
    echo "[server]"
    echo "host = \"$(toml_escape "$host")\"   # пусто = искать сервер автоматически"
    echo "port = $port"
  } > "$CONF"
  chmod 644 "$CONF"
  ok "Конфиг записан: $CONF"
}
write_config

mkdir -p "$STATE_DIR"
[ "$TEST_MODE" = 1 ] || chown -R "$SVC_USER" "$STATE_DIR"

# ---------- служба ----------
say "Устанавливаю службу $SERVICE"
mkdir -p "$(dirname "$UNIT")" "$(dirname "$CTL")"
cat > "$UNIT" <<UNITEOF
[Unit]
Description=JARVIS speaker (колонка)
After=network-online.target sound.target
Wants=network-online.target

[Service]
Type=simple
User=$SVC_USER
WorkingDirectory=/opt/jarvis-speaker/speaker
Environment=PYTHONUNBUFFERED=1
Environment=JARVIS_STATE_DIR=/var/lib/jarvis
Environment=JARVIS_SPEAKER_CONFIG=/etc/jarvis/speaker.toml
ExecStart=/opt/jarvis-speaker/venv/bin/python -m jarvis_speaker
Restart=always
RestartSec=2
TimeoutStopSec=5
StandardInput=null

[Install]
WantedBy=multi-user.target
UNITEOF
cp "$SRC/speaker/install/jarvis-speaker" "$CTL"
chmod 755 "$CTL"
ok "Служба и команда jarvis-speaker установлены"

# Обновление с сервера: колонка кладёт update/request.json, systemd запускает помощника
# от root. Код из архива от root не запускается. Сам помощник новая версия подменяет
# только после того, как колонка снова подключилась к серверу.
mkdir -p "$(dirname "$UPD_HELPER")"
install -m 755 "$SRC/speaker/install/apply-update.sh" "$UPD_HELPER"
mkdir -p "$STATE_DIR/update"
[ "$TEST_MODE" = 1 ] || chown "$SVC_USER" "$STATE_DIR/update"
cat > "$UPD_PATH" <<'UNITEOF'
[Unit]
Description=JARVIS: обновление колонки с сервера (ожидание запроса)

[Path]
PathExists=/var/lib/jarvis/update/request.json
Unit=jarvis-speaker-update.service

[Install]
WantedBy=multi-user.target
UNITEOF
cat > "$UPD_UNIT" <<'UNITEOF'
[Unit]
Description=JARVIS: установка обновления колонки

[Service]
Type=oneshot
ExecStart=/usr/local/lib/jarvis-speaker/apply-update
TimeoutStartSec=15min
UNITEOF
sysd daemon-reload
sysd enable --now jarvis-speaker-update.path >/dev/null 2>&1 || warn "не удалось включить обновление с сервера"
ok "Обновление с сервера включено (jarvis-speaker-update.path)"

# Локальная сеть через роутер: точка доступа иногда не отдаёт прямые кадры
# другим устройствам дома. Скрипт берёт текущий шлюз, адрес сервера не хранит.
if [ "$TEST_MODE" != 1 ]; then
  install -m 755 "$SRC/speaker/install/lan-via-router.sh" \
    "$ROOT/usr/local/lib/jarvis-speaker/lan-via-router"
  cat > "$ROOT/etc/NetworkManager/dispatcher.d/50-jarvis-lan-via-router" <<EOF
#!/bin/sh
case "\$1" in
  lo|docker*|br-*|veth*|tun*|wg*) exit 0 ;;
esac
case "\$2" in
  up|dhcp4-change) ;;
  *) exit 0 ;;
esac
exec $ROOT/usr/local/lib/jarvis-speaker/lan-via-router
EOF
  chmod 755 "$ROOT/etc/NetworkManager/dispatcher.d/50-jarvis-lan-via-router"
  rm -f "$ROOT/etc/NetworkManager/dispatcher.d/50-jarvis-via-router"
  if [ -n "${SVC_USER:-}" ]; then
    printf '%s ALL=(root) NOPASSWD: %s\n' "$SVC_USER" \
      "$ROOT/usr/local/lib/jarvis-speaker/lan-via-router" \
      > "$ROOT/etc/sudoers.d/jarvis-lan-route"
    chmod 440 "$ROOT/etc/sudoers.d/jarvis-lan-route"
  fi
  "$ROOT/usr/local/lib/jarvis-speaker/lan-via-router" \
    || warn "маршрут локальной сети через роутер не поставлен"
  ok "Локальная сеть через роутер (lan-via-router)"
fi

# Анимация загрузки: стартует в самом начале загрузки (до сети и до основной
# службы), рисует бегущую точку и сама отдаёт кольцо программе колонки.
# Системный python3 + python3-spidev: venv и тяжёлые модули тут не нужны.
cat > "$BOOT_UNIT" <<'UNITEOF'
[Unit]
Description=JARVIS: анимация загрузки на светодиодах
DefaultDependencies=no
Conflicts=shutdown.target
Before=shutdown.target
ConditionPathExists=/opt/jarvis-speaker/speaker/jarvis_speaker/bootanim.py

[Service]
Type=simple
Environment=JARVIS_SPEAKER_CONFIG=/etc/jarvis/speaker.toml
Environment=JARVIS_BOOTANIM_MAX=180
ExecStart=/usr/bin/python3 -I /opt/jarvis-speaker/speaker/jarvis_speaker/bootanim.py
ExecStopPost=/bin/rm -rf /run/jarvis-bootanim
TimeoutStopSec=2

[Install]
WantedBy=sysinit.target
UNITEOF
sysd daemon-reload
sysd enable "$BOOT_SERVICE" >/dev/null 2>&1 || warn "не удалось включить $BOOT_SERVICE"
ok "Анимация загрузки на светодиодах включена ($BOOT_SERVICE)"

# Телевизор: --tv ставит, --no-tv убирает; уже стоит — обновляем (дополнения, юниты, логотип)
if [ "$TV" = on ] || { [ "$TV" != off ] && tv_installed; }; then
  install_tv
elif [ "$TV" = off ]; then
  remove_tv
fi

if [ "$NO_START" = 1 ]; then
  sysd daemon-reload; sysd enable "$SERVICE" >/dev/null 2>&1 || true
  say "Служба установлена, но не запущена (--no-start)"
else
  sysd daemon-reload
  sysd enable "$SERVICE" >/dev/null 2>&1
  sysd restart "$SERVICE"
  if [ "$TEST_MODE" != 1 ]; then
    sleep 4
    if systemctl is-active --quiet "$SERVICE"; then ok "Служба запущена"; else warn "Служба не запустилась:"; journalctl -u "$SERVICE" -n 15 --no-pager -o cat || true; fi
  fi
fi

# ---------- проверка ----------
if [ "$TEST_MODE" != 1 ]; then
  say "Самопроверка"
  ( cd "$APP_DIR/speaker" && sudo -u "$SVC_USER" env JARVIS_STATE_DIR="$STATE_DIR" JARVIS_SPEAKER_CONFIG="$CONF" \
      "$APP_DIR/venv/bin/python" -m jarvis_speaker --doctor ) || warn "Есть замечания, см. выше"
fi

echo
say "Готово"
cat <<DONE
  Управление:   jarvis-speaker status | logs | wake | wake-test | monitor | restart | config | doctor | demo | bootanim | tv
  Отладка в браузере компьютера: jarvis-speaker monitor
  Кодовое слово: «Hey Jarvis» (openWakeWord). Проверка и подбор порога: jarvis-speaker wake-test
  Разбудить без голоса: jarvis-speaker wake
  На сервере колонку нужно одобрить: откройте веб-панель сервера (адрес он печатает
  при запуске, http://IP:8765/) и нажмите «Одобрить». Либо в консоли сервера:
  approve ${NAME:-имя}
DONE
if tv_installed; then
  cat <<DONE
  Телевизор: Kodi запускается сам, когда к HDMI подключён монитор (jarvis-speaker tv).
  YouTube и Jellyfin колонка поставит в Kodi сама при первом запуске (нужен интернет);
  ключи YouTube API и вход в Jellyfin — один раз пультом, см. README.
DONE
fi
if [ "$REBOOT" = 1 ]; then
  printf '\n\033[33mНужна перезагрузка (SPI, драйвер микрофона или телевизор): sudo reboot\033[0m\n'
fi
