"""ONVIF device discovery and stream URI resolution (minimal SOAP client, stdlib only).

* WS-Discovery: multicast Probe for `dn:NetworkVideoTransmitter` on 239.255.255.250:3702 and
  collect ProbeMatches (XAddrs, scopes). Used by `edge-agent discover`.
* SOAP 1.2 with a WS-Security UsernameToken **PasswordDigest**
  (Base64(SHA-1(nonce + created + password))), and the camera clock offset from
  GetSystemDateAndTime so digests are accepted by cameras whose clock drifts. If a device answers
  401 to the SOAP call, HTTP Digest auth (RFC 7616, MD5/SHA-256, qop=auth) is tried as well.
* GetCapabilities -> media/events XAddrs; GetProfiles; GetStreamUri (RTP-Unicast over RTSP).

Credentials are used only on the gateway (and stored only in streams.py's encrypted table).
Untrusted device XML is size-capped and parsed with the stdlib expat parser (no external entities).
"""

from __future__ import annotations

import base64
import hashlib
import http.client
import os
import re
import socket
import time
import uuid
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit

MAX_XML = 2 * 1024 * 1024

NS = {
    "s": "http://www.w3.org/2003/05/soap-envelope",
    "tds": "http://www.onvif.org/ver10/device/wsdl",
    "trt": "http://www.onvif.org/ver10/media/wsdl",
    "tt": "http://www.onvif.org/ver10/schema",
    "tev": "http://www.onvif.org/ver10/events/wsdl",
    "wsnt": "http://docs.oasis-open.org/wsn/b-2",
    "wsa": "http://www.w3.org/2005/08/addressing",
    "wsse": "http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-wssecurity-secext-1.0.xsd",
    "wsu": "http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-wssecurity-utility-1.0.xsd",
}
PW_DIGEST = "http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-username-token-profile-1.0#PasswordDigest"
B64_ENC = "http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-soap-message-security-1.0#Base64Binary"


class OnvifError(RuntimeError):
    pass


def local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def find_all(el: ET.Element, name: str) -> list[ET.Element]:
    return [e for e in el.iter() if local(e.tag) == name]


def find(el: ET.Element, name: str) -> ET.Element | None:
    for e in el.iter():
        if local(e.tag) == name:
            return e
    return None


def text(el: ET.Element | None, name: str | None = None) -> str | None:
    if el is None:
        return None
    if name is not None:
        el = find(el, name)
        if el is None:
            return None
    return (el.text or "").strip() or None


def parse_xml(data: bytes) -> ET.Element:
    if len(data) > MAX_XML:
        raise OnvifError("XML response too large")
    if b"<!ENTITY" in data or b"<!DOCTYPE" in data:
        raise OnvifError("XML with DTD/entities refused")
    try:
        return ET.fromstring(data)
    except ET.ParseError as e:
        raise OnvifError(f"bad XML: {e}") from e


# ---------------------------------------------------------------- WS-Security ---------------
def password_digest(nonce: bytes, created: str, password: str) -> str:
    return base64.b64encode(hashlib.sha1(nonce + created.encode() + password.encode()).digest()).decode()


def security_header(username: str, password: str, now: datetime | None = None, nonce: bytes | None = None) -> str:
    now = now or datetime.now(timezone.utc)
    created = now.strftime("%Y-%m-%dT%H:%M:%S.") + f"{now.microsecond // 1000:03d}Z"
    nonce = nonce or os.urandom(16)
    return (f'<wsse:Security s:mustUnderstand="1" xmlns:wsse="{NS["wsse"]}" xmlns:wsu="{NS["wsu"]}">'
            f"<wsse:UsernameToken><wsse:Username>{_esc(username)}</wsse:Username>"
            f'<wsse:Password Type="{PW_DIGEST}">{password_digest(nonce, created, password)}</wsse:Password>'
            f'<wsse:Nonce EncodingType="{B64_ENC}">{base64.b64encode(nonce).decode()}</wsse:Nonce>'
            f"<wsu:Created>{created}</wsu:Created></wsse:UsernameToken></wsse:Security>")


def _esc(s: str) -> str:
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")


def envelope(body: str, header: str = "") -> str:
    ns = " ".join(f'xmlns:{k}="{v}"' for k, v in NS.items() if k not in ("wsse", "wsu"))
    return f'<?xml version="1.0" encoding="UTF-8"?><s:Envelope {ns}><s:Header>{header}</s:Header><s:Body>{body}</s:Body></s:Envelope>'


