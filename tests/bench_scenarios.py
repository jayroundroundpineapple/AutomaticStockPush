"""Paired offline acceptance benchmark. Run python tests/bench_scenarios.py > /tmp/bench.json."""
import argparse
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from datetime import date, datetime, timedelta, timezone
import hashlib
import io
import json
import math
import os
from pathlib import Path
import platform
import shutil
import selectors
import resource
import tracemalloc
import subprocess
import sys
import tarfile
import tempfile
from time import perf_counter_ns, process_time_ns
from unittest.mock import patch

BASE = "33eca36"
SCENARIOS = ("cn", "us", "dca", "saas", "13f")
FIXTURES = ("test_pipeline", "test_saas_pipeline", "test_dca", "test_sec13f")
DAY = "2026-12-03"
NOW = datetime(2026, 12, 3, 9, tzinfo=timezone.utc)


class FixedDate(datetime):
    @classmethod
    def now(cls, tz=None):
        return NOW.astimezone(tz) if tz else NOW.replace(tzinfo=None)


class NoticeSource:
    def fetch_major_notices(self, **kwargs):
        return [{"id": "bench-cn", "code": "688981", "name": "示例企业",
                 "title": "关于收到立案调查告知书的公告", "notice_date": DAY,
                 "url": "https://example.invalid/cn/bench"}]

    def fetch_holder_changes(self, **kwargs):
        return []

    fetch_lhb_institution_stats = fetch_holder_changes
    fetch_block_trades = fetch_holder_changes

    def fetch_etf_snapshots(self, etfs):
        return {}


BLOCKED_IO = []


def offline(event, args):
    if event in {"socket.connect", "socket.getaddrinfo", "socket.sendto"}:
        BLOCKED_IO.append("network")
        raise PermissionError("benchmark forbids network")
    if event == "open" and isinstance(args[0], str) and Path(args[0]).name in {".env", "config.local.json"}:
        BLOCKED_IO.append("secret file")
        raise PermissionError("benchmark forbids secret files")


