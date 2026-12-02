import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from src.health import audit_sample, collect, distribution, timestamp


def write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")


class HealthTests(unittest.TestCase):
    def test_partial_delivery_and_precise_time_only(self):
        with TemporaryDirectory() as tmp:
            state = Path(tmp) / "state"
            def ev(ref, **signal):
                return {"revision": ref, "first_seen": "2026-11-29T01:01:00Z",
                        "signal":{"source":"CN_NOTICE", "sec_url":"https://example.invalid/notice", **signal}}
            write(state/"cn_events.json", {"key":[ev("1", filing_at="2026-11-29 09:00:45 北京时间"),
                                                  ev("2", filing_date="2026-11-29"),
                                                  ev("3", filing_time_kind="feed_update", filing_at="2026-11-29T00:00:00Z")]})
            out = state/"outbox"/"cn"
            record = {"batch":"cn:alert:1", "market":"cn", "kind":"intraday", "created_at":"2026-11-29T01:01:10Z",
                      "metadata":{"events":["key/1","key/2"]}, "parts":[
                          {"channel":"bark", "status":"accepted", "attempts":[
                              {"status":"retry", "finished_at":"2026-11-29T01:01:11Z"},
                              {"status":"accepted", "finished_at":"2026-11-29T01:01:20Z"}]},
                          {"channel":"wecom","status":"unknown", "attempts":[]},
                          {"channel":"wecom","status":"failed", "attempts":[]}]}
            write(out/"1.json", record)
            write(out/"2.json", {**record, "batch":"cn:report:2","kind":"daily",
                                "created_at":"2026-11-29T03:00:10Z", "parts":[]})
            start, end = timestamp("2026-11-29T00:00:00Z"), timestamp("2026-11-30T00:00:00Z")
            before = {p:p.read_bytes() for p in state.rglob("*.json")}
            result = collect(state, Path(tmp)/"archives", ["cn","dca"], start,end,2)
            self.assertEqual(before, {p:p.read_bytes() for p in state.rglob("*.json")})
            item = result["markets"]["cn"]
            self.assertEqual((item["batches"],item["events"]), (2,3))
            self.assertEqual(item["disclosed_to_discovered"], {"n":1,"p50_s":15,"p95_s":15})
            self.assertEqual(item["discovered_to_registered"], {"n":2,"p50_s":10,"p95_s":10})
            self.assertEqual(item["registered_to_accepted"]["p50_s"], 10)
            self.assertEqual(item["channels"]["wecom"]["statuses"], {"unknown":1,"failed":1})
            self.assertEqual(item["channels"]["wecom"]["batches"], 1)
            self.assertEqual(len(item["missing_archives"]), 2)
            self.assertEqual(len(result["audit_sample"]), 2)
            self.assertEqual(result["markets"]["dca"]["events"], None)
            self.assertEqual(result["markets"]["dca"]["registered_to_accepted"], distribution([]))

    def test_corrupt_record_and_out_of_window_are_visible(self):
        with TemporaryDirectory() as tmp:
            state = Path(tmp)
            write(state/"outbox"/"us"/"old.json", {"batch":"old","market":"us","kind":"daily",
                  "created_at":"2025-01-01T00:00:00Z","parts":[]})
            write(state/"outbox"/"us"/"bad.json", {"market":"us"})
            item = collect(state,None,["us"],timestamp("2026-01-01T00:00:00Z"),
                           timestamp("2027-01-01T00:00:00Z"))["markets"]["us"]
            self.assertEqual(item["batches"], 0)
            self.assertEqual(len(item["read_errors"]), 1)
            self.assertTrue(item["read_errors"][0].startswith("bad.json"))

    def test_sample_balances_sources(self):
        sample = [{"id":str(i),"type":"x" if i else "y","market":"cn"} for i in range(50)]
        self.assertEqual({r["type"] for r in audit_sample(sample, 2)}, {"x","y"})
        self.assertEqual(audit_sample(sample, 5), audit_sample(list(reversed(sample)), 5))
