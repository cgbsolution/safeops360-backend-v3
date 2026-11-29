#!/usr/bin/env bash
# Build the protected SafeOps Vision Edge Agent image. BUILD ONLY: this script never pushes.
#
#   REGISTRY=registry.example.com/safeops TAG=1.0.0 VARIANT=cpu scripts/build_image.sh
#   VARIANT=cuda BAKE_MODELS=0 scripts/build_image.sh
#   RUN_TESTS=0 scripts/build_image.sh            # skip the in-container test stage
#
# Variables:
#   REGISTRY     image name prefix (default: safeops)            -> ${REGISTRY}/safeops-edge-agent
#   TAG          version tag (default: 1.0.0)                     -> :${TAG}-${VARIANT}
#   VARIANT      cpu | cuda (default: cpu)
#   BAKE_MODELS  1 = weights baked in (air-gapped friendly, default) | 0 = fetched on first start
#   RUN_TESTS    1 = run the pytest suite against the compiled modules first (default) | 0
#   PLATFORM     e.g. linux/amd64 (default: the builder's platform)
set -euo pipefail

cd "$(dirname "$0")/.."
REGISTRY="${REGISTRY:-safeops}"
TAG="${TAG:-1.0.0}"
VARIANT="${VARIANT:-cpu}"
BAKE_MODELS="${BAKE_MODELS:-1}"
RUN_TESTS="${RUN_TESTS:-1}"
PLATFORM_ARG=()
[ -n "${PLATFORM:-}" ] && PLATFORM_ARG=(--platform "$PLATFORM")

case "$VARIANT" in cpu|cuda) ;; *) echo "VARIANT must be cpu or cuda" >&2; exit 2 ;; esac
IMAGE="${REGISTRY%/}/safeops-edge-agent:${TAG}-${VARIANT}"
DOCKERFILE="docker/Dockerfile.${VARIANT}"

export DOCKER_BUILDKIT=1
if [ "$RUN_TESTS" = "1" ]; then
  echo ">> test stage (pytest against the Cython-compiled modules)"
  docker build "${PLATFORM_ARG[@]}" -f "$DOCKERFILE" --build-arg BAKE_MODELS="$BAKE_MODELS" --target test \
    -t "${IMAGE}-test" .
fi

echo ">> runtime image $IMAGE"
docker build "${PLATFORM_ARG[@]}" -f "$DOCKERFILE" --build-arg BAKE_MODELS="$BAKE_MODELS" --target runtime \
  --label "org.opencontainers.image.revision=$(git rev-parse --short HEAD 2>/dev/null || echo unknown)" \
  -t "$IMAGE" .

echo ">> verifying: no edge_agent source, non-root user, compiled CLI answers"
docker run --rm --entrypoint sh "$IMAGE" -c \
  'test -z "$(find /opt/app -name "*.py" -o -name "*.pyc" -o -name "*.c")" && test "$(id -u)" != 0'
docker run --rm "$IMAGE" --version

echo
echo "Built $IMAGE (not pushed)."
echo "To publish, a release manager runs:  docker push $IMAGE"
