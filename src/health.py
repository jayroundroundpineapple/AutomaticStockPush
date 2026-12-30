"""Read-only operational statistics calculated from AutoPush's durable local evidence."""
from __future__ import annotations

import argparse
from copy import deepcopy
from functools import lru_cache
from src.read_models import manifest, version
from collections import Counter, defaultdict, deque
from datetime import datetime, timedelta, timezone
import hashlib
import json
from math import floor
from pathlib import Path
from zoneinfo import ZoneInfo

from src.delivery import MARKETS, ROOT, archive_path

LABELS = {"pending": "待发送", "sending": "发送中／待核", "accepted": "渠道受理", "confirmed": "确认",
          "retry": "待重试", "failed": "失败", "unknown": "结果未知", "unconfigured": "未配置"}


def timestamp(value):
    if not isinstance(value, str) or len(value) <= 10:
        return None
    try:
        if value.endswith(" 北京时间"):
            dt = datetime.strptime(value.removesuffix(" 北京时间"), "%Y-%m-%d %H:%M:%S")
            return dt.replace(tzinfo=ZoneInfo("Asia/Shanghai")).astimezone(timezone.utc)
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return dt.astimezone(timezone.utc) if dt.tzinfo else None
    except (ValueError, OverflowError):
        return None


def distribution(values):
    if not values:
        return {"n": 0, "p50_s": None, "p95_s": None}
    samples = sorted(values)

    def quantile(q):
        pos = q * (len(samples) - 1)
        left = floor(pos)
        return round(samples[left] + (pos-left) * (samples[min(left+1, len(samples)-1)] - samples[left]), 2)

    return {"n": len(samples), "p50_s": quantile(.5), "p95_s": quantile(.95)}


def lag(values, start, end):
    if start and end and end >= start:
        values.append((end - start).total_seconds())


def audit_sample(candidates, limit):
    """Round-robin sources and markets, stable selection for a fixed set of records."""
    groups = defaultdict(list)
    for row in candidates:
        groups[(row["market"], row["type"])].append(row)
    buckets = deque(deque(sorted(items, key=lambda r: hashlib.sha256(r["id"].encode()).digest()))
                    for _, items in sorted(groups.items()))
    sample = []
    while buckets and len(sample) < limit:
        bucket = buckets.popleft()
        sample.append(bucket.popleft())
        if bucket:
            buckets.append(bucket)
    return sample


def collect_market(market, state_dir, reports_dir, start, end, sample_rows):
    channels = defaultdict(Counter)
    channel_times = defaultdict(list)
    batches_by_channel = defaultdict(set)
    kinds = Counter()
    registration = {}
    archived = {p.name for p in (reports_dir / market).glob("*/*.md")} if reports_dir else set()
    missing_archives = []
    in_window = set()
    seen_batches = set()
    problems = []
    dispatch_times = []
    for path in sorted((state_dir / "outbox" / market).glob("*.json")):
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
            batch = record["batch"]
            created = timestamp(record["created_at"])
            parts = record["parts"]
            if not isinstance(batch, str) or not created or not isinstance(parts, list) or record.get("market") != market:
                raise ValueError("批次缺少市场、登记时刻或分片")
            if batch in seen_batches:
                problems.append(f"{path.name} 重复批次")
                continue
            seen_batches.add(batch)
            # A quick alert and a later daily report may both include the same evidence revision.
            for ref in record.get("metadata", {}).get("events", []):
                registration[ref] = min(created, registration.get(ref, created))
            if not start <= created < end:
                continue
            in_window.add(batch)
            kinds[record["kind"]] += 1
            if reports_dir and archive_path(market, "", record["kind"], batch).name not in archived:
                missing_archives.append(batch)
            for part in parts:
                ch = part["channel"]
                channels[ch][part["status"]] += 1
                batches_by_channel[ch].add(batch)
                receipts = [timestamp(a.get("finished_at")) for a in part.get("attempts", [])
                            if a.get("status") in ("accepted", "confirmed")]
                valid = [dt for dt in receipts if dt and dt >= created]
                if valid:
                    lag(channel_times[ch], created, min(valid))
                    lag(dispatch_times, created, min(valid))
        except (OSError, KeyError, ValueError, TypeError, AttributeError) as exc:
            problems.append(f"{path.name} 无法完整读取（{type(exc).__name__}）")

    discovery_times, enqueue_times = [], []
    event_count = 0
    path = state_dir / f"{market}_events.json"
    if market != "dca" and path.exists():
        try:
            ledger = json.loads(path.read_text(encoding="utf-8"))
            for key, revisions in ledger.items():
                for rec in revisions:
                    first = timestamp(rec.get("first_seen"))
                    if not first or not start <= first < end:
                        continue
                    ref = f"{key}/{rec['revision']}"
                    sig = rec["signal"]
                    event_count += 1
                    lag(enqueue_times, first, registration.get(ref))
                    if sig.get("filing_time_kind", "acceptance") in {"acceptance", "publication", "disclosure"}:
                        lag(discovery_times, timestamp(sig.get("filing_at")), first)
                    sample_rows.append({"market":market, "id":ref, "type":sig["source"], "url":sig.get("sec_url") or None})
        except (OSError, KeyError, ValueError, TypeError, AttributeError) as exc:
            problems.append(f"{path.name} 无法完整读取（{type(exc).__name__}）")
    return {"batches":len(in_window), "by_kind":dict(kinds), "events":event_count if market != "dca" else None,
            "channels":{ch:{"batches":len(batches_by_channel[ch]), "parts":sum(counts.values()),
                            "statuses":dict(counts), "registered_to_accepted":distribution(channel_times[ch])}
                        for ch, counts in sorted(channels.items())},
            "disclosed_to_discovered":distribution(discovery_times), "discovered_to_registered":distribution(enqueue_times),
            "registered_to_accepted":distribution(dispatch_times), "missing_archives":missing_archives if reports_dir else None,
            "read_errors":problems}


