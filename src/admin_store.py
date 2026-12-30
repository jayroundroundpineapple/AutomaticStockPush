"""Local drafts and configuration-only Git publishing for the watchlist editor."""
from __future__ import annotations

import json
import os
import re
from pathlib import Path
import subprocess
import tempfile

from src.watchlist_config import routing_settings
from src.admin_directory import directory, find
from src.watchlist_config import (
    MARKETS, apply_memberships, config_version, digest, memberships, normalize, write_json,
)


def git(root, *args, optional=False):
    result = subprocess.run(
        ["git", *args], cwd=root, capture_output=True, text=True, timeout=55,
        env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
    )
    if result.returncode and not optional:
        # stderr may contain remote credentials. Do not render it or log it.
        raise ValueError("Git 操作失败。请检查 origin、分支、网络、Git 身份和发布权限；草稿已保留。")
    return result.stdout.strip() if result.returncode == 0 else ""


class Store:
    def __init__(self, root, branch, *, offline=False):
        self.root = Path(root).resolve()
        git(self.root, "check-ref-format", "--branch", branch)
        self.branch = branch
        self.offline = offline
        self.ref = "HEAD" if offline else f"refs/remotes/origin/{branch}"
        git_dir = Path(git(self.root, "rev-parse", "--absolute-git-dir"))
        self.cache = git_dir / "autopush-admin" / digest(("offline/" if offline else "") + branch)[:12]
        self.cache.mkdir(parents=True, exist_ok=True, mode=0o700)

    @staticmethod
    def path(market):
        return f"config/{MARKETS[market]}"

    def config(self, market, rev=None):
        if self.offline and not rev:
            return json.loads((self.root / self.path(market)).read_text())
        raw = git(self.root, "show", f"{rev or self.ref}:{self.path(market)}", optional=not rev)
        if not raw and not rev:
            return json.loads((self.root / self.path(market)).read_text())
        return json.loads(raw)

    def draft_path(self, market):
        return self.cache / f"draft-{market}.json"

    def draft(self, market, cfg):
        path = self.draft_path(market)
        if path.exists():
            return json.loads(path.read_text())
        return {"base": config_version(cfg), "original": memberships(cfg, market), "rows": memberships(cfg, market)}

    def lookup(self, market, force=False):
        if self.offline:
            raise ValueError("离线试用已关闭证券目录联网查询")
        agent = os.environ.get("SEC_USER_AGENT") or self.config("us")["sec_user_agent"]
        return directory(self.cache, market, agent, force)

    @staticmethod
    def preferences(draft, cfg):
        return draft.get("preferences", routing_settings(cfg))

    @staticmethod
    def changed(draft):
        return draft["original"] != draft["rows"] or draft.get("preferences") != draft.get("prior_settings")

    def state(self, market):
        cfg = self.config(market)
        draft = self.draft(market, cfg)
        version = config_version(cfg)
        name = f"state/watchlist-scan-{market}.json"
        raw = "" if self.offline else git(self.root, "show", f"{self.ref}:{name}", optional=True)
        markers = [{**json.loads(raw), "location":"远端"}] if raw else []
        if (self.root / name).exists():
            markers.append({**json.loads((self.root / name).read_text()), "location":"本机"})
        marker = max((m for m in markers if m.get("version") == version),
                     key=lambda m: m["scanned_at"], default={})
        wp = cfg["watchlist"]
        logs = git(self.root, "log", self.ref, "-6", "--format=%h%x09%as%x09%s", "--", self.path(market), optional=True)
        view_rows = [dict(e) for e in draft["rows"]]
        directory_path = self.cache / f"directory-{market}.json"
        if directory_path.exists():
            by_symbol = {e["symbol"]: e for e in json.loads(directory_path.read_text())["rows"]}
            for row in view_rows:
                match = by_symbol.get(row["symbol"])
                if match and row["exchange"] in ("", match["exchange"]):
                    row.update(match)
        return {"rows": view_rows, "revision": digest(draft), "version": version,
                "conflict": draft["base"] != version, "dirty": self.changed(draft), "preferences": self.preferences(draft, cfg),
                "scanned_at": marker.get("scanned_at"), "scan_location": marker.get("location"), "history": logs.splitlines(),
                "proxies": wp.get("qqq_proxy_components", []), "branch": self.branch, "offline": self.offline}

    def refresh(self):
        if self.offline:
            raise ValueError("离线试用已关闭远端刷新与发布")
        git(self.root, "fetch", "--no-tags", "origin", f"refs/heads/{self.branch}:{self.ref}")

    def preview(self, market, terms, force=False):
        if not isinstance(terms, list) or not all(isinstance(t, str) for t in terms) or len(terms) > 150:
            raise ValueError("每次最多预览 150 个代码或名称")
        listing = self.lookup(market, force)
        saved = {e["symbol"] for e in self.draft(market, self.config(market))["rows"]}
        results = []
        for term in dict.fromkeys(t.strip() for t in terms if t.strip()):
            rows = find(listing["rows"], term)
            status = "待选择" if len(rows) > 1 else "未找到"
            if len(rows) == 1:
                status = "已关注" if rows[0]["symbol"] in saved else "可新增"
            results.append({"term": term, "status": status, "matches": rows})
        return {"results": results, "updated": listing["updated"], "warning": listing.get("warning", "")}

    def edit(self, market, req):
        action = req.get("action")
        cfg = self.config(market)
        draft = self.draft(market, cfg)
        if req.get("revision") != digest(draft):
            raise ValueError("草稿已更新，请刷新页面后再操作。")
        path = self.draft_path(market)
        if action == "discard":
            path.unlink(missing_ok=True)
            return
        if action == "rebase":
            self.rebase(draft, cfg, market)
        elif action == "preferences":
            start, end, gap = req.get("start"), req.get("end"), req.get("gap")
            if type(gap) is not int or not 0 <= gap <= 1440:
                raise ValueError("合并间隔应为 0–1440 分钟")
            quiet = None
            if start or end:
                if not all(re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", t or "") for t in (start, end)) or start == end:
                    raise ValueError("请同时设置不同的静默起止时间，或全部留空")
                quiet = {"zone": "Asia/Shanghai", "start": start, "end": end}
            draft.setdefault("prior_settings", cfg["watchlist"].get("alert_preferences", {}))
            draft["preferences"] = {"group_minutes": gap, "quiet_hours": quiet}
        elif action == "restore":
            parent = git(self.root, "log", "-1", "--format=%H", "--fixed-strings", "--grep=管理自选池", self.ref,
                         "--", self.path(market), optional=True)
            if not parent:
                raise ValueError("尚无后台发布记录可恢复")
            previous = self.config(market, parent + "^")
            draft["rows"] = memberships(previous, market)
            draft["prior_settings"] = cfg["watchlist"].get("alert_preferences", {})
            draft["preferences"] = previous["watchlist"].get("alert_preferences", {})
        elif action == "add":
            picks = req.get("picks")
            if not isinstance(picks, list) or not 1 <= len(picks) <= 150:
                raise ValueError("请选择要加入的证券")
            listing = self.lookup(market)
            valid = {(r["symbol"], r["exchange"]): r for r in listing["rows"]}
            seen = {r["symbol"] for r in draft["rows"]}
            for pick in picks:
                if not isinstance(pick, dict):
                    raise ValueError("证券数据格式错误")
                row = valid.get((normalize(pick.get("symbol", "")), pick.get("exchange", "")))
                if not row:
                    raise ValueError("找不到选中证券，请刷新目录后重试")
                if row["symbol"] not in seen:
                    new = {k: v for k, v in row.items() if k != "issuer_symbols"}
                    draft["rows"].append(dict(new, enabled=True, urgent=False, spotlight=False))
                    seen.add(row["symbol"])
        elif action in ("remove", "update"):
            row = next((r for r in draft["rows"] if r["symbol"] == req.get("symbol")), None)
            if not row:
                raise ValueError("当前草稿中找不到该证券")
            if action == "remove":
                draft["rows"].remove(row)
            else:
                flag, value = req.get("flag"), req.get("value")
                allowed = ("enabled", "urgent", "spotlight") if market == "us" else ("enabled", "urgent")
                if flag not in allowed or not isinstance(value, bool):
                    raise ValueError("不支持的配置项")
                row[flag] = value
        elif action == "publish":
            self.publish(market, draft)
            path.unlink(missing_ok=True)
            return
        else:
            raise ValueError("请选择有效操作")
        write_json(path, draft)

    @staticmethod
    def rebase(draft, cfg, market):
        if "preferences" in draft:
            settings = cfg["watchlist"].get("alert_preferences", {})
            if settings not in (draft["prior_settings"], draft["preferences"]):
                raise ValueError("远端提醒时段已更新，请核对后重新设置")
            draft["prior_settings"] = settings
        remote = {e["symbol"]: e for e in memberships(cfg, market)}
        before = {e["symbol"]: e for e in draft["original"]}
        mine = {e["symbol"]: e for e in draft["rows"]}
        for symbol in before.keys() | mine.keys():
            if before.get(symbol) == mine.get(symbol):
                continue
            if remote.get(symbol) not in (before.get(symbol), mine.get(symbol)):
                raise ValueError(f"{symbol} 同时被编辑。请记录草稿后放弃草稿，基于新版本重新设置。")
            if symbol in mine:
                remote[symbol] = mine[symbol]
            else:
                remote.pop(symbol, None)
        draft.update(base=config_version(cfg), original=memberships(cfg, market), rows=list(remote.values()))

    def publish(self, market, draft):
        self.refresh()
        head = git(self.root, "rev-parse", self.ref)
        cfg = self.config(market, head)
        entries = memberships(cfg, market)
        if not self.changed(draft):
            raise ValueError("草稿没有变更")
        if config_version(cfg) != draft["base"]:
            # A lost response after a successful push can safely be retried.
            same_rows = sorted(entries, key=lambda r: r["symbol"]) == sorted(draft["rows"], key=lambda r: r["symbol"])
            if same_rows and ("preferences" not in draft or draft["preferences"] == cfg["watchlist"].get("alert_preferences", {})):
                return
            raise ValueError("远端名单已更新。刷新状态后点击合并远端，草稿已保留。")
        new_cfg = apply_memberships(cfg, market, draft["rows"])
        if "preferences" in draft:
            if draft["preferences"]:
                new_cfg["watchlist"]["alert_preferences"] = draft["preferences"]
            else:
                new_cfg["watchlist"].pop("alert_preferences", None)
        with tempfile.TemporaryDirectory() as tmp:
            wt = Path(tmp) / "publish"
            git(self.root, "worktree", "add", "--detach", str(wt), head)
            try:
                path = self.path(market)
                write_json(wt / path, new_cfg)
                git(wt, "add", "--", path)
                git(wt, "commit", "-m", f"管理自选池 {market.upper()} {config_version(new_cfg)[:12]}", "--", path)
                git(wt, "push", "origin", f"HEAD:refs/heads/{self.branch}")
            finally:
                git(self.root, "worktree", "remove", "--force", str(wt), optional=True)
