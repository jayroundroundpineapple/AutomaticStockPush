"""Multi-channel notifier: PushPlus (WeChat) + free instant channels (Bark, Feishu/WeCom Webhook, Telegram)."""

from __future__ import annotations

import http.client
import json
import os
import re
from dataclasses import dataclass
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



@dataclass(frozen=True)
class Target:
    channel: str
    url: str
    token: str = ""
    chat: str = ""


@dataclass(frozen=True)
class Receipt:
    status: str
    code: str = ""
    reference: str = ""


def webhook_type(url: str) -> str:
    host = urllib.parse.urlsplit(url).hostname
    if host == "qyapi.weixin.qq.com":
        return "wecom"
    if host in {"open.feishu.cn", "open.larksuite.com"}:
        return "feishu"
    return "webhook"


def normalize_bark_url(value: str) -> str:
    """Accept a full Bark endpoint or a bare device key pasted into the secret."""
    value = (value or "").strip()
    if not value:
        return ""
    if re.match(r"https?://", value, re.I):
        return value
    if re.fullmatch(r"[A-Za-z0-9_-]{4,64}", value):
        return f"https://api.day.app/{value}"
    return ""


def configured_targets(kind: str, local: str | None) -> dict[str, Target]:
    targets = {}
    token = resolve_pushplus_token(local)
    if token:
        targets["pushplus"] = Target("pushplus", PUSHPLUS_ENDPOINT, token)
    for name in ("FAST_WEBHOOK_URL", "WECOM_WEBHOOK_URL", "FEISHU_WEBHOOK_URL"):
        url = _resolve_setting(name, name.lower(), local)
        if url:
            channel = webhook_type(url)
            targets.setdefault(channel, Target(channel, url))
    if kind == "intraday":
        bark = normalize_bark_url(_resolve_setting("BARK_URL", "bark_url", local))
        if bark:
            targets["bark"] = Target("bark", bark)
        bot = _resolve_setting("TELEGRAM_BOT_TOKEN", "telegram_bot_token", local)
        chat = _resolve_setting("TELEGRAM_CHAT_ID", "telegram_chat_id", local)
        if bot and chat:
            targets["telegram"] = Target("telegram", f"https://api.telegram.org/bot{bot}/sendMessage", chat=chat)
    return targets


def card_blocks(content: str):
    """Keep a list item with its indented evidence and any source link."""
    block = ""
    for line in content.splitlines(keepends=True):
        if block and not line.startswith((" ", "\t")):
            yield block
            block = ""
        block += line
    if block:
        yield block


def _split_heading_blocks(content: str, prefix: str) -> list[str]:
    """Split markdown losslessly before lines starting with ``prefix`` (e.g. '## ' or '### ')."""
    blocks: list[str] = []
    cur: list[str] = []
    for line in content.splitlines(keepends=True):
        if cur and line.startswith(prefix):
            blocks.append("".join(cur))
            cur = [line]
        else:
            cur.append(line)
    if cur:
        blocks.append("".join(cur))
    return blocks or [content]


def _section_blocks(content: str) -> list[str]:
    """Split markdown at top-level ## sections first, keeping content lossless."""
    return _split_heading_blocks(content, "## ")


def _split_utf8_bytes(content: str, max_bytes: int = 3600) -> list[str]:
    """Split by ## sections first, then ### / card boundaries, then lines, keeping bytes lossless."""
    if max_bytes < 4:
        raise ValueError("max_bytes must allow one Unicode character")
    chunks, current, used = [], "", 0

    def _flush() -> None:
        nonlocal current, used
        if current:
            chunks.append(current)
            current, used = "", 0

    def _push_unit(unit: str) -> bool:
        nonlocal current, used
        size = len(unit.encode())
        if size > max_bytes:
            return False
        if current and used + size > max_bytes:
            _flush()
        current += unit
        used += size
        return True

    def _push_line(line: str) -> None:
        nonlocal current, used
        if current and used + len(line.encode()) > max_bytes:
            _flush()
        for token in re.findall(r"\[[^\]\n]*\]\(https?://[^\s)]+\)|https?://[^\s)]+|.", line, re.S):
            size = len(token.encode())
            if current and used + size > max_bytes:
                _flush()
            if size > max_bytes:
                # Individual links longer than a channel's whole message must use the archive.
                for char in token:
                    n = len(char.encode())
                    if used + n > max_bytes:
                        _flush()
                    current, used = current + char, used + n
            else:
                current, used = current + token, used + size

    for section in _section_blocks(content):
        if _push_unit(section):
            continue
        for sub in _split_heading_blocks(section, "### "):
            if _push_unit(sub):
                continue
            for card in card_blocks(sub):
                if not _push_unit(card):
                    _push_line(card)
    if current or not chunks:
        chunks.append(current)
    return chunks


def fragments(channel: str, title: str, body: str) -> list[tuple[str, str]]:
    title = " ".join(title.splitlines())[:76]
    if channel == "bark":
        body = re.sub(r"\[([^\]]+)\]\((https?://[^)]+)\)", r"\1 \2", body)
        body = re.sub(r"[#\x60*]", "", body)
    limit = {"wecom": 4096, "telegram": 4096, "bark": 3500,
             "pushplus": 18000, "feishu": 16000}.get(channel, 3800)
    budget = limit - len(title.encode()) - 32
    parts = _split_utf8_bytes(body, budget)
    return [(title if len(parts) == 1 else f"{title} ({i}/{len(parts)})", part)
            for i, part in enumerate(parts, 1)]


