"""Outbound HTTPS to the SafeOps360 API (stdlib only, so TLS behaviour is fully under our control).

* TLS only: `http://` is refused unless EDGE_AGENT_ALLOW_INSECURE_HTTP=1 (local tests).
* Device token in the `X-Vision-Device-Token` header only, never in a URL.
* Optional certificate pinning: SHA-256 of the server's leaf certificate (DER), from
  EDGE_AGENT_PIN_SHA256. With `tls_verify="ca"` (default) the chain is validated AND the pin must
  match; with `"pin-only"` (self-signed on-prem servers) the pin alone authenticates the server.
* The agent needs no inbound ports.
"""

from __future__ import annotations

import hashlib
import http.client
import json
import socket
import ssl
import uuid
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlencode, urlsplit

from edge_agent import AGENT_VERSION


class TransportError(Exception):
    """Network / TLS failure: retry with backoff."""


class PinMismatch(TransportError):
    pass


@dataclass
class ApiError(Exception):
    status: int
    body: str

    def __str__(self) -> str:
        return f"HTTP {self.status}: {self.body[:300]}"

    @property
    def retryable(self) -> bool:
        return self.status in (408, 425, 429) or self.status >= 500


class Transport:
    def __init__(self, base_url: str, *, token: str | None = None, ca_file: str | None = None,
                 pins: list[str] | None = None, tls_verify: str = "ca", allow_insecure_http: bool = False,
                 timeout: float = 30.0):
        base = base_url.strip().rstrip("/")
        if base.endswith("/api"):
            base = base[:-4]
        u = urlsplit(base)
        if u.scheme not in ("https", "http"):
            raise ValueError(f"API URL must be https://... (got {base_url!r})")
        if u.scheme == "http" and not allow_insecure_http:
            raise ValueError("refusing plain http:// (TLS only). EDGE_AGENT_ALLOW_INSECURE_HTTP=1 is for local tests")
        self.base = base
        self.scheme = u.scheme
        self.host = u.hostname or ""
        self.port = u.port or (443 if u.scheme == "https" else 80)
        self.prefix = u.path.rstrip("/")
        self.token = token
        self.pins = [p.lower().replace(":", "") for p in (pins or [])]
        self.timeout = timeout
        self._ctx: ssl.SSLContext | None = None
        if u.scheme == "https":
            ctx = ssl.create_default_context()
            ctx.minimum_version = ssl.TLSVersion.TLSv1_2
            if ca_file:
                ctx.load_verify_locations(cafile=ca_file)
            if tls_verify == "pin-only":
                if not self.pins:
                    raise ValueError("EDGE_AGENT_TLS_VERIFY=pin-only needs EDGE_AGENT_PIN_SHA256")
                ctx.check_hostname = False
                ctx.verify_mode = ssl.CERT_NONE
            self._ctx = ctx

    def _conn(self, timeout: float) -> http.client.HTTPConnection:
        if self.scheme == "https":
            c: http.client.HTTPConnection = http.client.HTTPSConnection(self.host, self.port, context=self._ctx,
                                                                        timeout=timeout)
        else:
            c = http.client.HTTPConnection(self.host, self.port, timeout=timeout)
        try:
            c.connect()
        except (OSError, ssl.SSLError) as e:
            c.close()
            raise TransportError(f"connect {self.host}:{self.port}: {e}") from e
        if self.scheme == "https" and self.pins:
            der = c.sock.getpeercert(binary_form=True) if c.sock else None  # type: ignore[union-attr]
            fp = hashlib.sha256(der or b"").hexdigest()
            if fp not in self.pins:
                c.close()
                raise PinMismatch(f"server certificate SHA-256 {fp} does not match the configured pin")
        return c

    def request(self, method: str, path: str, *, body: bytes | None = None, content_type: str | None = None,
                query: dict | None = None, timeout: float | None = None, auth: bool = True) -> tuple[int, bytes]:
        url = self.prefix + path + (("?" + urlencode(query)) if query else "")
        headers = {"User-Agent": f"safeops-edge-agent/{AGENT_VERSION}", "Accept": "application/json"}
        if content_type:
            headers["Content-Type"] = content_type
        if auth and self.token:
            headers["X-Vision-Device-Token"] = self.token
        c = self._conn(timeout or self.timeout)
        try:
            c.request(method, url, body=body, headers=headers)
            r = c.getresponse()
            data = r.read()
            return r.status, data
        except (OSError, http.client.HTTPException, socket.timeout) as e:
            raise TransportError(f"{method} {path}: {e}") from e
        finally:
            c.close()

    def json(self, method: str, path: str, payload: Any = None, *, query: dict | None = None,
             timeout: float | None = None, auth: bool = True) -> Any:
        body = None if payload is None else json.dumps(payload, separators=(",", ":")).encode()
        status, data = self.request(method, path, body=body, content_type="application/json" if body else None,
                                    query=query, timeout=timeout, auth=auth)
        if not 200 <= status < 300:
            raise ApiError(status, data.decode("utf-8", "replace"))
        return json.loads(data) if data else {}

    def multipart(self, path: str, fields: dict[str, str], file_field: str, filename: str, file_type: str,
                  file_bytes: bytes, timeout: float = 120.0) -> Any:
        boundary = "edge" + uuid.uuid4().hex
        parts: list[bytes] = []
        for k, v in fields.items():
            # plain form field (no part Content-Type): what FastAPI's Form(...) expects for `meta`
            parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n'.encode()
                         + v.encode() + b"\r\n")
        parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{file_field}"; filename="{filename}"\r\n'
                     f"Content-Type: {file_type}\r\n\r\n".encode() + file_bytes + b"\r\n")
        parts.append(f"--{boundary}--\r\n".encode())
        status, data = self.request("POST", path, body=b"".join(parts),
                                    content_type=f"multipart/form-data; boundary={boundary}", timeout=timeout)
        if not 200 <= status < 300:
            raise ApiError(status, data.decode("utf-8", "replace"))
        return json.loads(data) if data else {}
