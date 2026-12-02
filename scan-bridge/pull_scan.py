"""Scan from the Brother MFC-L2710DW over the network (eSCL) into the scan inbox.

Used by web.py (the scan page). The scanner does not push scans anywhere on this model, so the server
asks for them. bridge.py then moves the finished files to the Paperless consume folder.

Every run works in a job directory below SCAN_JOBS (a temp directory). The PDFs are written there first,
then moved into the inbox, and the job directory is removed. Before each new run, job directories that
are older than JOB_MAX_AGE are removed. If any are still there after that, the run is refused: that
means something went wrong earlier.

Duplex: the feeder is single sided. Two sided documents are scanned in two passes. The fronts are
scanned first, the stack is turned over and put back in reverse order, and the backs are scanned. The
pages are then interleaved: front 1, back 1, front 2, back 2, ...

What was tested (2026-12-02), so the settings are not guesses:
- Feeder: InputSource "Feeder" in the pwg namespace, height 4200 (355.6 mm, the feeder maximum from
  ScannerCapabilities). The request matches the one SANE's airscan client sends (captured through a
  logging proxy). With InputSource in the scan namespace, the printer ignored the source and scanned the
  glass instead, so the namespace matters.
- The feeder reports only AdfSimplexInputCaps, so the device has no duplex feeder.
- Flatbed: InputSource "Platen", height 3507 (A4). Produces real pages.
- Blank pages (almost no dark pixels) are dropped. Handwriting gives about 1.8 % dark pixels, an empty
  page about 0 %. Average brightness is not used: a sheet with a little text is still about 251 of 255.
- Colour: the scanner accepts RGB24 for both sources. A colour scan with no colour in it is converted
  to grayscale.
"""

import io
import json
import logging
import os
import re
import shutil
import tempfile
import threading
import time
import urllib.error
import urllib.request

from PIL import Image
from pypdf import PdfWriter

log = logging.getLogger("scan")

SCANNER_URL = os.environ.get("SCANNER_URL", "http://192.168.178.60").rstrip("/")
INBOX = os.environ.get("SCAN_INBOX", "/var/spool/scan-bridge")
JOBS = os.environ.get("SCAN_JOBS", "/tmp/scan-jobs")
RESOLUTION = int(os.environ.get("SCAN_RESOLUTION", "300"))
BUSY_RETRIES = 6
BUSY_WAIT = 10
PAGE_BUSY_RETRIES = 20
PAGE_BUSY_WAIT = 3
PAGE_TIMEOUT = 120
JOB_MAX_AGE = 3600  # seconds

# A page counts as blank when fewer than this share of its pixels is dark.
BLANK_DARK_SHARE = 0.002
# A colour scan counts as coloured when the mean saturation is above this value (0-255).
COLOUR_SATURATION = 8

SOURCE_SETTINGS = {
    "feeder": {"input": "Feeder", "height": 4200},
    "flatbed": {"input": "Platen", "height": 3507},
}
COLOR_MODES = {"gray": "Grayscale8", "colour": "RGB24"}

# Same structure as the request SANE's airscan client sends. Note the namespaces: InputSource is pwg:,
# ColorMode is scan:.
SCAN_TEMPLATE = (
    '<?xml version="1.0" encoding="UTF-8"?>'
    '<scan:ScanSettings xmlns:pwg="http://www.pwg.org/schemas/2010/12/sm" '
    'xmlns:scan="http://schemas.hp.com/imaging/escl/2011/05/03">'
    '<pwg:Version>2.0</pwg:Version>'
    '<pwg:ScanRegions><pwg:ScanRegion>'
    '<pwg:ContentRegionUnits>escl:ThreeHundredthsOfInches</pwg:ContentRegionUnits>'
    '<pwg:XOffset>0</pwg:XOffset><pwg:YOffset>0</pwg:YOffset>'
    '<pwg:Width>2550</pwg:Width><pwg:Height>{height}</pwg:Height>'
    '</pwg:ScanRegion></pwg:ScanRegions>'
    '<pwg:InputSource>{input}</pwg:InputSource>'
    '<scan:ColorMode>{color}</scan:ColorMode>'
    '<pwg:DocumentFormat>image/jpeg</pwg:DocumentFormat>'
    '<scan:DocumentFormatExt>image/jpeg</scan:DocumentFormatExt>'
    '<scan:XResolution>{dpi}</scan:XResolution><scan:YResolution>{dpi}</scan:YResolution>'
    '<scan:Duplex>false</scan:Duplex>'
    '</scan:ScanSettings>'
)

