#!/usr/bin/env python3
"""Sidecar worker: runs the backup passes and reports status. Runs in the same container as web.py.

- start (control.json: enabled=true) runs a pass now; without a start, a pass runs when the
  interval has passed since the last one (NAS_BACKUP_INTERVAL_SECONDS, default weekly).
- stop (enabled=false) aborts the running pass. Batches not yet recorded are uploaded again later.
- The speed is the schedule from NAS_BACKUP_BWLIMIT, or a temporary override from the web app.
  The rate is changed on the running rclone through its remote control. A speed of 0 pauses
  the rclone process (SIGSTOP) until the speed is raised again (SIGCONT).
"""
from __future__ import annotations

import logging
import os
import signal
import subprocess
import sys
import time

import control as ctl
import nas_backup as nb

log = logging.getLogger("worker")

LOGIN_DAILY_SECONDS = 86400  # the Internxt login is renewed once a day while no pass runs


def minute_of_day(now: float) -> int:
    t = time.localtime(now)  # container TZ is Europe/Berlin
    return t.tm_hour * 60 + t.tm_min


class Worker:
    def __init__(self, cfg: nb.Config, interval: int):
        self.cfg = cfg
        self.state = cfg.log_dir
        self.interval = interval
        self.status = ctl.load_status(self.state)
        self.status.setdefault("sources", {})
        self.proc_pid: int | None = None  # rclone process the rate and pause state belong to
        self.paused = False
        self.rate: str | None = None      # rate currently set on that process

    # --- speed -------------------------------------------------------------

    def speed_now(self) -> ctl.Speed:
        control = ctl.load_control(self.state)
        timetable = ctl.schedule_from_control(control, self.cfg.bwlimit)
        return ctl.effective_speed(timetable, control.get("override"), time.time(), minute_of_day(time.time()))

    def bwlimit_for_new_process(self) -> str:
        """Rate a newly started rclone begins with. A paused speed starts as unlimited and is paused on the first tick."""
        speed = self.speed_now()
        return "off" if speed.rate == ctl.PAUSE else speed.rate

    def _set_rate(self, rate: str) -> None:
        result = subprocess.run(
            ["rclone", "rc", "--url", f"http://{nb.RC_ADDR}/", "core/bwlimit", f"rate={rate}"],
            capture_output=True, text=True, timeout=15,
        )
        if result.returncode == 0:
            self.rate = rate
        else:
            # rclone's remote control is not ready yet, or the process just ended. Try again on the next tick.
            log.debug("rate change to %s not applied yet: %s", rate, result.stderr.strip())

    def tick(self, proc: subprocess.Popen) -> bool:
        """Called every few seconds while rclone runs. False stops it."""
        if proc.pid != self.proc_pid:
            self.proc_pid, self.paused, self.rate = proc.pid, False, None
        control = ctl.load_control(self.state)
        if not control["enabled"]:
            return False

        speed = self.speed_now()
        if speed.rate == ctl.PAUSE:
            if not self.paused:
                os.kill(proc.pid, signal.SIGSTOP)
                self.paused = True
                log.info("transfer paused (speed 0)")
        else:
            if self.paused:
                os.kill(proc.pid, signal.SIGCONT)
                self.paused = False
                log.info("transfer resumed")
            if speed.rate != self.rate:
                self._set_rate(speed.rate)

        self.push({
            "state": "paused" if self.paused else "running",
            "rate": speed.rate,
            "rate_source": speed.source,
        })
        return True

    # --- passes ------------------------------------------------------------

    def push(self, fields: dict) -> None:
        self.status.update(fields)
        ctl.save_status(self.state, self.status)

    def report(self, event: dict) -> None:
        if event["event"] == "scan":
            sources = dict(self.status.get("sources", {}))
            sources[event["source"]] = {"files": event["files"], "bytes": event["bytes"], "scanned": time.time()}
            self.push({"sources": sources})
        elif event["event"] == "batch":
            self.push({"current": f"{event['source']}: batch {event['index']} of {event['batches']} "
                                  f"({event['files']} files)"})
        elif event["event"] == "login":
            self.push({"login_attempt_at": time.time()})
            if event["ok"]:
                self.push({"login_failures": 0, "login_renewed_at": time.time(), "login_error": None,
                           "error": None})
            else:
                failures = int(self.status.get("login_failures", 0)) + 1
                fields = {"login_failures": failures, "login_error": event["message"]}
                if failures >= nb.LOGIN_ATTEMPTS:
                    fields["error"] = (f"Internxt login failed {failures} times in a row: {event['message']}. "
                                       "Check the remote with rclone config reconnect (see README, Setup).")
                self.push(fields)

    def run_pass(self) -> None:
        self.push({"state": "running", "pass_started": time.time(), "current": None, "error": None})
        try:
            code = nb.cmd_run(self.cfg)
            result = "finished" if code == 0 else "finished with failed uploads (see logs)"
        except nb.Aborted:
            result = "stopped"
        except nb.ConfigError as exc:
            result = f"not started: {exc}"
        except nb.LoginFailed as exc:
            result = "stopped: login failed"
            self.push({"error": str(exc)})
        except Exception as exc:  # keep the worker alive; the web app shows the error
            log.exception("pass failed")
            result = "failed"
            self.push({"error": str(exc)})
        self.push({"state": "idle", "last_result": result, "last_pass_end": time.time(), "current": None})
        log.info("pass %s", result)

    def main(self) -> None:
        nb.set_hooks(tick=self.tick, bwlimit=self.bwlimit_for_new_process, report=self.report)
        handled = ctl.load_control(self.state)["pass_request"]
        while True:
            control = ctl.load_control(self.state)
            last_end = self.status.get("last_pass_end")
            now = time.time()
            due = control["enabled"] and (
                last_end is None
                or control["pass_request"] > handled
                or now - last_end >= self.interval
            )
            if due:
                handled = control["pass_request"]
                self.run_pass()
            else:
                if control["enabled"]:
                    state = "waiting"
                    next_pass = last_end + self.interval if last_end else None
                else:
                    state, next_pass = "stopped", None
                self.push({"state": state, "next_pass": next_pass, "rate": None, "rate_source": None})
                if time.time() - self.status.get("login_attempt_at", 0) >= LOGIN_DAILY_SECONDS:
                    nb.renew_login_daily(self.cfg)  # no pass runs here, so no rclone session holds the old token
                time.sleep(5)


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        cfg = nb.load_config()
        interval = int(os.environ.get("NAS_BACKUP_INTERVAL_SECONDS", "604800"))
        ctl.parse_timetable(cfg.bwlimit)
    except (nb.ConfigError, ValueError) as exc:
        log.error("%s", exc)
        return 2
    Worker(cfg, interval).main()
    return 0


if __name__ == "__main__":
    sys.exit(main())
