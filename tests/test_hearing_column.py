"""Настройки speaker.toml для отдельного слуха. Запуск: python tests/test_hearing_column.py"""
import importlib.util
import os
import sys
import tempfile

ROOT = os.path.join(os.path.dirname(__file__), "..")
SPEC = importlib.util.spec_from_file_location(
    "hearing_column", os.path.join(ROOT, "hearing", "column.py"))
column = importlib.util.module_from_spec(SPEC)
sys.modules["hearing_column"] = column
SPEC.loader.exec_module(column)


def test_hw_device():
    dev, card = column.hw_device("plughw:CARD=seeed4micvoicec,DEV=0")
    assert (dev, card) == ("hw:seeed4micvoicec,0", "seeed4micvoicec")
    dev, card = column.hw_device("plughw:2,0")
    assert (dev, card) == ("hw:2,0", "2")
    dev, card = column.hw_device("hw:seeed4micvoicec,0")
    assert (dev, card) == ("hw:seeed4micvoicec,0", "seeed4micvoicec")


def test_toml_maps_column_keys():
    text = """
[audio]
mic = "plughw:CARD=seeed4micvoicec,DEV=0"

[wake]
models = ["hey_jarvis"]
threshold = 0.42
min_threshold = 0.55
patience = 1
min_patience = 2
scout = 0.2
model_dir = ""

[leds]
enabled = false

[aec]
enabled = false
"""
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "speaker.toml")
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)
        cfg = column.load(path)
    assert cfg.device == "hw:seeed4micvoicec,0"
    assert cfg.card == "seeed4micvoicec"
    assert cfg.words == ["hey_jarvis"]
    assert cfg.threshold == 0.55
    assert cfg.patience == 2
    assert cfg.scout == 0.2
    assert cfg.leds is False
    assert cfg.aec is False
    assert cfg.model_dir


def test_missing_model_does_not_replace_hearing_word():
    text = """
[wake]
models = ["no_such_word"]
model_dir = "."
"""
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "speaker.toml")
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)
        cfg = column.load(path)
    assert cfg.words is None


def test_missing_file_leaves_hearing_defaults():
    cfg = column.load(os.path.join(tempfile.gettempdir(), "no-such-speaker.toml"))
    assert cfg.path is None
    assert cfg.device is None
    assert cfg.words is None
    assert cfg.threshold is None
    assert cfg.patience is None
    assert cfg.scout is None
    assert cfg.leds is None
    assert cfg.aec is None


if __name__ == "__main__":
    test_hw_device()
    test_toml_maps_column_keys()
    test_missing_file_leaves_hearing_defaults()
    print("ok")
