import contextlib
from datetime import datetime
import io
import json
from pathlib import Path
import tempfile
import unittest

from src.delivery import DeliveryQueue
from src.health import collect, timestamp
from src.market_sessions import latest_close_day
from src.research import compare, parse_csv
from src.watchlist_config import write_json
from src.workbench import Workbench

NOW = datetime.fromisoformat("2026-12-29T11:00:00+08:00")
POSITIONS = "market,symbol,quantity,cost,currency,group\n"
PRICES = "market,symbol,date,close,currency,basis\n"


class ResearchTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.app = Workbench(self.root, self.root/"private")
        self.state = self.root / "state"
        def fact(day, version):
            return dict(first_seen=f"2026-12-{day}T12:00:00Z", revision=version,
                        signal=dict(source="TEST", ticker="ABC", action_label=version,
                                    sec_url="javascript:bad", summary="record " + version, score=90))
        write_json(self.state/"us_events.json", {"key": [fact("21", "a"),fact("23", "b")]})
        write_json(self.state/"cn_events.json", {})
        self.before = {p:p.read_bytes() for p in self.state.rglob("*")}

    def api(self, action="feed", **values):
        return self.app.handle({"action":action, **values}, NOW)

    def edit(self, action, **values):
        return self.api(action, version=self.api()["version"], **values)

    def upload(self, kind, csv):
        preview = self.edit("preview", kind=kind, csv=csv)
        self.edit("import", token=preview["token"], kind=kind, csv=csv, acceptUnknown=True)
        return preview

    def tearDown(self):
        self.assertEqual(self.before, {p:p.read_bytes() for p in self.state.rglob("*")})

    def test_time_cutoff_is_enforced_for_detail_and_revision(self):
        now = self.api()["items"][0]
        old = self.api(asOf="2026-12-22")["items"][0]
        self.assertEqual((now["label"], old["label"]), ("b", "a"))
        self.assertEqual(old["url"], "")
        with self.assertRaises(KeyError):
            self.api("detail", id=now["id"], asOf="2026-12-22")
        self.assertEqual(len(self.api("detail",id=old["id"],asOf="2026-12-22")["timeline"]), 1)
        self.assertIn("summary", self.api("detail", id=now["id"])["changed"])
        self.assertEqual(self.api(asOf="2026-12-20")["items"], [])

    def test_journal_concurrency_export_and_privacy(self):
        data = self.api()
        ref = data["items"][0]["id"]
        self.edit("note", id=ref, text="review", due="2026-12-24", counter="new evidence")
        with self.assertRaises(ValueError):
            self.api("read", id=ref, version=data["version"])
        self.edit("read", id=ref)
        self.edit("rate", id=ref, rating="重复")
        self.assertEqual(self.api()["feedback"]["TEST"]["重复"],1)
        exported = self.edit("export")
        self.assertNotIn("undo",exported)
        self.assertEqual(exported["notes"][0]["event"], ref)
        self.assertEqual(self.app.journal.path.stat().st_mode & 0o077, 0)
        self.edit("review", id=exported["notes"][0]["id"])
        self.assertTrue(self.api()["notes"][0]["reviewed"])
        self.edit("clear", confirm="删除本机记录")
        self.assertFalse(self.app.journal.path.exists())

    def test_portfolio_preview_undo_and_currency_boundary(self):
        csv = POSITIONS + "us,ABC,2,100,USD,技术\ncn,000001,3,10,CNY,银行\n"
        preview = self.edit("preview", csv=csv, kind="positions")
        self.assertEqual(preview["unknown"], ["cn:000001"])
        self.assertFalse(self.app.journal.path.exists())
        with self.assertRaises(ValueError):
            self.edit("import", csv=csv, kind="positions", token=preview["token"])
        self.upload("positions",csv)
        self.assertEqual(self.api()["portfolio"]["excluded"], 2)
        self.upload("prices", PRICES+"us,ABC,2026-12-28,110,USD,raw\ncn,000001,2026-12-28,8,CNY,adjusted\n")
        self.assertEqual(self.api()["portfolio"]["totals"], {"USD":"220.00"})
        self.upload("positions",POSITIONS+"us,ABC,3,100,USD,技术\n")
        self.assertEqual(self.api()["portfolio"]["totals"]["USD"], "330.00")
        self.edit("undo")
        self.assertEqual(self.api()["portfolio"]["totals"]["USD"], "220.00")
        self.edit("remove",key="us:ABC")
        self.assertEqual(self.api()["portfolio"]["rows"][0]["symbol"],"000001")

    def test_reject_invalid_csv_and_future_close(self):
        for row in ["us,ABC,1,1,CNY,G", "cn,ABC,1,1,CNY,G","us,A,1,NaN,USD,G",
                    "us,A,1,0e99999999,USD,G", "us,A,1,1,USD,=formula", "us,A,1,1,USD,x\nus,A,1,1,USD,y"]:
            with self.assertRaises(ValueError):
                parse_csv(POSITIONS+row,"positions",NOW)
        for day in ("2026-12-25","2026-12-29"):
            with self.assertRaises(ValueError):
                parse_csv(PRICES+f"us,ABC,{day},30,USD,raw","prices",NOW)

    def test_compare_only_available_after_discovery_with_exact_sessions(self):
        csv=PRICES+"us,ABC,2026-12-24,100,USD,raw\nus,ABC,2026-12-28,110,USD,raw\n"
        csv+="us,VOO,2026-12-24,200,USD,raw\nus,VOO,2026-12-28,210,USD,raw\n"
        events=[dict(key="us:ABC",market="us",known="2026-12-23T23:00:00+00:00")]
        rows=compare(events,parse_csv(csv,"prices",NOW),"us:VOO",NOW)
        self.assertEqual(rows[0]["median"],5)
        self.assertEqual(rows[1]["missing"],1)
        rows=compare(events,parse_csv(csv.replace("210,USD,raw","210,USD,adjusted"),"prices",NOW),"us:VOO",NOW)
        self.assertEqual(rows[0]["count"],0)

    def test_reasons_stay_private_and_invalid_market_is_rejected(self):
        self.edit("reason", key="us:ABC", text="持续观察")
        self.assertEqual(self.api()["reasons"], {"us:ABC": "持续观察"})
        self.assertNotIn("reasons", self.api(asOf="2026-12-22"))
        with self.assertRaises(ValueError):
            self.edit("reason", key="cn:ABC", text="test")
        self.edit("reason", key="us:ABC", text="")
        self.assertEqual(self.api()["reasons"], {})

    def test_scan_requires_same_exchange_date_and_all_watched(self):
        from src.watchlist_config import config_version
        cfg = {"watchlist":{"core_tickers":["ABC","XYZ"]}}
        write_json(self.root/"config/watchlist.json", cfg)
        scan = dict(version=config_version(cfg),scanned_at="2026-12-28T17:00:00Z",
                    quotes={"ABC":{"status":"ok"},"OUTSIDE":{"status":"ok"}})
        path = self.state/"watchlist-scan-us.json"
        write_json(path,scan)
        self.before[path] = path.read_bytes()
        feed = self.api()
        self.assertEqual((feed["scans"]["us"]["total"],feed["scans"]["us"]["verified"]), (2,1))
        self.assertEqual(path.read_bytes(), self.before[path])
        write_json(path,dict(scan,scanned_at="2026-12-27T17:00:00Z"))
        self.before[path] = path.read_bytes()
        self.assertEqual(self.api()["scans"]["us"]["verified"],0)

    def test_exchange_calendar_rollover(self):
        now = datetime.fromisoformat("2027-02-12T16:00:00+08:00")
        self.assertEqual(latest_close_day("CN",now), "2027-02-04")


