#!/bin/bash
# Build mlab-mirswitch (lab/images/mirswitch/Dockerfile) on the lab VM. Normally run by
# build/sonic/build-mir.sh (step 7), which first builds the patched SAI-VPP debs into debs/.
#
#   lab/images/mirswitch/build.sh [tag]        (default tag mlab-mirswitch:m5)
#
# 1. builds the base mlab-sonic-vpp:latest from lab/images/sonic-vpp (its pinned
#    BASE/FRR_TEMPLATES ARGs; layer-cached, so normally a no-op), as `mlab deploy` does;
# 2. copies into a temporary build context: this directory (debs/ included), the repo's
#    mirswitch/ tree, and sonic-{psud,thermalctld,syseepromd,xcvrd} from the pinned build
#    tree ($SONIC_SRC/src/sonic-platform-daemons, default
#    <repo>/build/sonic/work/sonic-buildimage-src);
# 3. docker build, then removes the context.
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$HERE/../../.." && pwd)"
TAG="${1:-mlab-mirswitch:m5}"
SONIC_SRC="${SONIC_SRC:-$REPO/build/sonic/work/sonic-buildimage-src}"
DAEMONS="$SONIC_SRC/src/sonic-platform-daemons"
SUDO=""
docker info >/dev/null 2>&1 || SUDO="sudo"

for d in sonic-psud sonic-thermalctld sonic-syseepromd sonic-xcvrd; do
    [ -f "$DAEMONS/$d/setup.py" ] || { echo "build.sh: $DAEMONS/$d/setup.py missing" >&2; exit 1; }
done
for f in libsaivs_1.0.0_amd64.deb syncd-vs_1.0.0_amd64.deb BUILD-INFO VPP-BUILD-INFO; do
    [ -s "$HERE/debs/$f" ] || { echo "build.sh: $HERE/debs/$f missing: run build/sonic/build-mir.sh" >&2; exit 1; }
done
for p in libvppinfra vpp vpp-plugin-core vpp-plugin-dpdk; do  # eVPP
    n=$(find "$HERE/debs" -maxdepth 1 -name "${p}_*_amd64.deb" | wc -l)
    [ "$n" = 1 ] || { echo "build.sh: want one $HERE/debs/${p}_*_amd64.deb, found $n: run build/sonic/build-mir.sh" >&2; exit 1; }
done

$SUDO docker build -q -t mlab-sonic-vpp:latest "$REPO/lab/images/sonic-vpp"

CTX="$(mktemp -d)"
trap 'rm -rf "$CTX"' EXIT
cp "$HERE"/Dockerfile "$HERE"/mirsw-boot.sh "$HERE"/mirsw-ifmap "$HERE"/mirswitch.conf "$HERE"/semantic.json "$CTX"/
chmod 755 "$CTX/mirsw-ifmap"
cp -r "$HERE/debs" "$CTX/debs"
mkdir -p "$CTX/pmon"
for d in sonic-psud sonic-thermalctld sonic-syseepromd sonic-xcvrd; do
    # Sources only, no build leftovers (tests/ stays: their setup.py lists it as a package).
    tar -C "$DAEMONS" --exclude=build --exclude='*.egg-info' \
        --exclude=__pycache__ --exclude=.eggs -cf - "$d" | tar -C "$CTX/pmon" -xf -
done
tar -C "$REPO" --exclude=__pycache__ -cf - mirswitch | tar -C "$CTX" -xf -

$SUDO docker build -t "$TAG" "$CTX"
$SUDO docker inspect -f '{{.Id}}' "$TAG"
