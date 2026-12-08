# transcribe: MP3 to text

Upload MP3 files, get the spoken text. The model is faster-whisper with `large-v3`, running on the CPU.
Nothing is recorded live: the files are uploaded, then transcribed one after another in the background.

The page lists the files, newest first. Each file has its name and its status, and below it the
transcript. A file without a transcript shows an empty box, and the box fills in when the transcription
is done. The page refreshes itself every three seconds.

Two containers from one image (`infrastructure-transcribe:1`):

| Service | What it does |
| --- | --- |
| `transcribe` | The web page (`web.py`, gunicorn). Upload, list, health. Publishes nothing: buchindex-web reaches it on port 8000. |
| `transcribe-worker` | The background transcription (`worker.py`). Loads the model once and works through the queue. |

They share the data directory and talk through files; there is no broker. The page writes a job, the worker
takes the oldest queued job, writes the transcript and marks the job done. The worker runs as one process,
so the transcriptions do not compete for the CPU.

## Files

| File | Purpose |
| --- | --- |
| `store.py` | The job store shared by both processes: jobs, queue, heartbeat. Standard library only. |
| `web.py` | Flask: the page, `GET/POST /api/jobs`, `/health`. |
| `worker.py` | The worker: model, queue loop, heartbeat thread. `--health` is the health check of the worker. |
| `static/` | `index.html` and `app.js`. No build step. |
| `test_transcribe.py` | Unit tests. No model is loaded. |
| `Dockerfile`, `requirements.txt` | The image. |

## Data

Everything is under `${DATA_DIR}/transcribe` (the bind mount `/var/spool/transcribe`):

```
jobs/<id>/audio.mp3        the uploaded file
jobs/<id>/job.json         name, status (queued, running, done, failed), times, language, duration, error
jobs/<id>/transcript.txt   the text
worker.json                heartbeat of the worker
models/                    the model (about 3 GB), downloaded once
```

The model is in `${DATA_DIR}/transcribe/models`. If that directory is empty, the first start of the worker
downloads the model from Hugging Face (`Systran/faster-whisper-large-v3`). To avoid that download, copy a
model cache there first. Uploads and transcripts are kept: nothing deletes them automatically. Remove a job
by deleting its directory `jobs/<id>` while the worker does not run it.

## Setup

Nothing to configure in `.env`. The page is published on port 8089 of `HOST_IP` by `buchindex-web`, behind the
same login as the other pages (`${DATA_DIR}/buchindex/web/htpasswd`). Deploy:

```bash
docker compose up -d --build transcribe transcribe-worker
docker compose up -d buchindex-web     # publishes port 8089; the other buchindex pages restart briefly
```

Check:

```bash
docker compose ps transcribe transcribe-worker            # both (healthy)
curl -s http://127.0.0.1:8089/ -o /dev/null -w "%{http_code}\n"   # 401 without login
curl -s -u <user> http://<HOST_IP>:8089/health            # {"status":"ok","worker":"ready",...}
```

`worker` in `/health` is `loading` while the model loads, `ready` once it can transcribe, and `down` when the
worker's heartbeat is older than a minute.

## Settings (compose.yaml)

| Variable | Value | Meaning |
| --- | --- | --- |
| `TRANSCRIBE_MODEL` | `large-v3` | faster-whisper model. |
| `TRANSCRIBE_COMPUTE_TYPE` | `int8` | Precision on the CPU. `float32` is slower and needs about twice the memory. |
| `TRANSCRIBE_THREADS` | `6` | CPU threads for one transcription. The host has 16 cores; the other services keep the rest. |
| `TRANSCRIBE_LANGUAGE` | empty | Empty detects the language from the audio. A code such as `de` skips the detection. |
| `TRANSCRIBE_MAX_UPLOAD_MB` | `512` | Largest upload. nginx (`buchindex-web/nginx.conf`) allows the same size. |

The worker has a memory limit of 6 GiB; during a transcription it uses about 2.4 GiB. The audio is decoded by
PyAV, which is bundled with faster-whisper, so no ffmpeg is needed. Voice activity detection (`vad_filter`)
skips silence; it makes the transcription faster and avoids invented text in silent parts.

## Speed

Measured once on the Ryzen 5825U of this host, with 6 threads and int8: a 27 s test file took 27 s to transcribe.
That is about real time, so a one-hour recording needs roughly an hour. This is one measurement, not a benchmark;
the queue handles the files one after another.

## Tests

```bash
cd transcribe
docker run --rm -v "$PWD":/src:ro -w /src --entrypoint python infrastructure-transcribe:1 -m unittest -v test_transcribe
```

## Operations

- Logs: `docker compose logs -f transcribe-worker` shows each job with its duration.
- A job that was running when the worker stopped goes back to the queue when the worker starts again.
- A failed job shows the error in the page (hover over the status) and is not retried. Upload it again to retry.
- The worker is restarted by Docker if it stops. The health check (`worker.py --health`) reports an unhealthy
  worker when the heartbeat is stale or the model is still loading.
