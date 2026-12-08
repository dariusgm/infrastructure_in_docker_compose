#!/usr/bin/env python3
"""Back up NAS folders to Internxt Drive through rclone.

How a run works, per source folder:
1. Scan the NAS folder locally (size and mtime of every file). No Internxt traffic.
2. Compare with the local manifest. New or changed files are the only upload candidates.
3. Upload them with `rclone copy --files-from-raw --no-check-dest`, in batches. After each
   successful batch the manifest is updated and saved, so an interrupted run resumes.
4. Push the manifest to Internxt (`<dest>/manifest-<name>.json.gz`, next to the folders). The push
   happens after every batch once NAS_BACKUP_MANIFEST_PUSH_SECONDS have passed since the last one
   (default 1 hour), and at the end of the folder. So a crash late in a long run leaves a recent
   manifest on Internxt, not one from the start of the run. After losing the NAS, a run fetches
   this manifest and continues from it.

Without a manifest (first run, or local state and remote manifest both gone), the folder is
checked against Internxt once with `rclone copy --size-only`, then the manifest is written.

Files deleted on the NAS stay on Internxt. Nothing is deleted remotely.

Usage:
    python3 nas_backup.py check     # rclone installed, new enough, Internxt login works
    python3 nas_backup.py plan      # local scan only: what would be uploaded, nothing is sent
    python3 nas_backup.py run       # one backup pass
    python3 nas_backup.py loop      # run, wait NAS_BACKUP_INTERVAL_SECONDS, repeat

Configuration comes from environment variables, see README.md.
"""
from __future__ import annotations

import argparse
import dataclasses
import fcntl
import json
import logging
import random
import os
import re
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Iterator
from pathlib import Path

import manifest as mf

MIN_RCLONE_VERSION = (1, 73)

DEFAULT_BWLIMIT = "07:00,80k 23:00,off"

DEFAULT_EXCLUDES = ["@eaDir/**", "#recycle/**", "@Recycle/**", ".DS_Store", "Thumbs.db", "*.tmp"]

log = logging.getLogger("nas_backup")

# Remote control of the running rclone processes, used by the sidecar (worker.py).
RC_ADDR = "127.0.0.1:5572"
RC_FLAGS = ["--rc", "--rc-addr", RC_ADDR, "--rc-no-auth"]
TICK_SECONDS = 2

# Hooks set by the sidecar. Without them the command line behaves as before.
# tick(proc) runs every TICK_SECONDS while rclone runs; return False to stop that rclone.
# bwlimit() gives the rate for the next rclone start; report(event) receives progress events.
_tick: Callable[[subprocess.Popen], bool] | None = None
_bwlimit: Callable[[], str] | None = None
_report: Callable[[dict], None] = lambda event: None


class Aborted(Exception):
    """A run was stopped from the web app. Batches not yet recorded are uploaded again next time."""


def set_hooks(tick=None, bwlimit=None, report=None) -> None:
    global _tick, _bwlimit, _report
    _tick, _bwlimit = tick, bwlimit
    _report = report or (lambda event: None)


class ConfigError(Exception):
    """The configuration is wrong, or a source is not usable. Nothing has been uploaded."""


@dataclasses.dataclass(frozen=True)
class Source:
    name: str   # folder name on Internxt
    path: Path  # folder on the NAS mount, inside the container


@dataclasses.dataclass(frozen=True)
class Config:
    sources: list[Source]
    remote: str           # rclone remote name, e.g. "internxt"
    dest: str             # folder on Internxt that holds the backup
    bwlimit: str          # rclone --bwlimit, e.g. "550k" or "08:00,550k 23:00,off"
    transfers: int        # parallel uploads
    checkers: int         # parallel comparisons (only used for full checks)
    retries: int          # extra attempts per upload if rclone fails
    batch: int            # files per rclone call; the manifest is saved after each batch
    log_dir: Path
    excludes: list[str]
    manifest_push_seconds: int = 3600  # push the manifest to Internxt at most this often during a folder


