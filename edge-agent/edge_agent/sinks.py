"""Where pipeline output goes: the SQLite queue (live) or JSONL files (replay)."""

from __future__ import annotations

import json
import threading
from pathlib import Path

from edge_agent.evidence import Artifact, ext_for, spool_write
from edge_agent.store import Store


class QueueSink:
    """Live agent: events -> store; evidence -> spool file (already blurred) + store row."""

    def __init__(self, store: Store, spool_dir: Path):
        self.store = store
        self.spool_dir = Path(spool_dir)
        self.spool_dir.mkdir(parents=True, exist_ok=True)

    def event(self, ev: dict) -> None:
        self.store.add_event(ev)

    def evidence(self, *, idempotency_key, command_id, rule_code, artifact: Artifact, blur_version: str) -> int:
        meta = artifact.meta(idempotency_key=idempotency_key, command_id=command_id, blur_version=blur_version)
        ref = (idempotency_key or command_id or "x").rsplit(":", 1)[-1]
        name = f"{ref}-{artifact.kind.lower()}.{ext_for(artifact.mime)}"
        path = spool_write(self.spool_dir, name, artifact.data)
        return self.store.add_evidence(idem=idempotency_key, command_id=command_id, rule_code=rule_code,
                                       kind=artifact.kind, mime=artifact.mime, meta=meta, path=str(path),
                                       nbytes=len(artifact.data))


class JsonlSink:
    """Replay: write exactly what would have been uplinked. Events -> `events.jsonl`; evidence
    manifests (the multipart `meta` + mime + byte count) -> `<events>.evidence.jsonl`; evidence
    bytes -> `evidence_dir` when given."""

    def __init__(self, events_path: Path, manifest_path: Path | None = None, evidence_dir: Path | None = None):
        self.events_path = Path(events_path)
        self.manifest_path = Path(manifest_path) if manifest_path else self.events_path.with_suffix(".evidence.jsonl")
        self.evidence_dir = Path(evidence_dir) if evidence_dir else None
        self.events_path.parent.mkdir(parents=True, exist_ok=True)
        self._ev = open(self.events_path, "w", encoding="utf-8")
        self._mf = open(self.manifest_path, "w", encoding="utf-8")
        self._lock = threading.Lock()
        self.events: list[dict] = []
        self.manifests: list[dict] = []
        if self.evidence_dir:
            self.evidence_dir.mkdir(parents=True, exist_ok=True)

    def event(self, ev: dict) -> None:
        with self._lock:
            self.events.append(ev)
            self._ev.write(json.dumps(ev, sort_keys=True) + "\n")
            self._ev.flush()

    def evidence(self, *, idempotency_key, command_id, rule_code, artifact: Artifact, blur_version: str) -> None:
        meta = artifact.meta(idempotency_key=idempotency_key, command_id=command_id, blur_version=blur_version)
        rec = {"meta": meta, "mime": artifact.mime, "bytes": len(artifact.data), "ruleCode": rule_code}
        if self.evidence_dir:
            ref = (idempotency_key or command_id or "x").rsplit(":", 1)[-1]
            p = self.evidence_dir / f"{ref}-{artifact.kind.lower()}.{ext_for(artifact.mime)}"
            p.write_bytes(artifact.data)
            rec["file"] = str(p)
        with self._lock:
            self.manifests.append(rec)
            self._mf.write(json.dumps(rec, sort_keys=True) + "\n")
            self._mf.flush()

    def close(self) -> None:
        self._ev.close()
        self._mf.close()
