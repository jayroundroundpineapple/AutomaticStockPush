import unittest
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from src.saas.cloud_schedule import due_tasks


def jobs(stamp):
    return due_tasks(datetime.fromisoformat(stamp))


def task(market, mode, *options):
    return ("--market", market, "--mode", mode, *options)


class CloudScheduleTests(unittest.TestCase):
    def test_cn_open_lunch_and_close(self):
        pre = task("dca", "brief", "--session", "cn", "--slot", "pre_open")
        post = task("dca", "brief", "--session", "cn", "--slot", "post_close")
        scan = task("cn", "intraday")
        receipt = task("cn", "receipt", "--kind", "close_cn")
        self.assertNotIn(pre, jobs("2026-12-03T01:14:59Z"))
        self.assertIn(pre, jobs("2026-12-03T01:29:59Z"))
        self.assertNotIn(pre, jobs("2026-12-03T01:30:00Z"))
        for clock in ("01:30", "03:29", "05:00", "06:59"):
            self.assertIn(scan, jobs(f"2026-12-03T{clock}:00Z"))
        for clock in ("03:30", "04:45", "07:05"):
            self.assertNotIn(scan, jobs(f"2026-12-03T{clock}:00Z"))
        self.assertNotIn(receipt, jobs("2026-12-03T07:04:59Z"))
        self.assertIn(receipt, jobs("2026-12-03T07:05:00Z"))
        self.assertNotIn(post, jobs("2026-12-03T07:29:59Z"))
        self.assertIn(post, jobs("2026-12-03T08:49:00Z"))
        self.assertNotIn(receipt, jobs("2026-12-03T09:00:00Z"))

    def test_us_dst_and_early_close(self):
        scan = task("us", "intraday")
        pre = task("dca", "brief", "--session", "us", "--slot", "pre_open")
        post = task("dca", "brief", "--session", "us", "--slot", "post_close")
        receipt = task("us", "receipt", "--kind", "close_us")
        for day, opening in [("2026-03-06", 14), ("2026-03-09", 13),
                             ("2026-10-30", 13), ("2026-11-02", 14)]:
            self.assertIn(pre, jobs(f"{day}T{opening}:21:00Z"))
            self.assertIn(scan, jobs(f"{day}T{opening}:30:00Z"))
            self.assertNotIn(pre, jobs(f"{day}T{opening}:30:00Z"))
        self.assertIn(scan, jobs("2026-11-27T17:59:59Z"))
        self.assertIn(scan, jobs("2026-11-27T18:00:00Z"))  # early-close filing sweep
        self.assertIn(receipt, jobs("2026-11-27T18:06:00Z"))
        self.assertNotIn(post, jobs("2026-11-27T18:29:59Z"))
        self.assertIn(post, jobs("2026-11-27T18:35:00Z"))
        self.assertNotIn(receipt, jobs("2026-11-27T21:05:00Z"))

    def test_after_hours_cn_filing_windows(self):
        scan = task("cn", "intraday")
        receipt = task("cn", "receipt", "--kind", "close_cn")
        for clock in ("15:00", "15:04", "15:10", "15:14", "18:00", "18:34", "21:30"):
            with self.subTest(clock=clock):
                self.assertIn(scan, jobs(f"2026-12-03T{clock}:00+08:00"))
        for clock in ("15:05", "15:15", "15:35", "17:59", "18:05", "18:29", "21:31"):
            with self.subTest(clock=clock):
                self.assertNotIn(scan, jobs(f"2026-12-03T{clock}:00+08:00"))
        self.assertIn(receipt, jobs("2026-12-03T15:35:00+08:00"))
        self.assertNotIn(scan, jobs("2026-10-01T18:00:00+08:00"))

    def test_after_hours_sec_sweeps_keep_exchange_time_and_receipts(self):
        scan = task("us", "intraday")
        receipt = task("us", "receipt", "--kind", "close_us")
        for day, utc_close in [("2026-07-08", 20), ("2026-12-03", 21), ("2026-11-27", 18)]:
            with self.subTest(day=day):
                self.assertIn(scan, jobs(f"{day}T{utc_close}:13:00Z"))
                self.assertNotIn(scan, jobs(f"{day}T{utc_close}:15:00Z"))
                self.assertIn(receipt, jobs(f"{day}T{utc_close}:15:00Z"))
                self.assertNotIn(receipt, jobs(f"{day}T{utc_close}:03:00Z"))
        self.assertIn(scan, jobs("2026-07-09T00:00:00Z"))  # 20:00 EDT the prior day
        self.assertNotIn(scan, jobs("2026-07-09T00:01:00Z"))
        self.assertIn(scan, jobs("2026-11-28T01:00:00Z"))  # 20:00 EST after the early close
        self.assertNotIn(scan, jobs("2026-11-28T01:01:00Z"))
        self.assertNotIn(scan, jobs("2026-11-26T23:40:00Z"))  # US Thanksgiving

    def test_holidays_and_policy_windows(self):
        policy = task("policy", "policy")
        day = task("cn", "receipt", "--kind", "policy_day")
        night = task("cn", "receipt", "--kind", "policy_night")
        self.assertNotIn(task("us", "intraday"), jobs("2026-11-26T15:00:00Z"))
        self.assertNotIn(task("cn", "intraday"), jobs("2026-10-01T02:00:00Z"))
        self.assertIn(policy, jobs("2026-10-01T02:00:00Z"))
        for clock in ("08:59", "15:31", "17:59", "21:31"):
            self.assertNotIn(policy, jobs(f"2026-12-03T{clock}:00+08:00"))
        for clock in ("09:00", "15:30", "18:00", "21:30"):
            self.assertIn(policy, jobs(f"2026-12-03T{clock}:00+08:00"))
        for kind, start, end in ((day, "15:40", "16:30"), (night, "21:40", "22:30")):
            for clock in (start, end):
                self.assertIn(kind, jobs(f"2026-12-03T{clock}:00+08:00"))
        self.assertNotIn(day, jobs("2026-12-03T15:39:59+08:00"))
        self.assertNotIn(night, jobs("2026-12-03T22:31:00+08:00"))
        self.assertNotIn(policy, jobs("2026-12-05T10:00:00+08:00"))

    def test_watchdog_reports_and_previous_us_session(self):
        trigger = task("dca", "trigger", "--session", "us")
        daily = task("us", "daily")
        self.assertNotIn(trigger, jobs("2026-12-05T08:29:59+08:00"))
        self.assertIn(trigger, jobs("2026-12-05T09:51:00+08:00"))
        self.assertIn(daily, jobs("2026-12-05T11:32:00+08:00"))
        self.assertNotIn(daily, jobs("2026-12-05T11:45:00+08:00"))
        self.assertNotIn(daily, jobs("2026-11-27T10:00:00+08:00"))  # US Thanksgiving
        self.assertNotIn(trigger, jobs("2026-12-07T09:00:00+08:00"))  # NY Sunday
        self.assertIn(task("dca", "weekly"), jobs("2026-12-07T16:10:00+08:00"))
        self.assertIn(task("dca", "trigger", "--session", "cn"), jobs("2026-12-08T16:10:00+08:00"))
        self.assertNotIn(task("cn", "daily"), jobs("2026-12-04T17:44:59+08:00"))
        self.assertIn(task("cn", "daily"), jobs("2026-12-04T18:10:00+08:00"))
        self.assertIn(task("cn", "weekly"), jobs("2026-09-25T19:00:00+08:00"))  # shortened week
        self.assertNotIn(task("cn", "weekly"), jobs("2026-02-20T19:00:00+08:00"))  # closed all week

    def test_equivalent_times_order_and_no_duplicate_jobs(self):
        moment = datetime(2026, 12, 4, 7, 45, tzinfo=timezone.utc)
        results = due_tasks(moment)
        self.assertEqual(results, due_tasks(moment.replace(tzinfo=None)))
        self.assertEqual(results, due_tasks(moment.astimezone(ZoneInfo("Asia/Shanghai"))))
        self.assertEqual(len(results), len(set(results)))
        self.assertTrue(all("--role" not in args and "--dry-run" not in args for args in results))
        self.assertIn(task("cn", "receipt", "--kind", "close_cn"), results)
        self.assertIn(task("cn", "receipt", "--kind", "policy_day"), results)


if __name__ == "__main__":
    unittest.main()
