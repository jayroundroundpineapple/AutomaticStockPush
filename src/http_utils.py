"""Shared HTTPS SSL context helper (handles macOS Python.org installs cleanly without disabling TLS verification)."""

from __future__ import annotations

import os
import ssl

_CACHED_CTX: ssl.SSLContext | None = None


def get_ssl_context() -> ssl.SSLContext:
    """Return a verified SSLContext using system or standard CA bundles."""
    global _CACHED_CTX  # noqa: PLW0603
    if _CACHED_CTX is not None:
        return _CACHED_CTX

    paths = ssl.get_default_verify_paths()
    if (paths.cafile and os.path.exists(paths.cafile)) or (paths.capath and os.path.isdir(paths.capath)):
        _CACHED_CTX = ssl.create_default_context()
        return _CACHED_CTX

    for candidate in (
        "/etc/ssl/cert.pem",
        "/etc/ssl/certs/ca-certificates.crt",
        "/opt/homebrew/etc/openssl@3/cert.pem",
    ):
        if os.path.exists(candidate):
            _CACHED_CTX = ssl.create_default_context(cafile=candidate)
            return _CACHED_CTX

    _CACHED_CTX = ssl.create_default_context()
    return _CACHED_CTX
