#!/usr/bin/env bash
# Сторож телевизора JARVIS (служба jarvis-tv-watch, от root).
#
# Монитор или ТВ подключён к HDMI — Kodi (служба jarvis-tv) работает.
# Отключили — Kodi останавливается, но не сразу: многие телевизоры в режиме ожидания
# на миг «пропадают» с HDMI. Без монитора Kodi не запускается вовсе, колонка работает
# как обычно.
#
#   /var/lib/jarvis/tv/off   — телевизор выключен вручную (jarvis-speaker tv off)
#   рабочий стол Linux   — Pi загружается в рабочий стол (graphical.target) или он запущен:
#                          экран у него, Kodi не запускается (jarvis-speaker tv desktop off)
#   JARVIS_TV_GRACE          — сколько секунд ждать после отключения (по умолчанию 600)
set -u

UNIT="${JARVIS_TV_UNIT:-jarvis-tv}"
DRM="${JARVIS_DRM_DIR:-/sys/class/drm}"
OFF="${JARVIS_TV_OFF:-/var/lib/jarvis/tv/off}"
GRACE="${JARVIS_TV_GRACE:-600}"
STEP="${JARVIS_TV_STEP:-3}"
SYSTEMCTL="${JARVIS_SYSTEMCTL:-systemctl}"
ONCE="${1:-}"

connected() {
  local f
  for f in "$DRM"/card*-HDMI-A-*/status; do
    [ -r "$f" ] && [ "$(cat "$f" 2>/dev/null)" = connected ] && return 0
  done
  return 1
}

desktop() {
  [ "$($SYSTEMCTL get-default 2>/dev/null)" = graphical.target ] && return 0
  $SYSTEMCTL is-active --quiet display-manager
}

active() { $SYSTEMCTL is-active --quiet "$UNIT"; }

lost=0          # когда пропал монитор
said_desktop=0  # про рабочий стол пишем в журнал один раз
backoff=0       # Kodi падает: не перезапускаем чаще, чем раз в backoff секунд
next_try=0
while true; do
  now=$(date +%s)
  if [ -e "$OFF" ]; then
    if active; then echo "телевизор выключен вручную: останавливаю Kodi"; $SYSTEMCTL stop "$UNIT"; fi
    lost=0
  elif connected; then
    lost=0
    if ! active && desktop; then
      [ "$said_desktop" = 1 ] || echo "экран занят рабочим столом Linux: Kodi не запускаю (jarvis-speaker tv desktop off)"
      said_desktop=1
    elif ! active && [ "$now" -ge "$next_try" ]; then
      said_desktop=0
      if $SYSTEMCTL is-failed --quiet "$UNIT"; then
        backoff=$(( backoff ? backoff * 2 : 30 )); [ "$backoff" -gt 600 ] && backoff=600
        echo "Kodi завершился с ошибкой; следующая попытка через $backoff с"
        $SYSTEMCTL reset-failed "$UNIT" 2>/dev/null
        next_try=$(( now + backoff ))
      else
        echo "монитор подключён: запускаю Kodi"
        $SYSTEMCTL start --no-block "$UNIT"
        next_try=$(( now + 20 ))
      fi
    elif active; then
      backoff=0
    fi
  else
    if active; then
      [ "$lost" -eq 0 ] && { lost=$now; echo "монитор отключён: Kodi остановится через $GRACE с, если он не вернётся"; }
      if [ $(( now - lost )) -ge "$GRACE" ]; then
        echo "монитора нет $GRACE с: останавливаю Kodi"
        $SYSTEMCTL stop "$UNIT"
        lost=0
      fi
    else
      lost=0
    fi
  fi
  [ -n "$ONCE" ] && exit 0
  sleep "$STEP"
done
