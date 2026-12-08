"""Job store shared by the web page and the worker. Everything lives in files below TRANSCRIBE_DATA:

  jobs/<id>/audio.mp3        the uploaded file
  jobs/<id>/job.json         name, status and times (written atomically, see _write_json)
  jobs/<id>/transcript.txt   the text, written when the job is done
  worker.json                heartbeat of the worker, written every few seconds

The web page only adds jobs and reads them. The worker is the only one that changes a status
(claim, finish, fail), so no locking between the two processes is needed. Exactly one worker runs.
A job exists for the worker once its job.json exists, and job.json is written last.
"""

import json
import os
import re
import shutil
import time
import uuid
from pathlib import Path

QUEUED = "queued"
RUNNING = "running"
DONE = "done"
FAILED = "failed"

AUDIO = "audio.mp3"
TRANSCRIPT = "transcript.txt"
HEARTBEAT = "worker.json"
MAX_NAME = 200

_CONTROL = re.compile(r"[\x00-\x1f\x7f]")


class BadInput(Exception):
    """The upload is not usable. The message is shown to the user."""


def ensure(root):
    (Path(root) / "jobs").mkdir(parents=True, exist_ok=True)


def _jobs(root):
    return Path(root) / "jobs"


def _write_json(path, data):
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


def _write_text(path, text):
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def _read_job(job_dir):
    try:
        return json.loads((job_dir / "job.json").read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return None


def clean_name(filename):
    """Keep only the file name, without folders or control characters."""
    name = os.path.basename((filename or "").replace("\\", "/"))
    name = _CONTROL.sub("", name).strip()
    return name[:MAX_NAME] or "datei.mp3"


def add_job(root, name, save_audio):
    """Create a queued job. save_audio(path) writes the audio file; if it fails, nothing is left behind."""
    job_id = uuid.uuid4().hex
    job_dir = _jobs(root) / job_id
    job_dir.mkdir(parents=True)
    try:
        save_audio(job_dir / AUDIO)
        _write_json(job_dir / "job.json", {
            "id": job_id, "name": name, "status": QUEUED, "created": time.time(),
            "started": None, "finished": None, "error": None, "language": None, "duration": None,
        })
    except BaseException:
        shutil.rmtree(job_dir, ignore_errors=True)
        raise
    return job_id


def audio_path(root, job_id):
    return _jobs(root) / job_id / AUDIO


def list_jobs(root):
    """All jobs, newest first, with the transcript text where there is one."""
    jobs = []
    if not _jobs(root).is_dir():
        return jobs
    for job_dir in _jobs(root).iterdir():
        job = _read_job(job_dir)
        if job is None:
            continue
        text = ""
        if job["status"] == DONE:
            try:
                text = (job_dir / TRANSCRIPT).read_text(encoding="utf-8")
            except FileNotFoundError:
                pass
        job["text"] = text
        jobs.append(job)
    jobs.sort(key=lambda job: job["created"], reverse=True)
    return jobs


def count_by_status(root):
    counts = {QUEUED: 0, RUNNING: 0, DONE: 0, FAILED: 0}
    for job in list_jobs(root):
        counts[job["status"]] = counts.get(job["status"], 0) + 1
    return counts


def _update(root, job_id, **changes):
    job_dir = _jobs(root) / job_id
    job = _read_job(job_dir)
    job.update(changes)
    _write_json(job_dir / "job.json", job)
    return job


def claim_next(root):
    """Mark the oldest queued job as running and return it, or None when the queue is empty."""
    queued = [job for job in list_jobs(root) if job["status"] == QUEUED]
    if not queued:
        return None
    oldest = min(queued, key=lambda job: job["created"])
    return _update(root, oldest["id"], status=RUNNING, started=time.time(), error=None)


def finish(root, job_id, text, language, duration):
    job_dir = _jobs(root) / job_id
    _write_text(job_dir / TRANSCRIPT, text)
    _update(root, job_id, status=DONE, finished=time.time(), language=language, duration=duration)


def fail(root, job_id, error):
    _update(root, job_id, status=FAILED, finished=time.time(), error=error[:500])


def requeue_running(root):
    """Called once at worker start: a job still marked running was cut off by a restart."""
    for job in list_jobs(root):
        if job["status"] == RUNNING:
            _update(root, job["id"], status=QUEUED, started=None)


def write_heartbeat(root, model_state, job_id):
    _write_json(Path(root) / HEARTBEAT, {"time": time.time(), "model": model_state, "job": job_id})


def read_heartbeat(root):
    try:
        return json.loads((Path(root) / HEARTBEAT).read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return None
