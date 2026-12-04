"""Offline tests for the scan batch: cropping, blank and colour detection, batch operations, sending, and the
web API. The scanner is replaced by synthetic JPEG pages. Run from scan-bridge/:

    python -m unittest -v test_scan_batch
"""

import io
import os
import tempfile
import time
import unittest
from unittest import mock

from PIL import Image, ImageDraw
from pypdf import PdfReader

import batch
import pages as pg
import pull_scan
import web

DPI = pg.RESOLUTION  # 300
A4 = (2480, 3508)
A5 = (1748, 2480)


def jpeg(size=A4, ink=(), colour=False, background=255):
    """A scanned page as JPEG bytes. ink: rectangles (left, top, right, bottom) drawn in black, or in red
    when colour is True."""
    mode = "RGB" if colour else "L"
    image = Image.new(mode, size, background)
    draw = ImageDraw.Draw(image)
    for rect in ink:
        fill = (200, 30, 30) if colour else 0
        draw.rectangle(rect, fill=fill)
    out = io.BytesIO()
    image.save(out, "JPEG", quality=92)
    return out.getvalue()


def text_block(left, top, width, height):
    """A block of dark stripes, like text lines."""
    return [(left, top + y, left + width, top + y + 12) for y in range(0, height, 40)]


class Workspace(unittest.TestCase):
    """Each test gets its own staging and inbox directories."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.staging = os.path.join(self.tmp.name, "staging")
        self.inbox = os.path.join(self.tmp.name, "inbox")
        os.makedirs(self.inbox)
        patches = [
            mock.patch.object(batch, "STAGING", self.staging),
            mock.patch.object(pull_scan, "INBOX", self.inbox),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)
        self.addCleanup(self.tmp.cleanup)


class CropAndAnalysis(unittest.TestCase):
    def test_a5_content_is_cropped_to_its_size(self):
        # An A5 sheet at the top left of the A4 scan area, with text inside it.
        ink = text_block(150, 150, 1400, 2100)
        result = pg.analyse(jpeg(ink=ink), "gray")
        self.assertFalse(result["blank"])
        left, top, right, bottom = result["box"]
        margin = pg._margin_px()
        self.assertAlmostEqual(left, 150 - margin, delta=12)
        self.assertAlmostEqual(top, 150 - margin, delta=12)
        self.assertAlmostEqual(right, 1550 + margin, delta=12)
        self.assertLess(right - left, A5[0])
        self.assertLess(bottom - top, A5[1])

    def test_margin_is_five_millimetres(self):
        self.assertEqual(pg._margin_px(), round(5 / 25.4 * DPI))

    def test_blank_page(self):
        result = pg.analyse(jpeg(), "gray")
        self.assertTrue(result["blank"])
        self.assertIsNone(result["box"])
        self.assertFalse(result["colour"])

    def test_dark_speck_is_not_a_page(self):
        result = pg.analyse(jpeg(ink=[(10, 10, 20, 20)]), "gray")
        self.assertTrue(result["blank"])

    def test_colour_detected_only_in_colour_mode(self):
        ink = [(300, 300, 900, 900)]
        self.assertTrue(pg.analyse(jpeg(ink=ink, colour=True), "colour")["colour"])
        self.assertFalse(pg.analyse(jpeg(ink=ink, colour=True), "gray")["colour"])
        self.assertFalse(pg.analyse(jpeg(ink=ink), "colour")["colour"])

    def test_thumbnail_follows_the_crop(self):
        data = jpeg(ink=text_block(150, 150, 1400, 2100))
        info = pg.analyse(data, "gray")
        cropped = Image.open(io.BytesIO(pg.thumbnail(data, info["box"])))
        full = Image.open(io.BytesIO(pg.thumbnail(data, None)))
        self.assertLessEqual(max(cropped.size), pg.THUMB_PIXELS)
        self.assertLess(cropped.size[0] / cropped.size[1], full.size[0] / full.size[1] + 0.05)
        self.assertGreater(cropped.size[0] / cropped.size[1], 0.5)

    def test_pdf_pages_keep_their_size(self):
        with tempfile.TemporaryDirectory() as work:
            a5 = os.path.join(work, "a5.jpg")
            a4 = os.path.join(work, "a4.jpg")
            data5 = jpeg(ink=text_block(150, 150, 1400, 2100))
            with open(a5, "wb") as f:
                f.write(data5)
            with open(a4, "wb") as f:
                f.write(jpeg())
            box = pg.analyse(data5, "gray")["box"]
            out = os.path.join(work, "out.pdf")
            pg.write_pdf([(a5, box, False), (a4, None, False)], out, work)
            pdf = PdfReader(out)
            first = pdf.pages[0].mediabox
            second = pdf.pages[1].mediabox
            self.assertLess(float(first.width), 420)   # well below A4 width (595 pt)
            self.assertAlmostEqual(float(second.width), 595.3, delta=1)
            self.assertAlmostEqual(float(second.height), 841.9, delta=1)


class BatchOperations(Workspace):
    def add(self, *pages, layout="document", append=False):
        return batch.add_pages(list(pages), "gray", "flatbed", layout, append)

    def docs(self):
        return batch.view()

    def test_pages_go_to_one_document_and_blank_is_excluded(self):
        content = jpeg(ink=text_block(150, 150, 1000, 800))
        added, blanks = self.add(content, jpeg(), content)
        self.assertEqual((added, blanks), (3, 1))
        docs = self.docs()
        self.assertEqual(len(docs), 1)
        self.assertEqual([p["include"] for p in docs[0]["pages"]], [True, False, True])
        self.assertTrue(docs[0]["pages"][1]["blank"])

    def test_one_document_per_scan_by_default(self):
        content = jpeg(ink=text_block(150, 150, 500, 500))
        self.add(content, content)
        self.add(content)
        self.assertEqual([len(d["pages"]) for d in self.docs()], [2, 1])

    def test_append_joins_the_last_document(self):
        content = jpeg(ink=text_block(150, 150, 500, 500))
        self.add(content)
        self.add(content, append=True)
        self.add(content, append=True)
        self.assertEqual([len(d["pages"]) for d in self.docs()], [3])

    def test_append_on_an_empty_batch_starts_a_document(self):
        self.add(jpeg(ink=text_block(150, 150, 500, 500)), append=True)
        self.assertEqual(len(self.docs()), 1)

    def test_one_document_per_page(self):
        content = jpeg(ink=text_block(150, 150, 500, 500))
        self.add(content, jpeg(), content, layout="page")
        docs = self.docs()
        self.assertEqual([len(d["pages"]) for d in docs], [1, 1, 1])
        self.assertEqual([d["pages"][0]["blank"] for d in docs], [False, True, False])

    def test_documents_per_page_get_distinct_titles_and_files(self):
        content = jpeg(ink=text_block(150, 150, 500, 500))
        self.add(content, content, content, layout="page")
        titles = [d["title"] for d in self.docs()]
        self.assertEqual(len(set(titles)), 3)
        inbox_files = [batch.send_document(d["id"], self.inbox)["file"] for d in self.docs()]
        self.assertEqual(len(set(inbox_files)), 3)
        self.assertEqual(len(os.listdir(self.inbox)), 3)

    def test_unknown_layout_is_refused(self):
        with self.assertRaises(batch.BatchError):
            self.add(jpeg(), layout="book")

    def test_move_reorders_within_a_document(self):
        ids = self._three_pages()
        batch.move_page(ids[2], self.docs()[0]["id"], before=ids[0])
        self.assertEqual([p["id"] for p in self.docs()[0]["pages"]], [ids[2], ids[0], ids[1]])

    def test_move_to_new_document_empties_the_source(self):
        ids = self._three_pages()
        batch.move_page(ids[0], "new")
        self.assertEqual(len(self.docs()), 2)
        self.assertEqual([p["id"] for p in self.docs()[1]["pages"]], [ids[0]])
        batch.move_page(ids[1], self.docs()[1]["id"])
        batch.move_page(ids[2], self.docs()[1]["id"])
        self.assertEqual(len(self.docs()), 1)   # the first document is empty and removed
        self.assertEqual([p["id"] for p in self.docs()[0]["pages"]], [ids[0], ids[1], ids[2]])

    def test_move_into_another_document_before_a_page(self):
        ids = self._three_pages()
        batch.move_page(ids[0], "new")
        second = self.docs()[1]["id"]
        batch.move_page(ids[1], second, before=ids[0])
        self.assertEqual([p["id"] for p in self.docs()[1]["pages"]], [ids[1], ids[0]])
        self.assertEqual([p["id"] for p in self.docs()[0]["pages"]], [ids[2]])

    def test_move_before_a_page_of_another_document_is_refused(self):
        ids = self._three_pages()
        batch.move_page(ids[0], "new")
        with self.assertRaises(batch.BatchError):
            batch.move_page(ids[1], self.docs()[1]["id"], before=ids[2])

    def test_crop_toggle_regenerates_the_thumbnail(self):
        ids = self._three_pages()
        with open(batch._thumb_path(ids[0]), "rb") as f:
            before = f.read()
        batch.update_page(ids[0], crop=False)
        with open(batch._thumb_path(ids[0]), "rb") as f:
            self.assertNotEqual(before, f.read())
        self.assertFalse(self.docs()[0]["pages"][0]["crop"])

    def test_discard_removes_page_and_files(self):
        ids = self._three_pages()
        batch.discard_page(ids[1])
        self.assertFalse(os.path.exists(batch._raw_path(ids[1])))
        self.assertEqual(len(self.docs()[0]["pages"]), 2)

    def test_send_writes_included_pages_only_and_removes_the_document(self):
        content = jpeg(ink=text_block(150, 150, 1000, 800))
        self.add(content, jpeg(), content)
        doc = self.docs()[0]
        batch.set_title(doc["id"], "Lease contract 2026")
        result = batch.send_document(doc["id"], self.inbox)
        self.assertEqual(result, {"file": "Lease_contract_2026.pdf", "pages": 2, "left_out": 1})
        sent = os.path.join(self.inbox, "Lease_contract_2026.pdf")
        self.assertEqual(len(PdfReader(sent).pages), 2)
        self.assertEqual(batch.view(), [])
        self.assertFalse(os.path.exists(os.path.join(self.inbox, ".partial")))
        self.assertEqual(os.listdir(batch._pages_dir()), [])

    def test_send_never_overwrites_a_file_in_the_inbox(self):
        self.add(jpeg(ink=text_block(150, 150, 500, 500)))
        first = batch.view()[0]["id"]
        batch.set_title(first, "doc")
        batch.send_document(first, self.inbox)
        self.add(jpeg(ink=text_block(150, 150, 500, 500)))
        second = batch.view()[0]["id"]
        batch.set_title(second, "doc")
        result = batch.send_document(second, self.inbox)
        self.assertEqual(result["file"], "doc-1.pdf")

    def test_document_with_only_blank_pages_cannot_be_sent(self):
        self.add(jpeg())
        with self.assertRaises(batch.BatchError):
            batch.send_document(self.docs()[0]["id"], self.inbox)
        self.assertEqual(len(self.docs()), 1)

    def test_bad_ids_and_titles_are_refused(self):
        self.add(jpeg(ink=text_block(150, 150, 500, 500)))
        with self.assertRaises(batch.BatchError):
            batch.update_page("../../etc/passwd", crop=False)
        with self.assertRaises(batch.BatchError):
            batch.set_title(self.docs()[0]["id"], "   ")

    def test_old_batch_is_removed(self):
        self.add(jpeg(ink=text_block(150, 150, 500, 500)))
        old = time.time() - batch.MAX_AGE - 10
        os.utime(batch._state_path(), (old, old))
        self.assertTrue(batch.expire_old())
        self.assertEqual(batch.view(), [])

    def test_recent_batch_is_kept(self):
        self.add(jpeg(ink=text_block(150, 150, 500, 500)))
        self.assertFalse(batch.expire_old())
        self.assertEqual(len(batch.view()), 1)

    def _three_pages(self):
        content = jpeg(ink=text_block(150, 150, 500, 500))
        self.add(content, content, content)
        return [p["id"] for p in self.docs()[0]["pages"]]


class Interleave(unittest.TestCase):
    def test_backs_come_back_reversed(self):
        self.assertEqual(pull_scan.interleave([b"f1", b"f2"], [b"b2", b"b1"]), [b"f1", b"b1", b"f2", b"b2"])

    def test_different_counts_are_refused(self):
        with self.assertRaises(pull_scan.ScannerError):
            pull_scan.interleave([b"f1"], [b"b1", b"b2"])


class WebApi(Workspace):
    def setUp(self):
        super().setUp()
        self.client = web.app.test_client()
        self.headers = {"X-Requested-With": "scan-page"}
        web.state.update(busy=False, message="", pending=None)
        web._feeder.update(at=0.0, text="")
        feeder = mock.patch.object(pull_scan, "feeder_has_paper", return_value=False)
        feeder.start()
        self.addCleanup(feeder.stop)

    def wait_idle(self):
        for _ in range(200):
            with web.state_lock:
                if not web.state["busy"]:
                    return
            time.sleep(0.02)
        self.fail("scan did not finish")

    def test_post_without_header_is_refused(self):
        response = self.client.post("/api/scan", json={"source": "flatbed"})
        self.assertEqual(response.status_code, 403)

    def test_state_lists_an_empty_batch(self):
        body = self.client.get("/api/state").get_json()
        self.assertEqual(body["documents"], [])
        self.assertEqual(body["scanner"], "document feeder is empty")

    def test_flatbed_scan_adds_one_page(self):
        page = jpeg(ink=text_block(150, 150, 1000, 800))
        with mock.patch.object(pull_scan, "scan_once", return_value=("flatbed", [page])):
            response = self.client.post("/api/scan", json={"source": "flatbed"}, headers=self.headers)
            self.assertEqual(response.status_code, 200)
            self.wait_idle()
        docs = self.client.get("/api/state").get_json()["documents"]
        self.assertEqual(len(docs), 1)
        self.assertEqual(len(docs[0]["pages"]), 1)
        thumb = self.client.get(f"/api/page/{docs[0]['pages'][0]['id']}/thumb")
        self.assertEqual(thumb.mimetype, "image/jpeg")

    def test_two_sided_feeder_scan_waits_for_the_back(self):
        front = jpeg(ink=text_block(150, 150, 1000, 800))
        back = jpeg(ink=text_block(150, 150, 900, 700))
        with mock.patch.object(pull_scan, "choose_source", return_value="feeder"), \
                mock.patch.object(pull_scan, "duplex_front", return_value=("job-x", 1)):
            self.client.post("/api/scan", json={"source": "feeder", "sides": "two"}, headers=self.headers)
            self.wait_idle()
        self.assertTrue(self.client.get("/api/state").get_json()["pending"])
        with mock.patch.object(pull_scan, "duplex_back", return_value=[front, back]):
            self.client.post("/api/scan/continue", headers=self.headers)
            self.wait_idle()
        state = self.client.get("/api/state").get_json()
        self.assertFalse(state["pending"])
        self.assertEqual(len(state["documents"][0]["pages"]), 2)

    def test_send_moves_document_to_inbox(self):
        self.add_page()
        doc = self.client.get("/api/state").get_json()["documents"][0]
        response = self.client.post(f"/api/document/{doc['id']}/send", headers=self.headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(os.listdir(self.inbox)), 1)
        self.assertEqual(self.client.get("/api/state").get_json()["documents"], [])

    def test_move_and_title_through_the_api(self):
        self.add_page()
        self.add_page()
        docs = self.client.get("/api/state").get_json()["documents"]
        first, second = docs[0]["pages"][0]["id"], docs[0]["pages"][1]["id"]
        response = self.client.post(f"/api/page/{second}/move", json={"document": "new", "before": None},
                                    headers=self.headers)
        self.assertEqual(response.status_code, 200)
        docs = self.client.get("/api/state").get_json()["documents"]
        self.assertEqual(len(docs), 2)
        response = self.client.post(f"/api/document/{docs[0]['id']}/title", json={"title": "Invoice"},
                                    headers=self.headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.client.get("/api/state").get_json()["documents"][0]["title"], "Invoice")
        self.assertEqual(first, docs[0]["pages"][0]["id"])

    def test_scan_with_one_document_per_page(self):
        pages = [jpeg(ink=text_block(150, 150, 1000, 800)), jpeg(ink=text_block(150, 150, 900, 700))]
        with mock.patch.object(pull_scan, "scan_once", return_value=("feeder", pages)):
            self.client.post("/api/scan", json={"source": "feeder", "layout": "page"}, headers=self.headers)
            self.wait_idle()
        docs = self.client.get("/api/state").get_json()["documents"]
        self.assertEqual([len(d["pages"]) for d in docs], [1, 1])

    def test_invalid_scan_choice_is_refused(self):
        response = self.client.post("/api/scan", json={"source": "usb"}, headers=self.headers)
        self.assertEqual(response.status_code, 400)

    def add_page(self):
        batch.add_pages([jpeg(ink=text_block(150, 150, 500, 500))], "gray", "flatbed", append=True)


if __name__ == "__main__":
    unittest.main()
