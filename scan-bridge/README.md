# scan-bridge: scanning from the Brother MFC-L2710DW into Paperless

Scans from the Brother MFC-L2710DW (document feeder and flatbed) go to Paperless. The printer has no
network folder or FTP destination on this model (checked on the panel and in the web UI, firmware ZJ),
so the server pulls the scans over the network with eSCL, the protocol behind AirScan.

Scanned pages are collected in a **batch** first. You see every page as a preview, arrange the pages into
documents by drag and drop, and only then send each document to Paperless. Nothing is sent automatically.

Four parts:

| Part | What it does |
| --- | --- |
| `pull_scan.py` | Asks the scanner for pages (eSCL). Returns the raw page images. |
| `pages.py` | Image work: blank and colour detection, the crop box, thumbnails, PDF output. |
| `batch.py` | The batch: pages and documents kept in staging until they are sent. Sending writes a PDF into the inbox. |
| `web.py` + `static/` | The scan page (Flask, served by gunicorn): scan controls, preview, drag and drop. |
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
...
COPY bridge.py pull_scan.py pages.py batch.py web.py /opt/scan-bridge/
COPY static /opt/scan-bridge/static
...
ENTRYPOINT ["python", "/opt/scan-bridge/bridge.py"]
```

UID 1000 is the UID Paperless writes with, so the files on the share keep the same owner.

### `compose.yaml`

- `scan-bridge-init`: one-off. Gives the inbox and the staging folder to UID 1000.
- `scan-bridge`: runs `bridge.py`. No published port. Unchanged.
- `scan-web`: runs gunicorn with `web:app`. Same image, `entrypoint: []`, memory limit 256 MB, healthcheck
  on `/health`, read-only root file system with `/tmp` as tmpfs. Two volumes: the inbox and the staging
  folder (`SCAN_STAGING=/var/spool/scan-staging`).
- `buchindex-web`: depends on `scan-web` and publishes `${HOST_IP}:8087:8087`.

```yaml
  scan-bridge-init:
    command: ["sh", "-c", "chown -R 1000:1000 /inbox /staging"]
    volumes:
      - ${DATA_DIR}/scan-bridge/inbox:/inbox
      - ${DATA_DIR}/scan-bridge/staging:/staging

  scan-web:
    ...
    environment:
      SCANNER_URL: ${SCANNER_URL:-http://192.168.178.60}
      SCAN_STAGING: /var/spool/scan-staging
      HOME: /tmp
    volumes:
      - ${DATA_DIR}/scan-bridge/inbox:/var/spool/scan-bridge
      - ${DATA_DIR}/scan-bridge/staging:/var/spool/scan-staging
```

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

Open the page on port 8087.

### Scan controls

- **Source:** *Automatic* (default) uses the feeder if it holds paper, else the flatbed. *Document feeder*
  and *Flatbed* force one source.
- **Sides:** *One side* (default) or *Two sides*. Two sides applies to the feeder only (see below).
- **Colour:** *Grayscale* (default) or *Colour*. A colour scan without any colour is kept in grayscale.
- **Output:**
  - *One document for all pages of this scan* (default): the pages of the scan form one document.
  - *One document per page*: every page becomes a document of its own.
  - *Add to the last document instead of a new one* (only with one document for the scan): the pages join
    the last document of the batch. Use it for a stapled document scanned page by page on the flatbed.
    Use **New document** on the batch to start a fresh one.

Press **Scan**. The page refreshes while a scan runs. Only one scan runs at a time.

### Feeder

- Load the pages face up and push them in until the feeder takes them. The page shows "document feeder
  has paper" when it is ready.
- Pages from the feeder are added to the batch in one go.
- **Two sides:** the feeder is single sided. The page scans all fronts first. Then turn the stack over,
  put it back in **reverse** order, load it, and press **Continue**. The backs are interleaved with the
  fronts (front 1, back 1, front 2, back 2 ...).

### Flatbed

- Face down on the glass, lid closed. **One page per scan.** Place the next page and press Scan again.
  Stapled documents work this way: every page is scanned separately.
- Two sides on the flatbed: scan the front, turn the sheet over on the glass, scan again. Both sides are
  two pages in the batch, and you put them in order.
- The scan area is always A4. The page is cropped afterwards (see below).

### The batch

Every scanned page appears as a preview, in the order it was scanned. Pages are grouped into
**documents**, each with a title.

- **Drag and drop:** drag a page onto another page to put it in front of that page (in the same or
  another document). Drag it onto the empty part of a document to add it at the end. Drag it onto
  **New document** to split it off into its own document.
- **Touch screens:** each page has ◀ and ▶ buttons (move within the document) and a "Move to…" menu
  (another document or a new one).
- **Include:** a page is sent when its *include* box is ticked. Blank pages are shown with a *blank*
  badge and are not included. Tick *include* to keep one anyway.
- **Crop:** pages are cropped to their content by default (see below). Untick *crop* to keep the full
  A4 page of that scan.
- **✕:** removes a page from the batch.
- **Title:** the name of the document. It becomes the file name in Paperless (without the timestamp,
  which the bridge adds). Spaces and other characters are replaced with `_`.
- **Send to Paperless:** writes the document's included pages as one PDF into the inbox, then removes
  the document from the batch. The button is disabled when no page is included.
- **Discard document:** removes the document and its pages without sending.

Nothing is sent until you press a send button. Sent documents are not kept.

### Cropping

Each page is trimmed to its content: the bounding box of everything darker than a light grey, plus a
margin of 5 mm. An A5 sheet on the glass therefore becomes an A5 page in the PDF, and a full A4 page stays
A4. The crop uses the real resolution (300 dpi), so the size is correct.

Limits of the crop:

- It assumes the scanner lid behind the page is white (the Brother's lid is).
- It follows the ink, not the paper. A sheet whose last few centimetres are empty is trimmed at its last
  ink plus the margin.
- It does not straighten a sheet that was placed crooked on the glass.

### Messages

| Message | Meaning |
| --- | --- |
| `Done: N page(s) from the feeder added to the batch.` | The pages are in the batch. Check the preview. |
| `... N blank page(s) marked and not included.` | Blank pages are shown but not sent. Tick *include* to keep one. |
| `Sent <file> to Paperless with N page(s).` | The PDF is in the inbox and will be imported within about a minute. |
| `Not scanned: no paper in the document feeder` | Load the pages, then scan again. |
| `Not scanned: scanner not reachable` | The printer does not answer on `SCANNER_URL`. |
| `Not scanned: old scan data could not be removed, scanning refused` | See "Temp jobs" below. |
| `Not added: ...` | The batch refused the change, for example an empty title or a document with no pages to send. |

## Staging and temp jobs

- **Batch:** `SCAN_STAGING` (`${DATA_DIR}/scan-bridge/staging`, a real disk folder). It holds `batch.json`
  (the documents and page settings) and `pages/` (one raw scan and one preview per page). It survives a
  restart of `scan-web`.
- **Old batches:** a batch that has not been changed for 24 hours is removed when the next scan starts. The
  log says so. Send or discard documents before that.
- **Sending:** the PDF is written into `inbox/.partial/` and moved into the inbox in one step, so the bridge
  never sees a half-written file. A document that fails to send stays in the batch.
- **Two-sided feeder scans:** the fronts are kept in a job directory below `/tmp/scan-jobs` (tmpfs) until
  the backs are scanned, or until **Cancel** is pressed. Restarting `scan-web` drops a pending two-sided
  scan from memory; its job directory is removed later.
- **Before every scan:** job directories older than one hour are removed. If one cannot be removed, the
  scan is refused and the page says so. Check the container log.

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

Memory notes: a page is decoded at full size only while it is written into a PDF, one page at a time. The
blank, colour and crop checks and the previews run at 1/8 scale. A full A4 page is about 32 MB in RGB.

## API (used by the scan page)

The page calls these routes with JSON. Each request that changes something must send the header
`X-Requested-With: scan-page`; without it the server answers 403.

| Route | Does |
| --- | --- |
| `GET /api/state` | Busy flag, message, pending two-sided scan, scanner line, documents with their pages. |
| `POST /api/scan` | `{source, sides, color, layout, append}`. `layout` is `document` or `page`. Starts a scan in the background. |
| `POST /api/scan/continue`, `POST /api/scan/cancel` | The back pass of a two-sided feeder scan, or cancel it. |
| `GET /api/page/<id>/thumb` | The preview of a page (JPEG). |
| `POST /api/page/<id>/update` | `{crop}` or `{include}`. |
| `POST /api/page/<id>/move` | `{document, before}`. `document` is a document id or `"new"`. |
| `POST /api/page/<id>/discard` | Removes a page. |
| `POST /api/document` | Creates an empty document at the end. |
| `POST /api/document/<id>/title` | `{title}`. |
| `POST /api/document/<id>/send` | Sends the document to the inbox. |
| `POST /api/document/<id>/delete` | Discards the document and its pages. |

## Checks

```bash
docker compose ps scan-web scan-bridge                     # healthy / running
docker compose exec -T scan-web python -c "import urllib.request as u; print(u.urlopen('http://127.0.0.1:8000/health').read().decode())"
docker compose logs --tail 40 scan-web                      # scan progress and failures
docker compose logs --tail 30 scan-bridge                   # delivered and rejected files
docker compose exec -T scan-bridge ls -la /var/spool/scan-bridge   # files still waiting
docker compose exec -T scan-web ls -la /var/spool/scan-staging     # batch.json and pages/
findmnt /mnt/paperless-consume                             # the NAS share must be mounted
```

## Troubleshooting

- **502 on port 8087 after a restart of `scan-web`:** fixed by the `resolver` line in the nginx block.
  Without it, restart `buchindex-web`.
- **Blank pages from the feeder, the scanner counter does not move:** the input source must be sent in the
  pwg namespace as `Feeder`. A `scan:` namespace or the value `ADF` is ignored by the printer, which then
  scans the glass. The current code is correct; check it after changes to `SCAN_TEMPLATE`.
- **Scan stopped with no message, `scan-web` restarted:** the container was killed for memory. Look at
  `/health` (`oom_kill`). Send documents more often or check the image size.
- **The batch disappeared:** it was not changed for 24 hours, or the staging folder was removed. The log
  of `scan-web` says which.
- **A document is in the batch but not in Paperless after Send:** `docker compose logs paperless` shows
  consumption. Paperless imports the files a few at a time (OCR takes about 10 seconds per page).
- **Login refused:** the buchindex credentials are the same for ports 8085, 8086 and 8087.

## Tests

Offline, with synthetic scanner pages and the pinned library versions (Pillow 13.0.0, pypdf 7.2.0,
Flask 3.1.3):

```bash
cd scan-bridge && python -m unittest -v test_scan_batch
```

The tests cover the crop (A5 and A4 size, the margin), blank and colour detection, the PDF page sizes,
batch operations (add, move, split, discard, crop and include toggles, titles, sending, name clashes,
expiry), the page order of two-sided feeder scans, and the web API (header check, flatbed scan, two-sided
feeder scan with Continue, send, move).

Not yet tested on the printer: the crop on real pages (A5 from the flatbed and the feeder), a stapled
multi-page document on the flatbed, two-sided feeder scans with the batch, colour scans, and a restart of
`scan-web` during a batch.

## Limits

- The printer's own feeder is single sided. Two sides are merged in software.
- Blank pages are not sent by default and are shown in the batch. A page that is almost blank (for
  example a light form) may be marked blank: check the preview.
- The crop follows the ink (see "Cropping").
- Batches are kept for 24 hours without changes. Paperless holds the only copy after sending, so back up
  Paperless as usual.
