#!/usr/bin/env python3
"""Web page for the NAS backup: progress, speed, start and stop.

Plain HTML with the browser's default styling. Served on an internal port; nginx in front of
it asks for the login (see README.md). The worker (worker.py) does the transfers.
"""
from __future__ import annotations

import logging
import os
import re
import sys
import time
from pathlib import Path

from flask import Flask, redirect, render_template_string, request, url_for, jsonify

import control as ctl
import manifest as mf
import nas_backup as nb

log = logging.getLogger("web")

PAGE = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <meta http-equiv="refresh" content="15">
  <title>NAS backup</title>
</head>
<body>
  <h1>NAS backup to Internxt</h1>

  <h2>Status</h2>
  <table>
    <tr><th align="left">State</th><td>{{ state }}</td></tr>
    <tr><th align="left">Current step</th><td>{{ current or "-" }}</td></tr>
    <tr><th align="left">Last pass</th><td>{{ last_result or "-" }}{% if last_end %} at {{ last_end }}{% endif %}</td></tr>
    <tr><th align="left">Next pass</th><td>{{ next_pass or "-" }}</td></tr>
    <tr><th align="left">Error</th><td>{{ error or "-" }}</td></tr>
    <tr><th align="left">Status updated</th><td>{{ updated or "-" }}</td></tr>
  </table>
  <form method="post" action="{{ url_for('start') }}" style="display:inline">
    <button type="submit">Start</button>
  </form>
  <form method="post" action="{{ url_for('stop') }}" style="display:inline">
    <button type="submit">Stop</button>
  </form>

  <h2>Upload speed</h2>
  <table>
    <tr><th align="left">Now</th><td>{{ speed_text }}</td></tr>
    <tr><th align="left">Schedule</th><td>{{ schedule }} (Berlin time)</td></tr>
    <tr><th align="left">Temporary override</th><td>{{ override_text }}</td></tr>
  </table>

  <h3>Schedule (Berlin time)</h3>
  <p>Each row sets the speed from its time until the next row's time. The last row applies until the first row's time. Empty speed = unlimited, 0 = transfer off.</p>
  <form method="post" action="{{ url_for('schedule') }}">
    <table>
      <tr><th align="left">From</th><th align="left">Speed in Mbit/s</th></tr>
      {% for row in schedule_rows %}
      <tr>
        <td><input type="time" name="time" value="{{ row.time }}" required></td>
        <td><input type="text" inputmode="decimal" name="mbit" pattern="[0-9]*[.,]?[0-9]*" value="{{ row.mbit }}" placeholder="unlimited" title="Mbit/s, e.g. 0.6"></td>
      </tr>
      {% endfor %}
    </table>
    <button type="submit">Save schedule</button>
  </form>
  <form method="post" action="{{ url_for('schedule_reset') }}">
    <button type="submit">Reset schedule to default</button>
  </form>
  <form method="post" action="{{ url_for('speed') }}">
    <label>Speed in Mbit/s <input type="text" inputmode="decimal" name="mbit" pattern="[0-9]*[.,]?[0-9]*" value="0.6" title="Mbit/s, e.g. 0.6. Maximum {{ max_mbit }}" required></label>
    <label>for <input type="number" name="minutes" min="1" max="1440" step="1" value="60" required> minutes</label>
    <button type="submit">Set</button>
  </form>
  <p>0 turns the transfer off (the running upload is paused). Set a new value to resume.</p>
  {% if override %}
  <form method="post" action="{{ url_for('speed_clear') }}">
    <button type="submit">Clear override, back to schedule</button>
  </form>
  {% endif %}
  {% if message %}<p><strong>{{ message }}</strong></p>{% endif %}

  <h2>Progress per folder</h2>
  <table border="1" cellpadding="4">
    <tr>
      <th align="left">Folder</th><th>Files on NAS</th><th>Uploaded (manifest)</th>
      <th>Files done</th><th>Size uploaded</th><th>Size total</th><th>Last manifest update</th>
    </tr>
    {% for r in rows %}
    <tr>
      <td>{{ r.name }}</td>
      <td align="right">{{ r.files_total if r.files_total is not none else "not scanned yet" }}</td>
      <td align="right">{{ r.files_done }}</td>
      <td align="right">{{ "%.1f" % r.percent if r.percent is not none else "-" }} %</td>
      <td align="right">{{ r.bytes_done }}</td>
      <td align="right">{{ r.bytes_total or "-" }}</td>
      <td>{{ r.manifest_updated or "-" }}</td>
    </tr>
    {% endfor %}
  </table>
  <p>Uploaded counts the entries of the local manifest, which only lists files whose upload succeeded.</p>