def parse_source(entry: str) -> Source:
    """'Name=/mnt/path' gives the folder a name on Internxt. A bare '/mnt/path' uses its last part."""
    entry = entry.strip()
    if "=" in entry and not entry.startswith("/"):
        name, _, path = entry.partition("=")
        name = name.strip()
        if not name or "/" in name:
            raise ConfigError(f"Invalid source name in {entry!r}. Use Name=/path with no '/' in Name.")
        return Source(name=name, path=Path(path.strip()))
    path = Path(entry)
    return Source(name=path.name, path=path)


def load_config(env: dict[str, str] | None = None) -> Config:
    """Read and validate the configuration from the environment."""
    env = dict(os.environ) if env is None else env

    raw_sources = env.get("NAS_BACKUP_SOURCES", "")
    sources = [parse_source(entry) for entry in raw_sources.split(os.pathsep) if entry.strip()]
    if not sources:
        raise ConfigError("NAS_BACKUP_SOURCES is empty. Give the NAS folders, separated by ':'.")

    names = [s.name for s in sources]
    if len(set(names)) != len(names):
        raise ConfigError(f"Two sources have the same folder name: {names}. Folder names must differ.")

    remote = env.get("NAS_BACKUP_REMOTE", "internxt").strip()
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", remote):
        raise ConfigError(f"NAS_BACKUP_REMOTE has invalid characters: {remote!r}")

    # Empty (default) puts the folders in the Internxt root; "nas-backup" would wrap them in a folder.
    dest = env.get("NAS_BACKUP_DEST", "").strip().strip("/")

    excludes_raw = env.get("NAS_BACKUP_EXCLUDES")
    excludes = [e.strip() for e in excludes_raw.split(",") if e.strip()] if excludes_raw else DEFAULT_EXCLUDES

    batch = int(env.get("NAS_BACKUP_BATCH", "500"))
    if batch < 1:
        raise ConfigError("NAS_BACKUP_BATCH must be at least 1.")

    manifest_push_seconds = int(env.get("NAS_BACKUP_MANIFEST_PUSH_SECONDS", "3600"))
    if manifest_push_seconds < 0:
        raise ConfigError("NAS_BACKUP_MANIFEST_PUSH_SECONDS must be 0 or more.")

    return Config(
        sources=sources,
        remote=remote,
        dest=dest,
        # Upload is about 625 KiB/s (5 Mbit/s). Daytime is capped at 80 KiB/s (about 0.65 Mbit/s),
        # which leaves room for video calls. From 23:00 to 07:00 there is no limit.
        bwlimit=env.get("NAS_BACKUP_BWLIMIT", DEFAULT_BWLIMIT),
        transfers=int(env.get("NAS_BACKUP_TRANSFERS", "1")),
        checkers=int(env.get("NAS_BACKUP_CHECKERS", "1")),
        retries=int(env.get("NAS_BACKUP_RETRIES", "5")),
        batch=batch,
        log_dir=Path(env.get("NAS_BACKUP_LOG_DIR", str(Path.home() / ".local/state/nas-backup"))),
        excludes=excludes,
        manifest_push_seconds=manifest_push_seconds,
    )


def check_sources(cfg: Config) -> None:
    """Stop before any upload if a NAS folder is missing or empty."""
    for src in cfg.sources:
        if not src.path.is_dir():
            raise ConfigError(f"Source is not a folder (NAS not mounted?): {src.path}")
        if not any(src.path.iterdir()):
            raise ConfigError(f"Source folder is empty (share not mounted?): {src.path}")


def parse_rclone_version(output: str) -> tuple[int, int]:
    """Parse the first line of `rclone version`, e.g. 'rclone v1.73.0'."""
    match = re.search(r"v(\d+)\.(\d+)", output)
    if not match:
        raise ConfigError(f"Cannot read the rclone version from: {output.splitlines()[:1]}")
    return int(match.group(1)), int(match.group(2))