# One scan at a time: the scanner handles one job at a time.
scan_lock = threading.Lock()


class ScannerError(Exception):
    pass


# --- temp job directories -------------------------------------------------------------------------

def clean_old_jobs(now=None):
    """Remove job directories older than JOB_MAX_AGE. Raises ScannerError if old ones are still there,
    which means the cleanup failed and the scan must not run."""
    now = time.time() if now is None else now
    os.makedirs(JOBS, exist_ok=True)
    remaining = []
    for name in os.listdir(JOBS):
        path = os.path.join(JOBS, name)
        if not os.path.isdir(path) or now - os.path.getmtime(path) < JOB_MAX_AGE:
            continue
        try:
            shutil.rmtree(path)
            log.info("removed old job directory %s", name)
        except OSError as error:
            remaining.append(f"{name} ({error})")
    if remaining:
        raise ScannerError("old scan data could not be removed, scanning refused: " + ", ".join(remaining))
    for name in os.listdir(JOBS):
        path = os.path.join(JOBS, name)
        if os.path.isdir(path) and now - os.path.getmtime(path) >= JOB_MAX_AGE:
            raise ScannerError(f"old scan data still present ({name}), scanning refused")


def new_job(meta):
    os.makedirs(JOBS, exist_ok=True)
    path = tempfile.mkdtemp(prefix="job-", dir=JOBS)
    with open(os.path.join(path, "meta.json"), "w") as f:
        json.dump(meta, f)
    return path


def read_job(path):
    with open(os.path.join(path, "meta.json")) as f:
        return json.load(f)


def save_pages(path, name, pages):
    """Keep the raw page bytes of one pass in the job directory, one file per page."""
    for number, data in enumerate(pages, start=1):
        with open(os.path.join(path, f"{name}-{number:03d}.jpg"), "wb") as f:
            f.write(data)


def load_pages(path, name):
    files = sorted(f for f in os.listdir(path) if f.startswith(f"{name}-") and f.endswith(".jpg"))
    pages = []
    for file in files:
        with open(os.path.join(path, file), "rb") as f:
            pages.append(f.read())
    return pages


def remove_job(path):
    shutil.rmtree(path, ignore_errors=True)


# --- scanner -------------------------------------------------------------------------------------

def request(method, url, body=None, headers=None, timeout=30):
    req = urllib.request.Request(url, data=body, method=method, headers=headers or {})
    return urllib.request.urlopen(req, timeout=timeout)


def feeder_has_paper():
    """True when the document feeder reports paper. Raises ScannerError when the scanner does not answer."""
    try:
        with request("GET", f"{SCANNER_URL}/eSCL/ScannerStatus") as r:
            status = r.read().decode("utf-8", errors="replace")
    except (urllib.error.URLError, OSError) as error:
        raise ScannerError(f"scanner not reachable: {error}")
    match = re.search(r"<scan:AdfState>([^<]+)</scan:AdfState>", status)
    return bool(match) and match.group(1) == "ScannerAdfLoaded"


def scan_xml(source, color):
    settings = SOURCE_SETTINGS[source]
    return SCAN_TEMPLATE.format(dpi=RESOLUTION, input=settings["input"], height=settings["height"],
                                color=COLOR_MODES[color]).encode("utf-8")


def create_job(source, color):
    """Start a scan job. The scanner answers 503 while it is busy, so retry for a while."""
    for attempt in range(BUSY_RETRIES):
        try:
            with request("POST", f"{SCANNER_URL}/eSCL/ScanJobs", scan_xml(source, color),
                         {"Content-Type": "text/xml"}) as r:
                location = r.headers.get("Location")
                if not location:
                    raise ScannerError("scanner accepted the job without a job address")
                return location
        except urllib.error.HTTPError as error:
            if error.code != 503:
                raise ScannerError(f"scanner refused the job: HTTP {error.code}")
            log.info("scanner busy, retry %d/%d", attempt + 1, BUSY_RETRIES)
            time.sleep(BUSY_WAIT)
    raise ScannerError("scanner stayed busy, nothing scanned")


