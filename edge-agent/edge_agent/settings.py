"""Local (gateway-side) settings: paths and environment switches.

Everything the *server* decides arrives in the config payload (config_sync). Everything here is
decided on site by whoever runs the container: where the data volume is, which detector to use,
TLS pinning, the licence file path. None of it is ever sent to the server.

Environment variables (all optional):

  EDGE_AGENT_DATA_DIR          data volume root (default /data in the image, ./.data from source)
  EDGE_AGENT_MODEL_DIR         writable model store (default <data>/models)
  EDGE_AGENT_BAKED_MODEL_DIR   read-only weights baked into the image (default /opt/edge-agent/models)
  EDGE_AGENT_LICENSE_FILE      signed licence file (default <data>/license/licence.lic)
  EDGE_AGENT_BASE_MODEL        model_id@version of the person/vehicle model (default: yolox_s on
                               CUDA, yolox_tiny on CPU)
  EDGE_AGENT_PPE_MODEL         model_id@version of an installed PPE model (default: newest installed)
  EDGE_AGENT_ORT_PROVIDERS     comma list to force ONNX Runtime providers (e.g. CPUExecutionProvider)
  EDGE_AGENT_ORT_THREADS       intra-op threads for CPU inference (default: physical cores)
  EDGE_AGENT_CA_FILE           extra CA bundle (PEM) to trust for the API
  EDGE_AGENT_PIN_SHA256        comma list of SHA-256 fingerprints of the server's leaf certificate
  EDGE_AGENT_TLS_VERIFY        "ca" (default) or "pin-only" (self-signed on-prem; requires a pin)
  EDGE_AGENT_ALLOW_INSECURE_HTTP=1   allow http:// API URLs (local development / tests ONLY)
  EDGE_AGENT_INSTALLATION_ID   compare against a licence's installationBinding (optional)
  EDGE_AGENT_CLIP_ENCODERS     preference list for clip encoders (default libvpx; GPL encoders are
                               always refused)
  EDGE_AGENT_CLIP_FPS          frames per second kept in the 20 s ring buffer for clips (default 5)
  EDGE_AGENT_LOG_LEVEL         INFO (default), DEBUG, ...
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path


def _env(name: str, default: str | None = None) -> str | None:
    v = os.environ.get(name)
    return v if v not in (None, "") else default


def _default_data_dir() -> Path:
    if Path("/data").is_dir() and os.access("/data", os.W_OK):
        return Path("/data")
    return Path(__file__).resolve().parent.parent / ".data"


@dataclass
class LocalSettings:
    data_dir: Path
    model_dir: Path
    baked_model_dir: Path
    license_file: Path
    base_model: str | None
    ppe_model: str | None
    ort_providers: list[str] | None
    ort_threads: int | None
    ca_file: str | None
    pin_sha256: list[str] = field(default_factory=list)
    tls_verify: str = "ca"
    allow_insecure_http: bool = False
    installation_id: str | None = None
    clip_encoders: list[str] = field(default_factory=lambda: ["libvpx"])
    clip_fps: float = 5.0
    log_level: str = "INFO"

    # ---- derived paths (all inside the data volume) ----
    @property
    def config_dir(self) -> Path:
        return self.data_dir / "config"

    @property
    def secrets_dir(self) -> Path:
        return self.data_dir / "secrets"

    @property
    def queue_db(self) -> Path:
        return self.data_dir / "queue" / "uplink.sqlite3"

    @property
    def spool_dir(self) -> Path:
        return self.data_dir / "spool"

    @property
    def streams_db(self) -> Path:
        return self.secrets_dir / "streams.sqlite3"

    @property
    def gateway_key_file(self) -> Path:
        return self.secrets_dir / "gateway.key"

    @property
    def device_file(self) -> Path:
        return self.secrets_dir / "device.json"

    @property
    def health_file(self) -> Path:
        return self.data_dir / "health.json"

    @property
    def state_dir(self) -> Path:
        return self.data_dir / "state"

    @property
    def license_state_file(self) -> Path:
        """Monotonic licence clock (high-water mark). Kept outside the licence directory, which
        may be mounted read-only."""
        return self.state_dir / "licence_clock.json"

    def ensure_dirs(self) -> None:
        for d in (self.data_dir, self.config_dir, self.secrets_dir, self.queue_db.parent,
                  self.spool_dir, self.model_dir, self.state_dir):
            d.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.secrets_dir, 0o700)
        except OSError:
            pass


def load_settings() -> LocalSettings:
    data_dir = Path(_env("EDGE_AGENT_DATA_DIR") or _default_data_dir())
    pins = [p.strip().replace(":", "").lower() for p in (_env("EDGE_AGENT_PIN_SHA256", "") or "").split(",") if p.strip()]
    providers = _env("EDGE_AGENT_ORT_PROVIDERS")
    threads = _env("EDGE_AGENT_ORT_THREADS")
    return LocalSettings(
        data_dir=data_dir,
        model_dir=Path(_env("EDGE_AGENT_MODEL_DIR") or data_dir / "models"),
        baked_model_dir=Path(_env("EDGE_AGENT_BAKED_MODEL_DIR") or "/opt/edge-agent/models"),
        license_file=Path(_env("EDGE_AGENT_LICENSE_FILE") or data_dir / "license" / "licence.lic"),
        base_model=_env("EDGE_AGENT_BASE_MODEL"),
        ppe_model=_env("EDGE_AGENT_PPE_MODEL"),
        ort_providers=[p.strip() for p in providers.split(",")] if providers else None,
        ort_threads=int(threads) if threads else None,
        ca_file=_env("EDGE_AGENT_CA_FILE"),
        pin_sha256=pins,
        tls_verify=(_env("EDGE_AGENT_TLS_VERIFY", "ca") or "ca").lower(),
        allow_insecure_http=_env("EDGE_AGENT_ALLOW_INSECURE_HTTP") == "1",
        installation_id=_env("EDGE_AGENT_INSTALLATION_ID"),
        clip_encoders=[c.strip() for c in (_env("EDGE_AGENT_CLIP_ENCODERS", "libvpx") or "libvpx").split(",") if c.strip()],
        clip_fps=float(_env("EDGE_AGENT_CLIP_FPS", "5") or 5),
        log_level=_env("EDGE_AGENT_LOG_LEVEL", "INFO") or "INFO",
    )
