"""Gateway-local, encrypted stream table: `streamRef` -> RTSP URL + credentials.

The server only ever holds the opaque `streamRef` (e.g. "bay4-north"); the URL and credentials
live here, encrypted at rest with Fernet (AES-128-CBC + HMAC-SHA256, `cryptography`) under a
gateway key generated on first start (`<data>/secrets/gateway.key`, 0600). Nothing in this table
is ever sent to the server; `list` output masks credentials.

    edge-agent streams add --ref bay4-north --url rtsp://user:pass@10.0.0.5:554/Streaming/101
    edge-agent streams add --ref bay4-north --onvif http://10.0.0.5 --username u --password p
    edge-agent streams list
    edge-agent streams remove --ref bay4-north
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote, unquote, urlsplit, urlunsplit

from cryptography.fernet import Fernet, InvalidToken

from edge_agent.util import atomic_write_bytes, mask_url, restrict_file, utcnow, iso


def load_or_create_key(path: Path) -> bytes:
    path = Path(path)
    if path.is_file():
        return path.read_bytes().strip()
    key = Fernet.generate_key()
    atomic_write_bytes(path, key, mode=0o600)
    return key


@dataclass
class StreamEntry:
    ref: str
    url: str  # full URL including credentials (decrypted, in memory only)
    username: str | None = None
    password: str | None = None
    note: str | None = None

    def url_with_credentials(self) -> str:
        if not self.username:
            return self.url
        u = urlsplit(self.url)
        host = u.hostname or ""
        if u.port:
            host = f"{host}:{u.port}"
        auth = quote(self.username, safe="")
        if self.password is not None:
            auth += ":" + quote(self.password, safe="")
        return urlunsplit((u.scheme, f"{auth}@{host}", u.path, u.query, u.fragment))

    @property
    def masked(self) -> str:
        return mask_url(self.url_with_credentials())


def split_credentials(url: str) -> tuple[str, str | None, str | None]:
    """rtsp://u:p@h/x -> (rtsp://h/x, u, p)."""
    u = urlsplit(url)
    if u.username is None:
        return url, None, None
    host = u.hostname or ""
    if u.port:
        host = f"{host}:{u.port}"
    return (urlunsplit((u.scheme, host, u.path, u.query, u.fragment)), unquote(u.username),
            unquote(u.password) if u.password is not None else None)


class StreamTable:
    def __init__(self, db_path: Path, key_path: Path):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._f = Fernet(load_or_create_key(key_path))
        self._lock = threading.Lock()
        self._db = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._db.execute("CREATE TABLE IF NOT EXISTS streams (ref TEXT PRIMARY KEY, secret BLOB NOT NULL, "
                         "masked TEXT NOT NULL, updated TEXT NOT NULL)")
        self._db.commit()
        restrict_file(self.db_path, 0o600)

    def put(self, ref: str, url: str, username: str | None = None, password: str | None = None,
            note: str | None = None) -> StreamEntry:
        if not ref or "://" in ref or "@" in ref:
            raise ValueError("streamRef must be an opaque name (no URL, no credentials)")
        base, u, p = split_credentials(url)
        entry = StreamEntry(ref=ref, url=base, username=username or u, password=password if password is not None else p,
                            note=note)
        blob = self._f.encrypt(json.dumps({"url": entry.url, "username": entry.username,
                                           "password": entry.password, "note": note}).encode())
        with self._lock:
            self._db.execute("INSERT OR REPLACE INTO streams(ref, secret, masked, updated) VALUES (?,?,?,?)",
                             (ref, blob, entry.masked, iso(utcnow())))
            self._db.commit()
        return entry

    def get(self, ref: str) -> StreamEntry | None:
        with self._lock:
            r = self._db.execute("SELECT secret FROM streams WHERE ref = ?", (ref,)).fetchone()
        if not r:
            return None
        try:
            d = json.loads(self._f.decrypt(r[0]))
        except InvalidToken as e:
            raise RuntimeError(f"stream {ref}: cannot decrypt (wrong gateway key?)") from e
        return StreamEntry(ref=ref, url=d["url"], username=d.get("username"), password=d.get("password"),
                           note=d.get("note"))

    def remove(self, ref: str) -> bool:
        with self._lock:
            n = self._db.execute("DELETE FROM streams WHERE ref = ?", (ref,)).rowcount
            self._db.commit()
        return n > 0

    def list_masked(self) -> list[tuple[str, str, str]]:
        with self._lock:
            return [tuple(r) for r in self._db.execute("SELECT ref, masked, updated FROM streams ORDER BY ref")]

    def raw_rows(self) -> list[tuple]:
        """For tests: what is actually on disk."""
        with self._lock:
            return list(self._db.execute("SELECT ref, secret, masked FROM streams"))

    def close(self) -> None:
        with self._lock:
            self._db.close()
