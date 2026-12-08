import dataclasses
import os
import tempfile
import unittest
from types import SimpleNamespace
from pathlib import Path
from unittest import mock

import manifest as mf
import nas_backup as nb


class LoadConfigTests(unittest.TestCase):
    def test_defaults(self):
        cfg = nb.load_config({"NAS_BACKUP_SOURCES": "/mnt/a:/mnt/b"})
        self.assertEqual([s.path for s in cfg.sources], [Path("/mnt/a"), Path("/mnt/b")])
        self.assertEqual([s.name for s in cfg.sources], ["a", "b"])
        self.assertEqual(cfg.remote, "internxt")
        self.assertEqual(cfg.dest, "")
        self.assertEqual(cfg.bwlimit, "07:00,80k 23:00,off")
        self.assertEqual((cfg.transfers, cfg.checkers, cfg.batch), (1, 1, 500))
        self.assertEqual(cfg.excludes, nb.DEFAULT_EXCLUDES)
        self.assertEqual(cfg.manifest_push_seconds, 3600)

    def test_negative_manifest_push_interval_rejected(self):
        with self.assertRaises(nb.ConfigError):
            nb.load_config({"NAS_BACKUP_SOURCES": "/mnt/a", "NAS_BACKUP_MANIFEST_PUSH_SECONDS": "-1"})

    def test_empty_sources_rejected(self):
        with self.assertRaises(nb.ConfigError):
            nb.load_config({"NAS_BACKUP_SOURCES": ""})

    def test_duplicate_folder_names_rejected(self):
        with self.assertRaises(nb.ConfigError):
            nb.load_config({"NAS_BACKUP_SOURCES": "/mnt/x/Photos:/mnt/y/Photos"})

    def test_duplicate_explicit_names_rejected(self):
        with self.assertRaises(nb.ConfigError):
            nb.load_config({"NAS_BACKUP_SOURCES": "Same=/mnt/x:Same=/mnt/y"})

    def test_bad_remote_name_rejected(self):
        with self.assertRaises(nb.ConfigError):
            nb.load_config({"NAS_BACKUP_SOURCES": "/mnt/a", "NAS_BACKUP_REMOTE": "int:xt"})

    def test_zero_batch_rejected(self):
        with self.assertRaises(nb.ConfigError):
            nb.load_config({"NAS_BACKUP_SOURCES": "/mnt/a", "NAS_BACKUP_BATCH": "0"})


class RemotePathTests(unittest.TestCase):
    def test_root_and_wrapper(self):
        root = nb.load_config({"NAS_BACKUP_SOURCES": "/mnt/a"})
        wrapped = nb.load_config({"NAS_BACKUP_SOURCES": "/mnt/a", "NAS_BACKUP_DEST": "/nas-backup/"})
        self.assertEqual(nb.remote_folder(root, "darius"), "internxt:darius")
        self.assertEqual(nb.remote_folder(wrapped, "darius"), "internxt:nas-backup/darius")
        self.assertEqual(nb.remote_manifest(root, nb.Source("a", Path("/x"))), "internxt:manifest-a.json.gz")


class SourceNameTests(unittest.TestCase):
    def test_named_source(self):
        src = nb.parse_source("Bilder und Videos=/mnt/immich-originals/1")
        self.assertEqual((src.name, src.path), ("Bilder und Videos", Path("/mnt/immich-originals/1")))

    def test_bare_path_uses_last_part(self):
        self.assertEqual(nb.parse_source("/mnt/immich-originals/1").name, "1")

    def test_name_with_slash_rejected(self):
        with self.assertRaises(nb.ConfigError):
            nb.parse_source("a/b=/mnt/x")


class CheckSourcesTests(unittest.TestCase):
    def _cfg(self, path):
        return nb.load_config({"NAS_BACKUP_SOURCES": str(path)})

    def test_missing_folder_rejected(self):
        with self.assertRaises(nb.ConfigError):
            nb.check_sources(self._cfg("/definitely/not/mounted"))

    def test_empty_folder_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(nb.ConfigError):
                nb.check_sources(self._cfg(tmp))


