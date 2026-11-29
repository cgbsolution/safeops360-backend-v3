"""Native NVR/camera events: Hikvision ISAPI alertStream + ONVIF PullPoint, with synthetic samples
written for these tests (no vendor captures)."""

from datetime import datetime, timezone

from edge_agent.config_model import parse_payload
from edge_agent.native_events import (Cooldown, MultipartParser, NativeEventsManager, hik_forwardable, normalise,
                                      onvif_forwardable, parse_hik_alert, parse_pull_messages)
from edge_agent.onvif import parse_xml
from edge_agent.util import StopFlag

HIK_LINE = b"""<?xml version="1.0" encoding="UTF-8"?>
<EventNotificationAlert version="2.0" xmlns="http://www.isapi.org/ver20/XMLSchema">
<ipAddress>10.0.0.20</ipAddress><portNo>80</portNo><protocol>HTTP</protocol>
<channelID>3</channelID><dateTime>2026-11-30T15:31:02+05:30</dateTime><activePostCount>1</activePostCount>
<eventType>linedetection</eventType><eventState>active</eventState><eventDescription>linedetection alarm</eventDescription>
<DetectionRegionList><DetectionRegionEntry><regionID>1</regionID></DetectionRegionEntry></DetectionRegionList>
</EventNotificationAlert>"""

HIK_HEARTBEAT = b"""<?xml version="1.0" encoding="UTF-8"?>
<EventNotificationAlert version="2.0" xmlns="http://www.isapi.org/ver20/XMLSchema">
<ipAddress>10.0.0.20</ipAddress><channelID>1</channelID><dateTime>2026-11-30T15:31:05+05:30</dateTime>
<activePostCount>0</activePostCount><eventType>videoloss</eventType><eventState>inactive</eventState>
<eventDescription>videoloss alarm</eventDescription></EventNotificationAlert>"""

HIK_JSON = b'{"ipAddress":"10.0.0.20","channelID":2,"dateTime":"2026-11-30T15:32:00+05:30","eventType":"fielddetection","eventState":"active","eventDescription":"Intrusion"}'


def stream_bytes():
    parts = []
    for body, ctype, with_len in ((HIK_LINE, "application/xml", True), (HIK_HEARTBEAT, "application/xml", False),
                                  (HIK_JSON, "application/json", True)):
        hdr = f"--boundary\r\nContent-Type: {ctype}; charset=\"UTF-8\"\r\n"
        if with_len:
            hdr += f"Content-Length: {len(body)}\r\n"
        parts.append(hdr.encode() + b"\r\n" + body + b"\r\n")
    return b"".join(parts) + b"--boundary\r\n"


def test_isapi_multipart_parser_handles_arbitrary_chunking():
    data = stream_bytes()
    for chunk in (1, 7, 64, 4096):
        p = MultipartParser("boundary")
        bodies = []
        for i in range(0, len(data), chunk):
            bodies += [b for _, b in p.feed(data[i:i + chunk])]
        evs = [parse_hik_alert(b) for b in bodies]
        assert [e.event_type for e in evs] == ["linedetection", "videoloss", "fielddetection"], chunk


def test_isapi_alert_parsing_and_filtering():
    e = parse_hik_alert(HIK_LINE)
    assert e.vendor == "HIKVISION" and e.channel == "3" and e.state == "active"
    assert e.at == datetime(2026, 11, 30, 10, 1, 2, tzinfo=timezone.utc)
    assert e.data["regionID"] == "1"
    assert hik_forwardable(e, None)
    assert not hik_forwardable(parse_hik_alert(HIK_HEARTBEAT), None)          # keep-alive ignored
    assert hik_forwardable(parse_hik_alert(HIK_JSON), ["FieldDetection"])
    assert not hik_forwardable(e, ["fielddetection"])


