"""Download pinned weights into the model store and verify SHA-256; install site-supplied models.

    python -m edge_agent.models.fetch                 # default set (YOLOX-s, YOLOX-tiny, YuNet)
    python -m edge_agent.models.fetch --model yolox_nano@0.1.1rc0
    edge-agent models fetch / models list / models verify
    edge-agent models install --file ppe.onnx --role ppe --classes no_helmet,helmet,vest,no_vest \
        --license "Apache-2.0 (weights + data reviewed by <name> on <date>)" --model-id site_ppe --version 1

Air-gapped sites: run `fetch` on a connected machine with `--dir`, carry the directory across,
and point EDGE_AGENT_MODEL_DIR at it (hashes are re-checked on every load), or use the image
with baked weights (docker/Dockerfile.* BAKE_MODELS=1, the default).
"""

from __future__ import annotations

import argparse
import logging
import os
import re
import shutil
import sys
import tempfile
import urllib.request
from pathlib import Path

from edge_agent.detector import PPE_SLOT_CLASSES
from edge_agent.models.catalog import CATALOG, OPTIONAL_PPE, defaults
from edge_agent.models.registry import ModelEntry, ModelRegistry
from edge_agent.util import sha256_file

log = logging.getLogger(__name__)


class FetchError(RuntimeError):
    pass


def _download(url: str, dest: Path, expected_sha: str, timeout: float = 120.0) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".dl.", dir=str(dest.parent))
    os.close(fd)
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "safeops-edge-agent-model-fetch"})
        with urllib.request.urlopen(req, timeout=timeout) as r, open(tmp, "wb") as f:  # noqa: S310 (https, pinned)
            shutil.copyfileobj(r, f, 1 << 20)
        got = sha256_file(tmp)
        if got != expected_sha:
            raise FetchError(f"SHA-256 mismatch for {url}: expected {expected_sha}, got {got}")
        os.chmod(tmp, 0o644)  # mkstemp makes 0600; weights must be readable by the non-root agent user
        os.replace(tmp, dest)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def fetch(keys: list[str], store: Path, force: bool = False) -> list[ModelEntry]:
    reg = ModelRegistry(store)
    out = []
    for key in keys:
        spec = CATALOG.get(key) or OPTIONAL_PPE.get(key)
        if spec is None:
            raise FetchError(f"{key} is not in the pinned catalogue ({', '.join(CATALOG)})")
        dest = store / spec["file"]
        if dest.is_file() and not force and sha256_file(dest) == spec["sha256"]:
            log.info("%s already present and verified", key)
        else:
            if not spec["url"].startswith("https://"):
                raise FetchError(f"{key}: refusing non-HTTPS URL")
            log.info("downloading %s from %s", key, spec["url"])
            _download(spec["url"], dest, spec["sha256"])
        entry = ModelEntry(
            modelId=spec["modelId"], version=spec["version"], role=spec["role"], file=spec["file"],
            sha256=spec["sha256"], format=spec["format"], labels=list(spec["labels"]),
            classMap=dict(spec["classMap"]), license=spec["license"], source=spec["source"],
            blurModelVersion=spec.get("blurModelVersion"),
        )
        reg.register(entry)
        entry.store = str(store)
        out.append(entry)
    return out


_COPYLEFT = re.compile(r"\b(A?GPL|AFFERO|COPYLEFT)\b", re.I)


def _parse_classes(spec: str) -> tuple[list[str], dict[str, str]]:
    """`no_helmet,helmet` or `head:no_helmet,hardhat:helmet,person:` (empty = ignore that label).
    Order = the model's output class order."""
    labels, cmap = [], {}
    for item in [s.strip() for s in spec.split(",") if s.strip()]:
        label, _, target = item.partition(":")
        target = target if ":" in item else label
        if target and target not in PPE_SLOT_CLASSES:
            raise FetchError(f"class {target!r} is not a PPE-slot class ({', '.join(PPE_SLOT_CLASSES)})")
        labels.append(label)
        cmap[label] = target
    if not any(cmap.values()):
        raise FetchError("no label maps to a PPE-slot class")
    return labels, cmap


def install(*, file: Path, role: str, classes: str, license_text: str, store: Path,
            model_id: str | None = None, version: str | None = None, fmt: str = "yolox",
            input_rgb: bool | None = None, normalize: str | None = None,
            conf_threshold: float | None = None, source: str = "") -> ModelEntry:
    """Register a site-supplied model in the PPE slot after basic safety checks: licence text is
    mandatory and must not be copyleft, the ONNX must load, and Ultralytics exports (which carry
    an AGPL licence in their metadata) are refused."""
    if role != "ppe":
        raise FetchError("only --role ppe can be installed from a file (base/face models come from "
                         "the pinned catalogue)")
    if not license_text or not license_text.strip():
        raise FetchError("--license is required: record the code, weights and training-data licence")
    if _COPYLEFT.search(license_text) and not re.search(r"\bLGPL\b", license_text, re.I):
        raise FetchError("copyleft licences (GPL/AGPL) are not allowed in the shipped product")
    file = Path(file)
    if not file.is_file():
        raise FetchError(f"{file} not found")
    labels, cmap = _parse_classes(classes)
    import onnxruntime as ort

    try:
        sess = ort.InferenceSession(str(file), providers=["CPUExecutionProvider"])
    except Exception as e:
        raise FetchError(f"{file} is not a loadable ONNX model: {e}") from e
    meta = sess.get_modelmeta()
    blob = " ".join([meta.producer_name or "", meta.description or "", meta.domain or "",
                     " ".join(f"{k}={v}" for k, v in (meta.custom_metadata_map or {}).items())])
    if re.search(r"ultralytics", blob, re.I) or _COPYLEFT.search(blob):
        raise FetchError("this ONNX file carries Ultralytics/AGPL metadata; it cannot be shipped "
                         "(non-negotiable #5)")
    sha = sha256_file(file)
    model_id = model_id or file.stem.replace("@", "_")
    version = version or sha[:8]
    dest_name = f"{model_id}@{version}.onnx"
    store.mkdir(parents=True, exist_ok=True)
    dest = store / dest_name
    if dest.resolve() != file.resolve():
        shutil.copyfile(file, dest)
    if sha256_file(dest) != sha:
        raise FetchError("copy verification failed")
    entry = ModelEntry(modelId=model_id, version=version, role=role, file=dest_name, sha256=sha,
                       format=fmt, labels=labels, classMap=cmap, license=license_text.strip(),
                       source=source or f"installed from {file.name}", inputRgb=input_rgb,
                       normalize=normalize, confThreshold=conf_threshold)
    ModelRegistry(store).register(entry)
    entry.store = str(store)
    return entry


def main(argv: list[str] | None = None) -> int:
    from edge_agent.settings import load_settings

    ap = argparse.ArgumentParser(prog="python -m edge_agent.models.fetch")
    ap.add_argument("--model", action="append", help="model_id@version (repeatable); default set if omitted")
    ap.add_argument("--all", action="store_true", help="include optional models (e.g. yolox_nano)")
    ap.add_argument("--dir", help="model store directory (default EDGE_AGENT_MODEL_DIR)")
    ap.add_argument("--force", action="store_true")
    a = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    store = Path(a.dir) if a.dir else load_settings().model_dir
    keys = a.model or (list(CATALOG) if a.all else defaults(False))
    try:
        for e in fetch(keys, store, force=a.force):
            print(f"{e.key:24s} {e.role:5s} {e.sha256}  {e.license}")
    except FetchError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