def human(n: int) -> str:
    size = float(n)
    for unit in ["B", "KiB", "MiB", "GiB", "TiB"]:
        if size < 1024 or unit == "TiB":
            return f"{size:.1f} {unit}"
        size /= 1024
    raise AssertionError("unreachable")


def remote_folder(cfg: Config, *parts: str) -> str:
    """rclone path of a folder or file below the backup root on the remote."""
    path = "/".join(p for p in (cfg.dest, *parts) if p)
    return f"{cfg.remote}:{path}"


def manifest_path(cfg: Config, src: Source) -> Path:
    return cfg.log_dir / "manifests" / f"{src.name}.json.gz"


def remote_manifest(cfg: Config, src: Source) -> str:
    return remote_folder(cfg, f"manifest-{src.name}.json.gz")


def run_rclone(args: list[str]) -> int:
    """Run rclone and return its exit code. While it runs, the tick hook may pause, resume or stop it."""
    log.debug("running: %s", " ".join(args))
    try:
        proc = subprocess.Popen(args)
    except FileNotFoundError:
        log.error("rclone is not installed. Install rclone 1.73 or newer.")
        return 127
    while True:
        try:
            return proc.wait(timeout=TICK_SECONDS)
        except subprocess.TimeoutExpired:
            if _tick and not _tick(proc):
                os.kill(proc.pid, signal.SIGCONT)  # a stopped process cannot handle SIGTERM
                proc.terminate()
                proc.wait()
                raise Aborted("stopped from the web app")


def chunks(items: list[str], size: int) -> Iterator[list[str]]:
    for i in range(0, len(items), size):
        yield items[i:i + size]


# --- remote control session ----------------------------------------------------------------------
# One rclone rcd process per pass. It logs in once and keeps the session for every file, which is
# one login per pass instead of one per batch. Internxt's rate limit (error 1015, HTTP 429) stops the
# pass. The pass then waits with exponential backoff plus jitter and tries again.

RC_BACKOFF_FIRST = 60  # seconds before the first retry after a rate limit
RC_BACKOFF_MAX = 480   # the exponential part stops growing at 8 minutes
RC_JITTER = 60         # plus up to one minute of random jitter
CALL_TIMEOUT = 900     # seconds for one remote-control call
RCD_START_TIMEOUT = 30
_RATE_LIMIT = re.compile(r"\b(1015|429)\b")


class RateLimited(Exception):
    """Internxt refused a call with its rate limit (error 1015 or HTTP 429). The pass stops and waits."""


class CallFailed(Exception):
    """A remote-control call failed for another reason. The file is retried, then left pending."""


# Login: the Internxt token in rclone.conf expires. `rclone config reconnect` renews it from the stored
# email and password. A 401 from Internxt makes the pass renew the login and start a new rclone session
# (rclone reads the config only when it starts). LOGIN_ATTEMPTS failures in a row stop the pass, and the
# web app shows the error until a renewal works again.
LOGIN_ATTEMPTS = 3
RECONNECT_TIMEOUT = 120
_AUTH_FAILED = re.compile(r"\bUnauthorized\b|\bstatus 401\b")


class LoginExpired(Exception):
    """Internxt refused the login token (401). The pass renews the login and goes on."""


class LoginFailed(Exception):
    """The login could not be renewed LOGIN_ATTEMPTS times in a row. The pass stops."""


def reconnect_login(cfg: Config) -> tuple[bool, str]:
    """Run `rclone config reconnect` for the remote. Returns (ok, message). No rclone session needed."""
    try:
        proc = subprocess.run(["rclone", "config", "reconnect", f"{cfg.remote}:"],
                              capture_output=True, text=True, timeout=RECONNECT_TIMEOUT)
    except (FileNotFoundError, subprocess.TimeoutExpired) as exc:
        return False, f"rclone config reconnect: {exc}"
    if proc.returncode != 0:
        return False, f"rclone config reconnect exit {proc.returncode}: {proc.stderr.strip()[-200:]}"
    return True, "login renewed"


