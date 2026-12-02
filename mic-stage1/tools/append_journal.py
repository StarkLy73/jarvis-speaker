#!/usr/bin/env python3
"""Добавляет одну строку в журнал оценки эхоподавления по metrics.csv этапа 1.

ERLE здесь не считается: подавителя эха в тракте ещё нет.
Для сценария с музыкой пишется запас эха над тишиной — база для будущего ERLE.
"""

from __future__ import annotations

import argparse
import csv
import math
import re
from datetime import datetime, timezone
from pathlib import Path

COLUMNS = [
    "id",
    "utc",
    "scenario",
    "music",
    "capture_device",
    "playback_device",
    "format",
    "rate_hz",
    "period_frames",
    "buffer_frames",
    "duration_s",
    "blocks",
    "sequence_gaps",
    "xruns",
    "queue_drops",
    "rms_m1",
    "rms_m2",
    "rms_m3",
    "rms_m4",
    "peak_m1",
    "peak_m2",
    "peak_m3",
    "peak_m4",
    "echo_over_noise_db_m1",
    "echo_over_noise_db_m2",
    "echo_over_noise_db_m3",
    "echo_over_noise_db_m4",
    "erle_db",
    "playback_state_during_capture",
    "capture_state_during_capture",
    "notes",
]


def mean(values: list[float]) -> float:
    return sum(values) / len(values) if values else math.nan


def load_metrics(path: Path) -> dict:
    with path.open(newline="") as handle:
        rows = list(csv.DictReader(handle))
    if not rows:
        raise SystemExit(f"пустой {path}")
    sequences = [int(row["sequence"]) for row in rows]
    gaps = sum(1 for left, right in zip(sequences, sequences[1:]) if right != left + 1)
    frames = sum(int(row["frames"]) for row in rows)
    rms = []
    peak = []
    for index in range(1, 5):
        rms.append(mean([float(row[f"rms_m{index}"]) for row in rows]))
        peak.append(max(float(row[f"peak_m{index}"]) for row in rows))
    return {
        "blocks": len(rows),
        "gaps": gaps,
        "duration_s": frames / 48000.0,
        "xruns": int(rows[-1]["xruns_total"]),
        "drops": int(rows[-1]["queue_drops_total"]),
        "rms": rms,
        "peak": peak,
    }


def parse_alsa(log_text: str) -> dict:
    def grab(label: str) -> str:
        match = re.search(rf"{label}:\s+(.+)", log_text)
        return match.group(1).strip() if match else ""

    period = re.search(r"period:\s+(\d+)", log_text)
    buffer = re.search(r"buffer:\s+(\d+)", log_text)
    return {
        "rate": grab("rate").split()[0] if grab("rate") else "",
        "format": grab("format"),
        "period": period.group(1) if period else "",
        "buffer": buffer.group(1) if buffer else "",
    }


def proc_state(text: str, marker: str) -> str:
    chunk = text.split(marker, 1)
    if len(chunk) < 2:
        return ""
    body = chunk[1]
    end = body.find("\n===")
    if end >= 0:
        body = body[:end]
    match = re.search(r"^state:\s+(\S+)", body, re.MULTILINE)
    if match:
        return match.group(1)
    if re.search(r"^closed\s*$", body, re.MULTILINE):
        return "closed"
    return ""


def read_rows(path: Path) -> list[dict[str, str]]:
    if not path.exists():
        return []
    with path.open(newline="") as handle:
        return list(csv.DictReader(handle))


def echo_over_noise(music: list[float], silence: list[float]) -> list[str]:
    out = []
    for mic, quiet in zip(music, silence):
        if quiet <= 0 or mic <= 0:
            out.append("")
            continue
        out.append(f"{20.0 * math.log10(mic / quiet):.2f}")
    return out