class Replay:
    def __init__(self):
        from src import analyzer, cn_analyzer, dca_monitor, delivery, report_pipeline, sec13f
        from src import cn_summarizer, llm_summarizer, notifier
        from src.saas import dispatcher, runner, store
        from tests import test_dca, test_pipeline, test_saas_pipeline, test_sec13f
        self.__dict__.update({k: v for k,v in locals().items() if k != "self"})

    def run(self, name, root, release, memory_probe=False):
        d = self.delivery
        accepted = []
        quiet = name == "saas_quiet"
        def send(target, title, body, market):
            accepted.append((perf_counter_ns(), title, body, market))
            return self.notifier.Receipt("accepted", "fixture")
        facts = []
        fixture_calls = 0
        def counted(fn):
            def call(*args, **kwargs):
                nonlocal fixture_calls
                fixture_calls += 1
                return fn(*args, **kwargs)
            return call
        with ExitStack() as ctx:
            def replace(module, attr, value):
                ctx.enter_context(patch.object(module, attr, value))
            for mod in (self.analyzer, self.cn_analyzer, self.dca_monitor, self.runner):
                replace(mod, "datetime", FixedDate)
            target = self.notifier.Target("feishu", "https://example.invalid/mock")
            replace(d, "configured_targets", lambda *args: {"feishu": target})
            replace(d, "send_fragment", send)
            replace(self.dispatcher, "send_fragment", send)
            state, reports = root/"state", root/"reports"
            if name in {"13f", "saas", "saas_quiet"}:
                replace(self.store, "_utc_now", lambda now=None: now or NOW)
                store = self.store.SqliteSaasStore(root/"fixture.db", secret_key="offline-benchmark-fixture")
                user = store.redeem_code(store.generate_codes("pro_19_9", 30, 1, now=NOW)[0], now=NOW)
                store.bind_channel(user.sub_code, "feishu", "https://open.feishu.cn/open-apis/bot/v2/hook/offline", now=NOW)
                store.set_watchlist(user.sub_code,[{"market":"us","symbol":"NVDA","urgent":True}],now=NOW)
                replace(self.dispatcher, "_utc_now", lambda now=None: now or NOW)
            if name == "cn":
                cfg = {"watchlist":{"core_stocks":[{"code":"688981","name":"示例企业"}]}}
                client = NoticeSource()
                for attr in ("fetch_major_notices","fetch_holder_changes","fetch_lhb_institution_stats","fetch_block_trades","fetch_etf_snapshots"):
                    replace(client, attr, counted(getattr(client, attr)))
                def dispatch():
                    bundle, _, _ = self.cn_analyzer.run_cn_analysis(client,cfg,set(),{},mode="daily")
                    facts.extend((s.ticker,s.source) for s in bundle.risk_signals)
                    queue = self.report_pipeline.process_bundle(name,"daily",cfg,bundle,state,reports,None,
                                  self.cn_summarizer.summarize_cn_with_fallback,enable_llm=False,day=DAY)
                    return queue.drain()
            elif name == "us":
                cfg = {"watchlist":{"core_tickers":["NVDA"],"qqq_proxy_components":[]},
                       "elite_ciks":[],"thresholds":{"min_insider_buy_usd":50000}}
                client = self.test_pipeline.FakeSecClient()
                original = client.get_submissions
                def submissions(cik):
                    data = original(cik)
                    filings = data["filings"]["recent"]
                    filings["filingDate"] = [DAY for _ in filings["filingDate"]]
                    return data
                replace(client, "get_submissions", counted(submissions))
                replace(client, "get_text", counted(client.get_text))
                replace(client, "search_efts", counted(client.search_efts))
                def dispatch():
                    bundle, _, _ = self.analyzer.run_sec_analysis(client,cfg,set(),{},[],[],mode="daily")
                    facts.extend((s.ticker,s.source) for s in bundle.watchlist_signals)
                    queue = self.report_pipeline.process_bundle(name,"daily",cfg,bundle,state,reports,None,
                                  self.llm_summarizer.summarize_with_fallback,enable_llm=False,day=DAY)
                    return queue.drain()
            elif name == "dca":
                module = self.dca_monitor
                config = dict(self.test_dca.STAR50_CFG, source="tencent")
                cfg_path = root/"dca.json"
                cfg_path.write_text(json.dumps({"etfs":[config]}))
                sessions = []
                day = date.fromisoformat(DAY)
                while len(sessions) < 270:
                    if day.weekday()<5:
                        sessions.append(day.isoformat())
                    day -= timedelta(days=1)
                bars = [[s,90.0 if s==DAY else 100.0] for s in reversed(sessions)]
                for k,v in {"DCA_CONFIG_PATH":cfg_path,"PRICES_CACHE_PATH":state/"cache.json",
                            "DCA_STATE_PATH":state/"dca_state.json","DCA_REPORT_PATH":reports/"dca_latest.md",
                            "LOCAL_CONFIG_PATH":root/"local-placeholder.json"}.items():
                    replace(module,k,str(v))
                replace(module,"fetch_tencent_kline",counted(lambda *a,**kw:bars))
                ctx.enter_context(patch.dict(os.environ,{"AUTOPUSH_DCA_CHANNELS":"feishu"}))
                def dispatch():
                    return module.main(["--mode","weekly","--market","cn"])
            elif quiet:
                batch = "us:intraday:"+DAY
                args = argparse.Namespace(market="us", mode="intraday", lookback_days=1,
                                          no_llm=True, dry_run=False, price_only=True, role="primary")
                def unchanged_quotes(market, tickers, **kwargs):
                    if (market, tickers) != ("us", ["NVDA"]):
                        raise ValueError("quiet scan missed its expected watchlist")
                    if "coverage" in kwargs:
                        kwargs["coverage"]["NVDA"] = {"status":"ok", "as_of":NOW.isoformat()}
                    return []
                replace(self.runner, "ROOT_DIR", root)
                replace(self.runner, "collect_price_anomaly_signals", counted(unchanged_quotes))
                def dispatch():
                    return self.runner._run_market_cycle(store, args, batch)
            elif name == "saas":
                signals = [self.test_saas_pipeline._sig("NVDA",sid="hit"), self.test_saas_pipeline._sig("MU",sid="miss")]
                def dispatch():
                    stats = self.dispatcher.dispatch_to_subscribers(store,"us","intraday","us:intraday:"+DAY,
                                          "盘中快讯",signals,"",now=NOW,max_workers=1)
                    facts.extend([("matched","NVDA")] if stats["sent_parts"] and "NVDA" in accepted[0][2] else [])
                    return stats["failed_parts"]
            else:
                config_dir = root/"config"
                config_dir.mkdir()
                fixture = self.test_sec13f
                funds = [{"cik":str(i),"name":f"Fund {i}","track_13f_holdings":True} for i in (1,2,3)]
                (config_dir/"watchlist.json").write_text(json.dumps({"elite_ciks":funds}))
                (config_dir/"thirteen_f.json").write_text(json.dumps(dict(fixture.TCFG,ai_conclusion=False)))
                client = fixture.IntegrationTests()._client()
                for attr in ("get_submissions","get_text","fetch_filing_index_json"):
                    replace(client,attr,counted(getattr(client,attr)))
                replace(self.runner,"ROOT_DIR",root)
                replace(self.runner,"SecClient",lambda **kwargs:client)
                replace(self.sec13f.CusipMapper,"map_many",lambda _,keys:fixture.fake_mapper(keys))
                args=argparse.Namespace(role="primary",dry_run=False,force=False,no_llm=True)
                def dispatch():
                    return self.runner._run_thirteen_f_cycle(store,args,"us:13f:benchmark")
            if memory_probe:
                tracemalloc.start()
                ctx.callback(tracemalloc.stop)
            due = release()
            cpu_start = process_time_ns()
            started = perf_counter_ns()
            rc = dispatch()
            finished = perf_counter_ns()
            cpu_ms = (process_time_ns() - cpu_start) / 1e6
            peak_allocated = tracemalloc.get_traced_memory()[1] if memory_probe else None
            if BLOCKED_IO:
                raise PermissionError("blocked I/O attempted: " + ", ".join(sorted(set(BLOCKED_IO))))
            if quiet:
                heartbeat = store.get_heartbeat("primary", "us:price") or {}
                if heartbeat.get("batch_id") != batch or heartbeat.get("status") != "ok" or fixture_calls != 1:
                    raise ValueError("quiet scan did not check its fixture and persist completion")
                facts.append(("NVDA", "quiet-scan-checkpoint"))
            has_unexpected_delivery = bool(accepted) if quiet else not accepted
            if rc or has_unexpected_delivery:
                raise ValueError(f"return={rc} accepted={len(accepted)}")
            corpus = "\n".join(title+"\n"+body for _,title,body,_ in accepted)
            if name == "dca":
                facts.extend((s,"in-report") for s in ("科创50","MA200","RSI") if s in corpus)
            if name == "13f":
                facts.extend((s,"in-report") for s in ("LLY","Fund 1","Fund 2","Fund 3") if s in corpus)
            archives = sorted((reports/name).rglob("*.md")) if name in {"cn","us","dca"} else []
            if name in {"cn","us","dca"}:
                records = [json.loads(p.read_text()) for p in (state/"outbox"/name).glob("*.json")]
                parts = [part for record in records for part in record["parts"]]
                if len(archives) != 1 or not parts or any(part["status"] != "accepted" for part in parts):
                    raise ValueError("archive or durable public receipts missing")
            if not facts:
                raise ValueError("expected evidence was absent")
            return {"first_ms":(accepted[0][0]-started)/1e6 if accepted else None,
                    "all_ms":(accepted[-1][0]-started)/1e6 if accepted else None,
                    "release_to_first_ms":(accepted[0][0]-due)/1e6 if accepted else None,
                    "release_to_all_ms":(accepted[-1][0]-due)/1e6 if accepted else None,
                    "release_to_persisted_ms":(finished-due)/1e6,
                    "local_dispatch_wait_ms":(started-due)/1e6,
                    "durable_ms":(finished-started)/1e6, "cpu_ms":cpu_ms, "archives":len(archives), "parts":len(accepted),"source_calls":fixture_calls,
                    "facts":sorted(facts), "sender_calls":len(accepted), "model_calls":0,
                    "peak_python_alloc_bytes":peak_allocated,
                    "process_peak_rss_bytes":resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * (1 if sys.platform=="darwin" else 1024),
                    "render_sha256":hashlib.sha256(corpus.encode()).hexdigest()}


