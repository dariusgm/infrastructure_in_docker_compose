# MP3 transcription with faster-whisper (large-v3, CPU). One image for two services in compose:
# transcribe (the web page, gunicorn) and transcribe-worker (worker.py, the background transcription).
# The CPU wheels of ctranslate2 come with faster-whisper, so nothing else is installed. Audio decoding
# uses the PyAV wheel (bundled FFmpeg), so no ffmpeg package is needed.
FROM python:3.11-slim-trixie

ENV PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

COPY requirements.txt /opt/transcribe/requirements.txt
RUN pip install -r /opt/transcribe/requirements.txt && pip check

# The container runs as root, like nas-backup. Docker runs rootless here, so files written to the bind
# mount belong to the host user, not to root. cap_drop ALL (compose) removes the capabilities root would have.
COPY store.py web.py worker.py /opt/transcribe/
COPY static /opt/transcribe/static
WORKDIR /opt/transcribe

EXPOSE 8000
CMD ["python", "/opt/transcribe/worker.py"]