def pull_pages(job):
    """Fetch pages until the source is empty. Returns the page images as bytes.

    The scanner answers 503 while it is still feeding the next sheet, so 503 is retried for a while.
    404 means the job is finished.
    """
    pages = []
    busy = 0
    while True:
        try:
            with request("GET", f"{job}/NextDocument", timeout=PAGE_TIMEOUT) as r:
                pages.append(r.read())
                busy = 0
                log.info("page %d received", len(pages))
        except urllib.error.HTTPError as error:
            if error.code == 503 and busy < PAGE_BUSY_RETRIES:
                busy += 1
                time.sleep(PAGE_BUSY_WAIT)
                continue
            if error.code in (404, 503) and pages:
                return pages
            if error.code == 503:
                raise ScannerError("no page could be scanned (source empty or busy)")
            raise ScannerError(f"scanner returned HTTP {error.code} while reading the pages")


def delete_job(job):
    try:
        request("DELETE", job, timeout=10).close()
    except (urllib.error.URLError, OSError):
        pass


def run_pass(source, color):
    """One pass through the source. Returns the raw page bytes."""
    job = create_job(source, color)
    try:
        return pull_pages(job)
    finally:
        delete_job(job)


# --- pages ---------------------------------------------------------------------------------------

def _pixels(image):
    return image.get_flattened_data() if hasattr(image, "get_flattened_data") else image.getdata()


def is_blank(image):
    """True when the page has (almost) no dark pixels: an empty glass or a blank back side."""
    grey = image.convert("L")
    dark = sum(1 for v in _pixels(grey) if v < 200)
    return dark / (grey.size[0] * grey.size[1]) < BLANK_DARK_SHARE


def has_colour(image):
    saturation = image.convert("HSV").split()[1]
    values = _pixels(saturation)
    return sum(values) / (saturation.size[0] * saturation.size[1]) > COLOUR_SATURATION


def interleave(fronts, backs):
    """Front and back passes to one list of pages in document order.

    The backs come out of the feeder in reverse order (the stack was turned over and put back reversed),
    so back i belongs to sheet n-i.
    """
    if len(fronts) != len(backs):
        raise ScannerError(f"front and back passes have different page counts ({len(fronts)} and {len(backs)})")
    pages = []
    for index, front in enumerate(fronts):
        pages.append(front)
        pages.append(backs[len(backs) - 1 - index])
    return pages


