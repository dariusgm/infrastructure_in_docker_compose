"""Scan delivery: moves scans from the inbox to the Paperless consume folder.

pull_scan.py puts each scan into the inbox. This process moves every settled file into the consume
folder, which is the NAS share Paperless imports from (see scan-bridge/README.md). A file that cannot
be delivered, because the share is not mounted or a write fails, stays in the inbox and is retried.
"""

import logging
import os
import re
import shutil
import time

INBOX = os.environ.get("SCAN_INBOX", "/var/spool/scan-bridge")
CONSUME = os.environ.get("SCAN_CONSUME_DIR", "/consume")
# "1": deliver only while something is mounted on CONSUME. Without this, scans would land in an empty
# local folder when the NAS is offline. Tests set it to "0".
REQUIRE_MOUNT = os.environ.get("SCAN_REQUIRE_MOUNT", "1") == "1"
RETRY_SECONDS = 60
# A file is delivered only after it has been unchanged for this long.
SETTLE_SECONDS = 30
# File types Paperless imports. Anything else is moved to inbox/rejected and not retried.
SUPPORTED = {".pdf", ".jpg", ".jpeg", ".png", ".tif", ".tiff"}
# Temporary copies in the consume folder use this prefix. Paperless ignores them, because the name ends
# in ".part", and a crash leaves them behind to be removed on the next start.
TMP_PREFIX = ".scan-bridge-"
REJECTED = os.path.join(INBOX, "rejected")

log = logging.getLogger("scan-bridge")


def consume_ready():
    if not REQUIRE_MOUNT:
        return os.path.isdir(CONSUME)
    with open("/proc/mounts") as mounts:
        return any(len(parts) > 1 and parts[1] == CONSUME for parts in (line.split() for line in mounts))


def remove_leftovers():
    if not consume_ready():
        return
    for name in os.listdir(CONSUME):
        if name.startswith(TMP_PREFIX):
            os.remove(os.path.join(CONSUME, name))
            log.info("removed leftover temporary file %s", name)


def deliver(path):
    """Move one file from the inbox into the consume folder. True when it has left the inbox."""
    name = os.path.basename(path)
    if os.path.splitext(name)[1].lower() not in SUPPORTED:
        os.makedirs(REJECTED, exist_ok=True)
        os.replace(path, os.path.join(REJECTED, name))
        log.warning("moved %s to rejected: Paperless does not import this file type", name)
        return True
    if not consume_ready():
        log.warning("consume folder %s is not mounted, %s stays in the inbox", CONSUME, name)
        return False

    stamp = time.strftime("%Y%m%d-%H%M%S")
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", name)
    final_name = f"{stamp}_{safe}"
    n = 1
    while os.path.exists(os.path.join(CONSUME, final_name)):
        final_name = f"{stamp}-{n}_{safe}"
        n += 1
    tmp = os.path.join(CONSUME, TMP_PREFIX + final_name + ".part")
    try:
        shutil.copyfile(path, tmp)
        os.replace(tmp, os.path.join(CONSUME, final_name))
    except OSError as error:
        log.error("delivering %s failed, it stays in the inbox: %s", name, error)
        try:
            os.remove(tmp)
        except OSError:
            pass
        return False
    os.remove(path)
    log.info("delivered %s as %s", name, final_name)
    return True


def sweep():
    """Try to deliver every settled file in the inbox."""
    for name in sorted(os.listdir(INBOX)):
        path = os.path.join(INBOX, name)
        if not os.path.isfile(path):
            continue
        if time.time() - os.path.getmtime(path) < SETTLE_SECONDS:
            continue
        deliver(path)


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    os.makedirs(INBOX, exist_ok=True)
    remove_leftovers()
    log.info("delivering from %s to %s", INBOX, CONSUME)
    while True:
        try:
            sweep()
        except OSError as error:
            log.error("delivery pass failed: %s", error)
        time.sleep(RETRY_SECONDS)


if __name__ == "__main__":
    main()
