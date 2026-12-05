#!/usr/bin/env bash
# Build platform mir's patched SAI-VPP and VPP (eVPP) and the mlab-mirswitch image on the lab VM.
#
#   build/sonic/build-mir.sh            (env: TAG=mlab-mirswitch:m5, FORCE=1 rebuilds the debs)
#
# The VPP half (steps 4b and 5b, below the sairedis ones):
#   4b. mir's copy of the VPP source, work/mir-sonic-vpp/platform/vpp/vppbld/repo, is checked
#       against a base commit built deterministically in a temporary index (vppbld/vpp_version
#       + vppbld/plugins/src copied into src/plugins + vppbld/patches/series, i.e. what
#       vppbld's repo_clone made for the stock build). The first run proves the copy's working
#       tree equals it and moves HEAD there (no file is rewritten); every run then resets to it
#       and applies patches/vpp/series (git apply --index), stopping at the first patch that
#       does not apply;
#   5b. VPP's own install-dep, install-ext-deps and pkg-deb (CUSTOM_VERSION = the platform's
#       VPP_VERSION_SONIC, which the library sonames carry) in the same slave image, through
#       the tree's `make sonic-slave-run`. Not vppbld's Makefile: it tries a download first
#       (a published deb of that version would be stock) and re-clones VPP from the network.
#       The debs are kept in work/mir-vpp-debs/<source stamp>/; skipped when that is complete.
#       Debs already in build-root/ are removed only if an identical copy is kept elsewhere,
#       else moved to work/mir-vpp-debs/.displaced-<time>/. Build output: work/mir-vpp-<stamp>.log.
#   The VPP source is reset to the base at the end (and on exit), like src/sonic-sairedis.
#   The stock tree's VPP (and so vpp/vs) is never touched; target/debs/trixie keeps the
#   stock-built VPP debs, so the sairedis build (step 5) still compiles against them.
#
# Steps (each prints its elapsed time):
#   1. pins: the stock tree work/docker-sonic-vpp (build.sh's) is at build/sonic/PINNED
#      (sonic-buildimage, sonic-platform-vpp, the src/sonic-sairedis gitlink, the trixie
#      slave tag), and so is mir's own copy of it, work/mir-sonic-vpp (made on the first
#      run with `cp -a`); refuses otherwise, like build.sh's drift check. Recovers from an
#      interrupted earlier run (see below);
#   2. resets mir-sonic-vpp's src/sonic-sairedis to its pinned submodule commit;
#   3. copies mirswitch/semantic/*.{h,cpp} into its vslib/vpp/;
#   4. applies patches/sairedis/series in order (git apply --index), stops at the first
#      patch that does not apply and names it;
#   5. rebuilds the sairedis packages there (one dpkg-buildpackage of src/sonic-sairedis,
#      ccache on) with the tree's own make, for libsaivs and syncd-vs, and keeps them in
#      work/mir-sairedis-debs/<source stamp>/. Skipped when that directory is complete: the
#      stamp covers the patched source (the staged diff plus the copied files);
#   6. copies the debs the image needs into lab/images/mirswitch/debs/ (git-ignored);
#   7. builds the image with lab/images/mirswitch/build.sh;
#   8. resets src/sonic-sairedis again, prints the step times and BUILD OK.
#
# The stock tree is only read (pins, and the one-time copy): the patched build happens in
# work/mir-sonic-vpp, so build.sh docker-sonic-vpp (the vpp baseline) can never pick up
# patched source or debs, however a run ends. Interrupted runs: mir-sonic-vpp/.build-mir-run
# exists from step 2 until the end of a run; a run that finds it says so, refuses while a
# slave container still has mir-sonic-vpp mounted, and otherwise goes on (step 2 resets
# the source, step 5 never reuses debs left in that tree's target/).
# Nothing is deleted: a rebuilt stamp directory renames the old one aside.
# Log: work/build-mir.log. On failure the last line is "BUILD FAILED: build-mir (<why>)".
# BUILD_MIR_FAKE_MAKE=<cmd> (tests only) runs <cmd> in mir-sonic-vpp instead of the make.
set -uo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$HERE/../.." && pwd)"
WORK="$HERE/work"
PINNED="$HERE/PINNED"
STOCK_TREE="$WORK/docker-sonic-vpp"
TREE="$WORK/mir-sonic-vpp"
SAI="$TREE/src/sonic-sairedis"
DEBS="$TREE/target/debs/trixie"
RUNMARK="$TREE/.build-mir-run"
MIRDEBS="$WORK/mir-sairedis-debs"
SERIES_DIR="$REPO/patches/sairedis"
SEMANTIC="$REPO/mirswitch/semantic"
DEBS_OUT="$REPO/lab/images/mirswitch/debs"
VBLD="$TREE/platform/vpp/vppbld"
VREPO="$VBLD/repo"
MIRVPPDEBS="$WORK/mir-vpp-debs"
VPP_SERIES_DIR="$REPO/patches/vpp"
# What the image installs from the VPP build (the base image's VPP packages).
VPP_NEED_PKGS=(libvppinfra vpp vpp-plugin-core vpp-plugin-dpdk)
VPP_RECIPE=1  # bump when step 5b's recipe changes in a way the stamp cannot see
VPP_MAKE_FLAGS="PLATFORM=vpp DPDK_MLX4_PMD=n DPDK_MLX5_PMD=n DPDK_MLX5_COMMON_PMD=n"
TAG="${TAG:-mlab-mirswitch:m5}"
FORCE="${FORCE:-0}"
FAKE_MAKE="${BUILD_MIR_FAKE_MAKE:-}"
LOG="$WORK/build-mir.log"
# The slave image the docker-sonic-vpp build used (`make showtag` with build.sh's env).
SLAVE="sonic-slave-trixie:346967bb42d"
# build.sh's environment for docker-sonic-vpp (INCLUDE_FIPS=n is part of the slave tag), but
# trixie only: no bookworm pass for a trixie deb.
MAKE_ENV=(NOBULLSEYE=1 NOBUSTER=1 NOBOOKWORM=1 BUILD_SKIP_TEST=y INCLUDE_FIPS=n)
MAKE_ARGS=(SONIC_BUILD_JOBS=1 "SONIC_BUILD_VARS=SONIC_CONFIG_USE_CCACHE=y")
# What the image installs. The build makes all of src/sonic-sairedis's packages; these two
# carry vslib (libsaivs.so, where SAI-VPP lives) and the syncd linked against it.
NEED=(libsaivs_1.0.0_amd64.deb syncd-vs_1.0.0_amd64.deb)
# Every package (and its logs) of the one src/sonic-sairedis build in target/debs/trixie.
FAMILY=(libsairedis libsaivs libsaimetadata syncd-vs python3-pysairedis)
RECIPE=1  # bump when step 5's recipe changes in a way the stamp cannot see