class ExcluderTests(unittest.TestCase):
    def test_anchored_pattern_with_slash(self):
        ex = mf.Excluder(["@eaDir/**"])
        self.assertTrue(ex.matches("@eaDir/a/b.jpg"))
        self.assertFalse(ex.matches("x/@eaDir/a.jpg"))

    def test_name_pattern_at_any_depth(self):
        ex = mf.Excluder(["*.tmp", ".DS_Store"])
        self.assertTrue(ex.matches("a/b/c.tmp"))
        self.assertTrue(ex.matches("a/.DS_Store"))
        self.assertFalse(ex.matches("a/tmp.txt"))

    def test_single_star_does_not_cross_slash(self):
        ex = mf.Excluder(["a/*.jpg"])
        self.assertTrue(ex.matches("a/x.jpg"))
        self.assertFalse(ex.matches("a/b/x.jpg"))


class ScanTests(unittest.TestCase):
    def test_scan_respects_excludes_and_skips_symlinks(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "@eaDir").mkdir()
            (root / "@eaDir" / "thumb.jpg").write_text("t")
            (root / "sub").mkdir()
            (root / "sub" / "photo.jpg").write_text("abc")
            (root / "link").symlink_to(root / "sub" / "photo.jpg")
            files = mf.scan(root, mf.Excluder(["@eaDir/**"]))
            self.assertEqual(set(files), {"sub/photo.jpg"})
            self.assertEqual(files["sub/photo.jpg"][0], 3)


class ManifestTests(unittest.TestCase):
    def test_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "m" / "x.json.gz"
            mf.save(path, "x", {"a/b.jpg": (10, 123), "c.txt": (1, 2)})
            self.assertEqual(mf.load(path), {"a/b.jpg": (10, 123), "c.txt": (1, 2)})

    def test_missing_is_none(self):
        self.assertIsNone(mf.load(Path("/nonexistent/manifest.json.gz")))

    def test_wrong_version_rejected(self):
        import gzip, json
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "m.json.gz"
            with gzip.open(path, "wt", encoding="utf-8") as fh:
                json.dump({"version": 99, "files": {}}, fh)
            with self.assertRaises(ValueError):
                mf.load(path)


class ChangedTests(unittest.TestCase):
    def test_smallest_first(self):
        current = {"big.mp4": (900, 1), "small.jpg": (2, 1), "mid.jpg": (50, 1)}
        self.assertEqual(mf.changed(current, None), ["small.jpg", "mid.jpg", "big.mp4"])

    def test_no_manifest_means_everything(self):
        self.assertEqual(mf.changed({"b": (1, 1), "a": (1, 1)}, None), ["a", "b"])

    def test_unchanged_is_skipped(self):
        self.assertEqual(mf.changed({"a": (1, 1)}, {"a": (1, 1)}), [])

    def test_size_or_mtime_change_and_new_file(self):
        current = {"a": (2, 1), "b": (1, 5), "new": (1, 1)}
        base = {"a": (1, 1), "b": (1, 4)}
        self.assertEqual(mf.changed(current, base), ["b", "new", "a"])  # smallest first

    def test_deleted_file_is_not_an_upload(self):
        self.assertEqual(mf.changed({}, {"gone": (1, 1)}), [])


class FakeSession:
    """Stands in for the rclone remote control. Records every copy. Can fail or rate-limit chosen files."""

    def __init__(self, fail=(), fail_once=(), rate_limit_on=None, remote_manifest=None):
        self.fail = set(fail)
        self.fail_once = set(fail_once)
        self.rate_limit_on = rate_limit_on
        self.remote_manifest = remote_manifest  # bytes of a manifest "on Internxt", served on fetch
        self.copies = []  # (dst_fs, dst_remote, size_only)
        self.proc = SimpleNamespace(pid=0)  # pid 0 is never stopped

    def alive(self):
        return True

    def start(self):
        pass

    def close(self):
        pass

    def copy_file(self, src_fs, src_remote, dst_fs, dst_remote, *, size_only):
        if not dst_fs.startswith("internxt:") and src_fs.startswith("internxt:"):
            # fetch of the manifest from Internxt into a local folder
            if self.remote_manifest is None:
                raise nb.CallFailed("object not found")
            Path(dst_fs, dst_remote).write_bytes(self.remote_manifest)
            return
        if dst_remote == self.rate_limit_on:
            raise nb.RateLimited("error code: 1015 (status 429)")
        if dst_remote in self.fail:
            raise nb.CallFailed("boom")
        if dst_remote in self.fail_once:
            self.fail_once.discard(dst_remote)
            raise nb.CallFailed("boom once")
        self.copies.append((dst_fs, dst_remote, size_only))

    def uploaded(self):
        return sorted(r for _, r, _ in self.copies if not r.startswith("manifest-"))

    def manifest_pushes(self):
        return [c for c in self.copies if c[1].startswith("manifest-")]


class BackupSourceTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.nas = self.root / "nas"
        self.nas.mkdir()
        self.state = self.root / "state"
        self.cfg = nb.load_config({
            "NAS_BACKUP_SOURCES": f"photos={self.nas}",
            "NAS_BACKUP_LOG_DIR": str(self.state),
            "NAS_BACKUP_BATCH": "2",
            "NAS_BACKUP_RETRIES": "0",
        })
        self.src = self.cfg.sources[0]

    def tearDown(self):
        self._tmp.cleanup()

    def _write(self, rel, content):
        p = self.nas / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content)
        return p

    def test_first_run_uploads_size_only_and_writes_manifest(self):
        self._write("a.jpg", "aaa")
        self._write("b/c.jpg", "cc")
        session = FakeSession()
        self.assertTrue(nb.backup_source(self.cfg, self.src, "T1", session))
        self.assertEqual(session.uploaded(), ["a.jpg", "b/c.jpg"])
        self.assertTrue(all(size_only for _, r, size_only in session.copies if not r.startswith("manifest-")))
        self.assertEqual(set(mf.load(nb.manifest_path(self.cfg, self.src))), {"a.jpg", "b/c.jpg"})

    def test_manifest_push_is_not_size_only(self):
        self._write("a.jpg", "a")
        session = FakeSession()
        nb.backup_source(self.cfg, self.src, "T1", session)
        pushes = session.manifest_pushes()
        self.assertEqual(len(pushes), 1)
        self.assertEqual(pushes[0][1], "manifest-photos.json.gz")
        self.assertFalse(pushes[0][2])

    def test_incremental_uploads_only_changed_files(self):
        self._write("a.jpg", "aaa")
        self._write("b.jpg", "bbb")
        self._write("c.jpg", "ccc")
        current = mf.scan(self.nas, mf.Excluder(self.cfg.excludes))
        base = {k: v for k, v in current.items() if k != "c.jpg"}
        base["b.jpg"] = (3, 0)  # b changed since then
        mf.save(nb.manifest_path(self.cfg, self.src), "photos", base)
        session = FakeSession()
        self.assertTrue(nb.backup_source(self.cfg, self.src, "T2", session))
        self.assertEqual(session.uploaded(), ["b.jpg", "c.jpg"])
        self.assertEqual(mf.load(nb.manifest_path(self.cfg, self.src))["b.jpg"], current["b.jpg"])

    def test_failed_file_stays_pending_and_is_uploaded_next_time(self):
        for i in range(4):
            self._write(f"f{i}.jpg", "x")
        mf.save(nb.manifest_path(self.cfg, self.src), "photos", {})
        session = FakeSession(fail={"f0.jpg"})
        self.assertFalse(nb.backup_source(self.cfg, self.src, "T4", session))
        recorded = mf.load(nb.manifest_path(self.cfg, self.src))
        self.assertEqual(set(recorded), {"f1.jpg", "f2.jpg", "f3.jpg"})

        session2 = FakeSession()
        self.assertTrue(nb.backup_source(self.cfg, self.src, "T5", session2))
        self.assertEqual(session2.uploaded(), ["f0.jpg"])

    def test_rate_limit_stops_the_folder_and_keeps_finished_files(self):
        for i in range(4):
            self._write(f"f{i}.jpg", "x")
        mf.save(nb.manifest_path(self.cfg, self.src), "photos", {})
        session = FakeSession(rate_limit_on="f2.jpg")
        with self.assertRaises(nb.RateLimited):
            nb.backup_source(self.cfg, self.src, "T6", session)
        self.assertEqual(set(mf.load(nb.manifest_path(self.cfg, self.src))), {"f0.jpg", "f1.jpg"})

        session2 = FakeSession()
        self.assertTrue(nb.backup_source(self.cfg, self.src, "T7", session2))
        self.assertEqual(session2.uploaded(), ["f2.jpg", "f3.jpg"])

    def test_manifest_is_pushed_at_end(self):
        self._write("a.jpg", "a")
        mf.save(nb.manifest_path(self.cfg, self.src), "photos", {})
        session = FakeSession()
        nb.backup_source(self.cfg, self.src, "T8", session)
        self.assertEqual(len(session.manifest_pushes()), 1)

    def test_manifest_is_pushed_during_run_when_interval_has_passed(self):
        for i in range(5):
            self._write(f"f{i}.jpg", "x")
        mf.save(nb.manifest_path(self.cfg, self.src), "photos", {})
        self.cfg = dataclasses.replace(self.cfg, manifest_push_seconds=0)  # push after every batch
        session = FakeSession()
        nb.backup_source(self.cfg, self.src, "T9", session)
        self.assertEqual(len(session.manifest_pushes()), 3 + 1)  # batches of 2, 2, 1, plus the final push

    def test_failed_periodic_push_does_not_stop_the_run(self):
        for i in range(4):
            self._write(f"f{i}.jpg", "x")
        mf.save(nb.manifest_path(self.cfg, self.src), "photos", {})
        self.cfg = dataclasses.replace(self.cfg, manifest_push_seconds=0)
        session = FakeSession(fail_once={"manifest-photos.json.gz"})
        self.assertTrue(nb.backup_source(self.cfg, self.src, "T10", session))
        self.assertEqual(session.uploaded(), ["f0.jpg", "f1.jpg", "f2.jpg", "f3.jpg"])

    def test_manifest_fetched_from_remote_when_local_missing(self):
        self._write("a.jpg", "aaa")
        payload = self.root / "remote.json.gz"
        mf.save(payload, "photos", mf.scan(self.nas, mf.Excluder(self.cfg.excludes)))  # what Internxt has
        session = FakeSession(remote_manifest=payload.read_bytes())
        self.assertTrue(nb.backup_source(self.cfg, self.src, "T11", session))
        self.assertEqual(session.uploaded(), [])  # a.jpg is already recorded as uploaded


