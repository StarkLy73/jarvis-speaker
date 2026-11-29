"""Контракты шины. Цифра в имени меняется только вместе с формой сообщения.

Пока соседний модуль не объявил новую цифру в своём манифесте,
обновление, которое её требует, не включается. Старый модуль остаётся текущим.
"""

BUS = "bus/1"
HEARING = "hearing/1"
LINK = "link/1"
PLAYBACK = "playback/1"

# hearing → поток up → link
TURN_OPEN = "turn_open"     # turn, word, azimuth_deg, rate, channels, format
TURN_CLOSE = "turn_close"   # turn, reason: pause|reject|local|server|hearing|eos

# link → шина → hearing
# turn_close с reason=server

# hearing → шина → playback
DUCK = "duck"               # seconds
RESTORE = "restore"         # seconds

# link → поток down → playback
PLAY = "play"               # play, kind: tts|media, rate, channels, format
STOP = "stop"               # play; play="*" гасит текущее

# playback → шина → link
PLAY_DONE = "play_done"     # play, reason: eof|stop|error|next

# link → шина → playback
VOLUME = "volume"           # value 0..1

# сервер → link → ядро. Соседи эти сообщения не видят.
# module_begin   name, version, sha256
# module_part    name, part, parts, data (base64, до 512 КБ)
# module_apply   name
# module_cancel  name
# link → сервер: module_status  name, state: receiving|staged|failed|busy|idle

# ядро → модуль
PEER_DOWN = "peer_down"     # name
SHUTDOWN = "shutdown"

# модуль → ядро
HELLO = "hello"             # name, version, provides
READY = "ready"
WELCOME = "welcome"