T0=$SECONDS
TIMES=()
RESET_ON_EXIT=0
VPP_RESET_ON_EXIT=0
SAI_PIN=""
VBASE=""

say() { echo "$@" 2>/dev/null || true; }  # never dies of a closed log pipe

reset_sairedis() {
  git -C "$SAI" reset -q --hard HEAD && git -C "$SAI" checkout -q -- . && git -C "$SAI" clean -fdq \
    && [ -z "$(git -C "$SAI" status --porcelain --untracked-files=normal)" ]
}

# mir's VPP source back to the base commit. Only files that differ are rewritten (so ninja
# and ccache rebuild little), and `clean` without -x keeps the ignored build outputs.
reset_vpp() {
  [ -n "$VBASE" ] && [ "$(git -C "$VREPO" rev-parse HEAD 2>/dev/null)" = "$VBASE" ] \
    && git -C "$VREPO" reset -q --hard HEAD && git -C "$VREPO" clean -fdq \
    && [ -z "$(git -C "$VREPO" status --porcelain --untracked-files=normal)" ]
}

# Cleanup before any output: a hangup or Ctrl-C that also killed `tee` must not stop it.
on_exit() {
  trap '' PIPE INT TERM HUP
  if [ "$RESET_ON_EXIT" = 1 ]; then
    RESET_ON_EXIT=0
    if reset_sairedis; then say "mir-sonic-vpp/src/sonic-sairedis reset to $SAI_PIN"
    else say "WARNING: could not reset $SAI (the next run resets it in step 2)"; fi
  fi
  if [ "$VPP_RESET_ON_EXIT" = 1 ]; then
    VPP_RESET_ON_EXIT=0
    if reset_vpp; then say "mir-sonic-vpp's VPP source reset to $VBASE"
    else say "WARNING: could not reset $VREPO (the next run resets it in step 4b)"; fi
  fi
}