def renew_login_daily(cfg: Config) -> bool:
    """Once a day, while no pass runs: renew the login and check it with a read-only call. Reports the outcome."""
    ok, message = reconnect_login(cfg)
    if ok:
        try:
            ok = subprocess.run(["rclone", "about", f"{cfg.remote}:"], capture_output=True,
                                text=True, timeout=RECONNECT_TIMEOUT).returncode == 0
            message = "daily login renewed" if ok else "daily check: rclone about failed after reconnect"
        except (FileNotFoundError, subprocess.TimeoutExpired) as exc:
            ok, message = False, f"daily check: {exc}"
    _report({"event": "login", "ok": ok, "message": message, "source": "daily"})
    return ok


def rate_limit_wait(attempt: int, rng=random) -> float:
    """Seconds to wait before retry number `attempt` (1 = first retry): 1, 2, 4, 8 minutes, capped at 8,
    plus up to one minute of jitter."""
    base = min(RC_BACKOFF_FIRST * 2 ** (attempt - 1), RC_BACKOFF_MAX)
    return base + rng.uniform(0, RC_JITTER)


def _is_stopped(pid: int) -> bool:
    """True when the process is stopped by SIGSTOP (the worker pauses a transfer that way)."""
    try:
        with open(f"/proc/{pid}/stat") as fh:
            state = fh.read().rsplit(")", 1)[1].split()[0]
    except (OSError, IndexError):
        return False
    return state == "T"


def check_tick(proc: subprocess.Popen) -> None:
    """Ask the tick hook whether to go on. Stop raises Aborted. A pause is waited out here."""
    while True:
        if _tick and not _tick(proc):
            raise Aborted("stopped from the web app")
        if not _is_stopped(proc.pid):
            return
        time.sleep(TICK_SECONDS)


