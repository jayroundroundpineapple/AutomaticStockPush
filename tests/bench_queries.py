"""Offline query microbenchmarks. Historical 100/1000 sparse-match fields stay at the top level.

Use --profiles all --history-scales 1,10,100 for the extended workload. Use the
same script, Python version, worker flags and initial state for both revisions.
"""
import argparse
from collections import Counter
import contextlib
import hashlib
import io
import json
import math
from pathlib import Path
import platform
import resource
import shutil
import statistics
import sys
import tempfile
import time
import tracemalloc
from types import SimpleNamespace

def offline(event, args):
    if event in {"socket.connect", "socket.getaddrinfo", "socket.sendto"}:
        raise PermissionError("benchmark forbids network")
    if event == "open" and isinstance(args[0], str):
        name = Path(args[0]).name
        if name == ".env" or name.startswith(".env.") or name == "config.local.json":
            raise PermissionError("benchmark forbids secret files")


if __name__ == "__main__":
    sys.dont_write_bytecode = True
    sys.addaudithook(offline)
sys.path.insert(0, str(Path.cwd()))
from src.delivery import DeliveryQueue, archive_path
from src.health import collect, timestamp
from src.saas import dispatcher

MARKETS = ("cn", "us", "dca")
START, END = map(timestamp, ["2026-11-30T00:00:00+08:00", "2026-12-30T00:00:00+08:00"])


def percentile(values, q):
    ordered = sorted(values)
    return ordered[math.ceil(len(values) * q) - 1] if ordered else None


def measure(fn, n=40, warmup=5, memory=True):
    """Isolate the first access and memory probe from the timed warm samples."""
    cold_start = time.perf_counter_ns()
    expected = None
    have_reference = False
    cold_error = None
    warmup_errors = Counter()
    try:
        expected = fn()
        have_reference = True
    except Exception as exc:
        cold_error = f"{type(exc).__name__}: {exc}"
    cold_ms = (time.perf_counter_ns() - cold_start) / 1e6
    for _ in range(warmup):
        try:
            value = fn()
            if have_reference and value != expected:
                raise ValueError("non-deterministic warmup result")
            expected, have_reference = value, True
        except Exception as exc:
            warmup_errors[f"{type(exc).__name__}: {exc}"] += 1
    times, cpu, errors = [], [], Counter()
    for _ in range(n):
        start = time.perf_counter_ns()
        cpu_start = time.process_time_ns()
        try:
            result = fn()
            duration = (time.perf_counter_ns() - start) / 1e6
            used = (time.process_time_ns() - cpu_start) / 1e6
            if have_reference and result != expected:
                raise ValueError("non-deterministic query result")
            expected, have_reference = result, True
            times.append(duration)
            cpu.append(used)
        except Exception as exc:
            errors[type(exc).__name__ + ": " + str(exc)] += 1
    peak = None
    memory_error = None
    if memory:
        tracemalloc.start()
        try:
            if fn() != expected and have_reference:
                raise ValueError("memory probe changed query result")
            peak = tracemalloc.get_traced_memory()[1]
        except Exception as exc:
            memory_error = f"{type(exc).__name__}: {exc}"
        finally:
            tracemalloc.stop()
    return dict(result=expected, p50=statistics.median(times) if times else None,
                p95=percentile(times, .95), p99=percentile(times, .99),
                ms=[round(v, 5) for v in times], cold_ms=cold_ms, cpu_p50_ms=percentile(cpu, .5),
                cpu_p95_ms=percentile(cpu, .95), cpu_p99_ms=percentile(cpu, .99),
                peak_python_alloc_bytes=peak, successes=len(times), failures=sum(errors.values()),
                errors=dict(errors), failure_rate=sum(errors.values())/n, measured_rounds=n,
                warmup=warmup, cold_error=cold_error, warmup_errors=dict(warmup_errors), memory_error=memory_error)


