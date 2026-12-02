import tempfile
import time
import unittest
from pathlib import Path

import control as ctl
import nas_backup as nb


class ScheduleTests(unittest.TestCase):
    TT = ctl.parse_timetable("07:00,80k 23:00,off")

    def test_parse_sorts_entries(self):
        self.assertEqual(ctl.parse_timetable("23:00,off 07:00,80k"), [(420, "80k"), (1380, "off")])

    def test_bad_entries_rejected(self):
        for bad in ["", "7:00,80k x", "25:00,80k", "07:00,80k 08:61,off"]:
            with self.assertRaises(ValueError, msg=bad):
                ctl.parse_timetable(bad)

    def test_rate_by_time_of_day(self):
        self.assertEqual(ctl.scheduled_rate(self.TT, 8 * 60), "80k")    # 08:00, daytime cap
        self.assertEqual(ctl.scheduled_rate(self.TT, 23 * 60 + 5), "off")
        self.assertEqual(ctl.scheduled_rate(self.TT, 3 * 60), "off")    # night, before the first entry
        self.assertEqual(ctl.scheduled_rate(self.TT, 7 * 60), "80k")    # boundary belongs to the new rate


class SpeedTests(unittest.TestCase):
    TT = ctl.parse_timetable("07:00,80k 23:00,off")

    def test_mbit_to_rclone(self):
        self.assertEqual(ctl.mbit_to_rclone(0.65), "79k")   # 0.65 Mbit/s = 79.1 KiB/s, rounded
        self.assertEqual(ctl.mbit_to_rclone(5), "610k")
        self.assertEqual(ctl.mbit_to_rclone(0.001), "1k")   # never 0: 0 is the pause

    def test_override_wins_until_it_expires(self):
        now = 1000.0
        override = {"mbit": 2, "until": now + 60}
        sp = ctl.effective_speed(self.TT, override, now, 8 * 60)
        self.assertEqual((sp.rate, sp.source), (ctl.mbit_to_rclone(2), "override"))
        sp = ctl.effective_speed(self.TT, override, now + 61, 8 * 60)
        self.assertEqual((sp.rate, sp.source), ("80k", "schedule"))

    def test_zero_override_means_pause(self):
        sp = ctl.effective_speed(self.TT, {"mbit": 0, "until": 2000.0}, 1000.0, 8 * 60)
        self.assertEqual((sp.rate, sp.source), (ctl.PAUSE, "override"))

    def test_validate_mbit(self):
        self.assertEqual(ctl.validate_mbit("0"), 0.0)
        self.assertEqual(ctl.validate_mbit("1,5"), 1.5)
        for bad in ["-1", "abc", "1000"]:
            with self.assertRaises(ValueError):
                ctl.validate_mbit(bad)


class ControlFileTests(unittest.TestCase):
    def test_defaults_and_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            self.assertEqual(ctl.load_control(state)["enabled"], False)
            c = ctl.load_control(state)
            c["enabled"] = True
            ctl.save_control(state, c)
            self.assertTrue(ctl.load_control(state)["enabled"])
            ctl.save_status(state, {"state": "idle"})
            self.assertEqual(ctl.load_status(state)["state"], "idle")
            self.assertIn("updated", ctl.load_status(state))


class WebTests(unittest.TestCase):
    def setUp(self):
        import web
        self._tmp = tempfile.TemporaryDirectory()
        self.state = Path(self._tmp.name)
        self.cfg = nb.load_config({"NAS_BACKUP_SOURCES": "darius=/mnt/x", "NAS_BACKUP_LOG_DIR": str(self.state)})
        self.client = web.create_app(self.cfg).test_client()

    def tearDown(self):
        self._tmp.cleanup()

    def test_page_renders(self):
        r = self.client.get("/")
        self.assertEqual(r.status_code, 200)
        self.assertIn(b"Upload speed", r.data)
        self.assertIn(b"darius", r.data)

    def test_start_and_stop(self):
        self.client.post("/start")
        self.assertTrue(ctl.load_control(self.state)["enabled"])
        self.assertEqual(ctl.load_control(self.state)["pass_request"], 1)
        self.client.post("/stop")
        self.assertFalse(ctl.load_control(self.state)["enabled"])

    def test_speed_override_and_zero(self):
        self.client.post("/speed", data={"mbit": "2", "minutes": "30"})
        ov = ctl.load_control(self.state)["override"]
        self.assertEqual(ov["mbit"], 2.0)
        self.assertGreater(ov["until"], time.time() + 29 * 60)
        self.client.post("/speed", data={"mbit": "0", "minutes": "5"})
        self.assertEqual(ctl.load_control(self.state)["override"]["mbit"], 0.0)
        self.client.post("/speed/clear")
        self.assertIsNone(ctl.load_control(self.state)["override"])

    def test_invalid_speed_is_not_stored(self):
        self.client.post("/speed", data={"mbit": "-3", "minutes": "5"})
        self.assertIsNone(ctl.load_control(self.state)["override"])

    def test_schedule_saved_and_used(self):
        self.client.post("/schedule", data={"time": ["07:00", "23:00"], "mbit": ["0.6", ""]})
        control = ctl.load_control(self.state)
        self.assertEqual(control["schedule"], [[420, ctl.mbit_to_rclone(0.6)], [1380, "off"]])
        tt = ctl.schedule_from_control(control, "")
        self.assertEqual(ctl.scheduled_rate(tt, 8 * 60), ctl.mbit_to_rclone(0.6))
        self.assertEqual(ctl.scheduled_rate(tt, 23 * 60 + 30), "off")

    def test_schedule_zero_is_pause_and_bad_time_rejected(self):
        self.client.post("/schedule", data={"time": ["07:00"], "mbit": ["0"]})
        self.assertEqual(ctl.load_control(self.state)["schedule"], [[420, ctl.PAUSE]])
        self.client.post("/schedule", data={"time": ["25:00"], "mbit": ["1"]})
        self.assertEqual(ctl.load_control(self.state)["schedule"], [[420, ctl.PAUSE]])

    def test_schedule_reset_falls_back_to_default(self):
        self.client.post("/schedule", data={"time": ["07:00"], "mbit": ["1"]})
        self.client.post("/schedule/reset")
        self.assertIsNone(ctl.load_control(self.state)["schedule"])

    def test_api_status(self):
        r = self.client.get("/api/status")
        self.assertEqual(r.status_code, 200)
        self.assertIn("control", r.get_json())


if __name__ == "__main__":
    unittest.main()
