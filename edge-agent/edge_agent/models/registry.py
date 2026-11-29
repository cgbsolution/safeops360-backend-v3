"""On-disk model registry keyed by `model_id@version`, with a SHA-256 check on every load.

Two stores are consulted: the read-only store baked into the image (EDGE_AGENT_BAKED_MODEL_DIR)
and the writable store on the data volume (EDGE_AGENT_MODEL_DIR); the writable one wins. Each
store has a `registry.json` mapping key -> entry. A file whose hash does not match its entry is
refused, so a corrupted or swapped weights file can never run silently.

Only these roles exist: `base` (person/vehicle/object), `ppe` (the PPE slot), `face` (privacy).
There is deliberately no way to register a test/fixture detector here; server config only ever
names models by key, and keys resolve through this registry.
"""

from __future__ import annotations

import json
import logging
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from edge_agent.util import atomic_write_json, sha256_file, utcnow, iso

log = logging.getLogger(__name__)

ROLES = ("base", "ppe", "face")


class ModelIntegrityError(RuntimeError):
    pass


@dataclass
class ModelEntry:
    modelId: str
    version: str
    role: str
    file: str
    sha256: str
    format: str
    labels: list[str]
    classMap: dict[str, str]
    license: str
    source: str = ""
    installedAt: str = ""
    inputRgb: bool | None = None
    normalize: str | None = None
    confThreshold: float | None = None
    blurModelVersion: str | None = None
    extra: dict[str, Any] = field(default_factory=dict)
    store: str = ""  # absolute directory (not persisted)

    @property
    def key(self) -> str:
        return f"{self.modelId}@{self.version}"

    @property
    def path(self) -> Path:
        return Path(self.store) / self.file

    @property
    def classes(self) -> list[str]:
        return sorted({c for c in self.classMap.values() if c})

    def to_json(self) -> dict[str, Any]:
        d = asdict(self)
        d.pop("store", None)
        return d


def _read(store: Path) -> dict[str, ModelEntry]:
    f = store / "registry.json"
    if not f.is_file():
        return {}
    try:
        raw = json.loads(f.read_text("utf-8"))
    except (OSError, json.JSONDecodeError) as e:
        log.error("model registry %s unreadable: %s", f, e)
        return {}
    out = {}
    for key, e in raw.get("models", {}).items():
        if e.get("role") not in ROLES:
            log.error("model registry %s: %s has unsupported role %r; ignored", f, key, e.get("role"))
            continue
        e = {k: v for k, v in e.items() if k in ModelEntry.__dataclass_fields__}
        entry = ModelEntry(**e)
        entry.store = str(store)
        out[key] = entry
    return out


class ModelRegistry:
    def __init__(self, writable: Path, baked: Path | None = None):
        self.writable = Path(writable)
        self.baked = Path(baked) if baked else None

    def entries(self) -> dict[str, ModelEntry]:
        out: dict[str, ModelEntry] = {}
        if self.baked and self.baked.is_dir():
            out.update(_read(self.baked))
        out.update(_read(self.writable))
        return out

    def get(self, key: str) -> ModelEntry | None:
        return self.entries().get(key)

    def by_role(self, role: str) -> list[ModelEntry]:
        return sorted((e for e in self.entries().values() if e.role == role),
                      key=lambda e: e.installedAt, reverse=True)

    def register(self, entry: ModelEntry) -> None:
        if entry.role not in ROLES:
            raise ValueError(f"role must be one of {ROLES}")
        self.writable.mkdir(parents=True, exist_ok=True)
        f = self.writable / "registry.json"
        raw = {"models": {}}
        if f.is_file():
            try:
                raw = json.loads(f.read_text("utf-8"))
            except json.JSONDecodeError:
                raw = {"models": {}}
        entry.installedAt = entry.installedAt or iso(utcnow())
        raw.setdefault("models", {})[entry.key] = entry.to_json()
        atomic_write_json(f, raw)

    def verify(self, entry: ModelEntry) -> Path:
        """Return the weights path after checking its SHA-256 against the registry entry."""
        p = entry.path
        if not p.is_file():
            raise ModelIntegrityError(f"{entry.key}: weights file missing at {p}")
        digest = sha256_file(p)
        if digest != entry.sha256:
            raise ModelIntegrityError(f"{entry.key}: SHA-256 mismatch (registry {entry.sha256[:12]}..., "
                                      f"file {digest[:12]}...); refusing to load")
        return p
