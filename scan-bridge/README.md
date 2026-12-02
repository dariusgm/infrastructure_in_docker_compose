# scan-bridge: scanning from the Brother MFC-L2710DW into Paperless

Scans from the Brother MFC-L2710DW (document feeder and flatbed) go to Paperless. The printer has no
network folder or FTP destination on this model (checked on the panel and in the web UI, firmware ZJ),
so the server pulls the scans over the network with eSCL, the protocol behind AirScan. Three parts:

| Part | What it does |
| --- | --- |
| `pull_scan.py` | Library. Asks the scanner for pages, checks and merges them, writes PDFs into the inbox. |
| `web.py` | The scan page (Flask, served by gunicorn). Options, background scans, two-sided scans, `/health`. |
| `bridge.py` | Runs all the time. Moves each settled file from the inbox to the Paperless consume folder. |

Paperless then imports the files as usual (see `paperless/README.md`).

## Installation

### 1. Requirements

- The printer is on the LAN with a fixed address (here `192.168.178.60`). The server reaches it on port
  80 (eSCL). Nothing has to be configured on the printer for this.
- The NAS share for the consume folder is mounted at `/mnt/paperless-consume` (`server/consume-mount.sh`).
- The buchindex login exists: `${DATA_DIR}/buchindex/web/htpasswd` (used by `buchindex-web`).

### 2. Configuration in `.env`

Nothing is required. Optional:

| Variable | Default | Meaning |
| --- | --- | --- |
| `SCANNER_URL` | `http://192.168.178.60` | Address of the scanner. |

`.env.example` documents the variable. No secret is needed for the scan page.

### 3. Deploy

On the server (the deploy user, in the deploy directory):

```bash
python3 deploy.py deploy          # from the workstation, the usual way
# or on the server:
docker compose up -d --build scan-bridge scan-web buchindex-web dashboard
```

`buchindex-web` is recreated to publish port 8087, so the buchindex pages on 8085 and 8086 are
interrupted for a moment.

Check after the start:

```bash
docker compose ps scan-bridge scan-web buchindex-web   # scan-web shows (healthy)
curl -s http://127.0.0.1:8087/ -o /dev/null -w "%{http_code}\n"   # 401: the login gate works
```

Open `http://<HOST_IP>:8087` and log in with the buchindex credentials.

### 4. Update later

Changes to `scan-bridge/` need a rebuild of `scan-bridge` and `scan-web` (same image). Changes to
`buchindex-web/nginx.conf` need `docker compose restart buchindex-web` (a mounted file change is not
picked up by a recreate). Check with `docker compose exec buchindex-web nginx -t`.

## Changes to the repository

### `scan-bridge/Dockerfile`

One image for `scan-bridge` and `scan-web`. The entry point is `bridge.py`. `scan-web` overrides it.

```dockerfile
FROM python:3.11-slim-trixie
ENV PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1 PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
RUN pip install "pillow==13.0.0" "pypdf==7.2.0" "flask==3.1.3" "gunicorn==27.0.1" && pip check
RUN groupadd --gid 1000 scanbridge \
    && useradd --uid 1000 --gid scanbridge --no-create-home --shell /usr/sbin/nologin scanbridge
COPY bridge.py pull_scan.py web.py /opt/scan-bridge/
WORKDIR /opt/scan-bridge
USER scanbridge
ENTRYPOINT ["python", "/opt/scan-bridge/bridge.py"]
```

UID 1000 is the UID Paperless writes with, so the files on the share keep the same owner.

### `compose.yaml`

Four services are new or changed:

- `scan-bridge-init`: one-off. Gives the inbox to UID 1000, like `laya-init`.
- `scan-bridge`: runs `bridge.py`. No published port.
- `scan-web`: runs gunicorn with `web:app`. Same image as `scan-bridge`, `entrypoint: []`, memory limit
  256 MB, healthcheck on `/health`, read-only root file system with `/tmp` as tmpfs.
- `buchindex-web`: now depends on `scan-web` and publishes `${HOST_IP}:8087:8087`.

