# Телевизор для install.sh (подключается через source, сам не запускается).
#
# Ставит Kodi и всё, чтобы Raspberry Pi с колонкой была ещё и ТВ-приставкой:
#   * Kodi (служба jarvis-tv) запускается, только когда к HDMI подключён монитор
#     или ТВ, — это решает сторож jarvis-tv-watch. Без монитора колонка как была;
#   * дополнения JARVIS для Kodi: ассистент поверх изображения, заставка-пейзажи;
#   * логотип JARVIS с начала загрузки (plymouth) и та же картинка как заставка Kodi,
#     без радуги, строк ядра и приглашения входа: до логотипа экран просто чёрный;
#   * репозиторий Jellyfin для Kodi (если есть интернет).
# Переменные берутся из install.sh: SRC ROOT TEST_MODE SVC_USER STATE_DIR REBOOT.

TV_SRC="$SRC/speaker/install/tv"
TV_UNIT="$ROOT/etc/systemd/system/jarvis-tv.service"
TV_WATCH_UNIT="$ROOT/etc/systemd/system/jarvis-tv-watch.service"
TV_WATCH="$ROOT/usr/local/lib/jarvis-speaker/tv-watch"
PLY_DIR="$ROOT/usr/share/plymouth/themes/jarvis"
PLY_CONF="$ROOT/etc/plymouth/plymouthd.conf"
PLY_DROPIN="$ROOT/etc/systemd/system/plymouth-quit.service.d/jarvis.conf"
JELLYFIN_REPO_URL="https://kodi.jellyfin.org/repository.jellyfin.kodi.zip"
TV_TARGET_SAVE="$STATE_DIR/tv/default-target"   # как загружалась Pi до --tv (рабочий стол)
BOOT_TOKENS="quiet splash loglevel=3 logo.nologo vt.global_cursor_default=0 plymouth.ignore-serial-consoles consoleblank=0"

tv_installed() { [ -f "$TV_UNIT" ]; }

tv_firmware_dir() {
  local d
  for d in /boot/firmware /boot; do
    [ -f "$ROOT$d/cmdline.txt" ] && { printf '%s' "$ROOT$d"; return 0; }
  done
  return 1
}

tv_home() {
  if [ "$TEST_MODE" = 1 ]; then printf '%s' "$ROOT/home/$SVC_USER"; return; fi
  getent passwd "$SVC_USER" | cut -d: -f6
}

# Тихая загрузка: консоль ядра на tty3, без логотипа ядра, курсора и радуги прошивки.
tv_boot_quiet() {
  local fw c line tok
  fw="$(tv_firmware_dir)" || { warn "cmdline.txt не найден: тихую загрузку настройте вручную"; return; }
  c="$fw/cmdline.txt"
  [ -f "$c.jarvis-bak" ] || cp -a "$c" "$c.jarvis-bak"
  line="$(head -n1 "$c" | tr -d '\r')"
  line="$(printf '%s' "$line" | sed -E 's/(^| )console=tty1( |$)/\1console=tty3\2/; s/(^| )loglevel=[0-9]+/\1loglevel=3/')"
  for tok in $BOOT_TOKENS; do
    case " $line " in
      *" $tok "*) ;;
      *" ${tok%%=*}="*) [ "$tok" != "${tok%%=*}" ] || line="$line $tok" ;;
      *) line="$line $tok" ;;
    esac
  done
  printf '%s\n' "$line" > "$c"
  ok "Загрузка без строк ядра: $c (копия: cmdline.txt.jarvis-bak)"
  local cfg="$fw/config.txt"
  if [ -f "$cfg" ] && ! grep -Eq '^[[:space:]]*disable_splash=1' "$cfg"; then
    # в config.txt комментарий только отдельной строкой
    # [all]: конец файла может быть внутри [pi4] или другого фильтра
    printf '\n# jarvis-tv: без радуги прошивки\n[all]\ndisable_splash=1\n' >> "$cfg"
    ok "Радуга прошивки выключена: $cfg"
  fi
}

tv_boot_restore() {
  local fw c cfg
  fw="$(tv_firmware_dir)" || return 0
  c="$fw/cmdline.txt"
  if [ -f "$c.jarvis-bak" ]; then
    cp -a "$c.jarvis-bak" "$c" && rm -f "$c.jarvis-bak"
    ok "cmdline.txt возвращён как был"
  fi
  cfg="$fw/config.txt"
  [ -f "$cfg" ] && sed -i '/^# jarvis-tv: без радуги прошивки$/{N;N;/\n\[all\]\ndisable_splash=1$/d}' "$cfg"
}

