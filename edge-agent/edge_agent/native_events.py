"""NVR / camera native analytics events -> `NVR_NATIVE_EVENT`.

Adapters:
  * ONVIF Profile T/M **PullPoint**: CreatePullPointSubscription, PullMessages loop, Renew,
    Unsubscribe (events service XAddr from GetCapabilities).
  * **Hikvision ISAPI** `GET /ISAPI/Event/notification/alertStream`: a long-lived multipart
    response (HTTP Digest auth) of `<EventNotificationAlert>` XML (or JSON on newer firmware).

Both normalise to the contract event with `ruleCode: "NVR_NATIVE_EVENT"`, `source: "NVR_NATIVE"`
and the vendor event in `payload.nativeEvent`. Only state-ON transitions are forwarded
(Hikvision `eventState=active`; ONVIF `PropertyOperation=Changed` with a true data item);
Hikvision's `videoloss`/inactive keep-alives are ignored. A camera only forwards native events
when it has an `NVR_NATIVE_EVENT` binding; its `cooldownSec` applies per (camera, event type).
The episode UUID is derived from (camera, vendor, type, time), so an event replayed after a
reconnect is the same idempotency key.

Camera config (`nativeEvents`, not specified by the contract yet - proposed shape):
    {"kind": "HIKVISION_ISAPI" | "ONVIF_PULLPOINT", "endpoint": "http://10.0.0.20",
     "credentialsRef": "<stream table ref; default the camera's streamRef>",
     "channel": 1, "eventTypes": ["linedetection", "fielddetection"], "zoneId": null}
"""

from __future__ import annotations

import http.client
import json
import logging
import re
import threading
import uuid
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Iterator
from urllib.parse import urlsplit

from edge_agent.onvif import NS, DigestAuth, OnvifClient, OnvifError, find, find_all, local, parse_xml, text
from edge_agent.util import Backoff, StopFlag, iso, parse_iso, utcnow

log = logging.getLogger(__name__)
_NS = uuid.UUID("2f0e6f2a-7c8d-4b1e-9d3a-6a1c0b7e9f55")
MAX_PART = 512 * 1024


@dataclass
class NativeEvent:
    vendor: str
    event_type: str
    state: str
    at: datetime
    channel: str | None = None
    topic: str | None = None
    description: str | None = None
    source: dict[str, str] = field(default_factory=dict)
    data: dict[str, str] = field(default_factory=dict)
    raw: str | None = None

    def as_payload(self) -> dict[str, Any]:
        d = {"vendor": self.vendor, "type": self.event_type, "state": self.state, "at": iso(self.at),
             "channel": self.channel, "topic": self.topic, "description": self.description,
             "source": self.source, "data": self.data}
        return {k: v for k, v in d.items() if v not in (None, {}, "")}


def normalise(ev: NativeEvent, *, gateway_id: str, camera_id: str, zone_id: str | None = None) -> dict[str, Any]:
    ep = str(uuid.uuid5(_NS, f"{camera_id}:{ev.vendor}:{ev.event_type}:{ev.channel}:{iso(ev.at)}"))
    at = iso(ev.at)
    return {
        "idempotencyKey": f"{gateway_id}:{camera_id}:{ep}",
        "cameraId": camera_id,
        "zoneId": zone_id,
        "ruleCode": "NVR_NATIVE_EVENT",
        "trackId": None,
        "trackCount": 1,
        "episodeUuid": ep,
        "startedAt": at,
        "endedAt": at,
        "peakConfidence": None,
        "framesCount": 0,
        "source": "NVR_NATIVE",
        "payload": {"bbox": None, "classes": {}, "frameRatio": None, "objectClass": None, "distanceM": None,
                    "nativeEvent": ev.as_payload()},
    }


class Cooldown:
    def __init__(self) -> None:
        self._last: dict[tuple[str, str], datetime] = {}

    def allow(self, camera_id: str, event_type: str, at: datetime, cooldown_sec: float) -> bool:
        k = (camera_id, event_type)
        last = self._last.get(k)
        if last is not None and (at - last).total_seconds() < cooldown_sec:
            return False
        self._last[k] = at
        return True


