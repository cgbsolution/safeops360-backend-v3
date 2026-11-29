"""Encrypted stream table + ONVIF (digest, discovery parsing, SOAP flow against a local fake camera)."""

import base64
import hashlib
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from edge_agent.onvif import (OnvifClient, password_digest, parse_probe_matches, probe_message, security_header)
from edge_agent.streams import StreamTable


def test_stream_table_encrypts_and_masks(tmp_path):
    t = StreamTable(tmp_path / "s.db", tmp_path / "gateway.key")
    e = t.put("bay4-north", "rtsp://admin:S3cr3t!@10.0.0.5:554/Streaming/Channels/101")
    assert e.masked == "rtsp://***:***@10.0.0.5:554/Streaming/Channels/101"
    raw = b"".join(bytes(r[1]) for r in t.raw_rows()) + "".join(r[2] for r in t.raw_rows()).encode()
    assert b"S3cr3t" not in raw and b"admin" not in raw
    assert b"S3cr3t" not in (tmp_path / "s.db").read_bytes()
    got = StreamTable(tmp_path / "s.db", tmp_path / "gateway.key").get("bay4-north")
    assert got.url_with_credentials() == "rtsp://admin:S3cr3t%21@10.0.0.5:554/Streaming/Channels/101"
    assert t.list_masked()[0][1].startswith("rtsp://***:***@")
    # a different gateway key cannot read it
    other = StreamTable(tmp_path / "s.db", tmp_path / "other.key")
    with pytest.raises(RuntimeError):
        other.get("bay4-north")


def test_stream_ref_must_be_opaque(tmp_path):
    t = StreamTable(tmp_path / "s.db", tmp_path / "k")
    with pytest.raises(ValueError):
        t.put("rtsp://a:b@h/x", "rtsp://h/x")


def test_ws_security_password_digest_vector():
    nonce = b"0123456789abcdef"
    created = "2026-11-30T10:00:00.000Z"
    expected = base64.b64encode(hashlib.sha1(nonce + created.encode() + b"pass").digest()).decode()
    assert password_digest(nonce, created, "pass") == expected
    hdr = security_header("admin", "pass", nonce=nonce)
    assert "PasswordDigest" in hdr and base64.b64encode(nonce).decode() in hdr and "pass<" not in hdr


PROBE_MATCH = b"""<?xml version="1.0" encoding="UTF-8"?>
<SOAP-ENV:Envelope xmlns:SOAP-ENV="http://www.w3.org/2003/05/soap-envelope"
  xmlns:wsa="http://schemas.xmlsoap.org/ws/2004/08/addressing" xmlns:d="http://schemas.xmlsoap.org/ws/2005/04/discovery"
  xmlns:dn="http://www.onvif.org/ver10/network/wsdl"><SOAP-ENV:Body><d:ProbeMatches><d:ProbeMatch>
  <wsa:EndpointReference><wsa:Address>urn:uuid:4a5b-test</wsa:Address></wsa:EndpointReference>
  <d:Types>dn:NetworkVideoTransmitter</d:Types>
  <d:Scopes>onvif://www.onvif.org/name/BAY4_NORTH onvif://www.onvif.org/hardware/TEST-CAM-1</d:Scopes>
  <d:XAddrs>http://10.0.0.5/onvif/device_service</d:XAddrs><d:MetadataVersion>1</d:MetadataVersion>
</d:ProbeMatch></d:ProbeMatches></SOAP-ENV:Body></SOAP-ENV:Envelope>"""


def test_discovery_parsing():
    assert b"NetworkVideoTransmitter" in probe_message("uuid:x")
    devs = parse_probe_matches(PROBE_MATCH)
    assert len(devs) == 1 and devs[0].xaddrs == ["http://10.0.0.5/onvif/device_service"]
    assert devs[0].name == "BAY4_NORTH" and devs[0].hardware == "TEST-CAM-1"


def test_xml_with_entities_refused():
    from edge_agent.onvif import OnvifError, parse_xml

    with pytest.raises(OnvifError):
        parse_xml(b'<!DOCTYPE x [<!ENTITY a "aaaa">]><x>&a;</x>')


ENV = ('<?xml version="1.0"?><s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope" '
       'xmlns:tds="http://www.onvif.org/ver10/device/wsdl" xmlns:trt="http://www.onvif.org/ver10/media/wsdl" '
       'xmlns:tt="http://www.onvif.org/ver10/schema"><s:Body>{}</s:Body></s:Envelope>')


class _Cam(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"])).decode()
        self.server.seen.append(body)
        port = self.server.server_address[1]
        if "GetSystemDateAndTime" in body:
            r = ENV.format("<tds:GetSystemDateAndTimeResponse><tds:SystemDateAndTime><tt:UTCDateTime><tt:Time>"
                           "<tt:Hour>10</tt:Hour><tt:Minute>0</tt:Minute><tt:Second>0</tt:Second></tt:Time><tt:Date>"
                           "<tt:Year>2026</tt:Year><tt:Month>11</tt:Month><tt:Day>30</tt:Day></tt:Date></tt:UTCDateTime>"
                           "</tds:SystemDateAndTime></tds:GetSystemDateAndTimeResponse>")
        elif "PasswordDigest" not in body:
            self.send_response(400)
            self.end_headers()
            self.wfile.write(ENV.format("<s:Fault><s:Reason><s:Text>NotAuthorized</s:Text></s:Reason></s:Fault>").encode())
            return
        elif "GetCapabilities" in body:
            r = ENV.format(f"<tds:GetCapabilitiesResponse><tds:Capabilities><tt:Media><tt:XAddr>http://127.0.0.1:{port}"
                           "/onvif/media</tt:XAddr></tt:Media><tt:Events><tt:XAddr>http://127.0.0.1:{port}/onvif/events"
                           "</tt:XAddr></tt:Events></tds:Capabilities></tds:GetCapabilitiesResponse>")
        elif "GetProfiles" in body:
            r = ENV.format('<trt:GetProfilesResponse><trt:Profiles token="main"><tt:Name>MainStream</tt:Name>'
                           "<tt:VideoEncoderConfiguration><tt:Encoding>H264</tt:Encoding><tt:Resolution><tt:Width>1920"
                           "</tt:Width><tt:Height>1080</tt:Height></tt:Resolution></tt:VideoEncoderConfiguration>"
                           '</trt:Profiles><trt:Profiles token="sub"><tt:Name>SubStream</tt:Name></trt:Profiles>'
                           "</trt:GetProfilesResponse>")
        elif "GetStreamUri" in body:
            tok = "sub" if ">sub<" in body else "main"
            r = ENV.format(f"<trt:GetStreamUriResponse><trt:MediaUri><tt:Uri>rtsp://10.0.0.5:554/{tok}</tt:Uri>"
                           "</trt:MediaUri></trt:GetStreamUriResponse>")
        else:
            r = ENV.format("")
        data = r.encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/soap+xml")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def test_onvif_profiles_and_stream_uri_with_digest():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Cam)
    srv.seen = []
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        c = OnvifClient(f"127.0.0.1:{srv.server_address[1]}", "admin", "pass")
        uri, prof = c.resolve_stream(0)
        assert uri == "rtsp://10.0.0.5:554/main" and prof.encoding == "H264" and prof.width == 1920
        uri, prof = c.resolve_stream("SubStream")
        assert uri.endswith("/sub")
        assert c.events_xaddr.endswith("/onvif/events")
        # the password itself never appears on the wire, only its digest
        assert all("pass<" not in b and ">pass" not in b for b in srv.seen)
    finally:
        srv.shutdown()