def finish(pages, color, per_page, source):
    """Turn raw page bytes into PDFs in the inbox. Blank pages are dropped first. The file name carries
    the source ("feeder" or "flatbed"), so Paperless shows where a document came from.

    Memory: a page is decoded only while it is checked or written, never all pages at once. The container
    has a 256 MB limit, and a full page is about 32 MB in RGB.
    """
    keep = []
    any_colour = False
    blank_dropped = 0
    for data in pages:
        with Image.open(io.BytesIO(data)) as image:
            # Blank and colour checks at 1/8 scale: JPEG decodes that size cheaply, and the checks do not
            # need full resolution.
            image.draft("RGB", (image.size[0] // 8, image.size[1] // 8))
            small = image.convert("RGB")
            if is_blank(small):
                blank_dropped += 1
                continue
            if color == "colour" and has_colour(small):
                any_colour = True
        keep.append(data)
    if not keep:
        raise ScannerError("the scan is blank, nothing delivered")
    grey = color == "gray" or not any_colour

    stamp = time.strftime("scan-%Y%m%d-%H%M%S") + f"-{source}"
    work = new_job({"stage": "writing", "created": stamp})
    try:
        page_pdfs = []
        for number, data in enumerate(keep, start=1):
            with Image.open(io.BytesIO(data)) as image:
                page = image.convert("L" if grey else "RGB")
                path = os.path.join(work, f"page-{number:03d}.pdf")
                page.save(path, "PDF", resolution=float(RESOLUTION))
                page.close()
            page_pdfs.append(path)

        groups = [[path] for path in page_pdfs] if per_page else [page_pdfs]
        files = []
        for number, group in enumerate(groups, start=1):
            suffix = f"-p{number}" if per_page else ""
            name = f"{stamp}{suffix}.pdf"
            out = os.path.join(work, "out-" + name)
            if len(group) == 1:
                shutil.copyfile(group[0], out)
            else:
                writer = PdfWriter()
                for path in group:
                    writer.append(path)
                with open(out, "wb") as f:
                    writer.write(f)
                writer.close()
            target = os.path.join(INBOX, name)
            shutil.move(out, target)
            files.append(target)
    finally:
        remove_job(work)
    log.info("wrote %d file(s), %d page(s), %d blank dropped", len(files), len(keep), blank_dropped)
    return {"files": files, "pages": len(keep), "blank_dropped": blank_dropped, "source": source}


def check_choices(source, color):
    if source not in ("auto", *SOURCE_SETTINGS):
        raise ScannerError(f"unknown source {source}")
    if color not in COLOR_MODES:
        raise ScannerError(f"unknown colour setting {color}")


def resolve_source(source, paper):
    if source == "auto":
        return "feeder" if paper else "flatbed"
    if source == "feeder" and not paper:
        raise ScannerError("no paper in the document feeder")
    return source


# --- public entry points -------------------------------------------------------------------------

def scan(source="auto", color="gray", per_page=False):
    """One pass, one or more PDFs. Returns a dict (files, pages, blank_dropped, source).

    source: "auto" (feeder if it holds paper, else flatbed), "feeder" or "flatbed".
    color: "gray" or "colour". per_page: one PDF per page instead of one PDF for all pages.
    """
    check_choices(source, color)
    with scan_lock:
        clean_old_jobs()
        paper = feeder_has_paper()
        source = resolve_source(source, paper)
        log.info("scan from %s, %s, %s", source, color, "one file per page" if per_page else "one document")
        pages = run_pass(source, color)
        result = finish(pages, color, per_page, source)
        return result


def duplex_front(color="gray"):
    """Duplex, first pass: scan the fronts from the feeder and keep them in a job directory.

    Returns the job directory name and the number of front pages. Call duplex_back() with it next.
    """
    check_choices("feeder", color)
    with scan_lock:
        clean_old_jobs()
        if not feeder_has_paper():
            raise ScannerError("no paper in the document feeder")
        fronts = run_pass("feeder", color)
        if not fronts:
            raise ScannerError("no page came from the feeder")
        job = new_job({"stage": "front", "color": color, "fronts": len(fronts)})
        save_pages(job, "front", fronts)
        return os.path.basename(job), len(fronts)


def duplex_back(job_name, per_page=False):
    """Duplex, second pass: scan the backs and write the interleaved document.

    Raises ScannerError (and removes the job) when the page counts differ.
    """
    path = os.path.join(JOBS, job_name)
    with scan_lock:
        clean_old_jobs()
        if not os.path.isdir(path):
            raise ScannerError("the front pass is gone (too old or cancelled), start again")
        meta = read_job(path)
        try:
            if not feeder_has_paper():
                raise ScannerError("no paper in the document feeder for the back pass")
            backs = run_pass("feeder", meta["color"])
            fronts = load_pages(path, "front")
            pages = interleave(fronts, backs)
            result = finish(pages, meta["color"], per_page, "feeder")
            return result
        finally:
            remove_job(path)


def duplex_cancel(job_name):
    path = os.path.join(JOBS, job_name)
    if os.path.isdir(path):
        remove_job(path)



def flatbed_front(color="gray"):
    """Two sides on the flatbed, one sheet: scan the front and keep it in a job directory.

    Returns the job directory name. Call flatbed_back() with it after the sheet is turned over.
    """
    check_choices("flatbed", color)
    with scan_lock:
        clean_old_jobs()
        pages = run_pass("flatbed", color)
        if len(pages) != 1:
            raise ScannerError(f"the glass returned {len(pages)} pages, expected 1")
        job = new_job({"stage": "flatbed-front", "color": color})
        save_pages(job, "front", pages)
        return os.path.basename(job)


def flatbed_back(job_name, per_page=False):
    """Two sides on the flatbed, second scan: scan the back and write front and back as one sheet."""
    path = os.path.join(JOBS, job_name)
    with scan_lock:
        clean_old_jobs()
        if not os.path.isdir(path):
            raise ScannerError("the front side is gone (too old or cancelled), start again")
        meta = read_job(path)
        try:
            backs = run_pass("flatbed", meta["color"])
            if len(backs) != 1:
                raise ScannerError(f"the glass returned {len(backs)} pages, expected 1")
            fronts = load_pages(path, "front")
            result = finish(fronts + backs, meta["color"], per_page, "flatbed")
            return result
        finally:
            remove_job(path)
