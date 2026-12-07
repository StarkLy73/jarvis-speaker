"""Проверка StatusResolver: приоритеты и тоны. Запуск: python tests/test_status.py"""
import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "speaker"))
from jarvis_speaker.status import StatusResolver  # noqa: E402


def make():
    states, tones = [], []
    r = StatusResolver(on_state=states.append, play=tones.append)
    return r, states, tones


def test_boot_then_no_network():
    r, st, to = make()
    assert r.state == "boot"
    r.update(booted=True)
    assert r.state == "no_network" and to == []       # сети и не было: без тона


def test_any_order_converges():
    """Сеть, связь и загрузка в любом порядке дают одно состояние."""
    import itertools
    steps = [dict(booted=True), dict(net_up=True), dict(link="up")]
    for order in itertools.permutations(steps):
        r, _, _ = make()
        for s in order:
            r.update(**s)
        assert r.state == "ready", (order, r.state)


def test_priorities():
    r, _, _ = make()
    r.update(booted=True, net_up=True, link="up", phase="listen")
    assert r.state == "listen"
    r.update(error_until=time.time() + 5)
    assert r.state == "error"
    r.update(muted=True)
    assert r.state == "muted"
    r.update(link="pending")
    assert r.state == "pending_approval"
    r.update(link="connecting")
    assert r.state == "searching_server"
    r.update(net_up=False)
    assert r.state == "no_network"


def test_sounds():
    r, st, to = make()
    r.update(booted=True, net_up=True)
    assert r.state == "searching_server" and to == []
    r.update(link="pending")
    assert to == ["pairing"]
    r.update(link="up")
    assert to == ["pairing", "connected"]
    r.update(phase="wake")
    assert to[-1] == "ack"
    r.update(phase=None)
    assert r.state == "ready" and to[-1] == "ack"      # из диалога тона нет
    r.update(link="down")
    assert to[-1] == "link_lost"
    r.update(link="up")
    assert to[-1] == "connected"
    r.update(net_up=False)
    assert to[-1] == "net_lost"
    n = len(to)
    r.update(link="down")                               # повтора тонов нет
    assert len(to) == n


def test_error_expires():
    r, _, to = make()
    r.update(booted=True, net_up=True, link="up", error_until=time.time() + 0.2)
    assert r.state == "error" and to[-1] == "error"
    time.sleep(0.3)
    r.refresh()
    assert r.state == "ready" and to[-1] == "error"    # возврат без тона


def test_link_drop_mid_dialog_does_not_flash_ready():
    r, states, _ = make()
    r.update(booted=True, net_up=True, link="up", phase="listen")
    states.clear()
    r.update(link="down", phase=None)          # одно обновление, как в App._abort_turn
    assert states == ["searching_server"], states


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)
