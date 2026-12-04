"""Scan page for the Brother scanner. Behind the Basic-Auth login of buchindex-web (port 8087).

The page has three parts: the scan controls (source, sides, colour), the batch (every scanned page, as a
preview, arranged into documents by drag and drop), and the send buttons. Nothing goes to Paperless until
a document is sent. See scan-bridge/README.md.

The page talks to /api/... with JSON. Every request that changes something must carry the header
X-Requested-With: scan-page. A plain cross-site form cannot send that header, so such requests are refused.
"""

import logging
import threading
import time

from flask import Flask, Response, jsonify, request
from werkzeug.exceptions import HTTPException

import batch
import pull_scan

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
app = Flask(__name__)

REQUIRED_HEADER = ("X-Requested-With", "scan-page")
FEEDER_CACHE_SECONDS = 10

state_lock = threading.Lock()
# busy: a scan is running. pending: a two-sided feeder scan waits for the back pass.
state = {"busy": False, "message": "", "pending": None}
_feeder = {"at": 0.0, "text": ""}


def set_message(message):
    with state_lock:
        state.update(busy=False, message=message)


def describe_added(count, source, blanks):
    message = f"Done: {count} page(s) from the {source} added to the batch."
    if blanks:
        message += f" {blanks} blank page(s) marked and not included."
    return message


def feeder_status():
    """The feeder line for the page. Cached for a few seconds so the page does not poll the printer hard."""
    now = time.monotonic()
    if now - _feeder["at"] >= FEEDER_CACHE_SECONDS:
        try:
            paper = pull_scan.feeder_has_paper()
            _feeder["text"] = "document feeder has paper" if paper else "document feeder is empty"
        except pull_scan.ScannerError:
            _feeder["text"] = "scanner not reachable"
        _feeder["at"] = now
    return _feeder["text"]


def run_scan(source, color, sides, layout, append):
    try:
        batch.expire_old()
        if sides == "two":
            if pull_scan.choose_source(source) == "feeder":
                job, count = pull_scan.duplex_front(color)
                with state_lock:
                    state.update(busy=False, pending={"job": job, "color": color, "layout": layout, "append": append},
                                 message=f"Front pages scanned: {count}. Turn the stack over, put it back in "
                                         "reverse order, load it into the feeder, then press Continue.")
                return
        resolved, pages = pull_scan.scan_once(source, color)
        _, blanks = batch.add_pages(pages, color, resolved, layout, append)
        message = describe_added(len(pages), resolved, blanks)
        if sides == "two":
            message += " Two sides on the flatbed: turn the sheet over, place it, and scan again."
        set_message(message)
    except pull_scan.ScannerError as error:
        logging.warning("not scanned (%s, %s): %s", source, color, error)
        set_message(f"Not scanned: {error}")
    except batch.BatchError as error:
        set_message(f"Not added: {error}")
    except Exception as error:  # the page must recover from any failure
        logging.exception("scan failed")
        set_message(f"Error: {error}")


def run_back(job, color, layout, append):
    try:
        pages = pull_scan.duplex_back(job)
        _, blanks = batch.add_pages(pages, color, "feeder", layout, append)
        set_message(describe_added(len(pages), "feeder", blanks))
    except pull_scan.ScannerError as error:
        logging.warning("back pass not scanned: %s", error)
        set_message(f"Not scanned: {error}")
    except Exception as error:
        logging.exception("back pass failed")
        set_message(f"Error: {error}")
    finally:
        with state_lock:
            state["pending"] = None


@app.before_request
def require_page_header():
    if request.method == "POST" and request.headers.get(REQUIRED_HEADER[0]) != REQUIRED_HEADER[1]:
        return jsonify(error="request refused"), 403


@app.errorhandler(batch.BatchError)
def batch_error(error):
    return jsonify(error=str(error)), 400


@app.errorhandler(HTTPException)
def http_error(error):
    return jsonify(error=error.description), error.code


def _body():
    return request.get_json(silent=True) or {}


PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Scan</title>
<link rel="stylesheet" href="/static/batch.css">
</head>
<body>
<h1>Scan</h1>
<p id="scanner">Scanner: checking...</p>

<form id="scan-form">
<fieldset>
<legend>Scan</legend>
<label>Source
  <select name="source">
    <option value="auto" selected>Automatic (feeder if it has paper, else flatbed)</option>
    <option value="feeder">Document feeder</option>
    <option value="flatbed">Flatbed (one page per scan)</option>
  </select>
</label>
<label>Sides
  <select name="sides">
    <option value="one" selected>One side</option>
    <option value="two">Two sides (feeder: fronts first, then the backs)</option>
  </select>
</label>
<label>Colour
  <select name="color">
    <option value="gray" selected>Grayscale</option>
    <option value="colour">Colour</option>
  </select>
