"""The scan batch: scanned pages wait here until they are sent to Paperless.

Nothing reaches the inbox until a document is sent. A batch holds documents, each an ordered list of
pages. A page is one scanned sheet: its raw JPEG, a thumbnail, its crop box, and whether it is included.
Blank pages are kept, marked, and not included by default.

Storage (SCAN_STAGING, a volume that survives restarts):
  batch.json        documents and page settings
  pages/<id>.jpg    raw scan of a page
  pages/<id>-thumb.jpg   preview, cropped when the page is cropped

A batch that has not been changed for MAX_AGE is removed when the next scan starts.
Sending a document writes one PDF into the inbox (through a .partial folder, so bridge.py never sees a
half-written file) and then removes that document from the batch.
"""

import json
import logging
import os
import re
import shutil
import tempfile
import threading
import time
import uuid

import pages as pg

log = logging.getLogger("batch")

STAGING = os.environ.get("SCAN_STAGING", "/var/spool/scan-staging")
MAX_AGE = 24 * 3600
ID_PATTERN = re.compile(r"^[0-9a-f]{32}$")
TITLE_MAX = 120

lock = threading.RLock()


class BatchError(Exception):
    pass


def _state_path():
    return os.path.join(STAGING, "batch.json")


def _pages_dir():
    return os.path.join(STAGING, "pages")


def _raw_path(pid):
    return os.path.join(_pages_dir(), f"{pid}.jpg")


def _thumb_path(pid):
    return os.path.join(_pages_dir(), f"{pid}-thumb.jpg")


def _load():
    try:
        with open(_state_path()) as f:
            return json.load(f)
    except FileNotFoundError:
        return {"documents": [], "pages": {}}


def _save(state):
    os.makedirs(STAGING, exist_ok=True)
    tmp = _state_path() + ".tmp"
    with open(tmp, "w") as f:
        json.dump(state, f)
    os.replace(tmp, _state_path())


def _check_id(value):
    if not isinstance(value, str) or not ID_PATTERN.match(value):
        raise BatchError("unknown page or document")
    return value


def _find_doc(state, did):
    _check_id(did)
    for doc in state["documents"]:
        if doc["id"] == did:
            return doc
    raise BatchError("unknown document")


def _find_page(state, pid):
    _check_id(pid)
    if pid not in state["pages"]:
        raise BatchError("unknown page")
    return state["pages"][pid]


def _doc_of(state, pid):
    for doc in state["documents"]:
        if pid in doc["pages"]:
            return doc
    raise BatchError("page is in no document")


def _effective_box(info):
    return info["box"] if info["crop"] and info["box"] else None


def _new_doc(state, position=None):
    # The number keeps titles apart when several documents are made in the same second (one per page).
    title = time.strftime("scan-%Y%m%d-%H%M%S") + f"-{len(state['documents']) + 1:02d}"
    doc = {"id": uuid.uuid4().hex, "title": title, "pages": []}
    if position is None:
        state["documents"].append(doc)
    else:
        state["documents"].insert(max(0, min(position, len(state["documents"]))), doc)
    return doc


def _remove_page_files(pid):
    for path in (_raw_path(pid), _thumb_path(pid)):
        try:
            os.remove(path)
        except FileNotFoundError:
            pass


def _clean_title(title):
    title = (title or "").strip()
    if not title or len(title) > TITLE_MAX:
        raise BatchError(f"the title must be 1 to {TITLE_MAX} characters")
    return title


# --- batch maintenance ---------------------------------------------------------------------------

def expire_old(now=None):
    """Remove the whole batch when it has not been changed for MAX_AGE."""
    now = time.time() if now is None else now
    with lock:
        try:
            age = now - os.path.getmtime(_state_path())
        except FileNotFoundError:
            return False
        if age < MAX_AGE:
            return False
        shutil.rmtree(_pages_dir(), ignore_errors=True)
        os.remove(_state_path())
        log.warning("removed a batch that was not changed for 24 hours")
        return True


# --- adding and changing pages -------------------------------------------------------------------

LAYOUTS = ("document", "page")


def add_pages(raws, colour_mode, source, layout="document", append=False):
    """Add scanned pages (raw JPEG bytes, in scan order) to the batch.

    layout "document": all pages of this scan form one document. With append, they join the last document
    of the batch instead of starting a new one (for a stapled document scanned page by page).
    layout "page": every page is a document of its own.

    Returns (number of pages added, number of blank pages among them).
    """
    if layout not in LAYOUTS:
        raise BatchError("unknown output layout")
    if not raws:
        return 0, 0
    with lock:
        state = _load()
        if layout == "document" and append and state["documents"]:
            doc = state["documents"][-1]
        else:
            doc = None   # a new document, made for the first page (or for each page)
        os.makedirs(_pages_dir(), exist_ok=True)
        written = []
        blanks = 0
        try:
            for data in raws:
                if doc is None or layout == "page":
                    doc = _new_doc(state)
                pid = uuid.uuid4().hex
                info = pg.analyse(data, colour_mode)
                with open(_raw_path(pid), "wb") as f:
                    f.write(data)
                written.append(pid)
                page = {
                    "box": info["box"], "crop": True, "colour": info["colour"], "blank": info["blank"],
                    "include": not info["blank"], "source": source, "size": info["size"],
                }
                with open(_thumb_path(pid), "wb") as f:
                    f.write(pg.thumbnail(data, _effective_box(page)))
                state["pages"][pid] = page
                doc["pages"].append(pid)
                blanks += info["blank"]
            _save(state)
        except Exception:
            for pid in written:
                _remove_page_files(pid)
            raise
        log.info("added %d page(s) from the %s, %d blank", len(raws), source, blanks)
        return len(raws), blanks