# ---------------------------------------------------------------- Hikvision ISAPI -----------
class MultipartParser:
    """Incremental multipart/mixed parser for an endless HTTP body. feed(bytes) -> parts."""

    def __init__(self, boundary: str):
        self.delim = b"--" + boundary.strip('"').encode()
        self.buf = b""

    def feed(self, data: bytes) -> Iterator[tuple[dict[str, str], bytes]]:
        self.buf += data
        while True:
            start = self.buf.find(self.delim)
            if start < 0:
                self.buf = self.buf[-(len(self.delim) + 4):]
                return
            hdr_end = self.buf.find(b"\r\n\r\n", start)
            if hdr_end < 0:
                if len(self.buf) - start > MAX_PART:
                    self.buf = b""
                return
            headers: dict[str, str] = {}
            for line in self.buf[start + len(self.delim):hdr_end].split(b"\r\n"):
                if b":" in line:
                    k, v = line.split(b":", 1)
                    headers[k.decode("latin-1").strip().lower()] = v.decode("latin-1").strip()
            body_start = hdr_end + 4
            clen = headers.get("content-length")
            if clen and clen.isdigit():
                end = body_start + int(clen)
                if len(self.buf) < end:
                    return
                body = self.buf[body_start:end]
                self.buf = self.buf[end:]
            else:
                nxt = self.buf.find(self.delim, body_start)
                if nxt < 0:
                    if len(self.buf) - body_start > MAX_PART:
                        self.buf = b""
                    return
                body = self.buf[body_start:nxt].rstrip(b"\r\n")
                self.buf = self.buf[nxt:]
            if body.strip():
                yield headers, body


def _parse_time(s: str | None) -> datetime:
    if not s:
        return utcnow()
    try:
        return parse_iso(s)
    except ValueError:
        return utcnow()


def parse_hik_alert(body: bytes) -> NativeEvent | None:
    """One alertStream part (XML or JSON) -> NativeEvent (None for keep-alives / unparseable)."""
    b = body.strip()
    if b.startswith(b"{"):
        try:
            d = json.loads(b)
        except json.JSONDecodeError:
            return None
        d = d.get("EventNotificationAlert", d)
        et, st = str(d.get("eventType", "")), str(d.get("eventState", ""))
        return NativeEvent(vendor="HIKVISION", event_type=et, state=st, at=_parse_time(d.get("dateTime")),
                           channel=str(d.get("channelID") or d.get("dynChannelID") or "") or None,
                           description=d.get("eventDescription"), raw=b.decode("utf-8", "replace")[:4000])
    try:
        root = parse_xml(b)
    except OnvifError:
        return None
    if local(root.tag) != "EventNotificationAlert":
        return None
    region = find(root, "regionID")
    data = {}
    for key in ("ipAddress", "activePostCount", "targetType", "detectionTarget"):
        v = text(root, key)
        if v:
            data[key] = v
    if region is not None and region.text:
        data["regionID"] = region.text.strip()
    return NativeEvent(vendor="HIKVISION", event_type=text(root, "eventType") or "", state=text(root, "eventState") or "",
                       at=_parse_time(text(root, "dateTime")),
                       channel=text(root, "channelID") or text(root, "dynChannelID"),
                       description=text(root, "eventDescription"), data=data,
                       raw=b.decode("utf-8", "replace")[:4000])


def hik_forwardable(ev: NativeEvent, allowed_types: list[str] | None) -> bool:
    if ev.state.lower() != "active":
        return False  # includes the periodic `videoloss` / inactive heartbeat
    if allowed_types:
        return ev.event_type.lower() in {t.lower() for t in allowed_types}
    return ev.event_type.lower() not in ("videoloss", "")


class IsapiAlertStream:
    def __init__(self, endpoint: str, username: str | None, password: str | None,
                 on_event: Callable[[NativeEvent], None], stop: StopFlag, timeout: float = 90.0):
        self.endpoint = endpoint.rstrip("/")
        self.auth = DigestAuth(username, password or "") if username else None
        self.on_event = on_event
        self.stop = stop
        self.timeout = timeout
        self.connected = False
        self.errors = 0

    def _open(self):
        u = urlsplit(self.endpoint)
        path = "/ISAPI/Event/notification/alertStream"
        cls = http.client.HTTPSConnection if u.scheme == "https" else http.client.HTTPConnection
        headers: dict[str, str] = {}
        for attempt in range(2):
            c = cls(u.hostname, u.port or (443 if u.scheme == "https" else 80), timeout=self.timeout)
            c.request("GET", path, headers=headers)
            r = c.getresponse()
            if r.status == 401 and self.auth and attempt == 0:
                challenge = r.getheader("WWW-Authenticate", "")
                r.read()
                c.close()
                headers = {"Authorization": self.auth.header("GET", path, challenge)}
                continue
            if r.status != 200:
                c.close()
                raise OnvifError(f"alertStream HTTP {r.status}")
            return c, r
        raise OnvifError("alertStream auth failed")

    def run(self) -> None:
        bo = Backoff(1.0, 60.0)
        while not self.stop.is_set():
            try:
                c, r = self._open()
            except (OSError, OnvifError, http.client.HTTPException) as e:
                self.connected = False
                self.errors += 1
                log.warning("ISAPI %s: %s", self.endpoint, e)
                if self.stop.sleep(bo.next_delay()):
                    return
                continue
            self.connected = True
            bo.reset()
            m = re.search(r'boundary="?([^";]+)"?', r.getheader("Content-Type", ""))
            parser = MultipartParser(m.group(1) if m else "boundary")
            try:
                while not self.stop.is_set():
                    chunk = r.read1(8192) if hasattr(r, "read1") else r.read(8192)
                    if not chunk:
                        break
                    for _hdrs, body in parser.feed(chunk):
                        ev = parse_hik_alert(body)
                        if ev is not None:
                            self.on_event(ev)
            except (OSError, http.client.HTTPException) as e:
                log.warning("ISAPI stream %s dropped: %s", self.endpoint, e)
            finally:
                self.connected = False
                c.close()