def worker(root):
    os.chdir(root)
    sys.path.insert(0,str(root))
    sys.addaudithook(offline)
    replay=Replay()
    if BLOCKED_IO:
        raise PermissionError("worker attempted blocked I/O during import")
    print("ready",flush=True)

    def release():
        # Set up database and inputs before the controller releases this simulated job.
        print("prepared", file=sys.__stdout__, flush=True)
        return int(sys.stdin.readline())
    for line in sys.stdin:
        request=line.strip()
        memory_probe, case = request.startswith("memory:"), request.removeprefix("memory:")
        BLOCKED_IO.clear()
        try:
            with tempfile.TemporaryDirectory(dir=root) as temp, redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                row=replay.run(case,Path(temp),release,memory_probe)
        except Exception as exc:
            row={"error":f"{type(exc).__name__}: {exc}", "failure_type":type(exc).__name__}
        print(json.dumps(row,ensure_ascii=False),flush=True)


def setup(root, baseline, current):
    common=["src",*(f"tests/{s}.py" for s in FIXTURES),"tests/__init__.py"]
    archive=subprocess.run(["git","archive",BASE,*common],cwd=root,check=True,capture_output=True)
    with tarfile.open(fileobj=io.BytesIO(archive.stdout),mode="r:") as tar:
        for m in tar.getmembers():
            if m.isfile() and m.name.endswith((".py",".sql")):
                dst=baseline/m.name
                dst.parent.mkdir(parents=True,exist_ok=True)
                dst.write_bytes(tar.extractfile(m).read())
    shutil.copytree(baseline/"tests",current/"tests")
    for f in (root/"src").rglob("*"):
        if f.is_file() and f.suffix in {".py",".sql"}:
            dst=current/f.relative_to(root)
            dst.parent.mkdir(parents=True,exist_ok=True)
            shutil.copyfile(f,dst)
    return subprocess.check_output(["git","rev-parse",BASE],cwd=root,text=True).strip()


