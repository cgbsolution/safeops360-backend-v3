"""SafeOps Vision Edge Agent.

Runs on site next to the cameras: sample -> detect (ONNX Runtime) -> track -> zones/rules ->
episode -> face blur -> evidence -> SQLite store-and-forward -> HTTPS uplink to SafeOps360.

Contract: safeops_360/docs/vision/ARCHITECTURE.md section 4. This package must not import the
backend's `app` package; it speaks only the published HTTP contract.
"""

__version__ = "1.0.0"
AGENT_VERSION = __version__