# ---------------------------------------------------------------- HTTP Digest ---------------
@dataclass
class DigestAuth:
    """Minimal RFC 7616 client (qop=auth, MD5 / SHA-256), shared with the ISAPI adapter."""

    username: str
    password: str
    nc: int = 0

    def header(self, method: str, uri: str, challenge: str) -> str:
        params = dict(re.findall(r'(\w+)="?([^",]*)"?', challenge))
        realm, nonce = params.get("realm", ""), params.get("nonce", "")
        algo = params.get("algorithm", "MD5").upper()
        hfn = (lambda s: hashlib.sha256(s.encode()).hexdigest()) if algo.startswith("SHA-256") else (
            lambda s: hashlib.md5(s.encode()).hexdigest())  # noqa: S324 (protocol-mandated)
        self.nc += 1
        nc = f"{self.nc:08x}"
        cnonce = uuid.uuid4().hex[:16]
        ha1 = hfn(f"{self.username}:{realm}:{self.password}")
        ha2 = hfn(f"{method}:{uri}")
        qop = "auth" if "auth" in params.get("qop", "auth").split(",") else ""
        resp = hfn(f"{ha1}:{nonce}:{nc}:{cnonce}:{qop}:{ha2}") if qop else hfn(f"{ha1}:{nonce}:{ha2}")
        h = (f'Digest username="{self.username}", realm="{realm}", nonce="{nonce}", uri="{uri}", '
             f'response="{resp}", algorithm={algo}')
        if qop:
            h += f', qop={qop}, nc={nc}, cnonce="{cnonce}"'
        if "opaque" in params:
            h += f', opaque="{params["opaque"]}"'
        return h


def http_call(url: str, body: bytes | None, headers: dict[str, str], *, method: str = "POST",
              auth: DigestAuth | None = None, timeout: float = 10.0) -> tuple[int, bytes, dict[str, str]]:
    u = urlsplit(url)
    path = (u.path or "/") + (("?" + u.query) if u.query else "")
    conn_cls = http.client.HTTPSConnection if u.scheme == "https" else http.client.HTTPConnection
    for attempt in range(2):
        c = conn_cls(u.hostname, u.port or (443 if u.scheme == "https" else 80), timeout=timeout)
        try:
            c.request(method, path, body=body, headers=headers)
            r = c.getresponse()
            data = r.read(MAX_XML + 1)
            hdrs = {k.lower(): v for k, v in r.getheaders()}
        except (OSError, http.client.HTTPException) as e:
            raise OnvifError(f"{url}: {e}") from e
        finally:
            c.close()
        if r.status == 401 and auth is not None and attempt == 0 and "www-authenticate" in hdrs \
                and hdrs["www-authenticate"].lower().startswith("digest"):
            headers = dict(headers, Authorization=auth.header(method, path, hdrs["www-authenticate"]))
            continue
        return r.status, data, hdrs
    return r.status, data, hdrs


# ---------------------------------------------------------------- discovery -----------------
@dataclass
class DiscoveredDevice:
    address: str
    xaddrs: list[str]
    scopes: list[str] = field(default_factory=list)
    types: str = ""

    @property
    def name(self) -> str | None:
        for s in self.scopes:
            if "/name/" in s:
                return s.rsplit("/name/", 1)[1]
        return None

    @property
    def hardware(self) -> str | None:
        for s in self.scopes:
            if "/hardware/" in s:
                return s.rsplit("/hardware/", 1)[1]
        return None


def probe_message(message_id: str | None = None) -> bytes:
    mid = message_id or f"uuid:{uuid.uuid4()}"
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<e:Envelope xmlns:e="http://www.w3.org/2003/05/soap-envelope" '
        'xmlns:w="http://schemas.xmlsoap.org/ws/2004/08/addressing" '
        'xmlns:d="http://schemas.xmlsoap.org/ws/2005/04/discovery" '
        'xmlns:dn="http://www.onvif.org/ver10/network/wsdl">'
        f"<e:Header><w:MessageID>{mid}</w:MessageID>"
        '<w:To e:mustUnderstand="true">urn:schemas-xmlsoap-org:ws:2005:04:discovery</w:To>'
        '<w:Action e:mustUnderstand="true">http://schemas.xmlsoap.org/ws/2005/04/discovery/Probe</w:Action>'
        "</e:Header><e:Body><d:Probe><d:Types>dn:NetworkVideoTransmitter</d:Types></d:Probe></e:Body></e:Envelope>"
    ).encode()


def parse_probe_matches(data: bytes) -> list[DiscoveredDevice]:
    root = parse_xml(data)
    out = []
    for m in find_all(root, "ProbeMatch"):
        addr = text(m, "Address") or ""
        xaddrs = (text(m, "XAddrs") or "").split()
        scopes = (text(m, "Scopes") or "").split()
        out.append(DiscoveredDevice(address=addr, xaddrs=xaddrs, scopes=scopes, types=text(m, "Types") or ""))
    return out


def ws_discovery(timeout: float = 3.0, group: str = "239.255.255.250", port: int = 3702,
                 interface_ip: str | None = None) -> list[DiscoveredDevice]:
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
    sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 2)
    if interface_ip:
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton(interface_ip))
    sock.settimeout(0.5)
    found: dict[str, DiscoveredDevice] = {}
    try:
        sock.sendto(probe_message(), (group, port))
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            try:
                data, _ = sock.recvfrom(65535)
            except socket.timeout:
                continue
            try:
                for d in parse_probe_matches(data):
                    found[d.address or ",".join(d.xaddrs)] = d
            except OnvifError:
                continue
    finally:
        sock.close()
    return list(found.values())


