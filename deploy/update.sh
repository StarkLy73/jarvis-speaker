#!/bin/bash
# Забирает ветку modular с GitHub во второй каталог, переключает ссылку и
# перезапускает службу. Если за 20 секунд не готовы слух, связь и
# воспроизведение, ссылка возвращается на прежнюю копию.
#
#   /home/jarvis/jarvis-speaker/deploy/update.sh
set -eu

REPO="${JARVIS_REPO:-https://github.com/StarkLy73/jarvis-speaker.git}"
BRANCH="${JARVIS_BRANCH:-modular}"
SLOTS=/home/jarvis/jarvis-slots
LINK=/home/jarvis/jarvis-speaker
PATHS="hearing link playback runtime common deploy"
META=/var/lib/jarvis/git.json

as_root() {
  if [ "$(id -u)" -eq 0 ]; then
    "$@"
  else
    sudo "$@"
  fi
}

pick_python() {
  if [ -x /opt/py64/usr/bin/python3.13 ]; then
    echo /opt/py64/usr/bin/python3.13
  else
    command -v python3
  fi
}

clone_into() {
  dest=$1
  rm -rf "$dest"
  mkdir -p "$(dirname "$dest")"
  if ! git clone --depth 1 --filter=blob:none --sparse --branch "$BRANCH" "$REPO" "$dest"; then
    git clone --depth 1 --sparse --branch "$BRANCH" "$REPO" "$dest"
  fi
  git -C "$dest" sparse-checkout set $PATHS
  if [ ! -f "$dest/hearing/models/jarvis.onnx" ] && [ -f /home/jarvis/jarvis-modular/hearing/models/jarvis.onnx ]; then
    mkdir -p "$dest/hearing/models"
    cp -a /home/jarvis/jarvis-modular/hearing/models/*.onnx "$dest/hearing/models/"
  fi
}

wait_ready() {
  since=$1
  i=0
  while [ "$i" -lt 20 ]; do
    i=$((i + 1))
    sleep 1
    if ! as_root systemctl is-active --quiet jarvis-speaker.service; then
      continue
    fi
    log=$(as_root journalctl -u jarvis-speaker --since "$since" -o cat || true)
    ok=0
    for name in hearing link playback; do
      if printf '%s\n' "$log" | grep -q " ${name} готов"; then
        ok=$((ok + 1))
      fi
    done
    if [ "$ok" -eq 3 ]; then
      return 0
    fi
  done
  echo "Служба не подтвердила три модуля:" >&2
  as_root journalctl -u jarvis-speaker --since "$since" -o cat | tail -n 40 >&2 || true
  return 1
}

clear_module_slots() {
  "$1" - <<'PY'
import json
from pathlib import Path
path = Path("/var/lib/jarvis/state.json")
if not path.exists():
    raise SystemExit(0)
data = json.loads(path.read_text(encoding="utf-8"))
for name in ("hearing", "link", "playback"):
    cur = dict(data.get(name) or {})
    cur["current"] = None
    cur["previous"] = None
    cur["probation"] = False
    data[name] = cur
path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
PY
}

if [ "${1:-}" = "--wait-since" ]; then
  wait_ready "$2"
  echo "Слух, связь и воспроизведение готовы"
  exit 0
fi

if [ ! -L "$LINK" ] && [ ! -d "$LINK" ]; then
  echo "Сначала установка: deploy/install.sh" >&2
  exit 1
fi

current=$(basename "$(readlink -f "$LINK")")
case "$current" in
  a) other=b ;;
  b) other=a ;;
  *)
    echo "Ссылка $LINK ведёт не в слот a/b: $current" >&2
    exit 1
    ;;
esac

export GIT_TERMINAL_PROMPT=0
PY=$(pick_python)
incoming=$SLOTS/.incoming
clone_into "$incoming"
SITE=""
case "$PY" in
  /opt/py64/*) SITE=/opt/py64/usr/lib/python3.13/site-packages ;;
esac
export PYTHONPATH="${SITE}${SITE:+:}$incoming"
if ! "$PY" -c "import numpy, onnxruntime, hearing, link, playback, runtime"; then
  rm -rf "$incoming"
  echo "Новая копия не импортируется, текущая остаётся" >&2
  exit 1
fi
if ! (cd "$incoming" && "$PY" -m runtime check); then
  rm -rf "$incoming"
  echo "Контракты новой копии не сходятся, текущая остаётся" >&2
  exit 1
fi

new=$(git -C "$incoming" rev-parse HEAD)
old=$(git -C "$SLOTS/$current" rev-parse HEAD 2>/dev/null || echo none)
if [ "$new" = "$old" ]; then
  rm -rf "$incoming"
  echo "Уже стоит $new"
  exit 0
fi

rm -rf "$SLOTS/$other"
mv "$incoming" "$SLOTS/$other"
ln -sfn "$SLOTS/$other" "$LINK"
clear_module_slots "$PY"
since=$(date -Iseconds)
as_root systemctl restart jarvis-speaker.service
if wait_ready "$since"; then
  mkdir -p "$(dirname "$META")"
  printf '{"current":"%s","previous":"%s","commit":"%s"}\n' "$other" "$current" "$new" >"$META"
  echo "Включена $new. Предыдущая копия: $current ($old)"
  exit 0
fi

echo "Новая копия молчит, возвращаю $current" >&2
ln -sfn "$SLOTS/$current" "$LINK"
clear_module_slots "$PY"
since=$(date -Iseconds)
as_root systemctl restart jarvis-speaker.service
wait_ready "$since" || true
exit 1