def write_markdown(path: Path, rows: list[dict[str, str]]) -> None:
    lines = [
        "# Журнал оценки эхоподавления",
        "",
        "Этап 1 снимает четыре канала AC108 и не меняет звук динамика.",
        "Подавителя эха в тракте ещё нет, поэтому колонка ERLE пустая.",
        "Пока динамик играет, в журнал пишется запас уровня эха над тишиной:",
        "`20·log10(RMS_музыка / RMS_тишина)` по каждому каналу.",
        "Это не ERLE. ERLE появится на этапе 4 как отношение мощности эха",
        "до подавления к остатку после подавления, только на отрезках без речи пользователя.",
        "",
        "Каналы M1–M4 здесь — порядок ALSA (0…3), не проверенная геометрия корпуса.",
        "Физическое соответствие разъёмам ещё не снято.",
        "",
        "Условия зачёта этапа 1: 4 канала, 48000 Гц, S32_LE, разрывов sequence нет,",
        "queue drops = 0, XRUN = 0, и в это же время динамик может играть.",
        "",
        "| id | сценарий | длительность, с | XRUN | drops | разрывы | RMS M1…M4 | эхо над тишиной, дБ | ERLE, дБ | динамик во время захвата |",
        "| --- | --- | ---: | ---: | ---: | ---: | --- | --- | --- | --- |",
    ]
    for row in rows:
        rms = ", ".join(row[f"rms_m{i}"] for i in range(1, 5))
        echo = ", ".join(row[f"echo_over_noise_db_m{i}"] or "—" for i in range(1, 5))
        lines.append(
            "| {id} | {scenario} | {duration_s} | {xruns} | {queue_drops} | {sequence_gaps} | {rms} | {echo} | {erle} | {play} |".format(
                id=row["id"],
                scenario=row["scenario"],
                duration_s=row["duration_s"],
                xruns=row["xruns"],
                queue_drops=row["queue_drops"],
                sequence_gaps=row["sequence_gaps"],
                rms=rms,
                echo=echo,
                erle=row["erle_db"] or "—",
                play=row["playback_state_during_capture"] or "—",
            )
        )
    lines.append("")
    path.write_text("\n".join(lines), encoding="utf-8")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--scenario", required=True)
    parser.add_argument("--stamp", required=True)
    parser.add_argument("--record", required=True)
    parser.add_argument("--music", default="")
    parser.add_argument("--journal", required=True)
    parser.add_argument("--markdown", required=True)
    args = parser.parse_args()

    record = Path(args.record)
    metrics = load_metrics(record / "metrics.csv")
    log_text = (record / "run.log").read_text(encoding="utf-8", errors="replace")
    during = (record / "alsa_during.txt").read_text(encoding="utf-8", errors="replace")
    alsa = parse_alsa(log_text)
    journal = Path(args.journal)
    rows = read_rows(journal)

    silence = next(
        (row for row in reversed(rows) if row["scenario"].startswith("silence")),
        None,
    )
    echo = ["", "", "", ""]
    notes = "AEC нет в тракте этапа 1. ERLE не измерялся."
    if not args.scenario.startswith("silence"):
        if silence is None:
            notes += " Нет строки тишины, запас эха не посчитан."
        else:
            echo = echo_over_noise(
                metrics["rms"],
                [float(silence[f"rms_m{i}"]) for i in range(1, 5)],
            )
            notes += " Запас эха над тишиной посчитан по среднему RMS."

    row = {
        "id": f"{args.stamp}-{args.scenario}",
        "utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "scenario": args.scenario,
        "music": args.music,
        "capture_device": "hw:1,0",
        "playback_device": "plughw:Headphones" if args.music else "",
        "format": alsa["format"],
        "rate_hz": alsa["rate"],
        "period_frames": alsa["period"],
        "buffer_frames": alsa["buffer"],
        "duration_s": f"{metrics['duration_s']:.2f}",
        "blocks": str(metrics["blocks"]),
        "sequence_gaps": str(metrics["gaps"]),
        "xruns": str(metrics["xruns"]),
        "queue_drops": str(metrics["drops"]),
        "erle_db": "",
        "playback_state_during_capture": proc_state(during, "card0 playback status"),
        "capture_state_during_capture": proc_state(during, "card1 capture status"),
        "notes": notes,
    }
    for index, value in enumerate(metrics["rms"], start=1):
        row[f"rms_m{index}"] = f"{value:.8f}"
    for index, value in enumerate(metrics["peak"], start=1):
        row[f"peak_m{index}"] = f"{value:.8f}"
    for index, value in enumerate(echo, start=1):
        row[f"echo_over_noise_db_m{index}"] = value

    rows.append(row)
    journal.parent.mkdir(parents=True, exist_ok=True)
    with journal.open("w", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=COLUMNS)
        writer.writeheader()
        writer.writerows(rows)
    write_markdown(Path(args.markdown), rows)
    print(
        f"journal {row['id']} blocks={row['blocks']} gaps={row['sequence_gaps']} "
        f"xruns={row['xruns']} drops={row['queue_drops']} "
        f"capture={row['capture_state_during_capture']} "
        f"playback={row['playback_state_during_capture']}"
    )


if __name__ == "__main__":
    main()
