#!/bin/sh
# Локальная сеть через роутер, а не прямым ARP.
#
# 22.11.2026, гостиная после переноса в другую розетку: Wi-Fi и интернет есть,
# шлюз пингуется, а до сервера и до второй колонки ядро отвечает
# «No route to host». ARP на их адреса остаётся пустым. Пакет с уже подставленным
# MAC сервера тоже уходит в пустоту. Тот же пакет на MAC роутера роутер
# пересылает, и TCP до сервера открывается.
#
# Точка доступа в этой точке не отдаёт станции прямые кадры другим устройствам
# локальной сети. Шлюз при этом жив. Маршрут подсети через шлюз с метрикой 50
# перекрывает kernel-маршрут «сразу в эфир» (обычно метрика 600): любой адрес
# этой сети, в том числе новый адрес сервера, уходит на роутер.
#
# Адрес сервера и адрес сети здесь не записаны. Берутся текущий default и
# подсеть того же интерфейса. Смена IP сервера, шлюза или самой подсети
# подхватывается заново при каждом запуске.
#
# Ограничение: UDP-broadcast «JARVIS?» роутер так не пересылает. Пустой
# server.host по-прежнему зависит от прямого широковещания. Поиск сервера
# без записанного адреса — отдельная задача.
#
# В тесте команда ip подменяется: JARVIS_IP=/path/to/fake-ip
set -eu
IP="${JARVIS_IP:-ip}"

"$IP" -4 route show | awk '
$1 == "default" && $2 == "via" {
  gw = $3
  for (i = 1; i <= NF; i++) if ($i == "dev") defdev = $(i + 1)
  next
}
$1 ~ /^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+\/[0-9]+$/ && $2 == "dev" {
  metric = 0
  dev = $3
  for (i = 1; i <= NF; i++) if ($i == "metric") metric = $(i + 1) + 0
  key = $1 SUBSEP dev
  if (!(key in metric_of) || metric < metric_of[key]) {
    metric_of[key] = metric
    nets[key] = $1
    devs[key] = dev
  }
}
END {
  if (gw == "" || defdev == "") exit 0
  for (key in metric_of) {
    if (devs[key] != defdev) continue
    if (metric_of[key] <= 50) continue
    print nets[key], gw, defdev
  }
}
' | while read -r net gw dev; do
  have=$("$IP" route show "$net" 2>/dev/null | grep -F "via $gw" | grep -F "metric 50" || true)
  if [ -n "$have" ]; then
    continue
  fi
  "$IP" route replace "$net" via "$gw" dev "$dev" onlink metric 50
  echo "$net via $gw dev $dev"
done
