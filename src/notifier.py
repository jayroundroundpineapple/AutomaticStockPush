"""Multi-channel notifier: PushPlus (WeChat) + free instant channels (Bark, Feishu/WeCom Webhook, Telegram)."""

from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from src.http_utils import get_ssl_context


PUSHPLUS_ENDPOINT = "https://www.pushplus.plus/send"


def _read_local_cfg(local_config_path: str | None) -> dict[str, Any]:
    if not local_config_path or not os.path.exists(local_config_path):
        return {}
    try:
        with open(local_config_path, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def resolve_pushplus_token(local_config_path: str | None = None) -> str:
    """Resolve PushPlus token from env var PUSHPLUS_TOKEN or optional gitignored config.local.json."""
    env_token = os.environ.get("PUSHPLUS_TOKEN", "").strip()
    if env_token:
        return env_token

    env_url = os.environ.get("PUSHPLUS_WEBHOOK_URL", "").strip()
    if "token=" in env_url:
        return urllib.parse.parse_qs(urllib.parse.urlparse(env_url).query).get("token", [""])[0].strip()

    data = _read_local_cfg(local_config_path)
    if data.get("pushplus_token"):
        return str(data["pushplus_token"]).strip()
    wurl = str(data.get("webhook_url") or "").strip()
    if "token=" in wurl:
        return urllib.parse.parse_qs(urllib.parse.urlparse(wurl).query).get("token", [""])[0].strip()
    return ""


def _resolve_setting(env_name: str, local_key: str, local_config_path: str | None = None) -> str:
    val = os.environ.get(env_name, "").strip()
    if val:
        return val
    return str(_read_local_cfg(local_config_path).get(local_key) or "").strip()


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


def _post_json(url: str, payload: dict[str, Any], timeout: int = 12) -> str:
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=timeout, context=get_ssl_context()) as resp:
        return resp.read().decode("utf-8", errors="ignore")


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
        try:
            body = _post_json(PUSHPLUS_ENDPOINT, payload, timeout=15)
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


def send_bark(
    title: str,
    body_text: str,
    bark_url: str,
    dry_run: bool = False,
) -> bool:
    """Send instant iOS lock-screen push via Bark (free, <1s delivery)."""
    if not bark_url:
        return False
    if dry_run:
        print(f"[Bark][DRY-RUN] Title: {title} ({len(body_text)} chars)")
        return True
    endpoint = bark_url.rstrip("/")
    payload = {
        "title": title[:100],
        "body": body_text[:3500],
        "group": "AutomaticStockPush",
        "level": "timeSensitive",
    }
    try:
        resp = _post_json(endpoint, payload, timeout=10)
        print(f"[Bark] 推送成功: {resp[:120]}")
        return True
    except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError) as exc:
        print(f"[Bark] 推送失败: {exc}", file=sys.stderr)
        return False


def _split_utf8_bytes(content: str, max_bytes: int = 3600) -> list[str]:
    """Split Markdown by line boundaries so every chunk stays under WeCom's 4096-byte UTF-8 limit."""
    if len(content.encode("utf-8")) <= max_bytes:
        return [content]
    chunks: list[str] = []
    cur: list[str] = []
    cur_bytes = 0
    for line in content.splitlines(keepends=True):
        line_bytes = len(line.encode("utf-8"))
        if cur_bytes + line_bytes > max_bytes and cur:
            chunks.append("".join(cur))
            cur = [line]
            cur_bytes = line_bytes
        else:
            cur.append(line)
            cur_bytes += line_bytes
    if cur:
        chunks.append("".join(cur))
    return chunks