```yaml
  scan-bridge-init:
    image: docker.io/library/busybox:1.37.0
    restart: "no"
    logging: *logging
    command: ["sh", "-c", "chown -R 1000:1000 /inbox"]
    volumes:
      - ${DATA_DIR}/scan-bridge/inbox:/inbox

  scan-web:
    build: ./scan-bridge
    image: infrastructure-scan-bridge
    entrypoint: []
    command: ["gunicorn", "--bind", "0.0.0.0:8000", "--workers", "1", "--threads", "4", "web:app"]
    depends_on:
      scan-bridge-init:
        condition: service_completed_successfully
    restart: unless-stopped
    logging: *logging
    user: "1000:1000"
    security_opt: [no-new-privileges:true]
    cap_drop: [ALL]
    read_only: true
    tmpfs: [/tmp]
    mem_limit: 256m
    pids_limit: 64
    healthcheck:
      test: ["CMD", "python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=4)"]
      interval: 30s
      timeout: 5s
      retries: 3
      start_period: 20s
    environment:
      SCANNER_URL: ${SCANNER_URL:-http://192.168.178.60}
      HOME: /tmp          # gunicorn writes a control socket to HOME; the root file system is read-only
    volumes:
      - ${DATA_DIR}/scan-bridge/inbox:/var/spool/scan-bridge
```

`scan-bridge` is the same, with `command` left to the image default (`bridge.py`), `mem_limit: 128m`
and no `HOME` override.

### `buchindex-web/nginx.conf`

A third server block, on port 8087, with the same Basic-Auth file as ports 8085 and 8086:

```nginx
server {
    listen 8087;
    server_tokens off;
    client_max_body_size 1m;
    auth_basic "buchindex";
    auth_basic_user_file /etc/nginx/htpasswd;
    # Resolve scan-web per request (Docker DNS). A fixed address would break when scan-web is restarted.
    resolver 127.0.0.11 valid=10s;
    set $scan_web http://scan-web:8000;
    location / {
        proxy_pass $scan_web;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-For $remote_addr;
        proxy_set_header X-Forwarded-Proto $scheme;
    }
}
```

### Other files

- `dashboard/index.html`: "Scanner" entry on port 8087 and a row in the port table.
- `server/steps/images.py`: `scan-bridge` is on the list of locally built images.
- `paperless/README.md`: the scanner section points here.
- `.env.example`: `SCANNER_URL` is documented (optional).

## Using the scan page

Open the page on port 8087. Choices:

- **Source:** *Automatic* (default) uses the feeder if it holds paper, else the flatbed. *Document feeder*
  and *Flatbed* force one source.
- **Sides:** *One side* (default) or *Two sides*.
- **Colour:** *Grayscale* (default) or *Colour*. A colour scan without any colour is converted to grayscale.
- **Output:** *One document for all pages* (default) or *One document per page*.

Press **Scan**. The page refreshes every 5 seconds while a scan runs. Only one scan runs at a time.

### Feeder (document feeder)

- Load the pages face up and push them in until the feeder takes them. The page shows "document feeder
  has paper" when it is ready.
- The feeder is single sided. For two sides, the page scans all fronts first. Then turn the stack over,
  put it back in **reverse** order, load it, and press **Continue**. The backs are interleaved with the
  fronts (front 1, back 1, front 2, back 2 ...).

### Flatbed

- Face down on the glass, lid closed.
- Two sides: one sheet only. Scan the front, turn the sheet over on the glass, press **Continue**. The
  result is one document with the front first, then the back.

### Output

- The file names carry the source: `scan-20261202-192725-feeder.pdf` (one document) or
  `scan-20261202-192725-feeder-p3.pdf` (one document per page). Paperless titles show the same name.
- Blank pages are dropped and counted in the message. If nothing is left, nothing is delivered.

### Messages

