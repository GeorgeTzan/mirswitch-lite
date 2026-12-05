#!/usr/bin/env bash
# Run mirswitch/semantic's GoogleTest suite (cmake + ctest) on the lab VM, inside the local
# sonic-slave-trixie image of the pinned docker-sonic-vpp build: g++, cmake and GoogleTest
# all come from there, nothing is downloaded. The repo is mounted read-only and the build
# dir is the container's /tmp, so nothing is written to the host.
#
#   build/sonic/test-semantic.sh [ctest args...]     e.g. -R ShadowFib
#
# Exits non-zero if configuring, building or any test fails.
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$HERE/../.." && pwd)"
SLAVE="sonic-slave-trixie:346967bb42d"  # as build-mir.sh
SUDO=""
docker info >/dev/null 2>&1 || SUDO="sudo"

$SUDO docker image inspect "$SLAVE" >/dev/null 2>&1 \
  || { echo "test-semantic.sh: image $SLAVE missing (built by build.sh docker-sonic-vpp)" >&2; exit 1; }

exec $SUDO docker run --rm --network none -v "$REPO:/repo:ro" --entrypoint /bin/bash "$SLAVE" \
  -c 'set -euo pipefail
      cmake -S /repo/mirswitch/semantic -B /tmp/mirsw-semantic -DCMAKE_BUILD_TYPE=Debug
      cmake --build /tmp/mirsw-semantic -j"$(nproc)"
      cd /tmp/mirsw-semantic && ctest --output-on-failure --no-tests=error "$@"' test-semantic "$@"