class RateLimitBackoffTests(unittest.TestCase):
    def test_first_wait_is_one_minute_plus_jitter(self):
        self.assertEqual(nb.rate_limit_wait(1, rng=mock.Mock(uniform=lambda a, b: b)), 120)
        self.assertEqual(nb.rate_limit_wait(1, rng=mock.Mock(uniform=lambda a, b: a)), 60)

    def test_exponential_then_capped_at_eight_minutes(self):
        no_jitter = mock.Mock(uniform=lambda a, b: a)
        self.assertEqual([nb.rate_limit_wait(n, rng=no_jitter) for n in (1, 2, 3, 4, 5, 9)],
                         [60, 120, 240, 480, 480, 480])

    def test_jitter_is_at_most_one_minute(self):
        for n in range(1, 10):
            wait = nb.rate_limit_wait(n)
            base = min(60 * 2 ** (n - 1), 480)
            self.assertGreaterEqual(wait, base)
            self.assertLessEqual(wait, base + 60)

    def test_rate_limit_text_detected(self):
        self.assertIsNotNone(nb._RATE_LIMIT.search("refresh token: error code: 1015 (status 429)"))
        self.assertIsNone(nb._RATE_LIMIT.search("object not found"))


class LoopTests(unittest.TestCase):
    def test_loop_survives_failed_run(self):
        cfg = nb.load_config({"NAS_BACKUP_SOURCES": "/mnt/a"})
        with mock.patch.object(nb, "cmd_run", side_effect=[nb.ConfigError("not mounted"), 1, 0]) as run, \
                mock.patch.object(nb.time, "sleep") as sleep:
            self.assertEqual(nb.cmd_loop(cfg, interval=5, max_runs=3), 0)
        self.assertEqual(run.call_count, 3)
        sleep.assert_called_with(5)