# The base commit of mir's VPP source (see 4b), built in a temporary index: the same inputs
# always give the same commit id. Prints it.
vpp_base_commit() {
  local vc="$1" idx f rel mode blob p tree
  idx="$(mktemp)" || return 1
  (
    export GIT_INDEX_FILE="$idx"
    git -C "$VREPO" read-tree "$vc" || exit 1
    while IFS= read -r -d '' f; do
      rel="${f#./}"; mode=100644; [ -x "$VBLD/plugins/src/$rel" ] && mode=100755
      blob="$(git -C "$VREPO" hash-object -w -- "$VBLD/plugins/src/$rel")" || exit 1
      git -C "$VREPO" update-index --add --cacheinfo "$mode,$blob,src/plugins/$rel" || exit 1
    done < <(cd "$VBLD/plugins/src" && find . -type f -print0 | sort -z)
    while IFS= read -r p; do
      case "$p" in ''|\#*) continue ;; esac
      git -C "$VREPO" apply --cached "$VBLD/patches/$p" || { echo "vppbld patch $p" >&2; exit 1; }
    done < "$VBLD/patches/series"
    tree="$(git -C "$VREPO" write-tree)" || exit 1
    GIT_AUTHOR_NAME=mirsw GIT_AUTHOR_EMAIL=mirsw@localhost GIT_AUTHOR_DATE='2000-01-01T00:00:00+0000' \
    GIT_COMMITTER_NAME=mirsw GIT_COMMITTER_EMAIL=mirsw@localhost GIT_COMMITTER_DATE='2000-01-01T00:00:00+0000' \
      git -C "$VREPO" commit-tree "$tree" -p "$vc" \
        -m "mirsw-base: vpp_version + vppbld/plugins/src + vppbld/patches/series (build-mir.sh)"
  )
  local rc=$?
  rm -f "$idx"
  return $rc
}

# Does mir's VPP working tree equal commit $1 exactly (ignored build outputs aside)?
vpp_tree_is() {
  local idx rc=0
  idx="$(mktemp)" || return 1
  GIT_INDEX_FILE="$idx" git -C "$VREPO" read-tree "$1" || rc=1
  GIT_INDEX_FILE="$idx" git -C "$VREPO" update-index -q --refresh >/dev/null 2>&1 || true
  [ "$rc" = 0 ] && [ -z "$(GIT_INDEX_FILE="$idx" git -C "$VREPO" diff-files --name-only)" ] \
    && [ -z "$(GIT_INDEX_FILE="$idx" git -C "$VREPO" ls-files --others --exclude-standard)" ] || rc=1
  rm -f "$idx"
  return $rc
}

fail() { trap - EXIT; on_exit; say "BUILD FAILED: build-mir ($*)"; exit 1; }
pinned() { grep -E "^$1=" "$PINNED" 2>/dev/null | head -1 | cut -d= -f2; }

step_begin() { STEP="$1"; STEP_T0=$SECONDS; say "=== $(date -Is) step $STEP ==="; }
step_end() {
  local line="step $STEP: $((SECONDS - STEP_T0))s${1:+ ($1)}"
  TIMES+=("$line"); say "$line"
}

family_files() {  # $1: dir -> the sairedis family's files in it (debs and logs)
  local p f
  for p in "${FAMILY[@]}"; do
    for f in "$1/$p"_* "$1/$p"-*; do [ -e "$f" ] && echo "$f"; done
  done
  return 0
}

check_tree() {  # $1: a docker-sonic-vpp tree -> fail unless it is at the pins
  local t="$1" bi_head vpp_head gitlink sai_head
  [ -e "$t/.git" ] || fail "no tree at $t"
  bi_head="$(git -C "$t" rev-parse HEAD)" || fail "git rev-parse $t"
  [ "$bi_head" = "$BI_PIN" ] || fail "sonic-buildimage drift in $t: HEAD $bi_head != PINNED $BI_PIN"
  vpp_head="$(git -C "$t/platform/vpp" rev-parse HEAD)" || fail "git rev-parse $t/platform/vpp"
  [ "$vpp_head" = "$VPP_PIN" ] || fail "sonic-platform-vpp drift in $t: HEAD $vpp_head != PINNED $VPP_PIN"
  gitlink="$(git -C "$t" ls-tree HEAD src/sonic-sairedis | awk '{print $3}')"
  [ -n "$gitlink" ] || fail "no src/sonic-sairedis gitlink in $t"
  sai_head="$(git -C "$t/src/sonic-sairedis" rev-parse HEAD)" || fail "git rev-parse $t/src/sonic-sairedis"
  [ "$sai_head" = "$gitlink" ] || fail "src/sonic-sairedis drift in $t: HEAD $sai_head != gitlink $gitlink"
  [ "$(cat "$t/.platform" 2>/dev/null)" = vpp ] || fail "$t is not configured for PLATFORM=vpp"
  [ -f "$t/target/debs/trixie/libswsscommon-dev_1.0.0_amd64.deb" ] || fail "$t was never built"
  SAI_PIN="$gitlink"
}