# Рабочий стол Linux (lightdm/labwc в Raspberry Pi OS с рабочим столом) держит HDMI:
# Kodi на GBM не получает экран и падает, на мониторе остаётся рабочий стол.
# С телевизором Pi загружается в консоль (multi-user.target), экран целиком у Kodi.
tv_console_boot() {
  local cur
  cur="$(systemctl get-default 2>/dev/null || true)"
  [ "$cur" = graphical.target ] || return 0
  [ -f "$TV_TARGET_SAVE" ] || printf '%s\n' "$cur" > "$TV_TARGET_SAVE"
  if systemctl set-default multi-user.target >/dev/null 2>&1; then
    ok "Рабочий стол Linux больше не запускается сам: экран отдан Kodi (рабочий стол: jarvis-speaker tv desktop on)"
  else
    warn "не удалось выключить рабочий стол: sudo systemctl set-default multi-user.target"
  fi
}

tv_console_restore() {
  [ -f "$TV_TARGET_SAVE" ] || return 0
  systemctl set-default "$(head -n1 "$TV_TARGET_SAVE")" >/dev/null 2>&1 && ok "Рабочий стол Linux снова запускается при загрузке"
  rm -f "$TV_TARGET_SAVE"
}

tv_plymouth() {
  local changed=1
  diff -rq "$TV_SRC/plymouth/jarvis" "$PLY_DIR" >/dev/null 2>&1 && grep -q '^Theme=jarvis' "$PLY_CONF" 2>/dev/null && changed=0
  mkdir -p "$PLY_DIR"
  cp -a "$TV_SRC/plymouth/jarvis/." "$PLY_DIR/"
  mkdir -p "$(dirname "$PLY_CONF")"
  if [ -f "$PLY_CONF" ] && grep -q '^\[Daemon\]' "$PLY_CONF"; then
    if grep -q '^Theme=' "$PLY_CONF"; then sed -i 's/^Theme=.*/Theme=jarvis/' "$PLY_CONF"
    else sed -i 's/^\[Daemon\]/[Daemon]\nTheme=jarvis/' "$PLY_CONF"; fi
  else
    printf '[Daemon]\nTheme=jarvis\n' > "$PLY_CONF"
  fi
  # plymouth уходит, оставив логотип на экране: его сменит заставка Kodi с той же картинкой
  mkdir -p "$(dirname "$PLY_DROPIN")"
  cat > "$PLY_DROPIN" <<'EOF'
[Service]
ExecStart=
ExecStart=-/usr/bin/plymouth quit --retain-splash
EOF
  if [ "$TEST_MODE" != 1 ] && [ "$changed" = 1 ]; then
    if command -v update-initramfs >/dev/null && ls /boot/firmware/initramfs* /boot/initrd* >/dev/null 2>&1; then
      update-initramfs -u >/dev/null 2>&1 && ok "Логотип добавлен в initramfs: виден с первых секунд загрузки" ||
        warn "update-initramfs не удался: логотип появится чуть позже"
    else
      ok "Логотип загрузки (без initramfs он появится чуть позже, чем мог бы)"
    fi
  fi
}

tv_units() {
  mkdir -p "$(dirname "$TV_WATCH")" "$(dirname "$TV_UNIT")"
  install -m 755 "$TV_SRC/tv-watch.sh" "$TV_WATCH"
  local home; home="$(tv_home)"
  cat > "$TV_UNIT" <<UNITEOF
[Unit]
Description=JARVIS: телевизор (Kodi)
After=systemd-user-sessions.service sound.target jarvis-speaker.service
Conflicts=getty@tty1.service
# запускает и останавливает сторож jarvis-tv-watch: только когда подключён монитор

[Service]
Type=simple
User=$SVC_USER
SupplementaryGroups=audio video render input
Environment=HOME=$home
Environment=JARVIS_TV_DIR=/var/lib/jarvis/tv
EnvironmentFile=-/etc/jarvis/tv.env
ExecStartPre=-/usr/bin/plymouth quit --retain-splash
ExecStart=/usr/bin/kodi --standalone \$KODI_ARGS
Restart=on-abnormal
RestartSec=5
TimeoutStopSec=20
# колонка важнее: при нехватке процессора Kodi уступает
CPUWeight=60
UNITEOF
  [ -f "$ROOT/etc/jarvis/tv.env" ] || {
    mkdir -p "$ROOT/etc/jarvis"
    printf '# Параметры Kodi для службы jarvis-tv\nKODI_ARGS=--windowing=gbm\n' > "$ROOT/etc/jarvis/tv.env"
  }
  cat > "$TV_WATCH_UNIT" <<'UNITEOF'
[Unit]
Description=JARVIS: сторож телевизора (Kodi только при подключённом мониторе)
After=systemd-user-sessions.service

[Service]
Type=simple
ExecStart=/usr/local/lib/jarvis-speaker/tv-watch
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
UNITEOF
}

