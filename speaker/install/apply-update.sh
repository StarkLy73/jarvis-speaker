#!/usr/bin/env bash
# Помощник обновления колонки JARVIS (запускается от root службой jarvis-speaker-update,
# когда колонка кладёт /var/lib/jarvis/update/request.json).
#
# Колонка уже проверила архив и распаковала его в update/stage/jarvis-speaker. Здесь:
#   1. копия текущей версии в /opt/jarvis-speaker/.prev;
#   2. новые файлы программы (как в install.sh), зависимости — только готовые колёса;
#   3. перезапуск службы и ожидание «здоровья»: новая версия пишет update/health,
#      когда подключилась к серверу;
#   4. нет «здоровья» за HEALTH_TIMEOUT секунд — откат на копию и перезапуск.
# Код из архива от root не запускается: только копирование файлов.
set -uo pipefail

APP_DIR="${JARVIS_APP_DIR:-/opt/jarvis-speaker}"
STATE_DIR="${JARVIS_STATE_DIR:-/var/lib/jarvis}"
CTL="${JARVIS_CTL:-/usr/local/bin/jarvis-speaker}"
SYSTEMCTL="${JARVIS_SYSTEMCTL:-systemctl}"
SERVICE="${JARVIS_SERVICE:-jarvis-speaker}"
HEALTH_TIMEOUT="${JARVIS_HEALTH_TIMEOUT:-120}"
TV_WATCH="${JARVIS_TV_WATCH:-/usr/local/lib/jarvis-speaker/tv-watch}"
PIP="${JARVIS_PIP:-$APP_DIR/venv/bin/pip}"

UPD="$STATE_DIR/update"
REQ="$UPD/request.json"
WORK="$UPD/request.work"
STAGE="$UPD/stage/jarvis-speaker"
PREV="$APP_DIR/.prev"
LOG="$UPD/apply.log"

[ -f "$REQ" ] || exit 0
mv -f "$REQ" "$WORK" || exit 1        # path-юнит больше не сработает на этот запрос
exec >>"$LOG" 2>&1
echo "=== $(date '+%F %T') обновление"

json() {   # json ПОЛЕ — значение строкового поля из запроса (без python от root из архива)
  sed -nE "s/.*\"$1\" *: *\"([^\"]*)\".*/\1/p" "$WORK" | head -n1
}
NEW="$(json version)"
OLD="$(json from)"
SVC_USER="$(stat -c %U "$STATE_DIR")"

result() {   # result ok|fail ТЕКСТ [rolled_back]
  local ok=false rb=false
  [ "$1" = ok ] && ok=true
  [ "${3:-}" = rolled_back ] && rb=true
  local msg="${2//\"/\'}"
  printf '{"ok": %s, "rolled_back": %s, "version": "%s", "from": "%s", "error": "%s", "at": %s}\n' \
    "$ok" "$rb" "$NEW" "$OLD" "$msg" "$(date +%s)" > "$UPD/result.json"
  chown "$SVC_USER" "$UPD/result.json" 2>/dev/null || true
  rm -f "$WORK"
  echo "итог: $1 $2"
}

copy_program() {   # copy_program ИСТОЧНИК (корень пакета)
  local src="$1"
  mkdir -p "$APP_DIR/speaker"
  rm -rf "$APP_DIR/common" "$APP_DIR/speaker/jarvis_speaker" "$APP_DIR/speaker/models" "$APP_DIR/speaker/install"
  cp -a "$src/common" "$APP_DIR/common" &&
  cp -a "$src/speaker/jarvis_speaker" "$src/speaker/models" "$src/speaker/install" "$APP_DIR/speaker/" &&
  cp -a "$src/speaker/requirements.txt" "$src/speaker/requirements-wake.txt" "$APP_DIR/speaker/" &&
  { [ ! -f "$src/speaker/speaker.example.toml" ] || cp -a "$src/speaker/speaker.example.toml" "$APP_DIR/speaker/"; } &&
  chown -R root:root "$APP_DIR/common" "$APP_DIR/speaker" 2>/dev/null
  find "$APP_DIR/common" "$APP_DIR/speaker" -name __pycache__ -prune -exec rm -rf {} + 2>/dev/null
  return 0
}

restart_service() {
  # упавшая несколько раз подряд новая версия упирается в лимит перезапусков systemd
  # (start-limit-hit): без reset-failed прежняя версия после отката не поднялась бы
  $SYSTEMCTL reset-failed "$SERVICE" 2>/dev/null || true
  $SYSTEMCTL restart "$SERVICE"
}

rollback() {
  echo "откат на $OLD"
  if [ -d "$PREV/speaker" ] && [ -d "$PREV/common" ]; then
    copy_program "$PREV"
    [ -f "$PREV/jarvis-speaker.ctl" ] && cp -a "$PREV/jarvis-speaker.ctl" "$CTL"
  fi
  restart_service
}

[ -n "$NEW" ] && [ -d "$STAGE/speaker/jarvis_speaker" ] && [ -f "$STAGE/common/jarvis_proto.py" ] ||
  { result fail "нет распакованного архива"; exit 1; }
grep -q "__version__ = \"$NEW\"" "$STAGE/speaker/jarvis_speaker/__init__.py" ||
  { result fail "версия в архиве не совпала с запросом"; exit 1; }

# 1. копия текущей версии
rm -rf "$PREV"; mkdir -p "$PREV/speaker"
cp -a "$APP_DIR/common" "$PREV/common" &&
cp -a "$APP_DIR/speaker/jarvis_speaker" "$APP_DIR/speaker/models" "$PREV/speaker/" &&
cp -a "$APP_DIR/speaker/requirements.txt" "$PREV/speaker/" ||
  { result fail "не удалось сохранить текущую версию"; exit 1; }