slave_users() {  # running containers with the mir tree mounted (a killed make's slave)
  docker ps -q | xargs -r docker inspect -f '{{.Name}} {{range .Mounts}}{{.Source}} {{end}}' 2>/dev/null \
    | grep -F "$TREE" | awk '{print $1}' || true
}

main() {
say "=== $(date -Is) build-mir.sh start (TAG=$TAG FORCE=$FORCE${FAKE_MAKE:+ FAKE_MAKE}) ==="
exec 9>"$WORK/build-mir.lock"
flock -n 9 || fail "another build-mir.sh is running"
trap on_exit EXIT

# 1. pins, mir's tree, an interrupted earlier run
step_begin "1 pins"
BI_PIN="$(pinned sonic-buildimage)"; VPP_PIN="$(pinned sonic-platform-vpp)"
[ -n "$BI_PIN" ] && [ -n "$VPP_PIN" ] || fail "PINNED lacks sonic-buildimage/sonic-platform-vpp"
check_tree "$STOCK_TREE"
docker image inspect "$SLAVE" >/dev/null 2>&1 || fail "slave image $SLAVE missing (make would rebuild it)"
if [ ! -e "$TREE/.git" ]; then
  # one-time copy of the stock tree (its fsroot.docker.* dirs are root's, hence sudo)
  if pgrep -f "build.sh docker-sonic-vpp" >/dev/null; then fail "build.sh docker-sonic-vpp is running"; fi
  [ -z "$(git -C "$STOCK_TREE/src/sonic-sairedis" status --porcelain)" ] \
    || fail "the stock tree's src/sonic-sairedis is not clean: not copying it"
  say "making $TREE from $STOCK_TREE (cp -a, once)"
  if [ -e "$TREE.tmp" ]; then  # an interrupted copy: only a partial duplicate of the stock tree
    say "discarding the interrupted copy $TREE.tmp"
    sudo rm -rf --one-file-system "$TREE.tmp" || fail "remove the interrupted copy $TREE.tmp"
  fi
  sudo cp -a --reflink=auto "$STOCK_TREE" "$TREE.tmp" || fail "copy $STOCK_TREE"
  mv "$TREE.tmp" "$TREE" || fail "mv $TREE.tmp $TREE"
fi
check_tree "$TREE"
local tag
tag="$(cd "$TREE" && env "${MAKE_ENV[@]}" make showtag 2>/dev/null | grep -E '^sonic-slave-trixie:' | tail -1)"
[ "$tag" = "$SLAVE" ] || fail "make showtag gives '${tag:-nothing}', not $SLAVE: the slave image would be rebuilt"
if [ -e "$RUNMARK" ]; then
  say "an earlier run did not finish ($(cat "$RUNMARK" 2>/dev/null)): recovering"
  local users
  users="$(slave_users)"
  [ -z "$users" ] || fail "slave container(s) of the interrupted run still running with $TREE mounted: $users (stop them first)"
fi
say "sonic-buildimage $BI_PIN, sonic-platform-vpp $VPP_PIN, sonic-sairedis $SAI_PIN, $SLAVE"
step_end

# 2. reset src/sonic-sairedis
step_begin "2 reset sairedis"
echo "pid $$ started $(date -Is)" > "$RUNMARK" || fail "write $RUNMARK"
RESET_ON_EXIT=1
reset_sairedis || fail "src/sonic-sairedis not clean after the reset: $(git -C "$SAI" status --porcelain | head -3)"
step_end

# 3. our sources into vslib/vpp (they must not replace upstream files)
step_begin "3 copy semantic sources"
shopt -s nullglob
local src=("$SEMANTIC"/*.h "$SEMANTIC"/*.cpp) f
shopt -u nullglob
for f in "${src[@]}"; do
  if git -C "$SAI" cat-file -e "HEAD:vslib/vpp/$(basename "$f")" 2>/dev/null; then
    fail "mirswitch/semantic/$(basename "$f") would replace upstream vslib/vpp/$(basename "$f")"
  fi
  cp "$f" "$SAI/vslib/vpp/" || fail "copy $f"
done
step_end "${#src[@]} files"

# 4. the patch series
step_begin "4 apply patches"
[ -f "$SERIES_DIR/series" ] || fail "no $SERIES_DIR/series"
local p n=0
while read -r p; do
  p="${p%%#*}"; p="${p//[[:space:]]/}"
  [ -n "$p" ] || continue
  [ -f "$SERIES_DIR/$p" ] || fail "patch $p listed in series but missing"
  git -C "$SAI" apply --index "$SERIES_DIR/$p" || fail "patch $p does not apply"
  say "applied $p"; n=$((n + 1))
done < "$SERIES_DIR/series"
step_end "$n patches"

# 4b. mir's VPP source: the base commit, then patches/vpp/series
step_begin "4b vpp source"
local vc vhead
[ -f "$VPP_SERIES_DIR/series" ] || fail "no $VPP_SERIES_DIR/series"
vc="$(tr -d '[:space:]' < "$VBLD/vpp_version")" && [ -n "$vc" ] || fail "no $VBLD/vpp_version"
[ -e "$VREPO/.git" ] || fail "no VPP source at $VREPO (the stock docker-sonic-vpp build makes it)"
VBASE="$(vpp_base_commit "$vc")" && [ -n "$VBASE" ] || fail "cannot build the VPP base commit"
vhead="$(git -C "$VREPO" rev-parse HEAD)" || fail "git rev-parse $VREPO"
if [ "$vhead" = "$vc" ]; then
  # first run: the stock build's source (a copy) must be the base exactly; HEAD moves, files stay
  vpp_tree_is "$VBASE" || fail "$VREPO differs from vpp_version + vppbld plugins + series: not touching it"
  git -C "$VREPO" reset -q "$VBASE" || fail "git reset $VBASE in $VREPO"
  say "VPP source: HEAD moved from $vc to the base $VBASE (working tree unchanged)"
elif [ "$vhead" != "$VBASE" ]; then
  # the base moved: PINNED / vppbld inputs (vpp_version, plugins, series) or the base recipe
  # changed since the last run, so HEAD is an older base
  say "VPP source recovery, after checking that HEAD $vhead is an earlier base built by this script:"
  say "  if vpp_version is still $vc and only the base recipe changed (same plugins and series):"
  say "    git -C $VREPO reset -q --hard $vhead && git -C $VREPO clean -fdq && git -C $VREPO reset -q $vc"
  say "  (HEAD back to vpp_version, the old base's files kept; the next run checks them against the new base)"
  say "  if vpp_version, the vppbld plugins or the series changed: rebuild the stock docker-sonic-vpp"
  say "  at the new pins, then copy its platform/vpp/vppbld/repo over mir's (a fresh copy)"
  fail "$VREPO HEAD is $vhead, neither vpp_version $vc nor the base $VBASE (recovery above)"
fi
VPP_RESET_ON_EXIT=1
reset_vpp || fail "VPP source not clean after the reset: $(git -C "$VREPO" status --porcelain | head -3)"
n=0
while read -r p; do
  p="${p%%#*}"; p="${p//[[:space:]]/}"
  [ -n "$p" ] || continue
  [ -f "$VPP_SERIES_DIR/$p" ] || fail "patch $p listed in patches/vpp/series but missing"
  git -C "$VREPO" apply --index "$VPP_SERIES_DIR/$p" || fail "VPP patch $p does not apply"
  say "applied $p"; n=$((n + 1))
done < "$VPP_SERIES_DIR/series"
# the version the platform's VPP debs carry (platform/vpp/rules/vpp.mk); libsaivs links them
local vbase_v vsuffix vver
vbase_v="$(sed -n 's/^VPP_VERSION_BASE *= *\([0-9]*\) *$/\1/p' "$TREE/platform/vpp/rules/vpp.mk")"
vsuffix="$(sed -n 's/^VPP_VERSION *= *\$(VPP_VERSION_BASE)\(-[0-9.]*\) *$/\1/p' "$TREE/platform/vpp/rules/vpp.mk")"
vver="$vbase_v$vsuffix$(sed -n 's/^VPP_VERSION_SONIC *= *\$(VPP_VERSION)\(+[a-z0-9]*\) *$/\1/p' "$TREE/platform/vpp/rules/vpp.mk")"
[ -f "$DEBS/libvppinfra_${vver}_amd64.deb" ] || fail "VPP version '$vver' from rules/vpp.mk: no stock-built libvppinfra_${vver}_amd64.deb"
step_end "$n patches, base $VBASE, version $vver"

local vstamp
vstamp="$( {
  echo "vpp-recipe=$VPP_RECIPE vpp=$vc base=$VBASE version=$vver slave=$SLAVE flags=$VPP_MAKE_FLAGS"
  git -C "$VREPO" diff --cached --binary HEAD
} | sha256sum | cut -c1-16)"
say "VPP source stamp $vstamp"
local vout="$MIRVPPDEBS/$vstamp"

# The stamp: everything step 5 builds from beyond the pinned commit.
local stamp
stamp="$( {
  echo "recipe=$RECIPE sairedis=$SAI_PIN slave=$SLAVE make=${MAKE_ENV[*]} ${MAKE_ARGS[*]}"
  # a fake make's set must never pass for the real one
  [ -z "$FAKE_MAKE" ] || echo "fake-make=$FAKE_MAKE"
  git -C "$SAI" diff --cached --binary HEAD
  for f in "${src[@]}"; do echo "file $(basename "$f")"; cat "$f"; done
} | sha256sum | cut -c1-16)"
say "source stamp $stamp"
local out="$MIRDEBS/$stamp"

# 5. sairedis packages
step_begin "5 make sairedis debs"
mkdir -p "$MIRDEBS" || fail "mkdir $MIRDEBS"
if [ -f "$MIRDEBS/STAMP" ]; then  # the first version kept one flat set: move it to its stamp
  local old
  old="$(cat "$MIRDEBS/STAMP")"
  [ -n "$old" ] && [ ! -e "$MIRDEBS/$old" ] || fail "cannot migrate the flat $MIRDEBS (stamp '$old')"
  mkdir "$MIRDEBS/.migrate-$old" || fail "mkdir for the migration"
  find "$MIRDEBS" -maxdepth 1 -type f -exec mv -t "$MIRDEBS/.migrate-$old"/ {} + || fail "migrate $MIRDEBS"
  (cd "$MIRDEBS/.migrate-$old" && sha256sum -- *.deb > SHA256SUMS) && touch "$MIRDEBS/.migrate-$old/.complete" \
    && mv "$MIRDEBS/.migrate-$old" "$MIRDEBS/$old" || fail "migrate $MIRDEBS"
  say "moved the earlier flat work/mir-sairedis-debs to work/mir-sairedis-debs/$old"
fi
if [ "$FORCE" != 1 ] && [ -f "$out/.complete" ]; then
  step_end "up to date: work/mir-sairedis-debs/$stamp is from this source"
else
  local users d
  users="$(slave_users)"
  [ -z "$users" ] || fail "slave container(s) running with $TREE mounted: $users"
  # make rebuilds a deb only if it is missing. These are mir's own outputs (kept per stamp
  # below); leftovers of an interrupted run are never reused.
  family_files "$DEBS" | xargs -r rm -f || fail "clear the sairedis family in $DEBS"
  local t_make=$SECONDS
  if [ -n "$FAKE_MAKE" ]; then
    ( cd "$TREE" && bash -c "$FAKE_MAKE" ) || fail "make sairedis debs (fake make: $FAKE_MAKE)"
  else
    ( cd "$TREE" && env "${MAKE_ENV[@]}" make "${MAKE_ARGS[@]}" "${NEED[@]/#/target/debs/trixie/}" ) \
      || fail "make sairedis debs (see $DEBS/libsairedis_1.0.0_amd64.deb.log)"
  fi
  for d in "${NEED[@]}"; do [ -s "$DEBS/$d" ] || fail "make left no $d"; done
  grep -E '^(Build start|Build end|Elapsed) time' "$DEBS/libsairedis_1.0.0_amd64.deb.log" 2>/dev/null || true
  local tmp="$MIRDEBS/.tmp-$stamp-$$"
  mkdir "$tmp" || fail "mkdir $tmp"
  family_files "$DEBS" | xargs -r cp -a -t "$tmp"/ || fail "keep the patched debs"
  {
    echo "source-stamp: $stamp"
    echo "sonic-sairedis: $SAI_PIN (src/sonic-sairedis gitlink of sonic-buildimage $BI_PIN)"
    echo "patches: $(grep -v '^[[:space:]]*\(#\|$\)' "$SERIES_DIR/series" | tr '\n' ' ')"
    echo "semantic-sources: $(for f in "${src[@]}"; do basename "$f"; done | tr '\n' ' ')"
    echo "built: $(date -Is) with $SLAVE by build/sonic/build-mir.sh${FAKE_MAKE:+ (FAKE MAKE)}"
  } > "$tmp/BUILD-INFO" && echo "$stamp" > "$tmp/STAMP" \
    && (cd "$tmp" && sha256sum -- *.deb > SHA256SUMS) && sync -f "$tmp/SHA256SUMS" \
    || fail "write BUILD-INFO/STAMP/SHA256SUMS in $tmp"
  for d in "${NEED[@]}"; do cmp -s "$DEBS/$d" "$tmp/$d" || fail "copy of $d differs"; done
  touch "$tmp/.complete" || fail "touch $tmp/.complete"
  if [ -e "$out" ]; then  # FORCE or an incomplete earlier one: keep it, renamed
    mv "$out" "$out.old-$(date +%Y%m%dT%H%M%S)" || fail "move the old $out aside"
  fi
  mv "$tmp" "$out" || fail "publish $out"
  step_end "make $((SECONDS - t_make))s"
fi
(cd "$out" && sha256sum --quiet -c SHA256SUMS) || fail "$out fails its SHA256SUMS"

# 5b. VPP packages
step_begin "5b make vpp debs"
mkdir -p "$MIRVPPDEBS" || fail "mkdir $MIRVPPDEBS"
local br="$VREPO/build-root" vlog="$WORK/mir-vpp-$vstamp.log"
if [ "$FORCE" != 1 ] && [ -f "$vout/.complete" ]; then
  step_end "up to date: work/mir-vpp-debs/$vstamp is from this source"
else
  local users d kept disp=""
  users="$(slave_users)"
  [ -z "$users" ] || fail "slave container(s) running with $TREE mounted: $users"
  # pkg-deb writes build-root/*.deb: clear the way without losing any deb
  shopt -s nullglob
  for d in "$br"/*.deb "$br"/*.buildinfo "$br"/*.changes; do
    kept=0
    for f in "$MIRVPPDEBS"/*/"$(basename "$d")"; do cmp -s "$d" "$f" && kept=1 && break; done
    if [ "$kept" = 1 ]; then rm -f "$d" || fail "rm $d"
    else
      [ -n "$disp" ] || { disp="$MIRVPPDEBS/.displaced-$(date +%Y%m%dT%H%M%S)"; mkdir "$disp" || fail "mkdir $disp"; }
      mv "$d" "$disp"/ || fail "move $d aside"
    fi
  done
  shopt -u nullglob
  [ -z "$disp" ] || say "build-root's earlier debs (no other copy) moved to $disp"
  # the slave runs this; no quotes in SONIC_RUN_CMDS (Makefile.work wraps it in su -c '...')
  # install-ext-deps rebuilds vpp-ext-deps (dpdk, rdma-core, ...; 15 min) whenever it is not
  # installed, i.e. in every fresh slave container, though the deb it made last time is still
  # in build/external (same name = same version, suffixed by the commit count): reuse it.
  printf '%s\n' '#!/bin/bash' 'set -euo pipefail' 'cd /sonic/platform/vpp/vppbld/repo' \
    "make UNATTENDED=y $VPP_MAKE_FLAGS install-dep" \
    'deb="$(make -s --no-print-directory -C build/external --eval '"'"'mirsw-print-deb: ; @echo $(DEV_DEB)'"'"' mirsw-print-deb)"' \
    'if [ -s "build/external/$deb" ]; then echo "reusing build/external/$deb"; sudo dpkg -i "build/external/$deb";' \
    "else make $VPP_MAKE_FLAGS install-ext-deps; fi" \
    "CUSTOM_VERSION=$vver make UNATTENDED=y -j4 $VPP_MAKE_FLAGS pkg-deb" \
    > "$TREE/.build-mir-vpp.sh" || fail "write $TREE/.build-mir-vpp.sh"
  local t_make=$SECONDS
  say "VPP build log: $vlog"
  ( cd "$TREE" && env "${MAKE_ENV[@]}" make sonic-slave-run "SONIC_RUN_CMDS=bash /sonic/.build-mir-vpp.sh" ) \
    > "$vlog" 2>&1 || { tail -30 "$vlog" | sed 's/^/  | /'; fail "make vpp debs (see $vlog)"; }
  local vdebs=("$br"/*_"${vver}"_amd64.deb)
  for d in "${VPP_NEED_PKGS[@]}"; do
    [ -s "$br/${d}_${vver}_amd64.deb" ] || fail "pkg-deb left no ${d}_${vver}_amd64.deb"
  done
  # the patch is in what was built (the API file the series adds). No grep -q: it would close
  # the pipe early, and pipefail would then see dpkg-deb's SIGPIPE.
  dpkg-deb -c "$br/vpp_${vver}_amd64.deb" | grep -F './usr/share/vpp/api/core/mirsw_hash.api.json' >/dev/null \
    || fail "vpp_${vver}_amd64.deb has no mirsw_hash.api.json: not the patched source"
  local tmp="$MIRVPPDEBS/.tmp-$vstamp-$$"
  mkdir "$tmp" || fail "mkdir $tmp"
  cp -a -t "$tmp"/ "${vdebs[@]}" || fail "keep the VPP debs"
  {
    echo "source-stamp: $vstamp"
    echo "vpp: $vc (vppbld/vpp_version of sonic-platform-vpp $VPP_PIN) + vppbld/plugins/src + vppbld/patches/series = base $VBASE"
    echo "version: $vver"
    echo "patches: $(grep -v '^[[:space:]]*\(#\|$\)' "$VPP_SERIES_DIR/series" | tr '\n' ' ')"
    echo "built: $(date -Is) with $SLAVE by build/sonic/build-mir.sh (VPP pkg-deb, make $((SECONDS - t_make))s)"
  } > "$tmp/BUILD-INFO" && echo "$vstamp" > "$tmp/STAMP" \
    && (cd "$tmp" && sha256sum -- *.deb > SHA256SUMS) && sync -f "$tmp/SHA256SUMS" \
    || fail "write BUILD-INFO/STAMP/SHA256SUMS in $tmp"
  touch "$tmp/.complete" || fail "touch $tmp/.complete"
  if [ -e "$vout" ]; then
    mv "$vout" "$vout.old-$(date +%Y%m%dT%H%M%S)" || fail "move the old $vout aside"
  fi
  mv "$tmp" "$vout" || fail "publish $vout"
  step_end "make $((SECONDS - t_make))s"
fi
(cd "$vout" && sha256sum --quiet -c SHA256SUMS) || fail "$vout fails its SHA256SUMS"

# 6. the image's debs (rewritten only when they differ, so docker's layer cache holds)
step_begin "6 copy debs"
mkdir -p "$DEBS_OUT" || fail "mkdir $DEBS_OUT"
local vneed=() src_of=()
for d in "${VPP_NEED_PKGS[@]}"; do vneed+=("${d}_${vver}_amd64.deb"); done
for f in "$DEBS_OUT"/*; do
  case " ${NEED[*]} BUILD-INFO ${vneed[*]} VPP-BUILD-INFO " in *" $(basename "$f") "*) ;; *) rm -f "$f" ;; esac
done
for d in "${NEED[@]}" BUILD-INFO; do src_of+=("$out/$d:$d"); done
for d in "${vneed[@]}"; do src_of+=("$vout/$d:$d"); done
src_of+=("$vout/BUILD-INFO:VPP-BUILD-INFO")
for f in "${src_of[@]}"; do
  local from="${f%:*}" to="${f##*:}"
  cmp -s "$from" "$DEBS_OUT/$to" || cp "$from" "$DEBS_OUT/$to" || fail "copy $to"
  cmp -s "$from" "$DEBS_OUT/$to" || fail "lab/images/mirswitch/debs/$to differs from $from"
done
ls -l "$DEBS_OUT"
step_end

# 7. the image
step_begin "7 image $TAG"
"$REPO/lab/images/mirswitch/build.sh" "$TAG" || fail "lab/images/mirswitch/build.sh $TAG"
step_end

# 8. source back to the pin, run marker off, summary
reset_sairedis || fail "reset $SAI at the end"
RESET_ON_EXIT=0
reset_vpp || fail "reset $VREPO at the end"
VPP_RESET_ON_EXIT=0
rm -f "$RUNMARK" || fail "rm $RUNMARK"
say "--- step times"
printf '%s\n' "${TIMES[@]}"
say "total: $((SECONDS - T0))s"
say "=== $(date -Is) BUILD OK: $TAG ($(docker image inspect -f '{{.Id}}' "$TAG" 2>/dev/null || sudo docker image inspect -f '{{.Id}}' "$TAG")) ==="
}

mkdir -p "$WORK"
main 2>&1 | tee -a "$LOG"
exit "${PIPESTATUS[0]}"
