#!/usr/bin/env bash
# Build SONiC images at pinned commits.
# Usage: build.sh docker-sonic-vpp | docker-sonic-vs | sonic-vpp-vm
# Env:   VPP_BRANCH=prior-to-build-change  (use that sonic-platform-vpp branch instead of the pin)
# Work dir: build/sonic/work/<target>/ ; log: build/sonic/work/<target>.log ; resumes if re-run.
# On failure: non-zero exit and the last output/log line is "BUILD FAILED: <target> (<step>)".
set -uo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
WORK="$HERE/work"
PINNED="$HERE/PINNED"
IMAGES="${HOME}/images"
TARGET="${1:-}"
BUILDIMAGE_URL=https://github.com/sonic-net/sonic-buildimage.git
VPP_URL=https://github.com/sonic-net/sonic-platform-vpp.git
VPP_BRANCH="${VPP_BRANCH:-}"

case "$TARGET" in
  docker-sonic-vpp) OUT=docker-sonic-vpp.gz; USES_VPP=1 ;;
  docker-sonic-vs)  OUT=docker-sonic-vs.gz;  USES_VPP=0 ;;
  sonic-vpp-vm)     OUT=sonic-vpp.img.gz;    USES_VPP=1 ;;
  *) echo "usage: $0 docker-sonic-vpp|docker-sonic-vs|sonic-vpp-vm" >&2; exit 2 ;;
esac

mkdir -p "$WORK" "$IMAGES"
LOG="$WORK/$TARGET.log"

fail() { echo "BUILD FAILED: $TARGET ($*)"; exit 1; }
pinned() { grep -E "^$1=" "$PINNED" 2>/dev/null | head -1 | cut -d= -f2; }

# Make platform/vpp match the intended commit (pin or VPP_BRANCH) and assert it.
# Must run after `make init`, which resets submodules to the superproject gitlinks.
set_vpp() {
  local want
  if [ -n "$VPP_BRANCH" ]; then
    git -C platform/vpp fetch origin "$VPP_BRANCH" || fail "fetch vpp branch $VPP_BRANCH"
    want="$(git -C platform/vpp rev-parse FETCH_HEAD)" || fail "resolve vpp branch"
  else
    want="$(pinned sonic-platform-vpp)"
    [ -n "$want" ] || want="$(git -C platform/vpp rev-parse HEAD)"
  fi
  if [ "$(git -C platform/vpp rev-parse HEAD)" != "$want" ]; then
    git -C platform/vpp fetch origin "$want" 2>/dev/null || git -C platform/vpp fetch origin
    git -C platform/vpp checkout -f "$want" || fail "checkout vpp $want"
  fi
  [ "$(git -C platform/vpp rev-parse HEAD)" = "$want" ] || fail "platform/vpp HEAD != $want"
  VPP_SHA="$want"
}

main() {
echo "=== $(date -Is) build.sh $TARGET start (VPP_BRANCH=${VPP_BRANCH:-none}) ==="

SRC="$WORK/sonic-buildimage-src"     # pristine clone, made once, shared by targets
DIR="$WORK/$TARGET"                  # per-target working copy

# 1. one-time clone
if [ ! -f "$SRC/.clone-done" ]; then
  rm -rf "$SRC"
  git clone --recurse-submodules "$BUILDIMAGE_URL" "$SRC" || fail "git clone"
  BI_SHA="$(pinned sonic-buildimage)"
  if [ -n "$BI_SHA" ]; then
    git -C "$SRC" checkout "$BI_SHA" || fail "checkout pinned sonic-buildimage"
    git -C "$SRC" submodule update --init --recursive || fail "submodule update"
  fi
  if [ ! -e "$SRC/platform/vpp/.git" ]; then
    echo "platform/vpp not populated by sonic-buildimage; adding submodule"
    rm -rf "$SRC/platform/vpp"
    git -C "$SRC" submodule add "$VPP_URL" platform/vpp || fail "submodule add platform/vpp"
  fi
  touch "$SRC/.clone-done"
fi

# 2. per-target copy (resumable: only created once)
if [ ! -d "$DIR" ]; then
  cp -a --reflink=auto "$SRC" "$DIR" || fail "copy work dir"
fi
cd "$DIR" || fail "cd $DIR"

# 3. every run: sonic-buildimage HEAD must equal the pin (drift is an error)
BI_HEAD="$(git rev-parse HEAD)"
BI_PIN="$(pinned sonic-buildimage)"
if [ -n "$BI_PIN" ] && [ "$BI_HEAD" != "$BI_PIN" ]; then
  fail "sonic-buildimage drift: work dir HEAD $BI_HEAD != PINNED $BI_PIN"
fi

# 4. make init (idempotent; resets submodules to gitlinks)
if [ ! -f .make-init-done ]; then
  make init || fail "make init"
  touch .make-init-done
fi

# 5. vpp pin / branch, applied AFTER make init and asserted on every run
VPP_SHA=""
if [ "$USES_VPP" = 1 ]; then
  set_vpp
  echo "sonic-platform-vpp at $VPP_SHA"
fi

# 6. record pins if no PINNED yet; record vpp branch retries
if [ ! -f "$PINNED" ]; then
  {
    echo "sonic-buildimage=$BI_HEAD"
    echo "sonic-platform-vpp=$(git -C platform/vpp rev-parse HEAD)"
  } > "$PINNED"
  echo "wrote $PINNED"; cat "$PINNED"
fi
if [ "$USES_VPP" = 1 ] && [ -n "$VPP_BRANCH" ] && ! grep -q "^# vpp-branch: $VPP_BRANCH $VPP_SHA" "$PINNED"; then
  sed -i "s/^sonic-platform-vpp=.*/sonic-platform-vpp=$VPP_SHA/" "$PINNED"
  echo "# vpp-branch: $VPP_BRANCH $VPP_SHA" >> "$PINNED"
fi

# 7. target commands
case "$TARGET" in
  docker-sonic-vpp)
    NOBULLSEYE=1 NOBUSTER=1 make configure PLATFORM=vpp || fail "make configure"
    set_vpp
    NOBULLSEYE=1 NOBUSTER=1 BUILD_SKIP_TEST=y INCLUDE_FIPS=n make SONIC_BUILD_JOBS=4 target/docker-sonic-vpp.gz || fail "make target/docker-sonic-vpp.gz"
    ;;
  docker-sonic-vs)
    make configure PLATFORM=vs || fail "make configure"
    make SONIC_BUILD_JOBS=4 target/docker-sonic-vs.gz || fail "make target/docker-sonic-vs.gz"
    ;;
  sonic-vpp-vm)
    [ -f .configured-vpp ] || { NOBULLSEYE=1 NOBUSTER=1 make configure PLATFORM=vpp || fail "make configure"; touch .configured-vpp; }
    set_vpp
    NOBULLSEYE=1 NOBUSTER=1 make SONIC_BUILD_JOBS=4 target/sonic-vpp.img.gz || fail "make target/sonic-vpp.img.gz"
    ;;
esac

# 8. publish
[ -s "target/$OUT" ] || fail "target/$OUT missing"
cp -f "target/$OUT" "$IMAGES/$OUT" || fail "copy to $IMAGES"
if [ "$TARGET" = docker-sonic-vpp ] && ! grep -q '^# vpp-container:' "$PINNED"; then
  echo "# vpp-container: ok" >> "$PINNED"
fi
echo "=== $(date -Is) BUILD OK: $TARGET -> $IMAGES/$OUT ==="
}

# Foreground pipeline: tee finishes before we exit, so the last line is never lost.
main 2>&1 | tee -a "$LOG"
exit "${PIPESTATUS[0]}"
