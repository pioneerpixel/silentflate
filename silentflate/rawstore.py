"""Content-addressed gzip store for raw bodies (SPEC section 9.1)."""

import gzip
import hashlib
import os
import re
import tempfile
from pathlib import Path


class RawStoreError(Exception):
    pass


class FileRawStore:
    def __init__(self, root):
        self.root = Path(root)

    def path(self, sha):
        if not re.fullmatch(r"[0-9a-f]{64}", sha or ""):
            raise RawStoreError("not a SHA-256")
        return self.root / sha[:2] / (sha + ".gz")

    def put(self, data):
        sha = hashlib.sha256(data).hexdigest()
        target = self.path(sha)
        if not target.exists():
            target.parent.mkdir(parents=True, exist_ok=True)
            handle, temp = tempfile.mkstemp(dir=target.parent, suffix=".tmp")
            with os.fdopen(handle, "wb") as out:
                out.write(gzip.compress(data, mtime=0))
                out.flush()
                os.fsync(out.fileno())
            os.replace(temp, target)
        return sha

    def get(self, sha):
        try:
            data = gzip.decompress(self.path(sha).read_bytes())
        except RawStoreError:
            raise
        except Exception as exc:   # OSError, EOFError, zlib.error
            raise RawStoreError(f"raw body {sha} unreadable: {type(exc).__name__}") from None
        if hashlib.sha256(data).hexdigest() != sha:
            raise RawStoreError(f"raw body {sha} does not match its hash")
        return data
