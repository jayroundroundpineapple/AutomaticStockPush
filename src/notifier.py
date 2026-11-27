"""PushPlus WeChat Markdown notifier (aligned with Vv_AI- reference implementation)."""

from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request

from src.http_utils import get_ssl_context


PUSHPLUS_ENDPOINT = "https://www.pushplus.plus/send"


def resolve_pushplus_token(local_config_path: str | None = None) -> str:
    """Resolve PushPlus token from env var PUSHPLUS_TOKEN or optional gitignored config.local.json."""
    env_token = os.environ.get("PUSHPLUS_TOKEN", "").strip()
    if env_token:
        return env_token

    env_url = os.environ.get("PUSHPLUS_WEBHOOK_URL", "").strip()
    if "token=" in env_url:
        return urllib.parse.parse_qs(urllib.parse.urlparse(env_url).query).get("token", [""])[0].strip()

    if local_config_path and os.path.exists(local_config_path):
        try:
            with open(local_config_path, encoding="utf-8") as f:
                data = json.load(f)
            if data.get("pushplus_token"):
                return str(data["pushplus_token"]).strip()
            wurl = str(data.get("webhook_url") or "").strip()
            if "token=" in wurl:
                return urllib.parse.parse_qs(urllib.parse.urlparse(wurl).query).get("token", [""])[0].strip()
        except Exception:  # noqa: BLE001
            pass
    return ""


def _split_markdown(content: str, max_chars: int = 18000) -> list[str]:
    if len(content) <= max_chars:
        return [content]
    chunks: list[str] = []
    cur: list[str] = []
    cur_len = 0
    for line in content.splitlines(keepends=True):
        if cur_len + len(line) > max_chars and cur:
            chunks.append("".join(cur))
            cur = [line]
            cur_len = len(line)
        else:
            cur.append(line)
            cur_len += len(line)
    if cur:
        chunks.append("".join(cur))
    return chunks


def send_pushplus(
    title: str,
    markdown_content: str,
    token: str,
    dry_run: bool = False,
) -> bool:
    """Send Markdown message to WeChat via PushPlus."""
    if dry_run:
        print(f"[PushPlus][DRY-RUN] Title: {title} ({len(markdown_content)} chars)")
        return True

    if not token:
        print("[PushPlus] 未配置 PUSHPLUS_TOKEN，跳过微信推送（仅生成本地报告）", file=sys.stderr)
        return False

    parts = _split_markdown(markdown_content)
    all_ok = True
    for idx, part in enumerate(parts, start=1):
        part_title = title if len(parts) == 1 else f"{title} ({idx}/{len(parts)})"
        payload = {
            "token": token,
            "title": part_title[:100],
            "content": part,
            "template": "markdown",
        }
        req = urllib.request.Request(
            PUSHPLUS_ENDPOINT,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=15, context=get_ssl_context()) as resp:
                body = resp.read().decode("utf-8", errors="ignore")
            parsed = json.loads(body) if body.startswith("{") else {}
            if parsed.get("code") == 200:
                print(f"[PushPlus] 推送成功 ({idx}/{len(parts)}): {body[:120]}")
            else:
                print(f"[PushPlus] 接口返回异常: {body[:200]}", file=sys.stderr)
                all_ok = False
        except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, json.JSONDecodeError) as exc:
            print(f"[PushPlus] 推送失败: {exc}", file=sys.stderr)
            all_ok = False
    return all_ok
