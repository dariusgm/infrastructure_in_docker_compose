"""Unit tests for the job store and the upload checks. No model is loaded here.

Run from the transcribe directory:  python3 -m unittest -v test_transcribe
"""

import io
import json
import os
import tempfile
import time
import unittest
from pathlib import Path

os.environ.setdefault("TRANSCRIBE_DATA", tempfile.mkdtemp(prefix="transcribe-test-"))

import store  # noqa: E402
import web  # noqa: E402


def fake_audio(content=b"ID3\x04\x00\x00"):
    def save(path):
        Path(path).write_bytes(content)
    return save


class StoreTest(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="store-test-")
        store.ensure(self.root)

    def test_clean_name_keeps_only_the_file_name(self):
        self.assertEqual(store.clean_name("../../etc/Vortrag.mp3"), "Vortrag.mp3")
        self.assertEqual(store.clean_name("C:\\Users\\x\\Notiz.mp3"), "Notiz.mp3")
        self.assertEqual(store.clean_name("a\x00b\n.mp3"), "ab.mp3")
        self.assertEqual(store.clean_name(""), "datei.mp3")
        self.assertEqual(len(store.clean_name("x" * 500 + ".mp3")), store.MAX_NAME)

    def test_job_goes_queued_running_done(self):
        job_id = store.add_job(self.root, "a.mp3", fake_audio())
        self.assertTrue(store.audio_path(self.root, job_id).exists())

        claimed = store.claim_next(self.root)
        self.assertEqual(claimed["id"], job_id)
        self.assertEqual(claimed["status"], store.RUNNING)
        self.assertIsNone(store.claim_next(self.root))

        store.finish(self.root, job_id, "Hallo Welt\n", "de", 3.5)
        job = store.list_jobs(self.root)[0]
        self.assertEqual(job["status"], store.DONE)
        self.assertEqual(job["text"], "Hallo Welt\n")
        self.assertEqual(job["language"], "de")

    def test_queue_is_oldest_first(self):
        first = store.add_job(self.root, "erste.mp3", fake_audio())
        time.sleep(0.01)
        store.add_job(self.root, "zweite.mp3", fake_audio())
        self.assertEqual(store.claim_next(self.root)["id"], first)

    def test_list_is_newest_first_and_empty_text_while_unfinished(self):
        store.add_job(self.root, "alt.mp3", fake_audio())
        time.sleep(0.01)
        store.add_job(self.root, "neu.mp3", fake_audio())
        jobs = store.list_jobs(self.root)
        self.assertEqual([job["name"] for job in jobs], ["neu.mp3", "alt.mp3"])
        self.assertTrue(all(job["text"] == "" for job in jobs))

    def test_failed_job_is_not_retried(self):
        job_id = store.add_job(self.root, "kaputt.mp3", fake_audio())
        store.claim_next(self.root)
        store.fail(self.root, job_id, "ValueError: broken " * 100)
        job = store.list_jobs(self.root)[0]
        self.assertEqual(job["status"], store.FAILED)
        self.assertLessEqual(len(job["error"]), 500)
        self.assertIsNone(store.claim_next(self.root))

    def test_requeue_after_restart(self):
        job_id = store.add_job(self.root, "abgebrochen.mp3", fake_audio())
        store.claim_next(self.root)
        store.requeue_running(self.root)
        self.assertEqual(store.claim_next(self.root)["id"], job_id)

    def test_failed_save_leaves_no_job(self):
        def broken(path):
            raise OSError("disk full")
        with self.assertRaises(OSError):
            store.add_job(self.root, "x.mp3", broken)
        self.assertEqual(list((Path(self.root) / "jobs").iterdir()), [])

    def test_heartbeat_round_trip(self):
        store.write_heartbeat(self.root, "ready", None)
        beat = store.read_heartbeat(self.root)
        self.assertEqual(beat["model"], "ready")
        self.assertLess(time.time() - beat["time"], 5)


class UploadCheckTest(unittest.TestCase):
    def test_mp3_signatures(self):
        self.assertTrue(web.is_mp3(b"ID3\x04"))
        self.assertTrue(web.is_mp3(b"\xff\xfb\x90"))   # MPEG frame sync
        self.assertFalse(web.is_mp3(b"RIFF"))           # WAV
        self.assertFalse(web.is_mp3(b"hallo"))
        self.assertFalse(web.is_mp3(b""))

    def test_upload_needs_the_page_header_and_mp3(self):
        client = web.app.test_client()
        data = {"file": (io.BytesIO(b"ID3\x04\x00"), "vortrag.mp3")}

        refused = client.post("/api/jobs", data=dict(data), content_type="multipart/form-data")
        self.assertEqual(refused.status_code, 403)

        headers = {"X-Requested-With": "transcribe-page"}
        ok = client.post("/api/jobs", data={"file": (io.BytesIO(b"ID3\x04\x00"), "vortrag.mp3")},
                         headers=headers, content_type="multipart/form-data")
        self.assertEqual(ok.status_code, 201, ok.get_data(as_text=True))
        self.assertEqual(ok.get_json(), {"added": 1})

        wrong_ext = client.post("/api/jobs", data={"file": (io.BytesIO(b"ID3\x04"), "a.wav")},
                                headers=headers, content_type="multipart/form-data")
        self.assertEqual(wrong_ext.status_code, 400)
        self.assertIn("Nur MP3", wrong_ext.get_json()["error"])

        fake = client.post("/api/jobs", data={"file": (io.BytesIO(b"hallo"), "fake.mp3")},
                           headers=headers, content_type="multipart/form-data")
        self.assertEqual(fake.status_code, 400)
        self.assertIn("keine gültige MP3", fake.get_json()["error"])

    def test_one_bad_file_adds_nothing(self):
        client = web.app.test_client()
        headers = {"X-Requested-With": "transcribe-page"}
        before = len(store.list_jobs(web.ROOT))
        response = client.post("/api/jobs", headers=headers, content_type="multipart/form-data", data={
            "file": [(io.BytesIO(b"ID3\x04"), "gut.mp3"), (io.BytesIO(b"nein"), "schlecht.mp3")],
        })
        self.assertEqual(response.status_code, 400)
        self.assertEqual(len(store.list_jobs(web.ROOT)), before)

    def test_health_reports_worker_state(self):
        store.write_heartbeat(web.ROOT, "loading", None)
        body = web.app.test_client().get("/health").get_json()
        self.assertEqual(body["status"], "ok")
        self.assertEqual(body["worker"], "loading")

    def test_worker_health_needs_ready_model(self):
        import worker
        store.write_heartbeat(worker.ROOT, "loading", None)
        self.assertEqual(worker.health(), 1)
        store.write_heartbeat(worker.ROOT, "ready", None)
        self.assertEqual(worker.health(), 0)
        stale = Path(worker.ROOT) / store.HEARTBEAT
        data = json.loads(stale.read_text())
        data["time"] = time.time() - 600
        stale.write_text(json.dumps(data))
        self.assertEqual(worker.health(), 1)


if __name__ == "__main__":
    unittest.main()