install_tv() {
  say "Телевизор: Kodi, логотип при загрузке, сторож HDMI"
  if [ "$TEST_MODE" != 1 ]; then
    if ! command -v kodi >/dev/null; then
      # Kodi большой (сотни МБ с зависимостями): ход виден, чтобы установка не казалась зависшей
      echo "  Скачиваю и ставлю Kodi — на Raspberry Pi это 5–15 минут, ход ниже"
      apt_install -q -o APT::Status-Fd=1 kodi 2>&1 | awk -F: '
        /^(E|W):/ { print "    " $0; fflush(); next }
        /^(dl|pm)status:/ { p = int($3); w = ($1 == "dlstatus") ? "скачивание" : "установка"
          if (w != lw || p >= lp + 5) { printf "    %s %d%%\n", w, p; fflush(); lw = w; lp = p } }' || true
      command -v kodi >/dev/null || { warn "Kodi не установился (sudo apt install kodi — покажет причину): телевизор пропущен"; return; }
    fi
    ok "Kodi $(dpkg-query -W -f='${Version}' kodi 2>/dev/null | sed 's/^[0-9]*://')"
    local pkg
    for pkg in kodi-inputstream-adaptive plymouth cec-utils unzip curl; do
      if apt_install -qq "$pkg" >/dev/null 2>&1; then ok "$pkg"; else warn "$pkg не установился"; fi
    done
    for g in audio video render input; do
      getent group "$g" >/dev/null && usermod -aG "$g" "$SVC_USER"
    done
    ok "Пользователь $SVC_USER добавлен в группы video, render, input (экран, пульт, CEC)"
  fi
  local home kodi a
  home="$(tv_home)"; kodi="$home/.kodi"
  mkdir -p "$kodi/addons" "$kodi/media" "$kodi/userdata"
  for a in "$TV_SRC/kodi/addons/"*/; do
    rm -rf "$kodi/addons/$(basename "$a")"
    cp -a "$a" "$kodi/addons/"
  done
  cp "$TV_SRC/kodi/splash.jpg" "$kodi/media/splash.jpg"
  ok "Дополнения JARVIS для Kodi и заставка запуска: $kodi"
  if [ "$TEST_MODE" != 1 ] && [ ! -d "$kodi/addons/repository.jellyfin.kodi" ]; then
    local tmp; tmp="$(mktemp)"
    if curl -fsSL --max-time 40 -o "$tmp" "$JELLYFIN_REPO_URL" && unzip -qo "$tmp" -d "$kodi/addons"; then
      ok "Репозиторий Jellyfin для Kodi (дополнение Jellyfin колонка поставит сама)"
    else
      warn "Репозиторий Jellyfin не скачан ($JELLYFIN_REPO_URL): Jellyfin можно поставить потом из Kodi"
    fi
    rm -f "$tmp"
  fi
  mkdir -p "$STATE_DIR/tv"
  if [ "$TEST_MODE" != 1 ]; then
    chown -R "$SVC_USER": "$kodi" "$STATE_DIR/tv"
  fi
  tv_units
  tv_plymouth
  [ "$TEST_MODE" = 1 ] || { tv_boot_quiet; tv_console_boot; }
  sysd daemon-reload
  sysd disable getty@tty1.service >/dev/null 2>&1 || true
  sysd enable jarvis-tv-watch.service >/dev/null 2>&1 || warn "не удалось включить jarvis-tv-watch"
  ok "Kodi запускается сам, когда подключён монитор (jarvis-tv-watch)"
  REBOOT=1
}

remove_tv() {
  tv_installed || [ -f "$TV_WATCH_UNIT" ] || return 0
  say "Убираю телевизор (Kodi как программа остаётся: apt remove kodi)"
  sysd disable --now jarvis-tv-watch.service 2>/dev/null || true
  sysd stop jarvis-tv.service 2>/dev/null || true
  rm -f "$TV_UNIT" "$TV_WATCH_UNIT" "$TV_WATCH" "$PLY_DROPIN"
  rmdir "$(dirname "$PLY_DROPIN")" 2>/dev/null || true
  [ -f "$PLY_CONF" ] && sed -i '/^Theme=jarvis$/d' "$PLY_CONF"
  rm -rf "$PLY_DIR"
  [ "$TEST_MODE" = 1 ] || { tv_boot_restore; tv_console_restore; }
  if [ "$TEST_MODE" != 1 ] && command -v update-initramfs >/dev/null && ls /boot/firmware/initramfs* >/dev/null 2>&1; then
    update-initramfs -u >/dev/null 2>&1 || true
  fi
  sysd daemon-reload || true
  sysd enable getty@tty1.service >/dev/null 2>&1 || true
  ok "Телевизор убран: загрузка снова с текстом, вход в консоль на экране"
  REBOOT=1
}