def send_webhook(
    title: str,
    markdown_content: str,
    webhook_url: str,
    dry_run: bool = False,
) -> bool:
    """Send alert or daily report to Feishu / WeCom / generic bot webhook (auto-chunks for WeCom 4096B limit)."""
    if not webhook_url:
        return False
    if dry_run:
        print(f"[Webhook][DRY-RUN] Title: {title} ({len(markdown_content)} chars)")
        return True
    low = webhook_url.lower()
    is_wecom = "qyapi.weixin.qq.com" in low
    is_feishu = "open.feishu.cn" in low or "open.larksuite.com" in low

    parts = _split_utf8_bytes(markdown_content, max_bytes=3600) if is_wecom else [markdown_content[:3800]]
    all_ok = True
    for idx, part in enumerate(parts, start=1):
        part_title = title if len(parts) == 1 else f"{title} ({idx}/{len(parts)})"
        if is_feishu:
            payload: dict[str, Any] = {
                "msg_type": "text",
                "content": {"text": f"{part_title}\n\n{part}"},
            }
        elif is_wecom:
            payload = {
                "msgtype": "markdown",
                "markdown": {"content": f"### {part_title}\n{part}"},
            }
        else:
            payload = {"title": part_title, "content": part}
        try:
            resp = _post_json(webhook_url, payload, timeout=12)
            print(f"[Webhook] 推送成功 ({idx}/{len(parts)}): {resp[:120]}")
        except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError) as exc:
            print(f"[Webhook] 推送失败 ({idx}/{len(parts)}): {exc}", file=sys.stderr)
            all_ok = False
    return all_ok


def send_telegram(
    title: str,
    text_content: str,
    bot_token: str,
    chat_id: str,
    dry_run: bool = False,
) -> bool:
    """Send instant alert via Telegram Bot API."""
    if not bot_token or not chat_id:
        return False
    if dry_run:
        print(f"[Telegram][DRY-RUN] Title: {title} ({len(text_content)} chars)")
        return True
    url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
    payload = {
        "chat_id": chat_id,
        "text": f"{title}\n\n{text_content[:3800]}",
        "disable_web_page_preview": True,
    }
    try:
        resp = _post_json(url, payload, timeout=10)
        print(f"[Telegram] 推送成功: {resp[:120]}")
        return True
    except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError) as exc:
        print(f"[Telegram] 推送失败: {exc}", file=sys.stderr)
        return False


def dispatch_fast_alert(
    title: str,
    fast_markdown: str,
    local_config_path: str | None = None,
    dry_run: bool = False,
) -> dict[str, bool]:
    """Fan-out P0 fast alert to all configured instant channels (Bark/Webhook/Telegram) + PushPlus."""
    results: dict[str, bool] = {}

    bark_url = _resolve_setting("BARK_URL", "bark_url", local_config_path)
    if bark_url:
        results["bark"] = send_bark(title, fast_markdown, bark_url, dry_run=dry_run)

    webhook_url = (
        _resolve_setting("FAST_WEBHOOK_URL", "fast_webhook_url", local_config_path)
        or _resolve_setting("FEISHU_WEBHOOK_URL", "feishu_webhook_url", local_config_path)
        or _resolve_setting("WECOM_WEBHOOK_URL", "wecom_webhook_url", local_config_path)
    )
    if webhook_url:
        results["webhook"] = send_webhook(title, fast_markdown, webhook_url, dry_run=dry_run)

    tg_token = _resolve_setting("TELEGRAM_BOT_TOKEN", "telegram_bot_token", local_config_path)
    tg_chat = _resolve_setting("TELEGRAM_CHAT_ID", "telegram_chat_id", local_config_path)
    if tg_token and tg_chat:
        results["telegram"] = send_telegram(title, fast_markdown, tg_token, tg_chat, dry_run=dry_run)

    pushplus_token = resolve_pushplus_token(local_config_path)
    results["pushplus"] = send_pushplus(title, fast_markdown, token=pushplus_token, dry_run=dry_run)
    return results


def dispatch_daily_report(
    title: str,
    markdown_content: str,
    local_config_path: str | None = None,
    dry_run: bool = False,
) -> dict[str, bool]:
    """Send daily report to PushPlus (unchanged) AND optionally sync to configured FAST_WEBHOOK_URL (WeCom/Feishu)."""
    results: dict[str, bool] = {}
    pushplus_token = resolve_pushplus_token(local_config_path)
    results["pushplus"] = send_pushplus(title, markdown_content, token=pushplus_token, dry_run=dry_run)

    webhook_url = (
        _resolve_setting("FAST_WEBHOOK_URL", "fast_webhook_url", local_config_path)
        or _resolve_setting("FEISHU_WEBHOOK_URL", "feishu_webhook_url", local_config_path)
        or _resolve_setting("WECOM_WEBHOOK_URL", "wecom_webhook_url", local_config_path)
    )
    if webhook_url:
        results["webhook"] = send_webhook(title, markdown_content, webhook_url, dry_run=dry_run)
    return results