class LoginSession(FakeSession):
    """A FakeSession whose Internxt login can expire. `expired_uploads` uploads are refused with 401;
    `verify_refused` checks after a renewal are refused with 401 too."""

    def __init__(self, expired_uploads=0, verify_refused=0, **kw):
        super().__init__(**kw)
        self.expired_uploads = expired_uploads
        self.verify_refused = verify_refused
        self.restarts = 0

    def start(self):
        self.restarts += 1

    def raw(self, method, params):
        if self.verify_refused:
            self.verify_refused -= 1
            raise nb.LoginExpired("Unauthorized (status 401)")
        return {}

    def copy_file(self, src_fs, src_remote, dst_fs, dst_remote, *, size_only):
        if self.expired_uploads and not src_fs.startswith("internxt:"):
            self.expired_uploads -= 1
            raise nb.LoginExpired("Unauthorized (status 401)")
        super().copy_file(src_fs, src_remote, dst_fs, dst_remote, size_only=size_only)


class LoginRenewalTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.nas = self.root / "nas"
        self.nas.mkdir()
        (self.nas / "a.jpg").write_bytes(b"aaa")
        (self.nas / "b.jpg").write_bytes(b"bbbb")
        self.cfg = nb.load_config({
            "NAS_BACKUP_SOURCES": f"photos={self.nas}",
            "NAS_BACKUP_LOG_DIR": str(self.root / "state"),
            "NAS_BACKUP_RETRIES": "0",
        })
        self.src = self.cfg.sources[0]
        self.events = []
        nb.set_hooks(report=self.events.append)

    def tearDown(self):
        nb.set_hooks()
        self._tmp.cleanup()

    def test_401_renews_login_and_upload_continues(self):
        session = LoginSession(expired_uploads=1)
        with mock.patch.object(nb, "reconnect_login", return_value=(True, "login renewed")) as reconnect:
            self.assertTrue(nb.backup_source(self.cfg, self.src, "stamp", session))
        self.assertEqual(reconnect.call_count, 1)
        self.assertGreaterEqual(session.restarts, 1)
        self.assertEqual(session.uploaded(), ["a.jpg", "b.jpg"])
        self.assertEqual([e["ok"] for e in self.events if e["event"] == "login"], [True])

    def test_three_failed_renewals_in_a_row_stop_the_pass(self):
        session = LoginSession(expired_uploads=99, verify_refused=99)
        with mock.patch.object(nb, "reconnect_login", return_value=(True, "login renewed")) as reconnect:
            with self.assertRaises(nb.LoginFailed):
                nb.backup_source(self.cfg, self.src, "stamp", session)
        self.assertEqual(reconnect.call_count, nb.LOGIN_ATTEMPTS)
        login_events = [e for e in self.events if e["event"] == "login"]
        self.assertEqual([e["ok"] for e in login_events], [False] * nb.LOGIN_ATTEMPTS)

    def test_failed_reconnect_counts_as_failed_login(self):
        session = LoginSession(expired_uploads=99)
        with mock.patch.object(nb, "reconnect_login", return_value=(False, "bad password")) as reconnect:
            with self.assertRaises(nb.LoginFailed) as ctx:
                nb.backup_source(self.cfg, self.src, "stamp", session)
        self.assertEqual(reconnect.call_count, nb.LOGIN_ATTEMPTS)
        self.assertIn("bad password", str(ctx.exception))

    def test_refused_again_right_after_renewal_stops_instead_of_looping(self):
        session = LoginSession(expired_uploads=99)
        with mock.patch.object(nb, "reconnect_login", return_value=(True, "login renewed")) as reconnect:
            with self.assertRaises(nb.LoginFailed):
                nb.backup_source(self.cfg, self.src, "stamp", session)
        self.assertEqual(reconnect.call_count, 1)

    def test_auth_error_text_detected(self):
        self.assertIsNotNone(nb._AUTH_FAILED.search("refresh token: Unauthorized (status 401)"))
        self.assertIsNone(nb._AUTH_FAILED.search("object not found"))


if __name__ == "__main__":
    unittest.main()