cp -a "$APP_DIR/speaker/requirements-wake.txt" "$PREV/speaker/" 2>/dev/null || touch "$PREV/speaker/requirements-wake.txt"
if [ -d "$APP_DIR/speaker/install" ]; then cp -a "$APP_DIR/speaker/install" "$PREV/speaker/"; else mkdir -p "$PREV/speaker/install"; fi
[ -f "$CTL" ] && cp -a "$CTL" "$PREV/jarvis-speaker.ctl"
echo "текущая версия $OLD сохранена в $PREV"

# 2. зависимости: только если списки изменились, только готовые колёса (без кода установки)
deps_changed=0
cmp -s "$STAGE/speaker/requirements.txt" "$APP_DIR/speaker/requirements.txt" || deps_changed=1
[ -f "$STAGE/speaker/requirements-wake.txt" ] &&
  ! cmp -s "$STAGE/speaker/requirements-wake.txt" "$APP_DIR/speaker/requirements-wake.txt" && deps_changed=1
if [ "$deps_changed" = 1 ]; then
  echo "списки пакетов изменились: pip"
  "$PIP" install -q --disable-pip-version-check --only-binary :all: -r "$STAGE/speaker/requirements.txt" ||
    { result fail "не удалось поставить новые пакеты (нет интернета?) — ничего не менял"; exit 1; }
  if [ -f "$STAGE/speaker/requirements-wake.txt" ]; then
    "$PIP" install -q --disable-pip-version-check --only-binary :all: -r "$STAGE/speaker/requirements-wake.txt" ||
      echo "пакеты кодового слова не обновились (колонка останется с прежними)"
  fi
fi

# Локальная сеть через роутер (0.13.9+). Ставится до перезапуска службы:
# иначе колонка, которой точка доступа не отдаёт прямые кадры соседям,
# не подключится и обновление откатится. Адрес сервера скрипт не содержит.
install_lan_route() {
  local src="$STAGE/speaker/install/lan-via-router.sh"
  [ -f "$src" ] || return 0
  if [ -z "${JARVIS_LAN_BIN:-}" ] && [ "$(id -u)" -ne 0 ]; then
    return 0
  fi
  local bin="${JARVIS_LAN_BIN:-/usr/local/lib/jarvis-speaker/lan-via-router}"
  local disp="${JARVIS_LAN_DISPATCH:-/etc/NetworkManager/dispatcher.d/50-jarvis-lan-via-router}"
  local sudoers="${JARVIS_LAN_SUDOERS:-/etc/sudoers.d/jarvis-lan-route}"
  local old="${JARVIS_LAN_OLD_DISPATCH:-/etc/NetworkManager/dispatcher.d/50-jarvis-via-router}"
  mkdir -p "$(dirname "$bin")" "$(dirname "$disp")" "$(dirname "$sudoers")"
  install -m 755 "$src" "$bin"
  cat > "$disp" <<EOF
#!/bin/sh
case "\$1" in
  lo|docker*|br-*|veth*|tun*|wg*) exit 0 ;;
esac
case "\$2" in
  up|dhcp4-change) ;;
  *) exit 0 ;;
esac
exec "$bin"
EOF
  chmod 755 "$disp"
  rm -f "$old"
  if [ -n "${SVC_USER:-}" ]; then
    printf '%s ALL=(root) NOPASSWD: %s\n' "$SVC_USER" "$bin" > "$sudoers"
    chmod 440 "$sudoers"
  fi
  "$bin" || echo "маршрут локальной сети не поставлен"
}

# 3. новая версия
copy_program "$STAGE" || { rollback; result fail "не удалось скопировать файлы" rolled_back; exit 1; }
install_lan_route
if [ -f "$STAGE/speaker/install/jarvis-speaker" ]; then
  cp "$STAGE/speaker/install/jarvis-speaker" "$CTL" && chmod 755 "$CTL"
fi
rm -f "$UPD/health"
echo "файлы $NEW на месте, перезапускаю службу"
restart_service

# 4. ждём «здоровья»
t=0
while [ "$t" -lt "$HEALTH_TIMEOUT" ]; do
  if [ -f "$UPD/health" ] && grep -qx "$NEW" "$UPD/health"; then
    # сторож телевизора (если телевизор стоит) — только после «здоровья», откатывать нечего
    if [ -f "$TV_WATCH" ] && [ -f "$STAGE/speaker/install/tv/tv-watch.sh" ] &&
       ! cmp -s "$STAGE/speaker/install/tv/tv-watch.sh" "$TV_WATCH"; then
      install -m 755 "$STAGE/speaker/install/tv/tv-watch.sh" "$TV_WATCH" &&
        $SYSTEMCTL try-restart jarvis-tv-watch 2>/dev/null && echo "сторож телевизора обновлён"
    fi
    if [ "$(id -u)" -eq 0 ] && [ -f "$STAGE/speaker/install/apply-update.sh" ]; then
      install -m 755 "$STAGE/speaker/install/apply-update.sh" \
        "${JARVIS_UPDATE_HELPER:-/usr/local/lib/jarvis-speaker/apply-update}"
    fi
    rm -rf "$UPD/stage" "$UPD/update.zip"
    result ok ""
    exit 0
  fi
  sleep 1; t=$((t + 1))
done
rollback
result fail "новая версия $NEW не подключилась к серверу за $HEALTH_TIMEOUT с — вернул $OLD" rolled_back
exit 1