PULL = b"""<?xml version="1.0" encoding="UTF-8"?>
<env:Envelope xmlns:env="http://www.w3.org/2003/05/soap-envelope" xmlns:tev="http://www.onvif.org/ver10/events/wsdl"
 xmlns:wsnt="http://docs.oasis-open.org/wsn/b-2" xmlns:tt="http://www.onvif.org/ver10/schema"
 xmlns:tns1="http://www.onvif.org/ver10/topics"><env:Body><tev:PullMessagesResponse>
 <tev:CurrentTime>2026-11-30T10:00:05Z</tev:CurrentTime><tev:TerminationTime>2026-11-30T10:10:05Z</tev:TerminationTime>
 <wsnt:NotificationMessage><wsnt:Topic Dialect="http://www.onvif.org/ver10/tev/topicExpression/ConcreteSet">tns1:RuleEngine/FieldDetector/ObjectsInside</wsnt:Topic>
  <wsnt:Message><tt:Message UtcTime="2026-11-30T10:00:03Z" PropertyOperation="Changed">
   <tt:Source><tt:SimpleItem Name="VideoSourceConfigurationToken" Value="vsc1"/><tt:SimpleItem Name="Rule" Value="Bay4Fence"/></tt:Source>
   <tt:Data><tt:SimpleItem Name="IsInside" Value="true"/></tt:Data></tt:Message></wsnt:Message></wsnt:NotificationMessage>
 <wsnt:NotificationMessage><wsnt:Topic>tns1:RuleEngine/FieldDetector/ObjectsInside</wsnt:Topic>
  <wsnt:Message><tt:Message UtcTime="2026-11-30T10:00:04Z" PropertyOperation="Changed">
   <tt:Source><tt:SimpleItem Name="VideoSourceConfigurationToken" Value="vsc1"/></tt:Source>
   <tt:Data><tt:SimpleItem Name="IsInside" Value="false"/></tt:Data></tt:Message></wsnt:Message></wsnt:NotificationMessage>
 <wsnt:NotificationMessage><wsnt:Topic>tns1:RuleEngine/CellMotionDetector/Motion</wsnt:Topic>
  <wsnt:Message><tt:Message UtcTime="2026-11-30T09:59:00Z" PropertyOperation="Initialized">
   <tt:Data><tt:SimpleItem Name="IsMotion" Value="true"/></tt:Data></tt:Message></wsnt:Message></wsnt:NotificationMessage>
</tev:PullMessagesResponse></env:Body></env:Envelope>"""


def test_onvif_pull_messages_parsing_and_filtering():
    evs = parse_pull_messages(parse_xml(PULL))
    assert len(evs) == 3
    on, off, init = evs
    assert on.event_type == "RuleEngine/FieldDetector/ObjectsInside" and on.state == "active"
    assert on.source["Rule"] == "Bay4Fence" and on.channel == "vsc1"
    assert onvif_forwardable(on, None) and onvif_forwardable(on, ["FieldDetector"])
    assert not onvif_forwardable(off, None)
    assert not onvif_forwardable(init, None)  # state dump at subscribe time


def test_normalised_event_shape_and_stable_key():
    e = parse_hik_alert(HIK_LINE)
    a = normalise(e, gateway_id="gw1", camera_id="cam1", zone_id="z1")
    b = normalise(parse_hik_alert(HIK_LINE), gateway_id="gw1", camera_id="cam1", zone_id="z1")
    assert a["idempotencyKey"] == b["idempotencyKey"]          # replay after reconnect = duplicate
    assert a["ruleCode"] == "NVR_NATIVE_EVENT" and a["source"] == "NVR_NATIVE"
    assert a["idempotencyKey"].startswith("gw1:cam1:")
    assert a["payload"]["nativeEvent"]["vendor"] == "HIKVISION"
    assert a["payload"]["nativeEvent"]["type"] == "linedetection"
    assert a["startedAt"] == a["endedAt"] == "2026-11-30T10:01:02.000Z"


def test_manager_routes_by_channel_with_cooldown():
    payload = {"schema": 1, "gatewayId": "gw1", "plantId": "p", "version": 1, "timezone": "UTC", "settings": {},
               "cameras": [
                   {"cameraId": "cam3", "streamRef": "nvr", "sampleFps": 3, "zones": [],
                    "rules": [{"bindingId": "n3", "ruleCode": "NVR_NATIVE_EVENT", "cooldownSec": 60}],
                    "nativeEvents": {"kind": "HIKVISION_ISAPI", "endpoint": "http://10.0.0.20", "channel": 3}},
                   {"cameraId": "cam2", "streamRef": "nvr", "sampleFps": 3, "zones": [], "rules": [],
                    "nativeEvents": {"kind": "HIKVISION_ISAPI", "endpoint": "http://10.0.0.20", "channel": 2}}]}
    cfg = parse_payload(payload)
    out = []
    m = NativeEventsManager(gateway_id="gw1", streams=None, sink=out.append, stop=StopFlag())
    m._start = lambda key: m.adapters.setdefault(key, object())  # no network in tests
    m.apply(cfg.cameras, cfg.timezone)
    key = next(iter(m.routes))
    m.handle(key, parse_hik_alert(HIK_LINE))
    m.handle(key, parse_hik_alert(HIK_LINE))       # inside cooldown
    m.handle(key, parse_hik_alert(HIK_JSON))       # channel 2 -> cam2, which has no NVR_NATIVE_EVENT binding
    assert [e["cameraId"] for e in out] == ["cam3"]


def test_cooldown_per_type():
    c = Cooldown()
    t = datetime(2026, 1, 1, tzinfo=timezone.utc)
    assert c.allow("c", "a", t, 60)
    assert not c.allow("c", "a", t.replace(second=30), 60)
    assert c.allow("c", "b", t.replace(second=30), 60)
    assert c.allow("c", "a", t.replace(minute=1, second=1), 60)