def view():
    """The batch as plain data for the page: documents in order, pages in order."""
    with lock:
        state = _load()
    documents = []
    for doc in state["documents"]:
        pages = []
        for pid in doc["pages"]:
            info = state["pages"][pid]
            pages.append({
                "id": pid, "include": info["include"], "blank": info["blank"], "crop": info["crop"],
                "cropable": info["box"] is not None, "colour": info["colour"],
            })
        documents.append({"id": doc["id"], "title": doc["title"], "pages": pages})
    return documents


def thumb_bytes(pid):
    with lock:
        _find_page(_load(), pid)
    with open(_thumb_path(pid), "rb") as f:
        return f.read()


def update_page(pid, crop=None, include=None):
    with lock:
        state = _load()
        info = _find_page(state, pid)
        if crop is not None and bool(crop) != info["crop"]:
            info["crop"] = bool(crop)
            with open(_raw_path(pid), "rb") as f:
                data = f.read()
            with open(_thumb_path(pid), "wb") as f:
                f.write(pg.thumbnail(data, _effective_box(info)))
        if include is not None:
            info["include"] = bool(include)
        _save(state)


def move_page(pid, document, before=None):
    """Move a page into a document, before another page of that document (None: at the end).

    document "new" creates a new document at the end of the batch and puts the page in it.
    """
    with lock:
        state = _load()
        _find_page(state, pid)
        source = _doc_of(state, pid)
        if document == "new":
            target = _new_doc(state)
        else:
            target = _find_doc(state, document)
        if before == pid:
            return
        if before is not None:
            _check_id(before)
            if before not in target["pages"]:
                raise BatchError("the page is not in that document")
        source["pages"].remove(pid)
        if before is None:
            target["pages"].append(pid)
        else:
            target["pages"].insert(target["pages"].index(before), pid)
        if source is not target and not source["pages"]:
            state["documents"].remove(source)
        _save(state)


def discard_page(pid):
    with lock:
        state = _load()
        _find_page(state, pid)
        source = _doc_of(state, pid)
        source["pages"].remove(pid)
        if not source["pages"]:
            state["documents"].remove(source)
        del state["pages"][pid]
        _save(state)
        _remove_page_files(pid)


def add_document():
    with lock:
        state = _load()
        _new_doc(state)
        _save(state)


def set_title(did, title):
    with lock:
        state = _load()
        _find_doc(state, did)["title"] = _clean_title(title)
        _save(state)


def delete_document(did):
    with lock:
        state = _load()
        doc = _find_doc(state, did)
        for pid in doc["pages"]:
            state["pages"].pop(pid, None)
            _remove_page_files(pid)
        state["documents"].remove(doc)
        _save(state)


# --- sending -------------------------------------------------------------------------------------

def _file_name(title):
    safe = re.sub(r"[^A-Za-z0-9._-]+", "_", title).strip("._")
    return (safe or "scan") + ".pdf"


def send_document(did, inbox):
    """Write the included pages of one document as one PDF into the inbox, then remove it from the batch.

    Returns a dict with the file name, the number of pages sent and the number left out (blank or
    excluded). Nothing is removed from the batch when writing fails.
    """
    with lock:
        state = _load()
        doc = _find_doc(state, did)
        included = [pid for pid in doc["pages"] if state["pages"][pid]["include"]]
        if not included:
            raise BatchError("no pages to send in this document")
        name = _file_name(doc["title"])
        parts = os.path.join(inbox, ".partial")
        os.makedirs(parts, exist_ok=True)
        work = tempfile.mkdtemp(prefix="send-", dir=parts)
        try:
            entries = []
            for pid in included:
                info = state["pages"][pid]
                entries.append((_raw_path(pid), _effective_box(info), info["colour"]))
            out = os.path.join(work, name)
            pg.write_pdf(entries, out, work)
            final = name
            number = 1
            while os.path.exists(os.path.join(inbox, final)):
                final = f"{os.path.splitext(name)[0]}-{number}.pdf"
                number += 1
            os.replace(out, os.path.join(inbox, final))
        finally:
            shutil.rmtree(work, ignore_errors=True)
            try:
                os.rmdir(parts)   # only when empty: a file waiting there is never touched
            except OSError:
                pass

        for pid in doc["pages"]:
            state["pages"].pop(pid, None)
            _remove_page_files(pid)
        state["documents"].remove(doc)
        _save(state)
    log.info("sent %s with %d page(s)", final, len(included))
    return {"file": final, "pages": len(included), "left_out": len(doc["pages"]) - len(included)}
