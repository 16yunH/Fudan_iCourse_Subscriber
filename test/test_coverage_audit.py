from datetime import date
import unittest

from scripts.audit_coverage import caption_timing, within_window


class CoverageAuditTests(unittest.TestCase):
    def test_overlapping_captions_are_not_counted_twice(self):
        segments = [
            {"start_ms": 0, "end_ms": 20_000, "text": "a"},
            {"start_ms": 10_000, "end_ms": 30_000, "text": "b"},
            {"start_ms": 600_000, "end_ms": 620_000, "text": "c"},
        ]
        result = caption_timing(segments)
        self.assertEqual(result["captioned_seconds"], 50)
        self.assertEqual(result["max_internal_gap_seconds"], 570)
        self.assertEqual(result["gaps_over_five_minutes"], [[30, 600]])

    def test_empty_captions_are_reported_as_missing(self):
        self.assertEqual(caption_timing([]), {"segments": 0})

    def test_semester_window_excludes_future_and_invalid_dates(self):
        since, through = date(2026, 9, 7), date(2026, 12, 1)
        self.assertTrue(within_window({"date": "2026-09-07"}, since, through))
        self.assertTrue(within_window({"date": "2026-12-01"}, since, through))
        self.assertFalse(within_window({"date": "2026-12-02"}, since, through))
        self.assertFalse(within_window({"date": "2026-09-06"}, since, through))
        self.assertFalse(within_window({"date": "unknown"}, since, through))


if __name__ == "__main__":
    unittest.main()
