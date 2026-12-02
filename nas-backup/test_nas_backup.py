import os
import tempfile
import unittest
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
        self.assertEqual((cfg.transfers, cfg.checkers, cfg.batch), (4, 8, 500))
        self.assertEqual(cfg.excludes, nb.DEFAULT_EXCLUDES)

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

    def _fake_rclone(self, batch_fail_index=None):
        """Stands in for rclone. Records every batch's file list and succeeds unless told otherwise."""
        calls = []
        counter = {"batch": 0}

        def fake(args):
            if args[1] == "copyto":
                return 0
            if "--files-from-raw" in args:
                lst = Path(args[args.index("--files-from-raw") + 1])
                files = lst.read_text().split()
                calls.append(files)
                index = counter["batch"]
                counter["batch"] += 1
                return 5 if index == batch_fail_index else 0
            return 0  # full copy
        return fake, calls

    def test_first_run_full_check_then_manifest(self):
        self._write("a.jpg", "aaa")
        self._write("b/c.jpg", "cc")
        fake, calls = self._fake_rclone()
        with mock.patch.object(nb, "run_rclone", side_effect=fake) as rc:
            self.assertTrue(nb.backup_source(self.cfg, self.src, "T1"))
        batches = [c.args[0] for c in rc.call_args_list if "--files-from-raw" in c.args[0]]
        self.assertTrue(batches)
        for cmd in batches:
            self.assertIn("--size-only", cmd)
            self.assertNotIn("--no-check-dest", cmd)
        saved = mf.load(nb.manifest_path(self.cfg, self.src))
        self.assertEqual(set(saved), {"a.jpg", "b/c.jpg"})

    def test_incremental_uploads_only_changed_files_in_batches(self):
        a = self._write("a.jpg", "aaa")
        b = self._write("b.jpg", "bbb")
        self._write("c.jpg", "ccc")
        self._write("d.jpg", "ddd")
        self._write("e.jpg", "eee")
        # Manifest from an earlier run that knew a, b, c, d but not e.
        current = mf.scan(self.nas, mf.Excluder(self.cfg.excludes))
        base = {k: v for k, v in current.items() if k != "e.jpg"}
        base["b.jpg"] = (3, 0)  # b changed since then
        mf.save(nb.manifest_path(self.cfg, self.src), "photos", base)

        fake, calls = self._fake_rclone()
        with mock.patch.object(nb, "run_rclone", side_effect=fake):
            self.assertTrue(nb.backup_source(self.cfg, self.src, "T2"))
        uploaded = sorted(f for batch in calls for f in batch)
        self.assertEqual(uploaded, ["b.jpg", "e.jpg"])
        self.assertEqual(len(calls), 1)  # two files, batch size 2
        self.assertEqual(mf.load(nb.manifest_path(self.cfg, self.src))["b.jpg"], current["b.jpg"])

    def test_batches_split_by_batch_size(self):
        for i in range(5):
            self._write(f"f{i}.jpg", "x")
        mf.save(nb.manifest_path(self.cfg, self.src), "photos", {})
        fake, calls = self._fake_rclone()
        with mock.patch.object(nb, "run_rclone", side_effect=fake):
            nb.backup_source(self.cfg, self.src, "T3")
        self.assertEqual([len(c) for c in calls], [2, 2, 1])

    def test_failed_batch_is_not_recorded_and_retried_next_time(self):
        for i in range(4):
            self._write(f"f{i}.jpg", "x")
        mf.save(nb.manifest_path(self.cfg, self.src), "photos", {})
        fake, calls = self._fake_rclone(batch_fail_index=0)
        with mock.patch.object(nb, "run_rclone", side_effect=fake):
            self.assertFalse(nb.backup_source(self.cfg, self.src, "T4"))
        recorded = mf.load(nb.manifest_path(self.cfg, self.src))
        self.assertEqual(set(recorded), {"f2.jpg", "f3.jpg"})  # batch 0 (f0, f1) stays pending

        # Next run: only the failed files are uploaded again.
        fake2, calls2 = self._fake_rclone()
        with mock.patch.object(nb, "run_rclone", side_effect=fake2):
            self.assertTrue(nb.backup_source(self.cfg, self.src, "T5"))
        self.assertEqual(sorted(f for c in calls2 for f in c), ["f0.jpg", "f1.jpg"])

    def test_manifest_is_pushed_at_end(self):
        self._write("a.jpg", "a")
        mf.save(nb.manifest_path(self.cfg, self.src), "photos", {})
        fake, _ = self._fake_rclone()
        with mock.patch.object(nb, "run_rclone", side_effect=fake) as rc:
            nb.backup_source(self.cfg, self.src, "T6")
        pushes = [c.args[0] for c in rc.call_args_list if c.args[0][1] == "copyto"]
        self.assertEqual(len(pushes), 1)
        self.assertEqual(pushes[0][3], "internxt:manifest-photos.json.gz")

    def test_manifest_fetched_from_remote_when_local_missing(self):
        self._write("a.jpg", "a")
        remote_base = {"a.jpg": (1, os.stat(self.nas / "a.jpg").st_mtime_ns)}

        def fake(args):
            if args[1] == "copyto" and args[2].startswith("internxt:"):
                mf.save(Path(args[3]), "photos", remote_base)  # pretend the download worked
                return 0
            return 0
        with mock.patch.object(nb, "run_rclone", side_effect=fake) as rc:
            self.assertTrue(nb.backup_source(self.cfg, self.src, "T7"))
        # The file is unchanged relative to the fetched manifest, so no batch upload happened.
        batch_calls = [c for c in rc.call_args_list if "--files-from-raw" in c.args[0]]
        self.assertEqual(batch_calls, [])


class LoopTests(unittest.TestCase):
    def test_loop_survives_failed_run(self):
        cfg = nb.load_config({"NAS_BACKUP_SOURCES": "/mnt/a"})
        with mock.patch.object(nb, "cmd_run", side_effect=[nb.ConfigError("not mounted"), 1, 0]) as run, \
                mock.patch.object(nb.time, "sleep") as sleep:
            self.assertEqual(nb.cmd_loop(cfg, interval=5, max_runs=3), 0)
        self.assertEqual(run.call_count, 3)
        sleep.assert_called_with(5)


if __name__ == "__main__":
    unittest.main()
