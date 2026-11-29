"""`edge-agent` command line.

    edge-agent run                                   run the agent (container default)
    edge-agent enrol --api https://api.example --code VEC-XXXX-XXXX-XXXX
    edge-agent streams add --ref bay4-north --url rtsp://user:pass@10.0.0.5:554/Streaming/101
    edge-agent streams add --ref bay4-north --onvif 10.0.0.5 --username admin --password ... [--profile 0]
    edge-agent streams list | remove --ref bay4-north
    edge-agent discover [--timeout 3]
    edge-agent models fetch [--model id@ver] [--all] | list | verify
    edge-agent models install --file ppe.onnx --role ppe --classes no_helmet,helmet,vest,no_vest --license "..."
    edge-agent status | healthcheck | license
    edge-agent bench ... | replay ...                (same as python -m edge_agent.bench / .replay)
"""

from __future__ import annotations

import argparse
import getpass
import json
import logging
import sys
import time
from pathlib import Path

from edge_agent import AGENT_VERSION
from edge_agent.settings import load_settings


def _log(level: str) -> None:
    logging.basicConfig(level=getattr(logging, level.upper(), logging.INFO),
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")


def cmd_run(a, s) -> int:
    from edge_agent.main import run

    return run(s)


def cmd_enrol(a, s) -> int:
    from edge_agent.health import hardware_info
    from edge_agent.transport import ApiError, TransportError
    from edge_agent.uplink import enrol, transport_kwargs

    s.ensure_dirs()
    if s.device_file.is_file() and not a.force:
        print(f"already enrolled ({s.device_file}); use --force to re-enrol with a new code", file=sys.stderr)
        return 2
    try:
        creds = enrol(a.api, a.code, hardware=hardware_info(), device_file=s.device_file,
                      transport_kw=transport_kwargs(s))
    except ApiError as e:
        print(f"enrolment refused: {e} (codes are single-use and expire after 24 h)", file=sys.stderr)
        return 3
    except (TransportError, ValueError) as e:
        print(f"enrolment failed: {e}", file=sys.stderr)
        return 3
    print(f"enrolled gateway {creds.gateway_id} (plant {creds.plant_id}); token {creds.token_prefix}... "
          f"stored in {s.device_file} (0600)")
    return 0


def _streams(s):
    from edge_agent.streams import StreamTable

    s.ensure_dirs()
    return StreamTable(s.streams_db, s.gateway_key_file)


def cmd_streams(a, s) -> int:
    t = _streams(s)
    if a.streams_cmd == "add":
        url = a.url
        password = a.password
        if a.username and password is None and not a.url:
            password = getpass.getpass("camera password: ")
        if a.onvif:
            from edge_agent.onvif import OnvifClient

            c = OnvifClient(a.onvif, a.username, password)
            url, prof = c.resolve_stream(a.profile)
            print(f"ONVIF profile {prof.name!r} ({prof.encoding} {prof.width}x{prof.height})")
        if not url:
            print("--url or --onvif is required", file=sys.stderr)
            return 2
        e = t.put(a.ref, url, username=a.username, password=password, note=a.note)
        print(f"stored {a.ref}: {e.masked}")
    elif a.streams_cmd == "list":
        rows = t.list_masked()
        for ref, masked, updated in rows:
            print(f"{ref:24s} {masked}   (updated {updated})")
        if not rows:
            print("no streams configured")
    elif a.streams_cmd == "remove":
        print("removed" if t.remove(a.ref) else "not found")
    return 0


def cmd_discover(a, s) -> int:
    from edge_agent.onvif import ws_discovery

    devs = ws_discovery(timeout=a.timeout, interface_ip=a.interface)
    for d in devs:
        print(f"{', '.join(d.xaddrs):48s} name={d.name or '-'} hardware={d.hardware or '-'}")
    if not devs:
        print("no ONVIF devices answered (multicast blocked? use --interface <gateway IP>)")
    return 0


def cmd_models(a, s) -> int:
    from edge_agent.models.fetch import FetchError, fetch, install
    from edge_agent.models.registry import ModelIntegrityError, ModelRegistry
    from edge_agent.models.catalog import CATALOG, defaults

    reg = ModelRegistry(s.model_dir, s.baked_model_dir)
    try:
        if a.models_cmd == "fetch":
            keys = a.model or (list(CATALOG) if a.all else defaults(False))
            for e in fetch(keys, s.model_dir, force=a.force):
                print(f"{e.key:24s} {e.role:5s} sha256={e.sha256} licence={e.license}")
        elif a.models_cmd == "list":
            for k, e in sorted(reg.entries().items()):
                print(f"{k:28s} role={e.role:5s} classes={','.join(e.classes)} licence={e.license} store={e.store}")
            if not reg.by_role("ppe"):
                print("(no PPE model installed: PPE rules report UNAVAILABLE)")
        elif a.models_cmd == "verify":
            bad = 0
            for k, e in sorted(reg.entries().items()):
                try:
                    reg.verify(e)
                    print(f"OK   {k}")
                except ModelIntegrityError as ex:
                    bad += 1
                    print(f"FAIL {k}: {ex}")
            return 1 if bad else 0
        elif a.models_cmd == "install":
            e = install(file=Path(a.file), role=a.role, classes=a.classes, license_text=a.license, store=s.model_dir,
                        model_id=a.model_id, version=a.version, fmt=a.format,
                        input_rgb=True if a.rgb else None, normalize=a.normalize, conf_threshold=a.conf,
                        source=a.source or "")
            print(f"installed {e.key} role={e.role} classes={e.classes} sha256={e.sha256}")
            print("restart the agent to load it; PPE rules become AVAILABLE for the classes it provides")
    except (FetchError, ModelIntegrityError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    return 0


def cmd_status(a, s) -> int:
    if not s.health_file.is_file():
        print("no health file yet (agent not started?)")
        return 1
    print(s.health_file.read_text("utf-8"))
    return 0


def cmd_healthcheck(a, s) -> int:
    """Container HEALTHCHECK: healthy when the agent wrote its health file in the last 3 minutes.
    (Detection keeps running when the server is unreachable or the licence is locked; those are
    reported in the file, not treated as container failures.)"""
    try:
        age = time.time() - s.health_file.stat().st_mtime
    except OSError:
        return 1
    return 0 if age < 180 else 1


def cmd_license(a, s) -> int:
    from edge_agent.license import LicenseManager

    s.ensure_dirs()
    m = LicenseManager(s.license_file, s.license_state_file, installation_id=s.installation_id)
    print(json.dumps({"file": str(s.license_file), **m.state.summary()}, indent=2))
    return 0 if m.state.operational else 1


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="edge-agent", description="SafeOps Vision Edge Agent")
    ap.add_argument("--version", action="version", version=AGENT_VERSION)
    ap.add_argument("--log-level", default=None)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("run", help="run the agent")
    p = sub.add_parser("enrol", help="swap a one-time enrolment code for the device token")
    p.add_argument("--api", required=True, help="backend origin, e.g. https://safeops-server.example.com")
    p.add_argument("--code", required=True)
    p.add_argument("--force", action="store_true")
    p = sub.add_parser("streams", help="gateway-local encrypted stream table")
    ss = p.add_subparsers(dest="streams_cmd", required=True)
    q = ss.add_parser("add")
    q.add_argument("--ref", required=True)
    q.add_argument("--url")
    q.add_argument("--onvif", help="device address or XAddr to resolve the RTSP URI from")
    q.add_argument("--profile", default="0")
    q.add_argument("--username")
    q.add_argument("--password")
    q.add_argument("--note")
    ss.add_parser("list")
    q = ss.add_parser("remove")
    q.add_argument("--ref", required=True)
    p = sub.add_parser("discover", help="ONVIF WS-Discovery probe")
    p.add_argument("--timeout", type=float, default=3.0)
    p.add_argument("--interface")
    p = sub.add_parser("models", help="model store")
    ms = p.add_subparsers(dest="models_cmd", required=True)
    q = ms.add_parser("fetch")
    q.add_argument("--model", action="append")
    q.add_argument("--all", action="store_true")
    q.add_argument("--force", action="store_true")
    ms.add_parser("list")
    ms.add_parser("verify")
    q = ms.add_parser("install", help="install a site-supplied PPE model into the PPE slot")
    q.add_argument("--file", required=True)
    q.add_argument("--role", required=True, choices=["ppe"])
    q.add_argument("--classes", required=True, help="output labels in order, e.g. no_helmet,helmet or head:no_helmet")
    q.add_argument("--license", required=True, help="code + weights + training-data licence, as reviewed")
    q.add_argument("--model-id")
    q.add_argument("--version")
    q.add_argument("--format", default="yolox", choices=["yolox", "xyxysc", "rtdetr"])
    q.add_argument("--rgb", action="store_true")
    q.add_argument("--normalize", choices=["none", "unit"])
    q.add_argument("--conf", type=float)
    q.add_argument("--source")
    sub.add_parser("status", help="print the local health file")
    sub.add_parser("healthcheck", help="exit 0 when the agent is alive (container HEALTHCHECK)")
    sub.add_parser("license", help="validate the licence file")
    sub.add_parser("bench", help="gateway sizing bench (see python -m edge_agent.bench --help)", add_help=False)
    sub.add_parser("replay", help="replay a recorded file (see python -m edge_agent.replay --help)", add_help=False)
    return ap


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] in ("bench", "replay"):
        if argv[0] == "bench":
            from edge_agent.bench import main as bench_main

            return bench_main(argv[1:])
        from edge_agent.replay import main as replay_main

        return replay_main(argv[1:])
    a = build_parser().parse_args(argv)
    s = load_settings()
    _log(a.log_level or s.log_level)
    handlers = {"run": cmd_run, "enrol": cmd_enrol, "streams": cmd_streams, "discover": cmd_discover,
                "models": cmd_models, "status": cmd_status, "healthcheck": cmd_healthcheck, "license": cmd_license}
    return handlers[a.cmd](a, s)


if __name__ == "__main__":
    sys.exit(main())
