"""Rate-limited SEC EDGAR API client using Python standard library only."""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from typing import Any

from src.http_utils import get_ssl_context


class SecClient:
    """Thin rate-limited wrapper for SEC EDGAR JSON, EFTS, Atom, and Archive XML endpoints."""

    def __init__(self, user_agent: str, min_interval_sec: float = 0.22, timeout_sec: int = 25) -> None:
        if not user_agent or "@" not in user_agent:
            raise ValueError("SEC EDGAR requires a User-Agent with contact email.")
        self.headers = {
            "User-Agent": user_agent,
            "Accept-Encoding": "identity",
        }
        self.min_interval_sec = min_interval_sec
        self.timeout_sec = timeout_sec
        self._last_req_ts = 0.0
        self._ticker_cache: dict[str, dict[str, Any]] | None = None
        self.efts_coverage: list[str] = []
        self._cik_to_ticker: dict[str, str] = {}

    def _throttle(self) -> None:
        elapsed = time.monotonic() - self._last_req_ts
        if elapsed < self.min_interval_sec:
            time.sleep(self.min_interval_sec - elapsed)
        self._last_req_ts = time.monotonic()

    def get_bytes(self, url: str, retries: int = 2) -> bytes:
        last_err: Exception | None = None
        for attempt in range(retries + 1):
            self._throttle()
            req = urllib.request.Request(url, headers=self.headers)
            try:
                with urllib.request.urlopen(req, timeout=self.timeout_sec, context=get_ssl_context()) as resp:
                    return resp.read()
            except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError) as exc:
                last_err = exc
                if isinstance(exc, urllib.error.HTTPError) and exc.code in (403, 404):
                    break
                time.sleep(0.8 * (attempt + 1))
        raise RuntimeError(f"SEC request failed for {url}: {last_err}")

    def get_json(self, url: str) -> Any:
        raw = self.get_bytes(url)
        return json.loads(raw.decode("utf-8", errors="replace"))

    def get_text(self, url: str) -> str:
        raw = self.get_bytes(url)
        return raw.decode("utf-8", errors="replace")

    def load_company_tickers(self) -> dict[str, dict[str, Any]]:
        """Download SEC official Ticker -> CIK mapping and build reverse CIK -> Ticker map."""
        if self._ticker_cache is not None:
            return self._ticker_cache
        data = self.get_json("https://www.sec.gov/files/company_tickers.json")
        by_ticker: dict[str, dict[str, Any]] = {}
        by_cik: dict[str, str] = {}
        for item in data.values():
            ticker = str(item.get("ticker", "")).upper().strip()
            cik_int = item.get("cik_str")
            if not ticker or cik_int is None:
                continue
            cik10 = str(int(cik_int)).zfill(10)
            entry = {
                "ticker": ticker,
                "cik": cik10,
                "title": str(item.get("title", "")).strip(),
            }
            by_ticker[ticker] = entry
            if cik10 not in by_cik:
                by_cik[cik10] = ticker
        self._ticker_cache = by_ticker
        self._cik_to_ticker = by_cik
        return by_ticker

    def cik_for_ticker(self, ticker: str) -> str | None:
        mapping = self.load_company_tickers()
        entry = mapping.get(ticker.upper().strip())
        return entry["cik"] if entry else None

    def ticker_for_cik(self, cik: str) -> str | None:
        if self._ticker_cache is None:
            self.load_company_tickers()
        return self._cik_to_ticker.get(str(cik).zfill(10))

    def get_submissions(self, cik10: str) -> dict[str, Any]:
        cik_padded = str(cik10).zfill(10)
        return self.get_json(f"https://data.sec.gov/submissions/CIK{cik_padded}.json")

    def search_efts(
        self,
        forms: list[str],
        days_back: int = 2,
        size: int = 80,
        extra_query: str | None = None,
    ) -> list[dict[str, Any]]:
        """Query EFTS search-index for recent SEC filings."""
        end_dt = datetime.now(timezone.utc).date()
        start_dt = end_dt - timedelta(days=max(1, days_back))
        params = {
            "forms": ",".join(forms),
            "startdt": start_dt.isoformat(),
            "enddt": end_dt.isoformat(),
            "from": "0",
            "size": str(size),
        }
        if extra_query:
            params["q"] = extra_query
        budget = max(1, size)
        rows = []
        pages = 0
        total = None
        exact = False
        incomplete = False
        while len(rows) < budget:
            page_size = min(100, budget - len(rows))
            params.update({"from": str(len(rows)), "size": str(page_size)})
            url = "https://efts.sec.gov/LATEST/search-index?" + urllib.parse.urlencode(params)
            try:
                hits = self.get_json(url)["hits"]
                page = hits["hits"]
            except Exception:
                if not rows:
                    raise
                incomplete = True
                break
            pages += 1
            count = hits.get("total")
            if isinstance(count, dict):
                total = count.get("value")
                exact = count.get("relation") == "eq"
            elif isinstance(count, int):
                total, exact = count, True
            rows.extend(page[:page_size])
            if exact and total is not None and len(rows) >= total:
                break
            if len(page) < page_size:
                incomplete = total is not None and total > len(rows)
                break
        else:
            incomplete = True
        note = "覆盖不完整" if incomplete else "已读完返回结果"
        self.efts_coverage.append(f"EFTS {forms[0]} · {start_dt} 至 {end_dt} · {pages} 页，读取 {len(rows)} / {total if total is not None else '未知'} 条，{note}")
        return rows

    def fetch_filing_index_json(self, dir_cik: str, accession: str) -> dict[str, Any]:
        cik_num = str(int(dir_cik))
        acc_clean = accession.replace("-", "")
        url = f"https://www.sec.gov/Archives/edgar/data/{cik_num}/{acc_clean}/index.json"
        return self.get_json(url)

    @staticmethod
    def build_archive_url(dir_cik: str, accession: str, filename: str) -> str:
        cik_num = str(int(dir_cik))
        acc_clean = accession.replace("-", "")
        return f"https://www.sec.gov/Archives/edgar/data/{cik_num}/{acc_clean}/{filename}"

    @staticmethod
    def build_human_index_url(dir_cik: str, accession: str) -> str:
        cik_num = str(int(dir_cik))
        acc_clean = accession.replace("-", "")
        return f"https://www.sec.gov/Archives/edgar/data/{cik_num}/{acc_clean}/{accession}-index.htm"
