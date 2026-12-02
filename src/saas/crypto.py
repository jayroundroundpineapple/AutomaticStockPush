"""Pure-stdlib authenticated symmetric encryption for subscriber channel credentials."""

from __future__ import annotations

import base64
import hashlib
import hmac
import os
import secrets

PREFIX = "enc:v1:"


def _derive_keys(secret_key: str) -> tuple[bytes, bytes]:
    raw = secret_key.encode("utf-8")
    enc_key = hashlib.sha256(b"autopush-saas-enc-v1:" + raw).digest()
    mac_key = hashlib.sha256(b"autopush-saas-mac-v1:" + raw).digest()
    return enc_key, mac_key


def _keystream(enc_key: bytes, nonce: bytes, length: int) -> bytes:
    out = bytearray()
    counter = 0
    while len(out) < length:
        block = hashlib.sha256(enc_key + nonce + counter.to_bytes(4, "big")).digest()
        out.extend(block)
        counter += 1
    return bytes(out[:length])


def encrypt_secret(plaintext: str, secret_key: str) -> str:
    """Encrypt a credential string (Webhook URL / Bark Key / PushPlus Token) with HMAC-SHA256."""
    text = (plaintext or "").strip()
    if not text:
        return ""
    if not secret_key or len(secret_key.strip()) < 8:
        raise ValueError("SAAS_SECRET_KEY 不能为空且长度至少 8 位")
    enc_key, mac_key = _derive_keys(secret_key.strip())
    nonce = secrets.token_bytes(16)
    pt_bytes = text.encode("utf-8")
    stream = _keystream(enc_key, nonce, len(pt_bytes))
    ct = bytes(a ^ b for a, b in zip(pt_bytes, stream))
    tag = hmac.new(mac_key, nonce + ct, hashlib.sha256).digest()
    blob = base64.urlsafe_b64encode(nonce + tag + ct).decode("ascii")
    return PREFIX + blob


def decrypt_secret(ciphertext: str, secret_key: str) -> str:
    """Decrypt and verify integrity of an encrypted credential string."""
    token = (ciphertext or "").strip()
    if not token:
        return ""
    if not token.startswith(PREFIX):
        raise ValueError("密文格式无效，缺少 enc:v1: 前缀")
    if not secret_key or len(secret_key.strip()) < 8:
        raise ValueError("SAAS_SECRET_KEY 不能为空且长度至少 8 位")
    try:
        raw = base64.urlsafe_b64decode(token[len(PREFIX):].encode("ascii"))
    except Exception as exc:  # noqa: BLE001
        raise ValueError("密文 Base64 解码失败") from exc
    if len(raw) < 48:
        raise ValueError("密文长度不足")
    nonce, tag, ct = raw[:16], raw[16:48], raw[48:]
    enc_key, mac_key = _derive_keys(secret_key.strip())
    expected = hmac.new(mac_key, nonce + ct, hashlib.sha256).digest()
    if not hmac.compare_digest(tag, expected):
        raise ValueError("密文校验失败（密钥错误或数据被篡改）")
    stream = _keystream(enc_key, nonce, len(ct))
    return bytes(a ^ b for a, b in zip(ct, stream)).decode("utf-8")


def resolve_secret_key(explicit_key: str | None = None) -> str:
    """Resolve SAAS_SECRET_KEY from argument or environment variable."""
    key = (explicit_key if explicit_key is not None else os.getenv("SAAS_SECRET_KEY", "")).strip()
    if len(key) < 8:
        raise ValueError("请设置至少 8 位的 SAAS_SECRET_KEY 环境变量以加密用户推送凭证")
    return key


def mask_secret(plaintext: str) -> str:
    """Return a masked display preview for a webhook URL or token without leaking secrets."""
    val = (plaintext or "").strip()
    if not val:
        return ""
    if val.startswith(("https://", "http://")):
        scheme, _, rest = val.partition("://")
        host, _, tail = rest.partition("/")
        suffix = tail[-4:] if len(tail) >= 4 else tail
        return f"{scheme}://{host}/.../****{suffix}" if tail else f"{scheme}://{host}"
    if len(val) <= 6:
        return "*" * max(2, len(val) - 2) + val[-2:]
    return val[:2] + "****" + val[-4:]
