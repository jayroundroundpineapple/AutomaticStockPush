"""Read-only projections. Durable JSON remains authoritative, never used for write decisions."""
from functools import lru_cache
import json
import os
from pathlib import Path


def version(path):
    try:
        s = path.stat()
    except FileNotFoundError:
        return None
    return s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns


def manifest(directory, suffix=".json"):
    try:
        with os.scandir(directory) as entries:
            return tuple(sorted((f.name, version(f)) for f in entries if f.name.endswith(suffix)))
    except FileNotFoundError:
        return ()


@lru_cache(maxsize=8)
def _document(path, signature):
    return json.loads(path.read_bytes())


def document(path, default=None):
    """Shared immutable view, for queries only. Replace files atomically on writes."""
    signature = version(path)
    return _document(path, signature) if signature else default


# A scan of a directory larger than the LRU would evict the next entry
# before every read. Retain only identifiers and statuses, never message bodies.
@lru_cache(maxsize=32768)
def receipt(path, signature):
    obj = json.loads(Path(path).read_bytes())
    return obj["batch"], tuple((part["channel"], part["status"]) for part in obj["parts"])


def receipts(directory):
    return (receipt(directory / name, stamp) for name, stamp in manifest(directory))