# ---------------------------------------------------------------- ONVIF PullPoint ------------
def _simple_items(el: ET.Element | None) -> dict[str, str]:
    if el is None:
        return {}
    return {i.get("Name", ""): i.get("Value", "") for i in find_all(el, "SimpleItem")}


def parse_pull_messages(root: ET.Element) -> list[NativeEvent]:
    out = []
    for nm in find_all(root, "NotificationMessage"):
        topic = text(nm, "Topic") or ""
        msg = None
        for e in nm.iter():
            if local(e.tag) == "Message" and e.get("UtcTime"):
                msg = e
                break
        if msg is None:
            continue
        src = _simple_items(find(msg, "Source"))
        data = _simple_items(find(msg, "Data"))
        op = msg.get("PropertyOperation", "")
        truthy = [v for v in data.values() if v.lower() in ("true", "1")]
        state = "active" if truthy else ("inactive" if data else op.lower() or "event")
        et = topic.split(":", 1)[-1] if topic else "unknown"
        out.append(NativeEvent(vendor="ONVIF", event_type=et, state=state, at=_parse_time(msg.get("UtcTime")),
                               topic=topic, source=src, data=data,
                               channel=src.get("VideoSourceConfigurationToken") or src.get("VideoSource")
                               or src.get("Source"), description=op or None))
    return out


def onvif_forwardable(ev: NativeEvent, allowed_types: list[str] | None) -> bool:
    if ev.description == "Initialized":  # state dump at subscription start, not a new event
        return False
    if ev.state != "active":
        return False
    if allowed_types:
        return any(t.lower() in (ev.topic or ev.event_type).lower() for t in allowed_types)
    return True


class PullPointSubscriber:
    def __init__(self, client: OnvifClient, on_event: Callable[[NativeEvent], None], stop: StopFlag,
                 termination: str = "PT600S", pull_timeout: str = "PT10S"):
        self.client = client
        self.on_event = on_event
        self.stop = stop
        self.termination = termination
        self.pull_timeout = pull_timeout
        self.address: str | None = None
        self.connected = False
        self.errors = 0

    def _wsa(self, action: str) -> str:
        return (f'<wsa:Action s:mustUnderstand="1">{action}</wsa:Action>'
                f"<wsa:MessageID>urn:uuid:{uuid.uuid4()}</wsa:MessageID>"
                f'<wsa:To s:mustUnderstand="1">{self.address}</wsa:To>')

    def subscribe(self) -> str:
        self.client.sync_time()
        if not self.client.events_xaddr:
            self.client.get_capabilities()
        if not self.client.events_xaddr:
            raise OnvifError("device has no events service")
        root = self.client.call(
            self.client.events_xaddr,
            f"<tev:CreatePullPointSubscription><tev:InitialTerminationTime>{self.termination}"
            "</tev:InitialTerminationTime></tev:CreatePullPointSubscription>",
            f"{NS['tev']}/EventPortType/CreatePullPointSubscriptionRequest")
        ref = find(root, "SubscriptionReference")
        addr = text(ref, "Address") if ref is not None else None
        if not addr:
            raise OnvifError("CreatePullPointSubscription returned no address")
        self.address = addr
        return addr

    def pull(self) -> list[NativeEvent]:
        action = f"{NS['tev']}/PullPointSubscription/PullMessagesRequest"
        root = self.client.call(self.address, f"<tev:PullMessages><tev:Timeout>{self.pull_timeout}</tev:Timeout>"
                                "<tev:MessageLimit>32</tev:MessageLimit></tev:PullMessages>", action,
                                extra_header=self._wsa(action), timeout=30)
        return parse_pull_messages(root)

    def renew(self) -> None:
        action = "http://docs.oasis-open.org/wsn/bw-2/SubscriptionManager/RenewRequest"
        self.client.call(self.address, f"<wsnt:Renew><wsnt:TerminationTime>{self.termination}"
                         "</wsnt:TerminationTime></wsnt:Renew>", action, extra_header=self._wsa(action))

    def unsubscribe(self) -> None:
        if not self.address:
            return
        action = "http://docs.oasis-open.org/wsn/bw-2/SubscriptionManager/UnsubscribeRequest"
        try:
            self.client.call(self.address, "<wsnt:Unsubscribe/>", action, extra_header=self._wsa(action))
        except OnvifError:
            pass
        self.address = None

    def run(self) -> None:
        import time

        bo = Backoff(1.0, 60.0)
        while not self.stop.is_set():
            try:
                self.subscribe()
                self.connected = True
                bo.reset()
                renew_at = time.monotonic() + 240
                while not self.stop.is_set():
                    for ev in self.pull():
                        self.on_event(ev)
                    if time.monotonic() >= renew_at:
                        self.renew()
                        renew_at = time.monotonic() + 240
            except OnvifError as e:
                self.errors += 1
                log.warning("ONVIF events %s: %s", self.client.device_xaddr, e)
            finally:
                self.connected = False
                self.unsubscribe()
            if self.stop.sleep(bo.next_delay()):
                return


