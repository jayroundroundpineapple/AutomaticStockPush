"""Offline rollback rehearsal on the versioned 33eca36 evidence, archives and personal-mode outbox.

Run from the candidate checkout with python3 -B tests/verify_snapshot.py.
The imported and restored trees, advisory lock and candidate writes are temporary.
"""
import hashlib
import io
import json
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
from types import SimpleNamespace

sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
BASE = "33eca36"
SCOPES = ("state", "reports", "config")


def require(condition, check):
    if not condition:
        raise ValueError(check)


def git(*args):
    return subprocess.check_output(["git", "-C", str(ROOT), *args], stderr=subprocess.DEVNULL)


def snapshot():
    tree = git("ls-tree", "-rz", BASE, "--", *SCOPES)
    expected = {}
    for line in tree.split(b"\0"):
        if line:
            fields, name = line.split(b"\t", 1)
            mode, kind, oid = fields.decode().split()
            path = Path(name.decode())
            require(kind == "blob" and mode == "100644" and path.parts[0] in SCOPES and not
                    any(x.startswith(".") or x == "config.local.json" for x in path.parts)
                    and path.suffix in {".md", ".json"}, "unexpected snapshot entry")
            expected[path] = oid
    result = {}
    stream = git("archive", "--format=tar", BASE, *SCOPES)
    with tarfile.open(fileobj=io.BytesIO(stream)) as archive:
        for member in archive.getmembers():
            if member.isdir():
                continue
            name = Path(member.name)
            require(name in expected and member.isfile() and name not in result, "archive membership mismatch")
            content = archive.extractfile(member).read()
            oid = expected[name]
            h = hashlib.new("sha1" if len(oid) == 40 else "sha256")
            h.update(f"blob {len(content)}\0".encode())
            h.update(content)
            require(h.hexdigest() == oid, "archive differs from tracked git blob")
            require((ROOT / name).read_bytes() == content, "candidate data differs from the pinned snapshot")
            result[name] = content
    require(result.keys() == expected.keys(), "missing snapshot files")
    return result


def install(tree, root):
    for relative, content in tree.items():
        dest = root / relative
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(content)


def verify_tree(tree, root):
    present = {p.relative_to(root) for p in root.rglob("*") if p.is_file()}
    require(present == tree.keys(), "restore left missing or extra files")
    require(all((root / p).read_bytes() == data for p, data in tree.items()), "restored bytes differ")


def check_readers(root, tree):
    from src.delivery import ACCEPTED, DeliveryQueue
    from src.read_models import document, version
    from src.workbench import dca_rows, delivery_view, ledger

    outbox, errors = delivery_view(root / "state")
    require(not errors, "outbox projection could not parse a batch")
    expected_batches = set()
    fragments = set()
    result = {}
    for market in ("cn", "us", "dca"):
        counts = Counter()
        statuses = Counter()
        queue = DeliveryQueue(root / "state", market)
        for rel, raw in tree.items():
            if rel.parts[:3] != ("state", "outbox", market):
                continue
            original = json.loads(raw)
            record = document(root / rel)
            require(record == original, "batch body or receipts changed")
            batch = original["batch"]
            require(batch not in expected_batches and queue.path(batch) == root / rel, "batch identity collision")
            expected_batches.add(batch)
            require(outbox[batch] == [{"channel": p["channel"], "status": p["status"]} for p in original["parts"]],
                    "outbox projection changed fragment statuses")
            by_channel = {}
            for part in original["parts"]:
                identity = (market, batch, part["channel"], part["part"])
                require(identity not in fragments, "duplicate fragment identity")
                fragments.add(identity)
                statuses[part["status"]] += 1
                by_channel.setdefault(part["channel"], []).append(part["status"] in ACCEPTED)
            require(queue.accepted(batch) == any(all(parts) for parts in by_channel.values()), "receipt classification differs")
            archive = list((root / "reports" / market).glob(f"*/{record['kind']}-{rel.stem}.md"))
            require(len(archive) == 1, "missing or ambiguous report archive")
            require(archive[0].read_bytes() == (original["metadata"]["report"].rstrip() + "\n").encode("utf-8"), "report differs from stored batch")
            counts["batches"] += 1
        require(counts["batches"] == len(list((root / "reports" / market).glob("*/*.md"))), "unlinked archive")
        if market in ("cn", "us"):
            rel = Path(f"state/{market}_events.json")
            histories = json.loads(tree[rel])
            rows, invalid = ledger(root / rel, version(root / rel), market)
            projected = {row["id"]: row for row in rows}
            require(not invalid and len(projected) == len(rows), "unreadable or duplicate revision identity")
            n = 0
            for key, history in histories.items():
                seen = set()
                for i, rev in enumerate(history):
                    require(rev["revision"] not in seen, "duplicate stored revision")
                    seen.add(rev["revision"])
                    row = projected.get(f"{market}/{key}/{rev['revision']}/{i}")
                    require(row and row["source"] == rev["signal"]["source"] and row["summary"] == rev["signal"]["summary"]
                            and row["fast"] == rev.get("fast") and row["daily"] == rev.get("daily"), "event projection mismatch")
                    n += 1
            require(n == len(rows), "event count differs")
            counts.update(events=len(histories), revisions=n)
        else:
            expected = {row["ticker"] for row in json.loads(tree[Path("config/dca.json")])["etfs"]}
            metrics = list(dca_rows(root, datetime(2026, 12, 25, tzinfo=timezone.utc)))
            require(len(metrics) == len(expected) and {m["key"] for m in metrics} == expected, "DCA target mismatch")
            prices = json.loads(tree[Path("state/dca_prices.json")])
            require(all(m["day"] == prices[m["key"]][-1][0] for m in metrics), "DCA close date mismatch")
            counts.update(targets=len(expected), bars=sum(len(prices[k]) for k in expected))
        result[market] = {**counts, "fragments": dict(sorted(statuses.items()))}
    require(expected_batches == outbox.keys(), "missing batch in combined projection")
    for rel, raw in tree.items():
        if rel.suffix == ".json":
            require(document(root / rel) == json.loads(raw), "stored JSON changed in the new reader")
    return result


