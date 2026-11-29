"""SafeOps Vision — camera findings → reviewable candidates → observations.

See docs/vision/ARCHITECTURE.md (safeops_360 repo). Module map:

  access.py         permission codes + plant-scope helpers (shared)
  settings.py       VisionSettings / VisionPlantSettings resolution, air-gap switch (shared)
  hooks.py          the seam between the edge-facing ingest and the server pipeline (shared)
  device_auth.py    enrolment codes, device tokens (core)
  config_publish.py gateway config payload build / diff / version (core)
  geometry.py       polygon validation, foot point, normalised maths (core; pure)
  evidence.py       evidence storage + signed URLs + access log (core)
  aggregator.py     events → candidates (pipeline)
  context.py        PTW / LOTO / HIRA context snapshot + context rules (pipeline)
  templates.py      deterministic observation drafts per rule (pipeline; pure)
  promotion.py      candidate → Observation through the existing create path (pipeline)
  review.py         review / merge / bulk-reject (pipeline)
  escalation.py     real-time escalation + ack window (pipeline)
  performance.py    daily rollup, precision, auto-promote state machine (pipeline)
  enrichment.py     optional VLM enrichment (pipeline; never constructed when air-gapped)
  patrol.py         virtual safety walk (pipeline)
  retention.py      evidence / raw-event retention with holds (pipeline)
  jobs.py           scheduler job functions (pipeline)
"""