</label>
<fieldset class="output">
<legend>Output</legend>
<label><input type="radio" name="layout" value="document" checked> One document for all pages of this scan</label>
<label><input type="radio" name="layout" value="page"> One document per page</label>
<label><input type="checkbox" name="append"> Add to the last document instead of a new one (one document over several scans, e.g. flatbed pages)</label>
</fieldset>
<button type="submit" id="scan-button">Scan</button>
</fieldset>
</form>

<div id="pending" hidden>
<p><button type="button" id="continue-button">Continue (scan the backs)</button>
<button type="button" id="cancel-button">Cancel</button></p>
</div>

<p id="message" role="status"></p>

<section id="batch-area">
<h2>Batch</h2>
<p class="hint">Scanned pages appear here. Nothing is sent to Paperless until you press
"Send to Paperless" on a document. Drag a page onto another page to put it before that page, onto a
document to add it at the end, or onto "New document" to split it off. Use the buttons if you are on a
touch screen.</p>
<p><button type="button" id="new-document">New document</button></p>
<div id="documents"></div>
</section>

<script src="/static/batch.js" defer></script>
</body>
</html>
"""


@app.get("/")
def index():
    return Response(PAGE, mimetype="text/html")


@app.get("/api/state")
def api_state():
    with state_lock:
        busy, message, pending = state["busy"], state["message"], state["pending"]
    return jsonify(busy=busy, message=message, pending=pending is not None,
                   scanner=feeder_status(), documents=batch.view())


@app.post("/api/scan")
def api_scan():
    data = _body()
    source = data.get("source", "auto")
    sides = data.get("sides", "one")
    color = data.get("color", "gray")
    layout = data.get("layout", "document")
    append = bool(data.get("append")) and layout == "document"
    if source not in ("auto", "feeder", "flatbed") or color not in ("gray", "colour") or sides not in ("one", "two") \
            or layout not in batch.LAYOUTS:
        return jsonify(error="invalid choice"), 400
    with state_lock:
        if state["busy"] or state["pending"]:
            return jsonify(error="a scan is running or waiting for the back side"), 409
        state.update(busy=True, message="Scanning...")
    threading.Thread(target=run_scan, args=(source, color, sides, layout, append), daemon=True).start()
    return jsonify(ok=True)


@app.post("/api/scan/continue")
def api_continue():
    with state_lock:
        pending = state["pending"]
        if not pending or state["busy"]:
            return jsonify(error="no two-sided scan is waiting"), 409
        state.update(busy=True, message="Scanning the backs...")
    threading.Thread(target=run_back, args=(pending["job"], pending["color"], pending["layout"], pending["append"]),
                     daemon=True).start()
    return jsonify(ok=True)


@app.post("/api/scan/cancel")
def api_cancel():
    with state_lock:
        pending = state["pending"]
        state.update(pending=None, message="Two-sided scan cancelled.")
    if pending:
        pull_scan.duplex_cancel(pending["job"])
    return jsonify(ok=True)


@app.get("/api/page/<pid>/thumb")
def api_thumb(pid):
    return Response(batch.thumb_bytes(pid), mimetype="image/jpeg",
                    headers={"Cache-Control": "no-cache"})


@app.post("/api/page/<pid>/update")
def api_update_page(pid):
    data = _body()
    batch.update_page(pid, crop=data.get("crop"), include=data.get("include"))
    return jsonify(ok=True)


@app.post("/api/page/<pid>/move")
def api_move_page(pid):
    data = _body()
    batch.move_page(pid, data.get("document"), data.get("before"))
    return jsonify(ok=True)


@app.post("/api/page/<pid>/discard")
def api_discard_page(pid):
    batch.discard_page(pid)
    return jsonify(ok=True)


@app.post("/api/document")
def api_new_document():
    batch.add_document()
    return jsonify(ok=True)


@app.post("/api/document/<did>/title")
def api_title(did):
    batch.set_title(did, _body().get("title"))
    return jsonify(ok=True)


@app.post("/api/document/<did>/send")
def api_send(did):
    result = batch.send_document(did, pull_scan.INBOX)
    message = f"Sent {result['file']} to Paperless with {result['pages']} page(s)."
    if result["left_out"]:
        message += f" {result['left_out']} blank or excluded page(s) left out."
    set_message(message)
    return jsonify(ok=True, message=message)


@app.post("/api/document/<did>/delete")
def api_delete_document(did):
    batch.delete_document(did)
    return jsonify(ok=True)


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
    with state_lock:
        busy = state["busy"]
    info = {
        "status": "ok" if events.get("oom_kill", 0) == 0 else "oom",
        "memory_mb": round(int(current) / 2**20) if current and current.isdigit() else None,
        "limit_mb": round(int(limit) / 2**20) if limit and limit.isdigit() else limit,
        "oom": events.get("oom", 0),
        "oom_kill": events.get("oom_kill", 0),
        "busy": busy,
    }
    return jsonify(info)
