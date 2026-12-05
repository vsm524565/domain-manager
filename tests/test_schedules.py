"""Cron semantics (adapted from InfraGuard schedule.sh): fields, impossible
calendars, leap days, Vixie OR, DST skipped/repeated times, bounded search."""

import datetime as dt
import time
import unittest
from zoneinfo import ZoneInfo

from domain_manager import schedules

UTC = dt.timezone.utc


def runs(expression, zone, after, count=5):
    _, iso = schedules.preview(expression, zone, count, after=after)
    return iso


class Fields(unittest.TestCase):
    def test_malformed_and_out_of_range_refused(self):
        for bad in ("", "* * * *", "* * * * * *", "60 * * * *", "* 24 * * *", "* * 0 * *",
                    "* * * 13 *", "* * * * 8", "5-1 * * * *", "*/0 * * * *", "a * * * *",
                    "1,,2 * * * *", "* * * * MON", "x" * 101, "* * * *\n*"):
            with self.subTest(bad=bad), self.assertRaises(schedules.ScheduleError):
                schedules.compile_cron(bad)

    def test_lists_ranges_steps_and_n_step(self):
        cron = schedules.compile_cron("0,30 9-17/4 */10 1 5/1")
        self.assertEqual(cron.minutes, {0, 30})
        self.assertEqual(cron.hours, {9, 13, 17})
        self.assertEqual(cron.doms, {1, 11, 21, 31})
        self.assertEqual(cron.dows, {5, 6, 0})          # 5/1 = 5..7, and 7 is Sunday

    def test_whitespace_normalized(self):
        expr, _ = schedules.preview("  0   9 * *  * ", "UTC", 1, after=dt.datetime(2027, 1, 1, tzinfo=UTC))
        self.assertEqual(expr, "0 9 * * *")


class Calendar(unittest.TestCase):
    def test_impossible_dates_refused_without_search(self):
        for bad in ("0 0 30 2 *", "0 0 31 4,6,9,11 *", "0 0 31 2-4/2 *"):
            with self.subTest(bad=bad), self.assertRaises(schedules.ScheduleError):
                schedules.compile_cron(bad)

    def test_leap_day_is_valid_and_years_away(self):
        after = dt.datetime(2028, 3, 1, tzinfo=UTC)
        self.assertEqual(runs("0 0 29 2 *", "UTC", after, 2),
                         ["2032-02-29T00:00:00+00:00", "2036-02-29T00:00:00+00:00"])

    def test_century_rule_2100_is_not_leap(self):
        after = dt.datetime(2096, 3, 1, tzinfo=UTC)
        self.assertEqual(runs("0 0 29 2 *", "UTC", after, 1), ["2104-02-29T00:00:00+00:00"])

    def test_valid_but_rare_beyond_window_reports_empty_not_invalid(self):
        # Feb 29 that is a Sunday ('*/7' starts with *, so day fields AND):
        # 2032, then 2060: no run inside the 8-year window after 2032.
        after = dt.datetime(2032, 3, 1, tzinfo=UTC)
        started = time.monotonic()
        self.assertEqual(runs("0 0 29 2 */7", "UTC", after, 1), [])
        self.assertLess(time.monotonic() - started, 2.0)

    def test_vixie_or_when_both_day_fields_restricted(self):
        # 13th of the month OR Friday.
        got = runs("0 12 13 * 5", "UTC", dt.datetime(2026, 12, 31, tzinfo=UTC), 4)
        self.assertEqual([d[:10] for d in got], ["2027-01-01", "2027-01-08", "2027-01-13", "2027-01-15"])

    def test_and_when_either_day_field_starts_with_star(self):
        got = runs("0 12 13 * */7", "UTC", dt.datetime(2026, 1, 1, tzinfo=UTC), 2)
        # Sunday the 13th only (*/7 = Sunday): 2026-09-13, 2026-12-13.
        self.assertEqual([d[:10] for d in got], ["2026-09-13", "2026-12-13"])

    def test_day_of_week_7_is_sunday(self):
        self.assertEqual(runs("0 0 * * 7", "UTC", dt.datetime(2027, 1, 1, tzinfo=UTC), 1),
                         runs("0 0 * * 0", "UTC", dt.datetime(2027, 1, 1, tzinfo=UTC), 1))


class DaylightSaving(unittest.TestCase):
    zone = "Europe/London"   # 2027: clocks forward 28 Mar 01:00, back 31 Oct 02:00

    def test_skipped_local_time_never_runs(self):
        got = runs("30 1 * * *", self.zone, dt.datetime(2027, 3, 26, 12, tzinfo=UTC), 3)
        self.assertEqual([d[:10] for d in got], ["2027-03-27", "2027-03-29", "2027-03-30"])

    def test_repeated_local_time_runs_twice(self):
        got = runs("30 1 * * *", self.zone, dt.datetime(2027, 10, 30, 12, tzinfo=UTC), 3)
        self.assertEqual(got, ["2027-10-31T01:30:00+01:00", "2027-10-31T01:30:00+00:00",
                               "2027-11-01T01:30:00+00:00"])
        utc = [dt.datetime.fromisoformat(g).astimezone(UTC) for g in got[:2]]
        self.assertEqual(utc[1] - utc[0], dt.timedelta(hours=1))

    def test_results_strictly_after_and_ordered(self):
        after = dt.datetime(2027, 6, 1, 8, 0, tzinfo=UTC)
        got = [dt.datetime.fromisoformat(g) for g in runs("*/20 * * * *", "UTC", after, 4)]
        self.assertTrue(all(a < b for a, b in zip(got, got[1:])))
        self.assertGreater(got[0], after)


class Checks(unittest.TestCase):
    def test_defaults_and_complete_validation(self):
        errors = {}
        self.assertEqual(schedules.validate_checks(schedules.defaults(), "UTC", errors),
                         schedules.defaults())
        self.assertEqual(errors, {})

    def test_https_cannot_be_disabled_and_shapes(self):
        checks = schedules.defaults()
        checks["https"]["enabled"] = False
        checks["tls"] = {"enabled": 1, "schedule": "0 * * * *"}   # int is not bool
        del checks["dns"]
        errors = {}
        self.assertIsNone(schedules.validate_checks(checks, "UTC", errors))
        self.assertIn("checks", errors)

    def test_unknown_zone(self):
        for bad in ("Mars/Olympus", "../etc", "", None):
            with self.subTest(bad=bad), self.assertRaises(schedules.ScheduleError):
                schedules.timezone(bad)
        self.assertIsInstance(schedules.timezone("Europe/London"), ZoneInfo)


if __name__ == "__main__":
    unittest.main()