class Session:
    """The rclone rcd process of one pass. Calls go to it over the remote-control API."""

    def __init__(self, cfg: Config, stamp: str):
        self.cfg = cfg
        self.stamp = stamp
        self.proc: subprocess.Popen | None = None

    def alive(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def start(self) -> None:
        """Start the daemon. This is the only login of the pass, unless the daemon dies and is started again."""
        self.close()
        args = [
            "rclone", "rcd", "--rc-addr", RC_ADDR, "--rc-no-auth",
            "--transfers", str(self.cfg.transfers), "--checkers", str(self.cfg.checkers),
            "--bwlimit", _bwlimit() if _bwlimit else self.cfg.bwlimit,
            "--retries", "3", "--low-level-retries", "10",
            "--log-file", str(self.cfg.log_dir / f"{self.stamp}-rcd.log"), "--log-level", "INFO",
        ]
        try:
            self.proc = subprocess.Popen(args)
        except FileNotFoundError:
            raise CallFailed("rclone is not installed")
        deadline = time.monotonic() + RCD_START_TIMEOUT
        while time.monotonic() < deadline:
            if not self.alive():
                raise CallFailed(f"rclone rcd exited with code {self.proc.returncode}")
            try:
                self.raw("rc/noop", {})
                log.info("rclone remote control started (one login for this pass)")
                return
            except CallFailed:
                time.sleep(0.5)
        raise CallFailed("rclone rcd did not answer")

    def raw(self, method: str, params: dict):
        req = urllib.request.Request(
            f"http://{RC_ADDR}/{method}", data=json.dumps(params).encode("utf-8"),
            method="POST", headers={"Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=CALL_TIMEOUT) as resp:
                return json.loads(resp.read() or b"{}")
        except urllib.error.HTTPError as exc:
            text = exc.read().decode("utf-8", "replace")
            if _RATE_LIMIT.search(text):
                raise RateLimited(text[:300])
            if _AUTH_FAILED.search(text):
                raise LoginExpired(text[:300])
            raise CallFailed(f"{method}: HTTP {exc.code}: {text[:300]}")
        except OSError as exc:  # connection refused, timeout, reset
            raise CallFailed(f"{method}: {exc}")

    def call(self, method: str, params: dict):
        """One call. It runs in a thread so the tick hook (stop and pause) is still seen while it waits."""
        box: dict = {}

        def run():
            try:
                box["result"] = self.raw(method, params)
            except BaseException as exc:  # handed back to the calling thread
                box["error"] = exc

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        while thread.is_alive():
            thread.join(TICK_SECONDS)
            if thread.is_alive() and self.alive():
                try:
                    check_tick(self.proc)
                except Aborted:
                    self.close()  # ends the daemon, so the call fails at once
                    raise
        if "error" in box:
            raise box["error"]
        return box["result"]

    def copy_file(self, src_fs: str, src_remote: str, dst_fs: str, dst_remote: str, *, size_only: bool) -> None:
        params = {"srcFs": src_fs, "srcRemote": src_remote, "dstFs": dst_fs, "dstRemote": dst_remote}
        if size_only:
            params["_config"] = {"SizeOnly": True}
        self.call("operations/copyfile", params)

    def close(self) -> None:
        proc, self.proc = self.proc, None
        if proc is None or proc.poll() is not None:
            return
        os.kill(proc.pid, signal.SIGCONT)  # a stopped process cannot handle SIGTERM
        proc.terminate()
        try:
            proc.wait(timeout=30)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()


def ensure_session(session: Session) -> None:
    if not session.alive():
        session.start()


def renew_in_pass(session: Session, cfg: Config) -> None:
    """Renew the login after a 401 and start a new rclone session. Gives up with LoginFailed after
    LOGIN_ATTEMPTS failed renewals in a row. Every attempt is reported."""
    for failures in range(1, LOGIN_ATTEMPTS + 1):
        session.close()
        ok, message = reconnect_login(cfg)
        if ok:
            try:
                session.start()
                session.raw("operations/about", {"fs": f"{cfg.remote}:"})
            except LoginExpired as exc:
                ok, message = False, f"Internxt refused the renewed login: {exc}"
            except RateLimited as exc:
                ok, message = False, f"rate limited while checking the login: {exc}"
                wait_polled(session, rate_limit_wait(failures))
            except CallFailed as exc:
                ok, message = False, str(exc)
        _report({"event": "login", "ok": ok, "message": message, "source": "pass"})
        if ok:
            log.info("Internxt login renewed; continuing the pass.")
            return
        log.warning("Login renewal %d of %d failed: %s", failures, LOGIN_ATTEMPTS, message)
    raise LoginFailed(f"Internxt login failed {LOGIN_ATTEMPTS} times in a row: {message}")


def call_with_login(session: Session, cfg: Config, fn):
    """Run fn(). On a 401 renew the login and run fn once more. A second 401 stops the pass, so a
    renewal that succeeds but is refused again cannot loop."""
    try:
        return fn()
    except LoginExpired as exc:
        log.warning("Internxt login expired (%s). Renewing it.", exc)
        renew_in_pass(session, cfg)
    try:
        return fn()
    except LoginExpired:
        raise LoginFailed("Internxt refused the request again right after a login renewal")


def tick(session: Session) -> None:
    if session.alive():
        check_tick(session.proc)


def wait_polled(session: Session, seconds: float) -> None:
    """Wait, staying responsive to Stop and pause from the web app."""
    end = time.monotonic() + seconds
    while True:
        left = end - time.monotonic()
        if left <= 0:
            return
        time.sleep(min(TICK_SECONDS, left))
        tick(session)


def copy_file_with_retries(session: Session, cfg: Config, src: Source, rel: str) -> bool:
    """Upload one file. Size-only: a file already on Internxt with the same size is skipped, so a resume
    after a stop or crash does not upload it twice. Retries other errors; a rate limit is not retried here."""
    def upload() -> None:
        ensure_session(session)
        session.copy_file(str(src.path), rel, remote_folder(cfg, src.name), rel, size_only=True)

    for attempt in range(1, cfg.retries + 2):
        try:
            call_with_login(session, cfg, upload)
            return True
        except CallFailed as exc:
            log.warning("%s: %s failed (attempt %d): %s", src.name, rel, attempt, exc)
            if attempt <= cfg.retries:
                time.sleep(min(2 ** attempt, 60))
    return False


def fetch_remote_manifest(session: Session, cfg: Config, src: Source, local: Path) -> bool:
    """Download the manifest pushed to Internxt, e.g. after the local state was lost."""
    local.parent.mkdir(parents=True, exist_ok=True)
    def download() -> None:
        ensure_session(session)
        session.copy_file(remote_folder(cfg), f"manifest-{src.name}.json.gz", str(local.parent), local.name,
                          size_only=False)

    try:
        call_with_login(session, cfg, download)
    except CallFailed as exc:
        log.info("%s: no manifest on Internxt (%s)", src.name, exc)
        return False
    return local.exists()


def push_manifest(session: Session, cfg: Config, src: Source, local: Path) -> bool:
    """Copy the local manifest to Internxt. Not size-only: an updated manifest can have the same size."""
    def upload() -> None:
        ensure_session(session)
        session.copy_file(str(local.parent), local.name, remote_folder(cfg), f"manifest-{src.name}.json.gz",
                          size_only=False)

    try:
        call_with_login(session, cfg, upload)
    except CallFailed as exc:
        log.error("Could not push the manifest of %s (%s). Local copy kept: %s", src.name, exc, local)
        return False
    return True


def backup_source(cfg: Config, src: Source, stamp: str, session: Session) -> bool:
    """Back up one folder. True if every new or changed file was uploaded. Raises RateLimited when
    Internxt refuses a call; the files uploaded so far are already in the manifest."""
    local = manifest_path(cfg, src)
    ensure_session(session)
    if not local.exists() and not fetch_remote_manifest(session, cfg, src, local):
        log.warning("%s: no manifest locally or on Internxt. Full check against Internxt.", src.name)

    base = mf.load(local) if local.exists() else None
    current = mf.scan(src.path, mf.Excluder(cfg.excludes))
    log.info("%s: %d files on the NAS", src.name, len(current))
    _report({"event": "scan", "source": src.name, "files": len(current),
             "bytes": sum(size for size, _ in current.values())})

    todo = mf.changed(current, base)
    size = sum(current[p][0] for p in todo)
    log.info("%s: %d files to upload (%s)%s", src.name, len(todo), human(size),
             ", full check against Internxt" if base is None else "")

    done = dict(base or {})
    all_ok = True
    last_push = time.monotonic()
    n_batches = -(-len(todo) // cfg.batch)
    try:
        for index, batch in enumerate(chunks(todo, cfg.batch)):
            _report({"event": "batch", "source": src.name, "index": index + 1, "batches": n_batches,
                     "files": len(batch)})
            for rel in batch:
                tick(session)
                if copy_file_with_retries(session, cfg, src, rel):
                    done[rel] = current[rel]
                else:
                    all_ok = False
                    log.error("%s: %s stays pending for the next run", src.name, rel)
            mf.save(local, src.name, done)
            log.info("%s: batch %d of %d saved (%d files recorded)", src.name, index + 1, n_batches, len(done))
            if time.monotonic() - last_push >= cfg.manifest_push_seconds and push_manifest(session, cfg, src, local):
                last_push = time.monotonic()
    except BaseException:
        mf.save(local, src.name, done)  # keep what was uploaded so far, also on a rate limit or stop
        raise
    push_ok = push_manifest(session, cfg, src, local)
    return all_ok and push_ok


def cmd_check(cfg: Config) -> int:
    try:
        out = subprocess.run(["rclone", "version"], capture_output=True, text=True, check=True).stdout
    except (FileNotFoundError, subprocess.CalledProcessError) as exc:
        log.error("rclone is not usable: %s", exc)
        return 1
    version = parse_rclone_version(out)
    if version < MIN_RCLONE_VERSION:
        log.error("rclone %d.%d is too old; 1.73 or newer has the internxt backend.", *version)
        return 1
    log.info("rclone %d.%d found", *version)

    # Listing the top level checks the login. It sends no data.
    code = run_rclone(["rclone", "lsf", "--max-depth", "1", f"{cfg.remote}:"])
    if code != 0:
        log.error("Cannot list %s: check the remote (rclone config) and the Internxt login.", cfg.remote)
        return code
    log.info("Internxt remote %s: reachable", cfg.remote)
    return 0


def cmd_plan(cfg: Config) -> int:
    """Local only: scan the NAS and compare with the manifest. Nothing is sent to Internxt."""
    check_sources(cfg)
    excluder = mf.Excluder(cfg.excludes)
    for src in cfg.sources:
        current = mf.scan(src.path, excluder)
        base = mf.load(manifest_path(cfg, src))
        if base is None:
            log.info("%s: %d files, no manifest yet: the first run checks and uploads all of them",
                     src.name, len(current))
            continue
        todo = mf.changed(current, base)
        size = sum(current[p][0] for p in todo)
        log.info("%s: %d files, %d new or changed, %s to upload",
                 src.name, len(current), len(todo), human(size))
    return 0


def cmd_run(cfg: Config) -> int:
    check_sources(cfg)
    cfg.log_dir.mkdir(parents=True, exist_ok=True)
    lock_path = cfg.log_dir / "lock"
    with open(lock_path, "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            log.error("Another backup is running (lock %s).", lock_path)
            return 75

        stamp = time.strftime("%Y%m%dT%H%M%S")
        session = Session(cfg, stamp)
        attempt = 0
        failed: list[str] = []
        try:
            while True:
                try:
                    failed = []
                    for src in cfg.sources:
                        if not backup_source(cfg, src, stamp, session):
                            failed.append(src.name)
                    break
                except RateLimited as exc:
                    # Stop the pass and wait. The files uploaded so far are in the manifest, so the
                    # next try continues where this one stopped.
                    attempt += 1
                    wait = rate_limit_wait(attempt)
                    log.warning("Internxt rate limit (%s). Pass paused, try %d in %d s.", exc, attempt, wait)
                    wait_polled(session, wait)
        finally:
            session.close()
        if failed:
            log.error("Sources with failed uploads: %s", ", ".join(failed))
            return 1
        log.info("Backup finished for %d source(s)", len(cfg.sources))
        return 0


def cmd_loop(cfg: Config, interval: int, max_runs: int | None = None) -> int:
    """Run forever, one pass every `interval` seconds. A failed pass does not stop the loop."""
    runs = 0
    while max_runs is None or runs < max_runs:
        try:
            cmd_run(cfg)
        except ConfigError as exc:
            log.error("Backup skipped: %s", exc)
        runs += 1
        log.info("Next backup in %d s", interval)
        time.sleep(interval)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=["check", "plan", "run", "loop"])
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
    )
    try:
        cfg = load_config()
        if args.command == "check":
            return cmd_check(cfg)
        if args.command == "plan":
            return cmd_plan(cfg)
        if args.command == "loop":
            interval = int(os.environ.get("NAS_BACKUP_INTERVAL_SECONDS", "604800"))
            return cmd_loop(cfg, interval)
        return cmd_run(cfg)
    except (ConfigError, ValueError) as exc:
        log.error("%s", exc)
        return 2


if __name__ == "__main__":
    sys.exit(main())
