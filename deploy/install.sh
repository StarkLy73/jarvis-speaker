#!/bin/bash
# Ставит колонку с GitHub и включает её при загрузке.
#
#   curl -fsSL -o /tmp/jarvis-install.sh \
#     https://raw.githubusercontent.com/StarkLy73/jarvis-speaker/modular/deploy/install.sh
#   bash /tmp/jarvis-install.sh
#
# Код лежит в /home/jarvis/jarvis-slots/a|b, ссылка /home/jarvis/jarvis-speaker
# смотрит на текущую копию. Состояние и токен — в /var/lib/jarvis, git их не трогает.
set -eu

REPO="${JARVIS_REPO:-https://github.com/StarkLy73/jarvis-speaker.git}"
BRANCH="${JARVIS_BRANCH:-modular}"
SLOTS=/home/jarvis/jarvis-slots
LINK=/home/jarvis/jarvis-speaker
STATE=/var/lib/jarvis
ENV_FILE=/etc/jarvis/speaker.env
UNIT=/etc/systemd/system/jarvis-speaker.service
PATHS="hearing link playback runtime common deploy"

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

if ! command -v git >/dev/null 2>&1; then
  as_root apt-get update
  as_root apt-get install -y git ca-certificates
fi

export GIT_TERMINAL_PROMPT=0
PY=$(pick_python)
SITE=""
case "$PY" in
  /opt/py64/*) SITE=/opt/py64/usr/lib/python3.13/site-packages ;;
esac

mkdir -p "$SLOTS"
if [ -e "$LINK" ] && [ ! -L "$LINK" ]; then
  echo "$LINK уже каталог, установку не продолжаю" >&2
  exit 1
fi
if [ ! -d "$SLOTS/a/.git" ]; then
  clone_into "$SLOTS/a"
fi
ln -sfn "$SLOTS/a" "$LINK"

as_root mkdir -p /etc/jarvis "$STATE"
as_root chown jarvis:jarvis "$STATE"
if [ ! -f "$ENV_FILE" ]; then
  tmp=$(mktemp)
  {
    echo "PYTHONUNBUFFERED=1"
    echo "PYTHONIOENCODING=utf-8"
    if [ -n "$SITE" ]; then
      echo "PYTHONPATH=$SITE"
    fi
    echo "JARVIS_HOME=$STATE"
    echo "JARVIS_SERVER=${JARVIS_SERVER:-192.168.1.74:8765}"
    echo "JARVIS_PLAYBACK=${JARVIS_PLAYBACK:-plughw:Headphones}"
  } >"$tmp"
  as_root cp "$tmp" "$ENV_FILE"
  rm -f "$tmp"
fi

src="$LINK/deploy/jarvis-speaker.service"
if [ ! -f "$src" ]; then
  echo "В копии нет $src" >&2
  exit 1
fi
unit=$(mktemp)
sed "s|@PYTHON@|$PY|g" "$src" >"$unit"
as_root cp "$unit" "$UNIT"
rm -f "$unit"

as_root tee /etc/sudoers.d/jarvis-speaker >/dev/null <<'EOF'
jarvis ALL=(root) NOPASSWD: /bin/systemctl restart jarvis-speaker.service, /usr/bin/systemctl restart jarvis-speaker.service, /bin/systemctl is-active --quiet jarvis-speaker.service, /usr/bin/systemctl is-active --quiet jarvis-speaker.service, /bin/journalctl -u jarvis-speaker *, /usr/bin/journalctl -u jarvis-speaker *
EOF
as_root chmod 440 /etc/sudoers.d/jarvis-speaker

export PYTHONPATH="${SITE}${SITE:+:}$LINK"
if ! "$PY" -c "import numpy, onnxruntime, hearing, link, playback, runtime"; then
  echo "Интерпретатор $PY не видит модули колонки" >&2
  exit 1
fi
(cd "$LINK" && "$PY" -m runtime check)

for old in hearing-test jarvis-modular; do
  if systemctl cat "$old.service" >/dev/null 2>&1; then
    as_root systemctl disable --now "$old.service" || true
  fi
done

as_root systemctl daemon-reload
as_root systemctl enable jarvis-speaker.service
since=$(date -Iseconds)
as_root systemctl restart jarvis-speaker.service
bash "$LINK/deploy/update.sh" --wait-since "$since"
echo "Колонка установлена: $LINK → $(readlink -f "$LINK")"