def simulate_cutover(root):
    from src.analyzer import SmartSignal
    from src.delivery import DeliveryQueue, archive_report, read_json, save_json
    from src.report_pipeline import collect_records
    from src.workbench import delivery_view, ledger
    from src.read_models import version

    day = "2099-12-31"
    path = root / "state/cn_events.json"
    events = read_json(path, {})
    old_count = len(events)
    fixture = SmartSignal("WATCHLIST_INFO", "ROLLBACK_FIXTURE", "SYNTH", "Fixture", "Fixture", "fixture", "test",
                          event_date=day, source_id="rollback-rehearsal")
    collect_records(SimpleNamespace(market_news=[fixture]), events, day)
    save_json(path, events)
    require(len(events) == old_count + 1 and any(r["source"] == fixture.source for r in ledger(path, version(path), "cn")[0]),
            "new event not visible after cutover")

    queue = DeliveryQueue(root / "state", "cn")
    for batch_file in sorted(queue.dir.glob("*.json")):
        record = read_json(batch_file, {})
        part = next((p for p in record["parts"] if p["status"] == "unknown"), None)
        if part:
            queue.resolve(record["batch"], part["channel"], part["part"], "confirmed")
            after = read_json(batch_file, {})["parts"]
            require(sum(p["status"] == "confirmed" for p in after) ==
                    sum(p["status"] == "confirmed" for p in record["parts"]) + 1, "temporary receipt update failed")
            require({"status": "confirmed", "channel": part["channel"]} in delivery_view(root / "state")[0][record["batch"]],
                    "new receipt not visible after cutover")
            break
    else:
        raise ValueError("ambiguous historical fragment required for rehearsal")

    archive_report(root / "reports", "cn", day, "daily", "snapshot-fixture", "temporary report")
    require((root / "reports/cn_latest.md").read_text() == "temporary report\n", "candidate archive not visible")


def run():
    start = time.perf_counter()
    tree = snapshot()
    with tempfile.TemporaryDirectory(prefix="autopush-rollback-") as folder:
        scratch = Path(folder)
        backup, active = scratch / "backup", scratch / "candidate"
        install(tree, backup)
        shutil.copytree(backup, active)
        verify_tree(tree, active)
        before = check_readers(active, tree)
        # Keep the existing delivery queue's advisory lock inside the temporary rehearsal.
        previous_tempdir = tempfile.tempdir
        tempfile.tempdir = folder
        try:
            simulate_cutover(active)
        finally:
            tempfile.tempdir = previous_tempdir
        cutover_elapsed = time.perf_counter() - start
        rollback_start = time.perf_counter()
        active.rename(scratch / "rolled-aside")
        shutil.copytree(backup, active)
        verify_tree(tree, active)
        require(check_readers(active, tree) == before, "reader results changed after rollback")
        rollback_elapsed = time.perf_counter() - rollback_start
    require(all((ROOT / p).read_bytes() == data for p, data in tree.items()), "checkout data changed during rehearsal")
    return {"revision": BASE, "files": len(tree), "bytes": sum(map(len, tree.values())),
            "files_by_scope": dict(Counter(p.parts[0] for p in tree)), "markets": before,
            "prepare_verify_simulate_seconds": round(cutover_elapsed, 3), "restore_verify_seconds": round(rollback_elapsed, 3),
            "elapsed_seconds": round(time.perf_counter() - start, 3), "verified": True}


if __name__ == "__main__":
    def no_network(event, args):
        if event in ("socket.connect", "socket.getaddrinfo", "socket.sendto"):
            raise RuntimeError("network disabled in rehearsal")
    sys.addaudithook(no_network)
    try:
        print(json.dumps(run(), sort_keys=True))
    except Exception as exc:
        # Source data, filenames and exception payloads must never be exposed.
        print(json.dumps({"verified": False, "error": type(exc).__name__}), file=sys.stderr)
        raise SystemExit(1)
