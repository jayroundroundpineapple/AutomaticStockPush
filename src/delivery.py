"""Durable report fragments. Credentials are resolved at delivery time and never serialized."""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from functools import lru_cache
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile
import uuid
from typing import Any
from urllib.parse import quote

from src.read_models import receipts
from src.notifier import card_blocks, configured_targets, fragments, query_pushplus_receipt, send_fragment

ROOT = Path(__file__).resolve().parents[1]
MARKETS = ("us", "cn", "dca")
ACCEPTED = {"accepted", "confirmed"}


def now_utc() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def fingerprint(*values: Any) -> str:
    raw = json.dumps(values, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode()).hexdigest()[:24]


def read_json(path, default):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default


def atomic_write(path, text):
    dest = Path(path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=dest.parent, delete=False) as stream:
        tmp = Path(stream.name)
        try:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise
    try:
        os.replace(tmp, dest)
    finally:
        tmp.unlink(missing_ok=True)


def save_json(path, obj):
    atomic_write(path, json.dumps(obj, ensure_ascii=False, sort_keys=True, indent=2) + "\n")


@contextmanager
def exclusive(name):
    # Unix runners and the local Mac share the same advisory-lock semantics.
    path = Path(tempfile.gettempdir()) / ("autopush-" + fingerprint(str(Path(name).resolve())) + ".lock")
    with path.open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def archive_path(market, day, kind, batch):
    return Path(market) / day / f"{kind}-{fingerprint(batch)}.md"


def archive_report(reports_dir, market, day, kind, batch, md):
    path = Path(reports_dir) / archive_path(market, day, kind, batch)
    if not path.exists():
        atomic_write(path, md.rstrip() + "\n")
    if market == "dca" or kind == "daily":
        latest = {"us": "latest.md", "cn": "cn_latest.md", "dca": "dca_latest.md"}[market]
        atomic_write(Path(reports_dir) / latest, path.read_text(encoding="utf-8"))
    return path


def notification_body(body, market, day, kind, batch):
    base = os.getenv("AUTOPUSH_REPORT_BASE_URL", "").strip().rstrip("/")
    if os.getenv("AUTOPUSH_FORMAT") == "full" or kind not in {"daily", "weekly"} or not base.startswith("https://"):
        return body
    link = f"[完整报告与逐笔时间]({base}/{quote(str(archive_path(market, day, kind, batch)))})"
    if market == "cn" and kind == "daily":
        # The A-share renderer has already chosen the cards for the mobile edition.
        front, separator, _ = body.partition("\n## 逐项证据\n")
        if separator and front.strip():
            return f"{front.rstrip()}\n\n{link}"
    blocks = list(card_blocks(body))
    excerpt = []
    size = 0
    for block in blocks:
        size += len(block.encode())
        if size > 1800:
            break
        excerpt.append(block)
    if len(excerpt) == len(blocks):
        return body
    summary = "".join(excerpt).rstrip()
    return f"{summary}\n\n{link}"


def add_delivery_arguments(parser):
    parser.add_argument("--prepare-only", action="store_true", help="只归档和登记待发，稍后单独投递")


def preview_only(args):
    return bool(args.dry_run or args.no_save_state or getattr(args, "ignore_seen", False))


@lru_cache(maxsize=512)
def _status_text(parts):
    return " ".join(f"{ch}/{s}={n}" for (ch, s), n in Counter(parts).items())


