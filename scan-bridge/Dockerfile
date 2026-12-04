# Scan service: bridge.py moves scans to the Paperless consume folder, web.py is the scan page
# (pull_scan.py does the scanning). Both run from this image; compose picks the command per service.
FROM python:3.11-slim-trixie

ENV PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

RUN pip install "pillow==13.0.0" "pypdf==7.2.0" "flask==3.1.3" "gunicorn==27.0.1" && pip check

# UID 1000 is the UID Paperless writes with, so the scans on the share get the same owner.
RUN groupadd --gid 1000 scanbridge \
    && useradd --uid 1000 --gid scanbridge --no-create-home --shell /usr/sbin/nologin scanbridge

COPY bridge.py pull_scan.py pages.py batch.py web.py /opt/scan-bridge/
COPY static /opt/scan-bridge/static
WORKDIR /opt/scan-bridge

USER scanbridge

ENTRYPOINT ["python", "/opt/scan-bridge/bridge.py"]
