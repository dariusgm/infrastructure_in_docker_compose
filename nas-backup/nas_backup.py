#!/usr/bin/env python3
"""Back up NAS folders to Internxt Drive through rclone.

How a run works, per source folder:
1. Scan the NAS folder locally (size and mtime of every file). No Internxt traffic.
2. Compare with the local manifest. New or changed files are the only upload candidates.
3. Upload them with `rclone copy --files-from-raw --no-check-dest`, in batches. After each
   successful batch the manifest is updated and saved, so an interrupted run resumes.
4. Push the manifest to Internxt (`<dest>/manifest-<name>.json.gz`, next to the folders). After losing the NAS,
   a run fetches this manifest and continues from it.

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
import logging
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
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

    return Config(
        sources=sources,
        remote=remote,
        dest=dest,
        # Upload is about 625 KiB/s (5 Mbit/s). Daytime is capped at 80 KiB/s (about 0.65 Mbit/s),
        # which leaves room for video calls. From 23:00 to 07:00 there is no limit.
        bwlimit=env.get("NAS_BACKUP_BWLIMIT", DEFAULT_BWLIMIT),
        transfers=int(env.get("NAS_BACKUP_TRANSFERS", "4")),
        checkers=int(env.get("NAS_BACKUP_CHECKERS", "8")),
        retries=int(env.get("NAS_BACKUP_RETRIES", "5")),
        batch=batch,
        log_dir=Path(env.get("NAS_BACKUP_LOG_DIR", str(Path.home() / ".local/state/nas-backup"))),
        excludes=excludes,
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


def batch_command(cfg: Config, src: Source, files_list: Path, log_file: Path, *, check: bool) -> list[str]:
    """Upload the listed files. check=False: no comparison with Internxt (manifest says they changed).
    check=True: compare each listed file by size first (no manifest yet)."""
    return [
        "rclone", "copy", str(src.path), remote_folder(cfg, src.name),
        "--files-from-raw", str(files_list),
        "--size-only" if check else "--no-check-dest",
        "--transfers", str(cfg.transfers),
        "--bwlimit", _bwlimit() if _bwlimit else cfg.bwlimit,
        "--retries", "3", "--low-level-retries", "10",
        "--stats", "60s", "--stats-one-line",
        "--log-file", str(log_file), "--log-level", "INFO",
        *RC_FLAGS,
    ]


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


def with_retries(cfg: Config, label: str, attempt_fn: Callable[[], int]) -> bool:
    """Run attempt_fn, retrying with backoff (1, 2, 4 ... up to 30 minutes). True on success."""
    for attempt in range(1, cfg.retries + 2):
        log.info("%s (attempt %d)", label, attempt)
        code = attempt_fn()
        if code == 0:
            return True
        if attempt <= cfg.retries:
            wait = min(60 * 2 ** (attempt - 1), 1800)
            log.warning("rclone exit %d, retrying in %d s", code, wait)
            time.sleep(wait)
    return False


def chunks(items: list[str], size: int) -> Iterator[list[str]]:
    for i in range(0, len(items), size):
        yield items[i:i + size]


def fetch_remote_manifest(cfg: Config, src: Source, local: Path) -> bool:
    """Download the manifest pushed to Internxt, e.g. after the local state was lost."""
    local.parent.mkdir(parents=True, exist_ok=True)
    code = run_rclone(["rclone", "copyto", remote_manifest(cfg, src), str(local), *RC_FLAGS])
    return code == 0 and local.exists()


def push_manifest(cfg: Config, src: Source, local: Path) -> bool:
    code = run_rclone(["rclone", "copyto", str(local), remote_manifest(cfg, src), "--no-check-dest", *RC_FLAGS])
    if code != 0:
        log.error("Could not push the manifest of %s (exit %d). Local copy kept: %s", src.name, code, local)
    return code == 0


def backup_source(cfg: Config, src: Source, stamp: str) -> bool:
    """Back up one folder. True if every new or changed file was uploaded."""
    local = manifest_path(cfg, src)
    if not local.exists() and not fetch_remote_manifest(cfg, src, local):
        log.warning("%s: no manifest locally or on Internxt. Full check against Internxt.", src.name)

    base = mf.load(local) if local.exists() else None
    current = mf.scan(src.path, mf.Excluder(cfg.excludes))
    log.info("%s: %d files on the NAS", src.name, len(current))
    _report({"event": "scan", "source": src.name, "files": len(current),
             "bytes": sum(size for size, _ in current.values())})

    check = base is None  # no manifest: compare with Internxt, file by file, before uploading
    todo = mf.changed(current, base)
    size = sum(current[p][0] for p in todo)
    log.info("%s: %d files to upload (%s)%s", src.name, len(todo), human(size),
             ", full check against Internxt" if check else "")

    done = dict(base or {})
    all_ok = True
    n_batches = -(-len(todo) // cfg.batch)
    list_dir = cfg.log_dir / "lists"
    list_dir.mkdir(parents=True, exist_ok=True)
    for index, batch in enumerate(chunks(todo, cfg.batch)):
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=list_dir, delete=False,
                                         prefix=f"{stamp}-{src.name}-", suffix=".txt") as fh:
            fh.write("\n".join(batch) + "\n")
            files_list = Path(fh.name)
        _report({"event": "batch", "source": src.name, "index": index + 1, "batches": n_batches,
                 "files": len(batch)})
        try:
            log_file = cfg.log_dir / f"{stamp}-{src.name}-batch{index:05d}.log"
            ok = with_retries(
                cfg, f"{src.name}: batch {index} ({len(batch)} files)",
                lambda: run_rclone(batch_command(cfg, src, files_list, log_file, check=check)),
            )
        finally:
            files_list.unlink(missing_ok=True)
        if ok:
            for p in batch:
                done[p] = current[p]
            mf.save(local, src.name, done)
        else:
            all_ok = False
            log.error("%s: batch %d failed, its files stay pending for the next run", src.name, index)

    push_ok = push_manifest(cfg, src, local)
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
        failed: list[str] = []
        for src in cfg.sources:
            if not backup_source(cfg, src, stamp):
                failed.append(src.name)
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