# ---------------------------------------------------------------- SOAP client ---------------
@dataclass
class Profile:
    token: str
    name: str
    encoding: str | None = None
    width: int | None = None
    height: int | None = None


class OnvifClient:
    def __init__(self, device_xaddr: str, username: str | None = None, password: str | None = None,
                 timeout: float = 10.0):
        if "://" not in device_xaddr:
            device_xaddr = f"http://{device_xaddr}"
        if urlsplit(device_xaddr).path in ("", "/"):
            device_xaddr = device_xaddr.rstrip("/") + "/onvif/device_service"
        self.device_xaddr = device_xaddr
        self.username = username
        self.password = password
        self.timeout = timeout
        self.clock_offset = timedelta(0)
        self._digest = DigestAuth(username, password or "") if username else None
        self.media_xaddr: str | None = None
        self.events_xaddr: str | None = None

    def call(self, url: str, body: str, action: str, *, extra_header: str = "", auth: bool = True,
             timeout: float | None = None) -> ET.Element:
        hdr = extra_header
        if auth and self.username:
            hdr = security_header(self.username, self.password or "", datetime.now(timezone.utc) + self.clock_offset) + hdr
        data = envelope(body, hdr).encode()
        headers = {"Content-Type": f'application/soap+xml; charset=utf-8; action="{action}"'}
        status, resp, _ = http_call(url, data, headers, auth=self._digest if auth else None,
                                    timeout=timeout or self.timeout)
        root = parse_xml(resp) if resp else None
        if status >= 400 or root is None or find(root, "Fault") is not None:
            reason = text(root, "Text") if root is not None else None
            raise OnvifError(f"{action.rsplit('/', 1)[-1]} failed: HTTP {status} {reason or ''}".strip())
        return root

    def sync_time(self) -> None:
        """Learn the camera's clock offset (GetSystemDateAndTime needs no auth)."""
        try:
            root = self.call(self.device_xaddr, "<tds:GetSystemDateAndTime/>",
                             f"{NS['tds']}/GetSystemDateAndTime", auth=False)
        except OnvifError:
            return
        utc = find(root, "UTCDateTime")
        if utc is None:
            return
        try:
            dt = datetime(int(text(utc, "Year")), int(text(utc, "Month")), int(text(utc, "Day")),
                          int(text(utc, "Hour")), int(text(utc, "Minute")), int(text(utc, "Second")),
                          tzinfo=timezone.utc)
        except (TypeError, ValueError):
            return
        self.clock_offset = dt - datetime.now(timezone.utc)

    def get_capabilities(self) -> dict[str, str | None]:
        root = self.call(self.device_xaddr,
                         "<tds:GetCapabilities><tds:Category>All</tds:Category></tds:GetCapabilities>",
                         f"{NS['tds']}/GetCapabilities")
        media, events = find(root, "Media"), find(root, "Events")
        self.media_xaddr = text(media, "XAddr") if media is not None else None
        self.events_xaddr = text(events, "XAddr") if events is not None else None
        return {"media": self.media_xaddr, "events": self.events_xaddr}

    def get_profiles(self) -> list[Profile]:
        if not self.media_xaddr:
            self.get_capabilities()
        root = self.call(self.media_xaddr or self.device_xaddr, "<trt:GetProfiles/>", f"{NS['trt']}/GetProfiles")
        out = []
        for p in find_all(root, "Profiles"):
            vec = find(p, "VideoEncoderConfiguration")
            res = find(vec, "Resolution") if vec is not None else None
            out.append(Profile(token=p.get("token", ""), name=text(p, "Name") or p.get("token", ""),
                               encoding=text(vec, "Encoding") if vec is not None else None,
                               width=int(text(res, "Width")) if res is not None and text(res, "Width") else None,
                               height=int(text(res, "Height")) if res is not None and text(res, "Height") else None))
        return out

    def get_stream_uri(self, profile_token: str) -> str:
        body = ("<trt:GetStreamUri><trt:StreamSetup><tt:Stream>RTP-Unicast</tt:Stream><tt:Transport>"
                "<tt:Protocol>RTSP</tt:Protocol></tt:Transport></trt:StreamSetup>"
                f"<trt:ProfileToken>{_esc(profile_token)}</trt:ProfileToken></trt:GetStreamUri>")
        root = self.call(self.media_xaddr or self.device_xaddr, body, f"{NS['trt']}/GetStreamUri")
        uri = text(root, "Uri")
        if not uri:
            raise OnvifError("GetStreamUri returned no Uri")
        return uri

    def resolve_stream(self, profile: int | str = 0) -> tuple[str, Profile]:
        """-> (rtsp uri WITHOUT credentials, profile). Credentials are added by the stream table."""
        self.sync_time()
        profiles = self.get_profiles()
        if not profiles:
            raise OnvifError("device has no media profiles")
        if isinstance(profile, int) or str(profile).isdigit():
            p = profiles[int(profile)]
        else:
            p = next((x for x in profiles if x.token == profile or x.name == profile), None)
            if p is None:
                raise OnvifError(f"profile {profile!r} not found")
        return self.get_stream_uri(p.token), p