def pct(values, p):
    vals=sorted(values)
    return round(vals[math.ceil(len(vals)*p)-1],4)


def summarize(samples):
    errors=[r["error"] for r in samples if "error" in r]
    ok=[r for r in samples if "error" not in r]
    summary={"successful":len(ok),"failures":len(errors),"errors":sorted(set(errors)),
             "timeouts": sum(r.get("failure_type")=="TimeoutError" for r in samples),
             "failure_rate": len(errors)/len(samples) if samples else None}
    if ok:
        for field in ("first_ms", "all_ms", "durable_ms", "cpu_ms", "release_to_first_ms",
                      "release_to_all_ms", "release_to_persisted_ms", "local_dispatch_wait_ms"):
            values = [r[field] for r in ok if r[field] is not None]
            summary[field] = {p:pct(values,q) for p,q in (("p50",.5),("p95",.95),("p99",.99))} if values else None
        summary["accepted_parts_per_second"] = round(sum(r["parts"] for r in ok) * 1000 / sum(r["durable_ms"] for r in ok), 2)
        summary["accepted_parts"]=[min(r["parts"] for r in ok),max(r["parts"] for r in ok)]
        summary["upstream_fixture_calls"]=[min(r["source_calls"] for r in ok),max(r["source_calls"] for r in ok)]
        summary["facts_example"]=ok[0]["facts"]
        summary["total_fixture_source_calls"]=sum(r["source_calls"] for r in ok)
        summary["total_mock_delivery_calls"]=sum(r["sender_calls"] for r in ok)
        summary["model_calls"]=sum(r["model_calls"] for r in ok)
    return summary