class ReadModelTests(unittest.TestCase):
    def test_receipt_replacement_and_archive_removal_invalidate_cache(self):
        with tempfile.TemporaryDirectory() as tmp:
            state, reports=Path(tmp)/"state",Path(tmp)/"reports"
            queue=DeliveryQueue(state,"us")
            batch="us:daily:2026-12-29"
            path=queue.path(batch)
            def read():
                return collect(state,reports,["us"],timestamp("2026-12-28T00:00:00Z"),NOW,0)["markets"]["us"]
            for status in ("failed","retry","accepted"):
                write_json(path,dict(batch=batch,market="us",created_at="2026-12-29T00:00:00Z",kind="daily",
                                     parts=[dict(channel="test",status=status)]))
                output=io.StringIO()
                with contextlib.redirect_stdout(output):
                    queue.summary()
                self.assertIn(status,output.getvalue())
                self.assertEqual(read()["channels"]["test"]["statuses"], {status:1})
                read()["channels"].clear()
                self.assertTrue(read()["channels"])
            from src.delivery import archive_path
            archive=reports/archive_path("us","2026-12-29","daily",batch)
            archive.parent.mkdir(parents=True)
            archive.write_text("test")
            self.assertEqual(read()["missing_archives"],[])
            archive.unlink()
            self.assertEqual(read()["missing_archives"],[batch])
            path.unlink()
            self.assertFalse(read()["batches"])

class DcaProvenanceTests(unittest.TestCase):
    def test_unverified_history_cannot_set_current_drawdown(self):
        from datetime import timedelta
        from src.workbench import dca_rows

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            item = dict(ticker="US1", name="demo", role="fixture", levels=[],
                        trigger_anchor="1m", market="US")
            write_json(root/"config/dca.json", dict(etfs=[item], reset_drawdown_pct=2))
            history = [[(NOW.date()-timedelta(days=i)).isoformat(), 10] for i in range(21, 0, -1)]
            write_json(root/"state/dca_prices.json", {"US1": history})
            get = lambda: next(dca_rows(root, NOW))
            row = get()
            self.assertEqual(row["day"], history[-1][0])
            self.assertFalse(row["valid"])
            self.assertNotIn("dd", row)
            meta = dict(source="Tiingo", adjustment="复权", close_type="完成日线")
            write_json(root/"state/dca_price_sources.json", {"US1": [dict(meta=meta, prices=history)]})
            self.assertTrue(get()["valid"])
            history[-1][1] = 12
            write_json(root/"state/dca_prices.json", {"US1": history})
            self.assertNotIn("level", get())