def prepared_queries(root):
    def health():
        result = collect(str(root/"state"), str(root/"reports"), MARKETS, START, END, 0)
        return sum(m["batches"] for m in result["markets"].values())

    def summary():
        with contextlib.redirect_stdout(io.StringIO()) as output:
            for market in MARKETS:
                DeliveryQueue(str(root/"state"), market).summary()
        return len(output.getvalue().splitlines())
    return health, summary


def snapshot(origin, destination):
    """Copy only the monitored journals. Health needs archive names, not document content."""
    counts = {}
    for market in MARKETS:
        outbox = Path("state", "outbox", market)
        (destination/outbox).mkdir(parents=True)
        files = sorted((origin/outbox).glob("*.json"))
        for path in files:
            shutil.copyfile(path, destination/outbox/path.name)
        counts[market] = len(files)
        events = Path("state", f"{market}_events.json")
        if (origin/events).is_file():
            shutil.copyfile(origin/events, destination/events)
        for path in (origin/"reports"/market).glob("*/*.md"):
            to = destination/path.relative_to(origin)
            to.parent.mkdir(parents=True, exist_ok=True)
            to.touch()
    return counts


def workload(size, profile):
    unique = size if profile != "duplicates" else max(1, size//10)
    events = []
    for i in range(size):
        identity = i % unique
        ticker = f"S{i%3}" if profile == "dense" else f"S{identity}"
        events.append(SimpleNamespace(source="PRICE_ANOMALY", source_id=f"p{identity}", ticker=ticker))
    users = []
    for i in range(size):
        symbols = [(j if profile=="dense" else (i+j)%unique) for j in range(10)]
        users.append(SimpleNamespace(watchlists=[dict(symbol=f"S{s}", market="us", urgent=int(j<3))
                                                 for j,s in enumerate(symbols)]))

    def build():
        return dispatcher.SignalIndex("us", events) if hasattr(dispatcher, "SignalIndex") else events

    def match():
        indexed = build()
        return sum(len(dispatcher._match_user_signals(u,"us",indexed,True)) for u in users)

    # Compare a complete, ordered per-recipient mapping against an independent oracle.
    indexed = build()
    ordered_ids = hashlib.sha256()
    total_hits = []
    for user in users:
        watched = {w["symbol"] for w in user.watchlists if w["urgent"]}
        expect = list(dict.fromkeys(e.source_id for e in events if e.ticker in watched))
        observed = [e.source_id for e in dispatcher._match_user_signals(user, "us", indexed, True)]
        if observed != expect:
            raise ValueError(f"{profile} ordered match mismatch for {size} users")
        ordered_ids.update(json.dumps(observed, separators=(",",":")).encode()+b"\n")
        total_hits.append(len(observed))
    shape = {"profile":profile, "subscribers":size, "input_signals":size,
             "unique_signals":unique, "unique_symbols":len({e.ticker for e in events}),
             "hits_per_user_min":min(total_hits), "hits_per_user_max":max(total_hits),
             "hit_fraction":sum(total_hits)/(size*size), "ordered_matches_sha256":ordered_ids.hexdigest()}
    return match, shape


def synthetic_batch(root, market, ordinal):
    kind = "daily" if ordinal % 2 else "intraday"
    day = "2026-12-03"
    batch = f"fixture:{market}:{ordinal}"
    outbox = root/"state"/"outbox"/market
    outbox.mkdir(parents=True,exist_ok=True)
    receipt = {"batch":batch, "market":market, "kind":kind, "created_at":day+"T10:00:00+08:00",
               "metadata":{"events":[]}, "parts":[{"channel":"feishu","status":"accepted","attempts":[
                   {"status":"accepted","finished_at":day+"T10:00:01+08:00"}]}]}
    (outbox/f"{ordinal}.json").write_text(json.dumps(receipt),encoding="utf-8")
    archive = root/"reports"/archive_path(market,day,kind,batch)
    archive.parent.mkdir(parents=True,exist_ok=True)
    archive.touch()


def history_case(root, counts, scale, rounds, warmup, memory):
    start = time.perf_counter_ns()
    for market,n in counts.items():
        for i in range(n*scale):
            synthetic_batch(root,market,i)
    create_ms = (time.perf_counter_ns()-start)/1e6
    health, summary = prepared_queries(root)
    h = measure(health,rounds,warmup,memory)
    s = measure(summary,rounds,warmup,memory)
    n = sum(counts.values())*scale
    if h["result"]!=n or s["result"]!=n:
        raise ValueError(f"synthetic {scale}x expected {n} registered batches and queue lines")
    start = time.perf_counter_ns()
    synthetic_batch(root,"cn",counts["cn"]*scale)
    write_ms = (time.perf_counter_ns()-start)/1e6
    rebuild = {}
    for name, fn in (("health",health),("summary",summary)):
        start = time.perf_counter_ns()
        value = fn()
        rebuild[name] = {"ms":(time.perf_counter_ns()-start)/1e6, "result":value}
        if value != n+1:
            raise ValueError(f"stale {name} after fixture append")
    return {"synthetic_batches":n, "scale":scale, "fixture_build_ms":create_ms,
            "one_batch_write_ms":write_ms, "first_read_after_append":rebuild, "health":h, "summary":s}


def parse_list(raw, cast):
    return list(dict.fromkeys(cast(v) for v in raw.split(",") if v))


def run(args=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--large",action="store_true")
    parser.add_argument("--sizes",help="override the default subscriber/signal sizes")
    parser.add_argument("--rounds",type=int,help="override 40 warm samples (10 above size 1000)")
    parser.add_argument("--warmup",type=int,default=5)
    parser.add_argument("--profiles",default="sparse",help="sparse,dense,duplicates or all")
    parser.add_argument("--history-scales",default="",help="synthetic receipt-count multipliers, e.g. 1,10,100")
    parser.add_argument("--no-memory",action="store_true",help="omit separately traced allocation probes")
    opts = parser.parse_args(args)
    sizes = parse_list(opts.sizes,int) if opts.sizes else [100,1000]+([5000] if opts.large else [])
    profiles = parse_list(opts.profiles,str)
    profiles = ["sparse","dense","duplicates"] if "all" in profiles else list(dict.fromkeys(["sparse",*profiles]))
    scales = parse_list(opts.history_scales,int)
    if (opts.rounds is not None and opts.rounds<1) or opts.warmup<0 or min([*sizes,*scales],default=1)<1:
        parser.error("sizes, rounds and scales must be positive and warmup must be non-negative")
    if set(profiles)-{"sparse","dense","duplicates"}:
        parser.error("unknown matching profile")
    memory = not opts.no_memory
    with tempfile.TemporaryDirectory() as tmp:
        root=Path(tmp)
        counts=snapshot(Path.cwd(),root)
        health,summary=prepared_queries(root)
        result={"health":measure(health,opts.rounds or 40,opts.warmup,memory),
                "summary":measure(summary,opts.rounds or 40,opts.warmup,memory)}
        for size in sizes:
            samples = {}
            for profile in profiles:
                fn,shape=workload(size,profile)
                value=measure(fn,opts.rounds or (10 if size>1000 else 40),opts.warmup,memory)
                value["workload"]=shape
                samples[profile]=value
            result[str(size)]=samples.pop("sparse")
            result[str(size)]["additional_profiles"]=samples
        result["health"]["synthetic_history_scales"]={
            str(scale):history_case(root/"scaled"/str(scale),counts,scale,opts.rounds or 40,opts.warmup,memory)
            for scale in scales}
        # Keep the historical top-level keys usable by consumers that iterate over query results.
        result["health"]["environment"]={
            "python":platform.python_version(),"platform":platform.platform(),"snapshot_batches":counts,
            "process_peak_rss_bytes":resource.getrusage(resource.RUSAGE_SELF).ru_maxrss*(1 if sys.platform=="darwin" else 1024),
            "notes":"Times are milliseconds. cold_ms is the first read of this fixture in the same interpreter; disk cache is OS-controlled. Warm timings exclude a separate Python allocation probe. Synthetic scaled histories have one accepted fragment per batch and no event ledger history. No simulated or real network calls or models are used."}
        return result


if __name__=="__main__":
    print(json.dumps(run()))
