"""Transcription worker. Runs as its own process (its own container in compose), next to the web page.

It loads faster-whisper (large-v3, CPU) once, then takes the queued jobs one after another, oldest first.
A heartbeat file (worker.json) tells the web page and the health check that it is alive and whether the
model is ready. See transcribe/README.md.

  python worker.py            run the worker
  python worker.py --health   exit 0 when the worker is alive and the model is ready, else 1 (health check)
"""

import logging
import os
import sys
import threading
import time

import store

ROOT = os.environ.get("TRANSCRIBE_DATA", "/var/spool/transcribe")
MODEL = os.environ.get("TRANSCRIBE_MODEL", "large-v3")
MODEL_DIR = os.environ.get("TRANSCRIBE_MODEL_DIR", "/models")
COMPUTE_TYPE = os.environ.get("TRANSCRIBE_COMPUTE_TYPE", "int8")
THREADS = int(os.environ.get("TRANSCRIBE_THREADS", "6"))
# Empty means: detect the language from the audio.
LANGUAGE = os.environ.get("TRANSCRIBE_LANGUAGE", "").strip() or None

HEARTBEAT_SECONDS = 10
# The health check accepts a heartbeat that is at most this old.
HEARTBEAT_MAX_AGE = 60
IDLE_SECONDS = 2

_state = {"model": "loading", "job": None}
_lock = threading.Lock()


def _snapshot():
    with _lock:
        return dict(_state)


def _set(**changes):
    with _lock:
        _state.update(changes)


def heartbeat_loop():
    # Own thread: a long transcription must not stop the heartbeat.
    while True:
        snap = _snapshot()
        store.write_heartbeat(ROOT, snap["model"], snap["job"])
        time.sleep(HEARTBEAT_SECONDS)


def transcribe(model, path):
    # faster-whisper returns the segments lazily: the decoding runs while they are read.
    segments, info = model.transcribe(
        str(path), language=LANGUAGE, beam_size=5, vad_filter=True,
    )
    lines = [segment.text.strip() for segment in segments]
    text = "\n".join(line for line in lines if line)
    return (text + "\n") if text else "", info


def health():
    heartbeat = store.read_heartbeat(ROOT)
    ok = (
        heartbeat is not None
        and time.time() - heartbeat["time"] < HEARTBEAT_MAX_AGE
        and heartbeat["model"] == "ready"
    )
    return 0 if ok else 1


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    store.ensure(ROOT)
    store.requeue_running(ROOT)
    threading.Thread(target=heartbeat_loop, daemon=True).start()

    from faster_whisper import WhisperModel

    logging.info("loading model %s (%s, %d threads)", MODEL, COMPUTE_TYPE, THREADS)
    started = time.time()
    model = WhisperModel(MODEL, device="cpu", compute_type=COMPUTE_TYPE,
                         cpu_threads=THREADS, download_root=MODEL_DIR)
    _set(model="ready")
    logging.info("model ready after %d s", time.time() - started)

    while True:
        job = store.claim_next(ROOT)
        if job is None:
            time.sleep(IDLE_SECONDS)
            continue
        job_id = job["id"]
        _set(job=job_id)
        logging.info("job %s: %s", job_id, job["name"])
        started = time.time()
        try:
            text, info = transcribe(model, store.audio_path(ROOT, job_id))
            store.finish(ROOT, job_id, text, info.language, round(info.duration, 1))
            logging.info("job %s done: %s, %.0f s of audio, %d s to transcribe",
                         job_id, info.language, info.duration, time.time() - started)
        except Exception as error:  # one broken file must not stop the queue
            logging.exception("job %s failed", job_id)
            store.fail(ROOT, job_id, f"{type(error).__name__}: {error}")
        finally:
            _set(job=None)


if __name__ == "__main__":
    if "--health" in sys.argv[1:]:
        sys.exit(health())
    main()
