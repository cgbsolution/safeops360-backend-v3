#!/bin/sh
# Build-time gate for the protected edge image. Fails the build when:
#   1. any edge_agent source (.py / .pyc / .c) or the test-only package is present;
#   2. any GPL codec library (x264, x265, xvid, postproc) is present anywhere in the image;
#   3. the FFmpeg that PyAV links was configured with --enable-gpl / --enable-nonfree, or offers
#      a GPL encoder;
#   4. OpenCV's bundled FFmpeg was built with --enable-gpl;
#   5. the compiled package does not import, or imports from source instead of extensions.
set -eu
APP=${1:-/opt/app}
fail() { echo "IMAGE CHECK FAILED: $*" >&2; exit 1; }

src=$(find "$APP" \( -name '*.py' -o -name '*.pyc' -o -name '*.c' -o -name '*.pyx' \) -print | head -5)
[ -z "$src" ] || fail "edge_agent source in image: $src"
[ ! -e "$APP/edge_agent/testing" ] || fail "test-only package edge_agent/testing shipped"
n=$(find "$APP/edge_agent" -name '*.so' | wc -l)
[ "$n" -ge 30 ] || fail "only $n compiled modules found"

gpl=$(find / -xdev \( -name 'libx264*' -o -name 'libx265*' -o -name 'libxvid*' -o -name 'libpostproc*' \) -print 2>/dev/null | head -5)
[ -z "$gpl" ] || fail "GPL codec library in image: $gpl"

for f in $(find / -xdev -name 'libavcodec*.so*' 2>/dev/null); do
  if grep -aq -- '--enable-gpl' "$f" || grep -aq -- '--enable-nonfree' "$f"; then
    fail "$f was configured with --enable-gpl/--enable-nonfree"
  fi
done

python - <<'PY'
import sys
import av
from av import _core
meta = _core.library_meta["libavcodec"]
cfg, lic = meta.get("configuration") or "", meta.get("license") or ""
print("PyAV", av.__version__, "FFmpeg", _core.ffmpeg_version_info, "licence:", lic)
assert "--enable-gpl" not in cfg and "--enable-nonfree" not in cfg, cfg
assert "GPL" not in lic.replace("LGPL", ""), lic
bad = [c for c in ("libx264", "libx264rgb", "libx265", "libxvid") if c in av.codecs_available]
assert not bad, bad
assert "libvpx" in av.codecs_available, "libvpx (VP8 clips) missing"
import edge_agent, edge_agent.cli, edge_agent.main, edge_agent.rules, edge_agent.models.fetch
for m in (edge_agent, edge_agent.cli, edge_agent.main, edge_agent.rules, edge_agent.models.fetch):
    assert m.__file__.endswith(".so"), m.__file__
from edge_agent.evidence import pick_encoder
enc = pick_encoder(["libvpx"])
assert enc and enc[0] == "libvpx", enc
print("edge_agent", edge_agent.__version__, "compiled OK; clip encoder", enc[0])
PY
# baked weights must be readable by the non-root agent user (air-gapped sites cannot re-fetch)
if [ -d /opt/edge-agent/models ]; then
  unreadable=$(find /opt/edge-agent/models -type f ! -perm -o+r -print | head -3)
  [ -z "$unreadable" ] || fail "baked model files not world-readable: $unreadable"
fi
echo "image checks passed"