class Worker:
    """A timed-out fixture cannot hold up later samples or leave a background sender."""
    def __init__(self, tree, root, timeout):
        self.tree, self.root, self.timeout = tree, root, timeout
        self.proc = None
        self.start_ms = None

    def start(self):
        start = perf_counter_ns()
        self.proc = subprocess.Popen(
            [sys.executable, "-s", "-B", str(Path(__file__).resolve()), "--worker", str(self.tree)],
            cwd=self.root, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
            env={"PATH":os.defpath, "HOME":str(self.tree), "TZ":"UTC", "PYTHONHASHSEED":"0"})
        if self.read() != "ready":
            raise RuntimeError("isolated worker did not initialize")
        self.start_ms = (perf_counter_ns()-start)/1e6

    def read(self):
        with selectors.DefaultSelector() as selector:
            selector.register(self.proc.stdout, selectors.EVENT_READ)
            if not selector.select(self.timeout):
                raise TimeoutError(f"worker exceeded {self.timeout:g}s")
        line = self.proc.stdout.readline()
        if not line:
            raise RuntimeError("worker exited before returning its sample")
        return line.strip()

    def run(self, case):
        try:
            if self.proc is None:
                self.start()
            self.proc.stdin.write(case+"\n")
            self.proc.stdin.flush()
            reply = self.read()
            if reply == "prepared":
                due = perf_counter_ns()
                self.proc.stdin.write(str(due)+"\n")
                self.proc.stdin.flush()
                reply = self.read()
            return json.loads(reply)
        except (OSError, ValueError, RuntimeError, TimeoutError) as exc:
            self.close()
            return {"error":str(exc), "failure_type":type(exc).__name__}

    def close(self):
        if self.proc is not None:
            if self.proc.poll() is None:
                self.proc.kill()
            self.proc.wait(timeout=5)
            self.proc.stdin.close()
            self.proc.stdout.close()
            self.proc = None