| Message | Meaning |
| --- | --- |
| `Done: N page(s) from the feeder ...` | Files are in the inbox and will be delivered within about a minute. |
| `Not scanned: no paper in the document feeder` | Load the pages, then scan again. |
| `Not scanned: the scan is blank, nothing delivered` | Every page was blank. Check the side and the glass. |
| `Not scanned: scanner not reachable` | The printer does not answer on `SCANNER_URL`. |
| `Not scanned: old scan data could not be removed, scanning refused` | See "Temp jobs" below. |

## Temp jobs

- Each scan works in a job directory below `/tmp/scan-jobs` (tmpfs, inside the container). PDFs are
  written there, moved into the inbox, and the job directory is removed.
- Two-sided scans keep the first side in a job directory until the second side is scanned, or until
  **Cancel** is pressed.
- Before every scan, job directories older than one hour are removed. If one cannot be removed, the scan
  is refused and the page says so. That means something went wrong earlier. Check the container log.
- Restarting `scan-web` drops a pending two-sided scan from memory. Its job directory is removed later by
  the cleanup.

## Health check

`GET /health` on the container (`127.0.0.1:8000`, not published) returns JSON:

```json
{"status": "ok", "memory_mb": 70, "limit_mb": 256, "oom": 0, "oom_kill": 0, "busy": false}
```

- `status` is `oom` when the kernel has killed a process of the container for lack of memory
  (`oom_kill` above 0). Then the scan that was running was lost.
- `memory_mb` against `limit_mb` shows how close the container is to its limit.
- The compose healthcheck calls this endpoint every 30 seconds. `docker compose ps` shows `healthy` or
  `unhealthy`.

Memory notes: a full-size A4 page is about 32 MB in RGB. Pages are written one at a time, and the blank
and colour checks run at 1/8 scale, so 20 full-size pages peak at about 135 MB.

## Checks

```bash
docker compose ps scan-web scan-bridge                     # healthy / running
docker compose exec -T scan-web python -c "import urllib.request as u; print(u.urlopen('http://127.0.0.1:8000/health').read().decode())"
docker compose logs --tail 40 scan-web                      # scan progress and failures
docker compose logs --tail 30 scan-bridge                   # delivered and rejected files
docker compose exec -T scan-bridge ls -la /var/spool/scan-bridge   # files still waiting
findmnt /mnt/paperless-consume                             # the NAS share must be mounted
```

## Troubleshooting

- **502 on port 8087 after a restart of `scan-web`:** fixed by the `resolver` line in the nginx block.
  Without it, restart `buchindex-web`.
- **Blank pages from the feeder, the scanner counter does not move:** the input source must be sent in the
  pwg namespace as `Feeder`. A `scan:` namespace or the value `ADF` is ignored by the printer, which then
  scans the glass. The current code is correct; check it after changes to `SCAN_TEMPLATE`.
- **Scan stopped with no message, `scan-web` restarted:** the container was killed for memory. Look at
  `/health` (`oom_kill`). Load fewer pages per run or check the image size.
- **Files in the inbox but not in Paperless:** `docker compose logs paperless` shows consumption. Paperless
  imports the files a few at a time (OCR takes about 10 seconds per page).
- **Login refused:** the buchindex credentials are the same for ports 8085, 8086 and 8087.

## Tests done (2026-12-02)

- On the printer: feeder, grayscale, one document per page (17 pages, imported into Paperless). Flatbed,
  grayscale, one page (imported into Paperless). Scanner settings for the feeder and the flatbed, checked
  against the request SANE sends.
- Offline with a fake scanner: page order for two-sided scans (feeder and flatbed), cleanup and refusal of
  old temp jobs, memory of the PDF writer (20 full-size pages, about 135 MB), blank and colour checks, page
  routes and messages.
- Not yet tested on the printer: colour scans, two-sided feeder scans, two-sided flatbed scans, and one
  document for all pages from the feeder.

## Limits

- The printer's own feeder is single sided. Two sides are merged in software.
- Blank pages are dropped. A page that is almost blank (for example a light form) may be dropped.
- Colour is not tested on the printer yet.
- Scans are not kept after delivery. Paperless holds the only copy, so back up Paperless as usual.