class DeliveryQueue:
    def __init__(self, state_dir, market, local_config=None):
        if market not in MARKETS:
            raise ValueError("unknown market")
        self.dir = Path(state_dir) / "outbox" / market
        self.market = market
        self.local = local_config

    def path(self, batch):
        return self.dir / (fingerprint(batch) + ".json")

    def enqueue(self, batch_id, title, md, kind, metadata=None):
        path = self.path(batch_id)
        with exclusive(self.dir):
            if path.exists():
                return read_json(path, {})
            targets = configured_targets(kind, self.local)
            setting = os.getenv(f"AUTOPUSH_{self.market.upper()}_CHANNELS", "").strip()
            if setting:
                targets = configured_targets("intraday", self.local)
            channels = list(dict.fromkeys(c.strip() for c in setting.split(",") if c.strip())) if setting else (["pushplus"] if self.market == "dca" else list(targets))
            if not channels:
                channels = ["pushplus"]
            parts = []
            for channel in channels:
                for index, (heading, body) in enumerate(fragments(channel, title, md), 1):
                    parts.append({"channel": channel, "part": index, "title": heading, "body": body,
                                  "status": "pending" if channel in targets else "unconfigured", "attempts": []})
            record = {"batch": batch_id, "market": self.market, "kind": kind, "created_at": now_utc(), "parts": parts,
                      "metadata": metadata or {}}
            save_json(path, record)
            return record

    def accepted(self, batch):
        record = read_json(self.path(batch), {})
        channels = defaultdict(list)
        for part in record.get("parts", []):
            channels[part["channel"]].append(part["status"] in ACCEPTED)
        return any(all(statuses) for statuses in channels.values())

    def drain(self, checkpoint=None, batch=None, channel=None, retry_failed=False):
        """Checkpoint sending *before* the POST. A crash leaves an ambiguous part for review."""
        result = Counter()
        problems = 0
        with exclusive(self.dir):
            files = [self.path(batch)] if batch else sorted(self.dir.glob("*.json"))
            if batch and not files[0].exists():
                raise ValueError("批次不存在")
            targets = None
            for path in files:
                record = read_json(path, {})
                if batch and channel and not any(p["channel"] == channel for p in record["parts"]):
                    raise ValueError("该批次没有登记此渠道")
                for part in record["parts"]:
                    name, status = part["channel"], part["status"]
                    if channel and name != channel:
                        continue
                    if status == "sending":
                        status = part["status"] = "unknown"
                        if part["attempts"]:
                            part["attempts"][-1].update(status=status, code="interrupted-before-receipt")
                        else:
                            part["attempts"].append({"id": uuid.uuid4().hex, "status": status,
                                                     "code": "interrupted-before-receipt", "finished_at": now_utc()})
                        save_json(path, record)
                        problems += 1
                    if name == "pushplus" and status == "accepted" and os.getenv("PUSHPLUS_ACCESS_KEY"):
                        attempt = part["attempts"][-1]
                        checked = part.get("receipt_checked", "")
                        recent = now_utc()
                        due = not checked or datetime.fromisoformat(recent) - datetime.fromisoformat(checked) >= timedelta(hours=1)
                        age = datetime.fromisoformat(recent) - datetime.fromisoformat(attempt["finished_at"])
                        if attempt.get("reference") and due and age < timedelta(days=3):
                            status = query_pushplus_receipt(attempt["reference"], os.environ["PUSHPLUS_ACCESS_KEY"])
                            part.update(status=status, receipt_checked=recent)
                            save_json(path, record)
                            if checkpoint and status != "accepted":
                                checkpoint(self.market)
                    if status in ACCEPTED:
                        result[status] += 1
                        continue
                    if status in {"unknown", "failed", "expired"} and not retry_failed:
                        result[status] += 1
                        continue
                    if part.get("next_attempt", "") > now_utc() and not retry_failed:
                        result["retry"] += 1
                        continue
                    if targets is None:
                        targets = configured_targets("intraday", self.local)
                    if name not in targets:
                        if status != "unconfigured":
                            part["status"] = "unconfigured"
                            save_json(path, record)
                        result["unconfigured"] += 1
                        continue
                    part["status"] = "sending"
                    attempt = {"id": uuid.uuid4().hex, "started_at": now_utc(), "status": "sending"}
                    part["attempts"].append(attempt)
                    save_json(path, record)
                    if checkpoint:
                        checkpoint(self.market)
                    try:
                        receipt = send_fragment(targets[name], part["title"], part["body"], self.market)
                    except Exception as exc:  # noqa: BLE001 - never let one channel abort the queue
                        from src.notifier import Receipt
                        receipt = Receipt("unknown", type(exc).__name__)
                    status = receipt.status
                    if status == "retry" and len(part["attempts"]) >= 5:
                        status = "failed"
                    attempt.update(status=status, code=receipt.code, reference=receipt.reference, finished_at=now_utc())
                    part["status"] = status
                    if status == "retry":
                        delay = timedelta(minutes=min(60, 2 ** len(part["attempts"])))
                        part["next_attempt"] = (datetime.now(timezone.utc) + delay).isoformat(timespec="seconds")
                    else:
                        part.pop("next_attempt", None)
                    save_json(path, record)
                    if checkpoint:
                        checkpoint(self.market)
                    result[status] += 1
                    if status not in ACCEPTED:
                        problems += 1
        print(f"[delivery:{self.market}] {dict(result)}")
        # 只把本轮真正需要人工处理的失败标红；历史 failed/unknown 和未配置渠道不再让每轮运行永久失败。
        return int(problems > 0)

    def resolve(self, batch, channel, part_number, outcome):
        if outcome not in {"confirmed", "failed"}:
            raise ValueError("人工核对结果应为 confirmed 或 failed")
        with exclusive(self.dir):
            path = self.path(batch)
            record = read_json(path, {})
            part = next((p for p in record.get("parts", []) if
                         p["channel"] == channel and p["part"] == part_number), None)
            if not part or part["status"] not in {"unknown", "accepted", "sending"}:
                raise ValueError("仅能核对本批次中已提交、回执待确认的指定分片")
            part.update(status=outcome, verified_at=now_utc(), verified_by="operator")
            save_json(path, record)

    def summary(self):
        for batch, parts in receipts(self.dir):
            print(batch, _status_text(parts))


def main(argv=None):
    parser = argparse.ArgumentParser(description="查询或按市场补送 AutoPush 已登记的消息")
    parser.add_argument("market", choices=MARKETS)
    parser.add_argument("--send", action="store_true", help="投递有资格发送的分片")
    parser.add_argument("--git-checkpoint", action="store_true")
    parser.add_argument("--resolve", choices=["confirmed", "failed"], help="按人工核查结果更新回执")
    parser.add_argument("--part", type=int)
    parser.add_argument("--batch")
    parser.add_argument("--channel")
    parser.add_argument("--retry-failed", action="store_true", help="重试指定批次及渠道的失败或未知分片，未知回执有重复风险")
    args = parser.parse_args(argv)
    if args.retry_failed and not (args.send and args.batch and args.channel):
        parser.error("重试需指定 --send --batch --channel")
    queue = DeliveryQueue(ROOT / "state", args.market, ROOT / "config.local.json")
    if args.resolve:
        if args.send or not (args.batch and args.channel and args.part):
            parser.error("人工核对需指定 --batch --channel --part，并独立于 --send 执行")
        queue.resolve(args.batch, args.channel, args.part, args.resolve)
        return 0
    if not args.send:
        queue.summary()
        return 0

    def checkpoint(market):
        subprocess.run(["bash", str(ROOT / "scripts/checkpoint.sh"), market], cwd=ROOT, check=True)

    outcome = queue.drain(checkpoint if args.git_checkpoint else None, args.batch, args.channel, args.retry_failed)
    if args.git_checkpoint:
        checkpoint(args.market)
    return outcome


if __name__ == "__main__":
    raise SystemExit(main())