def collect(state_dir, reports_dir, markets, start, end, limit=30):
    state = Path(state_dir).resolve()
    reports = Path(reports_dir).resolve() if reports_dir else None
    markets = tuple(markets)
    signature = tuple((version(state / f"{m}_events.json"), manifest(state / "outbox" / m),
                       manifest(reports / m, "") if reports else ()) for m in markets)
    return deepcopy(_collect(state, reports, markets, start, end, limit, signature))


@lru_cache(maxsize=4)
def _collect(state_dir, reports_dir, markets, start, end, limit, signature):
    samples = []
    by_market = {m:collect_market(m, Path(state_dir), Path(reports_dir) if reports_dir else None,
                                  start, end, samples) for m in markets}
    return {"window":{"start":start.isoformat(), "end_exclusive":end.isoformat()},
            "markets":by_market, "audit_sample":audit_sample(samples, limit)}


def show(report):
    print(f"统计窗口 {report['window']['start']} 至 {report['window']['end_exclusive']}（截止时刻不含）")
    for market, item in report["markets"].items():
        print(f"\n{market.upper()} · 去重批次 {item['batches']} · 事件修订 {item['events'] if item['events'] is not None else '无事件账本'}")
        if not item["channels"]:
            print("渠道分片无样本")
        for ch, info in item["channels"].items():
            counted = " / ".join(f"{LABELS.get(s,s)} {n}" for s,n in sorted(info["statuses"].items()))
            timing = info["registered_to_accepted"]
            delivery = (f"受理 P50 {timing['p50_s']:g} 秒 / P95 {timing['p95_s']:g} 秒（{timing['n']} 片）"
                        if timing["n"] else "受理时延无样本")
            print(f"  {ch}　{info['batches']} 批，{info['parts']} 片　{counted}　{delivery}")
        for key, label in (("disclosed_to_discovered","公开展示或 SEC 受理 → 发现（事件）"),
                           ("discovered_to_registered","发现 → 首次登记（事件）"),
                           ("registered_to_accepted","登记 → 首次渠道受理（分片）")):
            stats = item[key]
            desc = f"P50 {stats['p50_s']:g} 秒 / P95 {stats['p95_s']:g} 秒，{stats['n']} 个样本" if stats["n"] else "无样本"
            print(f"  {label}　{desc}")
        if item["missing_archives"]:
            print("  缺少本地归档　" + "、".join(item["missing_archives"]))
        for problem in item["read_errors"]:
            print("  读取异常　" + problem)
    print("\n人工抽检清单")
    for row in report["audit_sample"]:
        print(f"  {row['market']} {row['id']} {row['type']} {row['url'] or '没有来源链接'}")
    if not report["audit_sample"]:
        print("  无样本")


def main(argv=None):
    p = argparse.ArgumentParser(description="统计本地 AutoPush 批次、投递与事件延迟")
    p.add_argument("--state-dir", type=Path, default=ROOT / "state")
    p.add_argument("--reports-dir", type=Path, help="同时检查已登记批次的本地归档")
    p.add_argument("--market", choices=MARKETS, action="append", help="可重复，默认全部")
    p.add_argument("--days", type=int, default=7)
    p.add_argument("--until", help="窗口截止时刻，ISO 8601 带时区，默认当前时刻")
    p.add_argument("--sample", type=int, default=30)
    p.add_argument("--json", action="store_true")
    args = p.parse_args(argv)
    end = timestamp(args.until) if args.until else datetime.now(timezone.utc)
    if not end or not 1 <= args.days <= 3650 or not 0 <= args.sample <= 1000:
        p.error("截止时刻须包含时区；时间窗为 1–3650 天，抽检数量为 0–1000")
    report = collect(args.state_dir, args.reports_dir, list(dict.fromkeys(args.market or MARKETS)),
                     end-timedelta(days=args.days), end, args.sample)
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        show(report)
    return int(any(item["read_errors"] for item in report["markets"].values()))


if __name__ == "__main__":
    raise SystemExit(main())