def _post_json(url: str, payload: dict[str, Any], timeout: int = 12) -> str:
    req = urllib.request.Request(url, data=json.dumps(payload, ensure_ascii=False).encode(),
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout, context=get_ssl_context()) as response:
        return response.read().decode("utf-8", errors="replace")


def send_fragment(target: Target, title: str, body: str, market: str) -> Receipt:
    channel = target.channel
    if channel == "pushplus":
        payload = {"token": target.token, "title": title, "content": body, "template": "markdown"}
    elif channel == "wecom":
        payload = {"msgtype": "markdown", "markdown": {"content": f"### {title}\n{body}"}}
    elif channel == "feishu":
        payload = {"msg_type": "text", "content": {"text": f"{title}\n\n{body}"}}
    elif channel == "telegram":
        payload = {"chat_id": target.chat, "text": f"{title}\n\n{body}", "disable_web_page_preview": True}
    elif channel == "bark":
        level = "timeSensitive" if os.getenv("BARK_TIME_SENSITIVE") == "1" else "active"
        payload = {"title": title, "body": body, "group": f"AutoPush-{market}", "level": level}
        link = re.search(r"https?://[^\s)]+", body)
        if link:
            payload["url"] = link.group()
    else:
        payload = {"title": title, "content": body}
    try:
        raw = _post_json(target.url, payload)
    except urllib.error.HTTPError as exc:
        if exc.code == 429:
            return Receipt("retry", str(exc.code))
        return Receipt("unknown" if exc.code >= 500 or exc.code == 408 else "failed", str(exc.code))
    except (OSError, TimeoutError, http.client.HTTPException) as exc:
        # The server may have received the POST before the connection broke.
        return Receipt("unknown", type(exc).__name__)
    except ValueError as exc:
        return Receipt("failed", type(exc).__name__)
    if channel == "webhook" and not raw.strip():
        return Receipt("accepted", "HTTP 2xx")
    try:
        res = json.loads(raw)
    except ValueError:
        return Receipt("unknown", "invalid-response")
    if not isinstance(res, dict):
        return Receipt("unknown", "invalid-response")
    if channel == "telegram":
        if res.get("ok") is True:
            return Receipt("accepted", "ok", str((res.get("result") or {}).get("message_id", "")))
        code = res.get("error_code")
    else:
        key = next((k for k in ("errcode", "code", "StatusCode") if k in res), "")
        code = res.get(key)
        if code is None:
            return Receipt("unknown", "unrecognized-response")
        expected = 200 if channel in {"pushplus", "bark"} else 0
        if str(code) == str(expected):
            reference = res.get("data") if channel == "pushplus" else ""
            return Receipt("accepted", str(code), reference if isinstance(reference, str) else "")
    if code is None:
        return Receipt("unknown", "unrecognized-response")
    retryable = str(code) in {"429", "45009", "45011", "130101", "9499", "-1"}
    return Receipt("retry" if retryable else "failed", str(code))


def query_pushplus_receipt(reference: str, access_key: str) -> str:
    """Query the platform's send status without resubmitting the original content."""
    query = urllib.parse.urlencode({"shortCode": reference})
    url = "https://www.pushplus.plus/api/open/message/sendMessageResult?" + query
    req = urllib.request.Request(url, headers={"access-key": access_key})
    try:
        with urllib.request.urlopen(req, timeout=8, context=get_ssl_context()) as response:
            result = json.load(response)
        if result.get("code") == 200 and isinstance(result.get("data"), dict):
            return {2: "confirmed", 3: "failed"}.get(result["data"].get("status"), "accepted")
    except (OSError, ValueError, AttributeError):
        pass
    return "accepted"


# Kept for external callers of the original public functions.
def _direct(target: Target, title: str, body: str, configured: bool, dry_run: bool) -> bool:
    if dry_run:
        return True
    if not configured:
        return False
    results = [send_fragment(target, t, b, "manual") for t, b in fragments(target.channel, title, body)]
    return all(r.status == "accepted" for r in results)


def send_pushplus(title, markdown_content, token, dry_run=False):
    return _direct(Target("pushplus", PUSHPLUS_ENDPOINT, token), title, markdown_content, bool(token), dry_run)


def send_webhook(title, markdown_content, webhook_url, dry_run=False):
    return _direct(Target(webhook_type(webhook_url), webhook_url), title, markdown_content, bool(webhook_url), dry_run)


def send_bark(title, body_text, bark_url, dry_run=False):
    return _direct(Target("bark", bark_url), title, body_text, bool(bark_url), dry_run)


def send_telegram(title, text_content, bot_token, chat_id, dry_run=False):
    target = Target("telegram", f"https://api.telegram.org/bot{bot_token}/sendMessage", chat=chat_id)
    return _direct(target, title, text_content, bool(bot_token and chat_id), dry_run)


def _dispatch(title, body, local, dry_run, kind):
    return {key: _direct(target, title, body, True, dry_run)
            for key, target in configured_targets(kind, local).items()}


def dispatch_daily_report(title, markdown_content, local_config_path=None, dry_run=False):
    return _dispatch(title, markdown_content, local_config_path, dry_run, "daily")


def dispatch_fast_alert(title, fast_markdown, local_config_path=None, dry_run=False):
    return _dispatch(title, fast_markdown, local_config_path, dry_run, "intraday")
