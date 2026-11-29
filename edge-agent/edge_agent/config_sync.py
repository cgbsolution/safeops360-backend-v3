"""Config sync: `GET /api/vision/edge/config?have=N` at start and every `configPollSec`.

* The last good config is cached on disk (`<data>/config/current.json`, atomic replace) and loaded
  at start-up, so the agent detects with the cached config when the server is unreachable or the
  site is offline.
* A new version is validated completely (config_model.parse_payload) BEFORE it is applied; a bad
  payload is rejected and the running config stays. Apply is atomic from the cameras' view: each
  camera worker swaps its whole rule engine between two frames.
* The applied version is reported as `configVersion` on the next heartbeat.
"""

from __future__ import annotations

import json
import logging
import threading
import time
from pathlib import Path
from typing import Callable

from edge_agent.config_model import ConfigError, GatewayConfig, parse_payload
from edge_agent.transport import ApiError, TransportError
from edge_agent.util import StopFlag, atomic_write_json

log = logging.getLogger(__name__)


class ConfigSync:
    def __init__(self, api, cache_dir: Path, on_apply: Callable[[GatewayConfig], None],
                 stop: StopFlag | None = None):
        self.api = api
        self.cache_file = Path(cache_dir) / "current.json"
        self.on_apply = on_apply
        self.stop = stop or StopFlag()
        self.current: GatewayConfig | None = None
        self.last_error: str | None = None
        self.last_ok_at: float | None = None
        self.poll_sec = 300.0
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None

    @property
    def version(self) -> int | None:
        return self.current.version if self.current else None

    def load_cached(self) -> GatewayConfig | None:
        if not self.cache_file.is_file():
            return None
        try:
            raw = json.loads(self.cache_file.read_text("utf-8"))
            cfg = parse_payload(raw["payload"])
        except (OSError, ValueError, KeyError, ConfigError) as e:
            log.error("cached config unusable (%s); waiting for the server", e)
            return None
        self._apply(cfg, raw, persist=False)
        log.info("running on cached config v%s", cfg.version)
        return cfg

    def _apply(self, cfg: GatewayConfig, raw: dict, persist: bool) -> None:
        with self._lock:
            self.on_apply(cfg)
            self.current = cfg
            self.poll_sec = cfg.settings.config_poll_sec
            if persist:
                atomic_write_json(self.cache_file, raw)

    def poll_once(self) -> bool:
        """Returns True when a new config was applied."""
        try:
            r = self.api.config(self.version)
        except (TransportError, ApiError) as e:
            self.last_error = str(e)
            log.warning("config poll failed (%s); keeping config v%s", e, self.version)
            return False
        self.last_ok_at = time.time()
        if r.get("unchanged"):
            self.last_error = None
            return False
        payload = r.get("payload")
        try:
            cfg = parse_payload(payload)
        except (ConfigError, ValueError, TypeError) as e:
            self.last_error = f"config v{r.get('version')} rejected: {e}"
            log.error("%s; keeping v%s", self.last_error, self.version)
            return False
        if self.current is not None and cfg.version <= self.current.version and cfg.raw == self.current.raw:
            return False
        try:
            self._apply(cfg, {"version": r.get("version"), "publishedAt": r.get("publishedAt"), "payload": payload},
                        persist=True)
        except Exception as e:
            self.last_error = f"config v{cfg.version} failed to apply: {e}"
            log.exception("config apply failed; previous config stays")
            return False
        self.last_error = None
        log.info("applied config v%s (%d camera(s))", cfg.version, len(cfg.cameras))
        return True

    def run(self) -> None:
        while not self.stop.is_set():
            self.poll_once()
            if self.stop.sleep(self.poll_sec):
                break

    def start(self) -> None:
        self._thread = threading.Thread(target=self.run, name="config-sync", daemon=True)
        self._thread.start()
