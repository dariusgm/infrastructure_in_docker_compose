"""State shared by the web app and the sidecar worker: control and status files in the state dir.

control.json is written by the web app, read by the worker:
    enabled       false = no transfers, a running pass is stopped
    pass_request  counter; each "start" increases it
    override      temporary speed {"mbit": float, "until": unix time} or null

status.json is written by the worker, read by the web app.
"""
from __future__ import annotations

import json
import os
import re
import time
from dataclasses import dataclass
from pathlib import Path

CONTROL_FILE = "control.json"
STATUS_FILE = "status.json"
DEFAULT_CONTROL = {"enabled": False, "pass_request": 0, "override": None}
PAUSE = "pause"          # transfer off: the rclone process is stopped, not limited
MAX_MBIT = 100.0         # sanity limit for the form


def read_json(path: Path, default: dict) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return dict(default)


def write_json_atomic(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / (path.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def load_control(state: Path) -> dict:
    ctl = {**DEFAULT_CONTROL, **read_json(state / CONTROL_FILE, DEFAULT_CONTROL)}
    return ctl


def save_control(state: Path, ctl: dict) -> None:
    write_json_atomic(state / CONTROL_FILE, ctl)


def load_status(state: Path) -> dict:
    return read_json(state / STATUS_FILE, {})


def save_status(state: Path, status: dict) -> None:
    status = {**status, "updated": time.time()}
    write_json_atomic(state / STATUS_FILE, status)


# --- speed -----------------------------------------------------------------

def parse_timetable(spec: str) -> list[tuple[int, str]]:
    """'07:00,80k 23:00,off' -> [(420, '80k'), (1380, 'off')], sorted by time of day.

    The same format as rclone --bwlimit. Rates are rclone rates ('80k', '10M', 'off')."""
    entries = []
    for part in spec.split():
        match = re.fullmatch(r"(\d{1,2}):(\d{2}),(\S+)", part)
        if not match:
            raise ValueError(f"Bad bandwidth schedule entry: {part!r} (expected HH:MM,rate)")
        hour, minute, rate = int(match.group(1)), int(match.group(2)), match.group(3)
        if hour > 23 or minute > 59:
            raise ValueError(f"Bad time in bandwidth schedule: {part!r}")
        entries.append((hour * 60 + minute, rate))
    if not entries:
        raise ValueError("Empty bandwidth schedule")
    return sorted(entries)


def scheduled_rate(timetable: list[tuple[int, str]], minute_of_day: int) -> str:
    """The rate of the last entry that has started. Before the first entry the last one applies, as in rclone."""
    current = timetable[-1][1]
    for start, rate in timetable:
        if start <= minute_of_day:
            current = rate
    return current


def mbit_to_rclone(mbit: float) -> str:
    """Megabit per second to rclone's KiB/s. 1 Mbit/s = 1,000,000 / 8 / 1024 KiB/s."""
    kib = round(mbit * 1_000_000 / 8 / 1024)
    return f"{max(kib, 1)}k"


@dataclass(frozen=True)
class Speed:
    rate: str     # rclone rate, "off", or PAUSE
    source: str   # "schedule" or "override"


def effective_speed(timetable: list[tuple[int, str]], override: dict | None, now: float, minute_of_day: int) -> Speed:
    if override and now < float(override.get("until", 0)):
        mbit = float(override["mbit"])
        if mbit <= 0:
            return Speed(PAUSE, "override")
        return Speed(mbit_to_rclone(mbit), "override")
    return Speed(scheduled_rate(timetable, minute_of_day), "schedule")


def schedule_from_control(control: dict, default_spec: str) -> list[tuple[int, str]]:
    """The schedule set on the web page, or the default from the environment when none is set."""
    raw = control.get("schedule")
    if raw:
        return sorted((int(minute), str(rate)) for minute, rate in raw)
    return parse_timetable(default_spec)


def rate_from_form(value: str) -> str:
    """Form value in Mbit/s: empty = unlimited, 0 = pause, otherwise a rclone rate."""
    value = value.strip()
    if value == "":
        return "off"
    mbit = validate_mbit(value)
    return PAUSE if mbit == 0 else mbit_to_rclone(mbit)


def format_rate(rate: str) -> str:
    if rate == PAUSE:
        return "pause (0)"
    if rate == "off":
        return "unlimited"
    match = re.fullmatch(r"(\d+)k", rate)
    if match:
        mbit = int(match.group(1)) * 1024 * 8 / 1_000_000
        return f"{mbit:.2f} Mbit/s"
    return rate


def format_minute(minute: int) -> str:
    return f"{minute // 60:02d}:{minute % 60:02d}"


def validate_mbit(value: str) -> float:
    try:
        mbit = float(value.replace(",", "."))
    except ValueError:
        raise ValueError("Speed must be a number in Mbit/s. 0 turns the transfer off.")
    if mbit < 0 or mbit > MAX_MBIT:
        raise ValueError(f"Speed must be between 0 and {MAX_MBIT:g} Mbit/s.")
    return mbit
