from datetime import date, timedelta
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from zipfile import ZipFile
from zoneinfo import ZoneInfo

from dashboard import demo_data, gemini_choice
from model import Sample, midnight, read_export, sleep_nights, strain_days, summarize, weighted_baseline


class DashboardTests(unittest.TestCase):
    zone = ZoneInfo("Asia/Shanghai")
    day = date(2026, 11, 16)

    def test_apple_export_timestamp_and_duplicates(self):
        record = ('<Record type="HKQuantityTypeIdentifierHeartRate" sourceName="Example Watch" '
                  'unit="count/min" value="150" startDate="2026-11-16 10:00:00 +0800" '
                  'endDate="2026-11-16 10:00:00 +0800"><MetadataEntry key="x" value="y"/></Record>')
        xml = f'<HealthData><Me/>{record}{record}</HealthData>'
        first = midnight(self.day, self.zone)
        with TemporaryDirectory() as folder:
            path = Path(folder) / "export.xml"
            path.write_text(xml)
            zipped = Path(folder) / "health.zip"
            with ZipFile(zipped, "w") as archive:
                archive.writestr("apple_health_export/export.xml", xml)
            plain = read_export(path, first, first + 86400)
            self.assertEqual(plain, read_export(zipped, first, first + 86400))
            self.assertEqual(plain, {Sample("hr", first + 36000, first + 36000, 150, "Example Watch")})

    def test_cross_midnight_and_long_gap(self):
        cut = midnight(self.day, self.zone)
        previous = self.day - timedelta(days=1)
        samples = [Sample("hr", cut + offset, cut + offset, 130, "Watch")
                   for offset in (-60, 60, 3600)]
        zones = strain_days(samples, {previous: 60, self.day: 60}, 160, self.zone, 120)
        for day in (previous, self.day):
            self.assertAlmostEqual(sum(zones[day]), 1)
            self.assertAlmostEqual(zones[day][3], 1)

    def test_interpolation_crosses_multiple_zones(self):
        begin = midnight(self.day, self.zone)
        samples = [Sample("hr", begin + offset, begin + offset, hr, "Watch")
                   for offset, hr in ((0, 100), (60, 160))]
        zone_minutes = strain_days(samples, {self.day: 60}, 160, self.zone, 120)[self.day]
        for minutes in zone_minutes:
            self.assertAlmostEqual(minutes, 1 / 6)

    def test_sleep_stages_merge_and_wake_date(self):
        cut = midnight(self.day, self.zone)
        rows = [Sample("sleep", cut - 3600, cut + 4 * 3600, "AsleepCore", "Watch"),
                Sample("sleep", cut, cut + 8 * 3600, "Asleep", "Watch")]
        night = sleep_nights(rows, self.zone)[self.day]
        self.assertEqual(night["seconds"], 9 * 3600)
        self.assertIsNone(night["efficiency"])

    def test_baseline_ignores_selected_day_and_future(self):
        history = {self.day - timedelta(days=i): 60 for i in range(1, 8)}
        history.update({self.day: 150, self.day + timedelta(days=1): 1})
        self.assertEqual(weighted_baseline(history, self.day, 2), ((60, 2), 7))

    def test_demo_and_missing_data(self):
        empty = summarize([], self.day, self.zone, age=25)
        self.assertIsNone(empty["recovery"])
        self.assertIsNone(empty["strain"])
        self.assertIsNone(empty["healthspan"]["vo2"]["value"])
        demo = summarize(demo_data(self.day, self.zone), self.day, self.zone, maximum=195)
        self.assertTrue(0 <= demo["recovery"] <= 100)
        self.assertTrue(0 < demo["strain"] <= 21)
        self.assertAlmostEqual(sum(demo["zones"]), 70)
        self.assertEqual(demo["baseline"]["sdnn"], 30)

    def test_coach_accepts_only_local_observation_index(self):
        def result(text):
            return BytesIO(('{"candidates":[{"content":{"parts":[{"text":' + text +
                            '}]}}]}').encode())
        with patch("dashboard.urlopen", return_value=result('"1"')) as send:
            self.assertEqual(gemini_choice(["第一条", "第二条"], "gemini-example", "test"), "第二条")
            self.assertEqual(send.call_args.args[0].host, "generativelanguage.googleapis.com")
        with patch("dashboard.urlopen", return_value=result('"7"')):
            with self.assertRaises(ValueError):
                gemini_choice(["第一条"], "gemini-example", "test")


if __name__ == "__main__":
    unittest.main()