</body>
</html>
"""


def _schedule_rows(timetable: list[tuple[int, str]]) -> list[dict]:
    """Rows for the schedule form, with Mbit/s values (empty = unlimited, 0 = off)."""
    rows = []
    for minute, rate in timetable:
        if rate == "off":
            mbit = ""
        elif rate == ctl.PAUSE:
            mbit = "0"
        else:
            match = re.fullmatch(r"(\d+)k", rate)
            mbit = f"{int(match.group(1)) * 1024 * 8 / 1_000_000:.2f}" if match else ""
        rows.append({"time": ctl.format_minute(minute), "mbit": mbit})
    return rows


def fmt_time(ts: float | None) -> str | None:
    if not ts:
        return None
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts))


class ManifestCounter:
    """Counts manifest entries and their sizes. Re-reads a manifest only when its file changed."""

    def __init__(self):
        self._cache: dict[Path, tuple[float, int, int]] = {}

    def counts(self, path: Path) -> tuple[int, int, float | None]:
        if not path.exists():
            return 0, 0, None
        mtime = path.stat().st_mtime
        cached = self._cache.get(path)
        if cached and cached[0] == mtime:
            return cached[1], cached[2], mtime
        files = mf.load(path) or {}
        total = sum(size for size, _ in files.values())
        self._cache[path] = (mtime, len(files), total)
        return len(files), total, mtime


def create_app(cfg: nb.Config) -> Flask:
    app = Flask(__name__)
    state = cfg.log_dir
    counter = ManifestCounter()

    def page(message: str | None = None):
        now = time.time()
        status = ctl.load_status(state)
        control = ctl.load_control(state)
        timetable = ctl.schedule_from_control(control, cfg.bwlimit)
        speed = ctl.effective_speed(timetable, control.get("override"), now,
                                    time.localtime(now).tm_hour * 60 + time.localtime(now).tm_min)
        sources_status = status.get("sources", {})

        rows = []
        for src in cfg.sources:
            done, done_bytes, manifest_mtime = counter.counts(nb.manifest_path(cfg, src))
            scanned = sources_status.get(src.name, {})
            total_files = scanned.get("files")
            total_bytes = scanned.get("bytes")
            percent = (100.0 * done / total_files) if total_files else None
            rows.append({
                "name": src.name,
                "files_total": total_files,
                "files_done": done,
                "percent": percent,
                "bytes_done": nb.human(done_bytes),
                "bytes_total": nb.human(total_bytes) if total_bytes is not None else None,
                "manifest_updated": fmt_time(manifest_mtime),
            })

        override = control.get("override")
        override_text = "none"
        if override and now < float(override.get("until", 0)):
            override_text = f"{float(override['mbit']):g} Mbit/s until {fmt_time(float(override['until']))}"

        return render_template_string(
            PAGE,
            state=status.get("state", "unknown") + ("" if control["enabled"] else " (stopped by you)"),
            current=status.get("current"),
            last_result=status.get("last_result"),
            last_end=fmt_time(status.get("last_pass_end")),
            next_pass=fmt_time(status.get("next_pass")),
            error=status.get("error"),
            updated=fmt_time(status.get("updated")),
            speed_text=ctl.format_rate(speed.rate) + ("" if speed.rate == ctl.PAUSE else f", from {speed.source}"),
            schedule=", ".join(f"from {ctl.format_minute(m)} {ctl.format_rate(r)}" for m, r in timetable),
            schedule_rows=_schedule_rows(timetable),
            override=override and now < float(override.get("until", 0)),
            override_text=override_text,
            max_mbit=ctl.MAX_MBIT,
            rows=rows,
            message=message,
        )

    @app.get("/")
    def index():
        return page(request.args.get("message"))

    @app.post("/start")
    def start():
        control = ctl.load_control(state)
        control["enabled"] = True
        control["pass_request"] = int(control.get("pass_request", 0)) + 1
        ctl.save_control(state, control)
        return redirect(url_for("index", message="Start requested"))

    @app.post("/stop")
    def stop():
        control = ctl.load_control(state)
        control["enabled"] = False
        ctl.save_control(state, control)
        return redirect(url_for("index", message="Stop requested. A running upload stops after its current step."))

    @app.post("/speed")
    def speed():
        try:
            mbit = ctl.validate_mbit(request.form.get("mbit", ""))
            minutes = int(request.form.get("minutes", "60"))
            if not 1 <= minutes <= 1440:
                raise ValueError("Duration must be between 1 and 1440 minutes.")
        except ValueError as exc:
            return redirect(url_for("index", message=str(exc)))
        control = ctl.load_control(state)
        control["override"] = {"mbit": mbit, "until": time.time() + minutes * 60}
        ctl.save_control(state, control)
        text = "Transfer off (0)" if mbit == 0 else f"Speed set to {mbit:g} Mbit/s"
        return redirect(url_for("index", message=f"{text} for {minutes} minutes"))

    @app.post("/schedule")
    def schedule():
        times = request.form.getlist("time")
        mbits = request.form.getlist("mbit")
        try:
            rows = []
            for t, m in zip(times, mbits):
                match = re.fullmatch(r"(\d{1,2}):(\d{2})", t.strip())
                if not match or int(match.group(1)) > 23 or int(match.group(2)) > 59:
                    raise ValueError(f"Bad time: {t!r}")
                rows.append([int(match.group(1)) * 60 + int(match.group(2)), ctl.rate_from_form(m)])
            if not rows:
                raise ValueError("The schedule needs at least one row.")
        except ValueError as exc:
            return redirect(url_for("index", message=str(exc)))
        control = ctl.load_control(state)
        control["schedule"] = rows
        ctl.save_control(state, control)
        return redirect(url_for("index", message="Schedule saved"))

    @app.post("/schedule/reset")
    def schedule_reset():
        control = ctl.load_control(state)
        control["schedule"] = None
        ctl.save_control(state, control)
        return redirect(url_for("index", message="Schedule reset to the default"))

    @app.post("/speed/clear")
    def speed_clear():
        control = ctl.load_control(state)
        control["override"] = None
        ctl.save_control(state, control)
        return redirect(url_for("index", message="Override cleared, back to the schedule"))

    @app.get("/api/status")
    def api_status():
        status = ctl.load_status(state)
        control = ctl.load_control(state)
        return jsonify({"status": status, "control": control})

    return app


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        cfg = nb.load_config()
        ctl.parse_timetable(cfg.bwlimit)
    except (nb.ConfigError, ValueError) as exc:
        log.error("%s", exc)
        return 2
    host, _, port = os.environ.get("NAS_BACKUP_WEB_ADDR", "0.0.0.0:8092").rpartition(":")
    from waitress import serve
    serve(create_app(cfg), host=host or "0.0.0.0", port=int(port))
    return 0


if __name__ == "__main__":
    sys.exit(main())
