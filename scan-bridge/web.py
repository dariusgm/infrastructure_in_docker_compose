"""Scan page for the Brother scanner. Behind the Basic-Auth login of buchindex-web (port 8087).

Pick the source, the colour setting, one or two sides, and whether the pages become one document or one
document per page. Press Scan. Scans run in the background and the page refreshes until they are done.

Two sides: the fronts are scanned first. Feeder: turn the stack over, put it back in reverse order and
press Continue. Flatbed: one sheet only; turn it over on the glass and press Continue.
"""

import json
import logging
import threading

from flask import Flask, redirect, request
from markupsafe import escape

import pull_scan

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
app = Flask(__name__)

state_lock = threading.Lock()
# busy: a scan is running. pending: a duplex front pass waits for the back pass.
state = {"busy": False, "message": "", "pending": None}


def describe(result):
    message = f"Done: {result['pages']} page(s) from the {result['source']}, {len(result['files'])} file(s) sent to Paperless."
    if result["blank_dropped"]:
        message += f" {result['blank_dropped']} blank page(s) dropped."
    return message


def set_message(message):
    with state_lock:
        state.update(busy=False, message=message)


def run_single(source, color, per_page):
    try:
        set_message(describe(pull_scan.scan(source, color, per_page)))
    except pull_scan.ScannerError as error:
        logging.warning("not scanned (%s, %s): %s", source, color, error)
        set_message(f"Not scanned: {error}")
    except Exception as error:  # the page must recover from any failure
        logging.exception("scan failed")
        set_message(f"Error: {error}")


def run_front(source, color, per_page):
    """Two sides, first scan. Feeder: all fronts. Flatbed: the front of one sheet."""
    try:
        if source == "auto":
            source = "feeder" if pull_scan.feeder_has_paper() else "flatbed"
        if source == "feeder":
            job, count = pull_scan.duplex_front(color)
            message = (f"Front pages scanned: {count}. Turn the stack over, put it back in reverse "
                       "order, load it into the feeder, then press Continue.")
        else:
            job = pull_scan.flatbed_front(color)
            count = 1
            message = "Front side scanned. Turn the sheet over on the glass, then press Continue."
        with state_lock:
            state.update(busy=False, pending={"kind": source, "job": job, "count": count, "per_page": per_page},
                         message=message)
    except pull_scan.ScannerError as error:
        logging.warning("front pass not scanned: %s", error)
        set_message(f"Not scanned: {error}")
    except Exception as error:
        logging.exception("front pass failed")
        set_message(f"Error: {error}")


def run_back(kind, job, per_page):
    try:
        if kind == "flatbed":
            result = pull_scan.flatbed_back(job, per_page)
        else:
            result = pull_scan.duplex_back(job, per_page)
        set_message(describe(result))
    except pull_scan.ScannerError as error:
        logging.warning("back pass not scanned: %s", error)
        set_message(f"Not scanned: {error}")
    except Exception as error:
        logging.exception("back pass failed")
        set_message(f"Error: {error}")
    finally:
        with state_lock:
            state["pending"] = None


def feeder_line():
    try:
        return "document feeder has paper" if pull_scan.feeder_has_paper() else "document feeder is empty"
    except pull_scan.ScannerError:
        return "scanner not reachable"


PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Scan</title>
{refresh}
</head>
<body>
<h1>Scan</h1>
<p>Scanner: {feeder}</p>
{form}
<p>{message}</p>
</body>
</html>
"""

FORM = """<form method="post" action="/scan">
<p>Source:<br>
<label><input type="radio" name="source" value="auto" checked> Automatic (feeder if it has paper, else flatbed)</label><br>
<label><input type="radio" name="source" value="feeder"> Document feeder</label><br>
<label><input type="radio" name="source" value="flatbed"> Flatbed</label></p>
<p>Sides:<br>
<label><input type="radio" name="sides" value="one" checked> One side</label><br>
<label><input type="radio" name="sides" value="two"> Two sides (feeder, or one sheet on the flatbed)</label></p>
<p>Colour:<br>
<label><input type="radio" name="color" value="gray" checked> Grayscale</label><br>
<label><input type="radio" name="color" value="colour"> Colour</label></p>
<p>Output:<br>
<label><input type="radio" name="output" value="document" checked> One document for all pages</label><br>
<label><input type="radio" name="output" value="page"> One document per page</label></p>
<p><button type="submit"{disabled}>Scan</button></p>
</form>"""

CONTINUE = """<form method="post" action="/scan/back">
<button type="submit">Continue (scan the backs)</button>
</form>
<form method="post" action="/scan/cancel">
<button type="submit">Cancel</button>
</form>"""


@app.get("/")
def index():
    with state_lock:
        busy, message, pending = state["busy"], state["message"], state["pending"]
    refresh = '<meta http-equiv="refresh" content="5">' if busy else ""
    if busy:
        status = "scanning, please wait"
    else:
        status = feeder_line()
    if pending:
        form = CONTINUE
    else:
        form = FORM.format(disabled=" disabled" if busy else "")
    return PAGE.format(refresh=refresh, feeder=escape(status), form=form, message=escape(message))


@app.post("/scan")
def start():
    source = request.form.get("source", "auto")
    sides = request.form.get("sides", "one")
    color = request.form.get("color", "gray")
    per_page = request.form.get("output") == "page"
    with state_lock:
        if state["busy"] or state["pending"]:
            return redirect("/")
        if source not in ("auto", "feeder", "flatbed") or color not in ("gray", "colour") or sides not in ("one", "two"):
            state["message"] = "Invalid choice."
            return redirect("/")
        state.update(busy=True, message="Scanning...")
    if sides == "two":
        threading.Thread(target=run_front, args=(source, color, per_page), daemon=True).start()
    else:
        threading.Thread(target=run_single, args=(source, color, per_page), daemon=True).start()
    return redirect("/")


@app.post("/scan/back")
def back():
    with state_lock:
        pending = state["pending"]
        if not pending or state["busy"]:
            return redirect("/")
        state.update(busy=True, message="Scanning the backs...")
    threading.Thread(target=run_back, args=(pending["kind"], pending["job"], pending["per_page"]),
                     daemon=True).start()
    return redirect("/")


@app.post("/scan/cancel")
def cancel():
    with state_lock:
        pending = state["pending"]
        state.update(pending=None, message="Two-sided scan cancelled.")
    if pending:
        pull_scan.duplex_cancel(pending["job"])
    return redirect("/")


def _cgroup(name):
    try:
        with open(f"/sys/fs/cgroup/{name}") as f:
            return f.read().strip()
    except OSError:
        return None


@app.get("/health")
def health():
    """Container health: the app answers, plus memory use against the limit and the kernel's OOM kills.

    oom_kill above 0 means the kernel has killed a process of this container for lack of memory. Compare
    memory_mb with limit_mb to see how close it is.
    """
    current = _cgroup("memory.current")
    limit = _cgroup("memory.max")
    events = {}
    raw = _cgroup("memory.events") or ""
    for line in raw.splitlines():
        parts = line.split()
        if len(parts) == 2:
            events[parts[0]] = int(parts[1])
    info = {
        "status": "ok" if events.get("oom_kill", 0) == 0 else "oom",
        "memory_mb": round(int(current) / 2**20) if current and current.isdigit() else None,
        "limit_mb": round(int(limit) / 2**20) if limit and limit.isdigit() else limit,
        "oom": events.get("oom", 0),
        "oom_kill": events.get("oom_kill", 0),
        "busy": state["busy"],
    }
    return app.response_class(json.dumps(info), mimetype="application/json")