# ---------------------------------------------------------------- manager -------------------
class NativeEventsManager:
    """One adapter per distinct endpoint; routes events to the camera(s) configured for them."""

    def __init__(self, *, gateway_id: str, streams, sink: Callable[[dict], None], stop: StopFlag):
        self.gateway_id = gateway_id
        self.streams = streams
        self.sink = sink
        self.stop = stop
        self.cooldown = Cooldown()
        self.adapters: dict[str, Any] = {}
        self.threads: dict[str, threading.Thread] = {}
        self.routes: dict[str, list[tuple[Any, dict]]] = {}
        self.forwarded = 0
        self._stops: dict[str, StopFlag] = {}

    timezone = "UTC"

    def apply(self, cameras, timezone: str = "UTC") -> None:
        self.timezone = timezone
        routes: dict[str, list[tuple[Any, dict]]] = {}
        for cam in cameras:
            ne = cam.native_events
            binding = next((b for b in cam.rules if b.rule_code == "NVR_NATIVE_EVENT"), None)
            if not ne or binding is None:
                continue
            kind = str(ne.get("kind", "")).upper()
            ep = str(ne.get("endpoint", "")).rstrip("/")
            if kind not in ("HIKVISION_ISAPI", "ONVIF_PULLPOINT") or not ep or "@" in ep:
                log.warning("camera %s: bad nativeEvents config %r", cam.camera_id, ne)
                continue
            routes.setdefault(f"{kind}|{ep}|{ne.get('credentialsRef') or cam.stream_ref}", []).append((cam, ne))
        self.routes = routes
        for key in list(self.adapters):
            if key not in routes:
                self._stops.pop(key).set()
                self.adapters.pop(key)
                self.threads.pop(key, None)
        for key in routes:
            if key not in self.adapters:
                self._start(key)

    def _start(self, key: str) -> None:
        kind, ep, cref = key.split("|", 2)
        entry = self.streams.get(cref) if self.streams is not None and cref else None
        user, pw = (entry.username, entry.password) if entry else (None, None)
        stop = StopFlag()
        self._stops[key] = stop

        def on_event(ev: NativeEvent, key=key) -> None:
            self.handle(key, ev)

        if kind == "HIKVISION_ISAPI":
            ad = IsapiAlertStream(ep, user, pw, on_event, stop)
        else:
            ad = PullPointSubscriber(OnvifClient(ep, user, pw), on_event, stop)
        self.adapters[key] = ad
        t = threading.Thread(target=ad.run, name=f"native-{kind.lower()}", daemon=True)
        self.threads[key] = t
        t.start()

    def handle(self, key: str, ev: NativeEvent) -> None:
        for cam, ne in self.routes.get(key, []):
            ch = ne.get("channel")
            if ch is not None and ev.channel is not None and str(ch) != str(ev.channel):
                continue
            ok = hik_forwardable(ev, ne.get("eventTypes")) if ev.vendor == "HIKVISION" else \
                onvif_forwardable(ev, ne.get("eventTypes"))
            if not ok:
                continue
            binding = next((b for b in cam.rules if b.rule_code == "NVR_NATIVE_EVENT"), None)
            if binding is None:
                continue
            if binding.schedule is not None and not binding.schedule.is_active(ev.at, self.timezone):
                continue
            if not self.cooldown.allow(cam.camera_id, ev.event_type, ev.at, binding.cooldown_sec):
                continue
            self.sink(normalise(ev, gateway_id=self.gateway_id, camera_id=cam.camera_id,
                                zone_id=ne.get("zoneId") or binding.zone_id))
            self.forwarded += 1

    def status(self) -> dict[str, bool]:
        return {k.split("|")[1]: bool(getattr(a, "connected", False)) for k, a in self.adapters.items()}

    def close(self) -> None:
        for s in self._stops.values():
            s.set()