def cold_measure(tree, root, case, timeout):
    w = Worker(tree, root, timeout)
    started = perf_counter_ns()
    try:
        row = w.run(case)
        wall_ms = (perf_counter_ns()-started)/1e6
        return {"launch_to_ready_ms":w.start_ms, "launch_to_result_ms":wall_ms, "sample":row}
    finally:
        w.close()


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rounds",type=int,default=100)
    parser.add_argument("--warmup",type=int,default=5)
    parser.add_argument("--timeout", type=float, default=60.0, help="per worker response timeout in seconds")
    parser.add_argument("--cold-rounds", type=int, default=1, help="fresh interpreters per version and scenario")
    parser.add_argument("--worker",type=Path,help=argparse.SUPPRESS)
    args=parser.parse_args()
    if args.worker:
        worker(args.worker)
        return
    if args.timeout <= 0 or args.cold_rounds < 0:
        parser.error("timeout must be positive and cold rounds non-negative")
    if args.rounds<1 or args.warmup<0:
        parser.error("rounds must be positive and warmup non-negative")
    root=Path(__file__).resolve().parents[1]
    with tempfile.TemporaryDirectory() as temp, ExitStack() as stack:
        tmp=Path(temp)
        roots=[tmp/"baseline",tmp/"current"]
        revision=setup(root,*roots)
        workers=[Worker(tree, root, args.timeout) for tree in roots]
        for w in workers:
            stack.callback(w.close)
        results={}
        for case in (*SCENARIOS, "saas_quiet"):
            samples=[[],[]]
            for i in range(-args.warmup,args.rounds):
                for idx in ((0,1) if i%2==0 else (1,0)):
                    row=workers[idx].run(case)
                    if i>=0:
                        samples[idx].append(row)
            old,new=(summarize(rows) for rows in samples)
            cold = [[], []]
            for i in range(args.cold_rounds):
                for idx in ((0,1) if i%2==0 else (1,0)):
                    cold[idx].append(cold_measure(roots[idx], root, case, args.timeout))
            for idx, summary in enumerate((old,new)):
                summary["cold_process_samples"] = cold[idx]
                summary["separate_memory_probe"] = workers[idx].run("memory:"+case)
            comparable=[(a,b) for a,b in zip(*samples) if "error" not in a and "error" not in b]
            matched=sum(a["facts"]==b["facts"] and a["parts"]==b["parts"] and a["archives"]==b["archives"] for a,b in comparable)
            byte_matches=sum(a["render_sha256"]==b["render_sha256"] for a,b in comparable)
            primary = "durable_ms" if case == "saas_quiet" else "all_ms"
            ratio = old[primary]["p95"]/new[primary]["p95"] if comparable and new[primary]["p95"] else None
            release_metric = "release_to_persisted_ms" if case == "saas_quiet" else "release_to_all_ms"
            release_ratio = old[release_metric]["p95"]/new[release_metric]["p95"] if comparable and new[release_metric]["p95"] else None
            results[case]={"scheduled_metric":release_metric, "scheduled_p95_speedup":round(release_ratio,3) if release_ratio else None,
                           "scheduled_meets_100x":bool(release_ratio and release_ratio>=100 and matched==args.rounds and args.rounds>=100),
                           "baseline":old,"current":new,"matching_facts_and_parts":matched,
                           "primary_metric":primary,"identical_rendered_content":byte_matches,"paired_successes":len(comparable),
                           "p95_speedup":round(ratio,3) if ratio else None,
                           "meets_100x":bool(ratio and ratio>=100 and matched==args.rounds and args.rounds>=100),
                           "raw_paired_samples":list(zip(*samples))}
        failures = any(
            row["paired_successes"] != args.rounds or row["matching_facts_and_parts"] != args.rounds
            or any("error" in summary["separate_memory_probe"] or any("error" in item["sample"] for item in summary["cold_process_samples"])
                   for summary in (row["baseline"], row["current"]))
            for row in results.values())
        quiet = results.pop("saas_quiet")
        print(json.dumps({"baseline_commit":revision,"python":platform.python_version(),"platform":platform.platform(),
          "rounds":args.rounds,"warmup":args.warmup,"timeout_seconds":args.timeout,"cold_rounds":args.cold_rounds,
          "measurement_limits":{"memory":"RSS is process-lifetime high-water. Use fresh cold workers for per-scenario RSS. A separate traced dispatch reports Python allocation peak, excluded from timed samples.",
            "cold":"Fresh process and module imports, fresh state per sample. Disk cache is OS-controlled. launch_to_result_ms includes fixture setup, result validation and IPC.",
            "scheduler":"A controller releases an immediately runnable fixture after setup. release_to_* includes local dispatch wait (IPC); production scheduler/queue delay is unmeasured.",
            "requests":"Source calls on successful samples count instrumented mock source methods. Sender calls terminate at local mock acceptance. Real network, queue wait, model latency, paid costs, and disclosure-to-delivery were not measured."},
          "measurement":"Alternating paired local workers. Hot interpreter, fresh DB/state per sample. Synthetic sources and receiver; no scheduler, network, real subscriber or AI. Timing starts before scan/dispatch and ends at last mock platform acceptance (all_ms), with durable completion measured separately. Disclosure latency and live provider wait are unmeasured.",
          "scenarios":results, "quiet_scan":quiet},ensure_ascii=False))
        return int(failures)


if __name__=="__main__":
    sys.exit(main())
