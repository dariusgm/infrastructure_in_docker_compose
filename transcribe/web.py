"""Upload and overview page for the MP3 transcription. Behind the Basic-Auth login of buchindex-web (port 8089).

The page lists the files (newest first), each with its name, its status and the transcript below. A file
without transcript shows an empty box. The worker (worker.py) does the transcription in the background.
See transcribe/README.md.

Every request that changes something must carry the header X-Requested-With: transcribe-page. A plain
cross-site form cannot send that header, so such requests are refused.
"""

import logging
import os
import time
from pathlib import Path

from flask import Flask, jsonify, request
from werkzeug.exceptions import HTTPException

import store

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

ROOT = os.environ.get("TRANSCRIBE_DATA", "/var/spool/transcribe")
MAX_UPLOAD_MB = int(os.environ.get("TRANSCRIBE_MAX_UPLOAD_MB", "512"))
STATIC = Path(__file__).parent / "static"
REQUIRED_HEADER = ("X-Requested-With", "transcribe-page")

app = Flask(__name__, static_folder=str(STATIC), static_url_path="/static")
app.config["MAX_CONTENT_LENGTH"] = MAX_UPLOAD_MB * 1024 * 1024
store.ensure(ROOT)


def is_mp3(head):
    """An MP3 starts with an ID3 tag, or directly with an MPEG audio frame (sync bits 0xFFE)."""
    if head.startswith(b"ID3"):
        return True
    return len(head) >= 2 and head[0] == 0xFF and (head[1] & 0xE0) == 0xE0


def check_uploads(files):
    """Validate every file before any job is created, so a bad file does not leave the others half-added."""
    for upload in files:
        if not (upload.filename or "").lower().endswith(".mp3"):
            raise store.BadInput(f"Nur MP3-Dateien sind erlaubt: {store.clean_name(upload.filename)}")
        head = upload.stream.read(3)
        upload.stream.seek(0)
        if not is_mp3(head):
            raise store.BadInput(f"Die Datei ist keine gültige MP3-Datei: {store.clean_name(upload.filename)}")


@app.get("/health")
def health():
    heartbeat = store.read_heartbeat(ROOT)
    worker = "down"
    if heartbeat and time.time() - heartbeat["time"] < 60:
        worker = heartbeat["model"]  # "loading" or "ready"
    return jsonify(status="ok", worker=worker, jobs=store.count_by_status(ROOT)), 200


@app.get("/api/jobs")
def jobs():
    return jsonify(store.list_jobs(ROOT))


@app.post("/api/jobs")
def upload():
    if request.headers.get(REQUIRED_HEADER[0]) != REQUIRED_HEADER[1]:
        return jsonify(error="Anfrage abgelehnt."), 403
    files = [f for f in request.files.getlist("file") if f.filename]
    if not files:
        return jsonify(error="Keine Datei ausgewählt."), 400
    check_uploads(files)
    for upload_file in files:
        name = store.clean_name(upload_file.filename)
        store.add_job(ROOT, name, upload_file.save)
        logging.info("queued %s", name)
    return jsonify(added=len(files)), 201


@app.errorhandler(store.BadInput)
def bad_input(error):
    return jsonify(error=str(error)), 400


@app.errorhandler(HTTPException)
def http_error(error):
    # JSON for the page, also for the upload size limit (413).
    return jsonify(error=error.description), error.code


@app.errorhandler(Exception)
def unexpected(error):
    logging.exception("unexpected error")
    return jsonify(error="Interner Fehler."), 500


@app.get("/")
def index():
    return app.send_static_file("index.html")
