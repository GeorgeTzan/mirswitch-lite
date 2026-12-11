#!/usr/bin/env bash
# Rerun every experiment, in a fixed order, into docs/results/final/.
#
#   lab/bench/run-all.sh [--quick] [--only KEY[:PLATFORM][,...]]
#
# KEY is a mlab.exp.REGISTRY key (e5, e1, e2_pps, e3_scale, e4_ged, e6_bfd, e7); KEY:PLATFORM picks one run.
# Order: E5, E1 (its Faithful-ECMP row reads E5 from the same root), E2, E3/E8 (one run gives both),
# E4, E6, E7; each on vs, vpp, mir. --only runs log to <final>/logs/rerun-<stamp>-NN-<key>-<platform>.log.
# Each run lands in <final>/<results dir>/<platform>/<stamp>/ (python -m mlab.exp <key> --platform P
# --out <final>), its output in <final>/logs/NN-<key>-<platform>.log. After every experiment the script
# runs `mlab destroy --all`. A failed experiment (rc != 0, or a summary status other than "ok", e.g.
# "partial") is recorded and the next one runs; the exit code is then 1. Exit 2: usage error, a dirty work tree, or something already deployed.
#
# Before starting: the work tree must be clean (git status --porcelain is empty, results under
# docs/results/final/ excepted), so git_rev means something. The lab VM's checkout is a post-receive
# work tree with no .git: there the bare repo ~/mirswitch-lite.git (MLAB_BARE_REPO) and its main are used.
# <final>/run-all.json: {"started","finished","git_rev","quick","runs":[{"exp","platform","rc","dir","log",
# "status","quick"}]}; an --only run appends its runs (marked "rerun": true) to an existing run-all.json.
#
# Environment (tests): MLAB_PYTHON (default .venv/bin/python, else python3), MLAB_FINAL_DIR,
# MLAB_BARE_REPO.
set -u

REPO=$(cd "$(dirname "$0")/../.." && pwd)
PY=${MLAB_PYTHON:-}
if [ -z "$PY" ]; then
    if [ -x "$REPO/.venv/bin/python" ]; then PY="$REPO/.venv/bin/python"; else PY=python3; fi
fi
FINAL=${MLAB_FINAL_DIR:-$REPO/docs/results/final}
BARE=${MLAB_BARE_REPO:-$HOME/mirswitch-lite.git}

# The order, as "key:platform". Edit here, nowhere else. E5 runs before E1: E1's Faithful-ECMP
# row reads the newest E5 run in the same results root (docs/results/final).
PLAN="e5:vs e5:vpp e5:mir e1:vs e1:vpp e1:mir e2_pps:vs e2_pps:vpp e2_pps:mir e3_scale:vs e3_scale:vpp e3_scale:mir e4_ged:vs e4_ged:vpp e4_ged:mir e6_bfd:vs e6_bfd:vpp e6_bfd:mir e7:vs e7:vpp e7:mir"
KEYS="e5 e1 e2_pps e3_scale e4_ged e6_bfd e7"

resdir() {  # REGISTRY key -> results dir name (the run's <exp>)
    case "$1" in
        e1) echo e1_features ;;
        e5) echo e5_paths ;;
        e7) echo e7_util ;;
        vpp_txoff) echo vpp-txoff ;;
        *) echo "$1" ;;
    esac
}

usage() { sed -n '2,4p' "$0" | sed 's/^# \{0,1\}//'; }

QUICK=0
ONLY=""
while [ $# -gt 0 ]; do
    case "$1" in
        --quick) QUICK=1 ;;
        --only)
            [ $# -ge 2 ] || { echo "run-all: --only needs a list" >&2; usage >&2; exit 2; }
            ONLY=$(echo "$2" | tr ',' ' '); shift ;;
        --only=*) ONLY=$(echo "${1#--only=}" | tr ',' ' ') ;;
        -h|--help) usage; exit 0 ;;
        *) echo "run-all: unknown argument $1" >&2; usage >&2; exit 2 ;;
    esac
    shift
done
for k in $ONLY; do
    case " $KEYS " in *" ${k%%:*} "*) ;; *) echo "run-all: unknown key ${k%%:*} (keys: $KEYS)" >&2; exit 2 ;; esac
    case "$k" in *:*) case " $PLAN " in *" $k "*) ;; *) echo "run-all: $k is not in the plan" >&2; exit 2 ;; esac ;; esac
done

# ---- clean work tree, and the rev it is
if [ -d "$REPO/.git" ]; then
    GIT=(git -C "$REPO"); REVREF=HEAD
else
    GIT=(git --git-dir "$BARE" --work-tree "$REPO"); REVREF=main
fi
if ! DIRTY=$(cd "$REPO" && "${GIT[@]}" status --porcelain -- . ':(exclude)docs/results/final' 2>&1); then
    echo "run-all: cannot read the work tree's git status: $DIRTY" >&2; exit 2
fi
if [ -n "$DIRTY" ]; then
    echo "run-all: the work tree is not clean (commit, or move these away first):" >&2
    echo "$DIRTY" >&2
    exit 2
fi
REV=$("${GIT[@]}" rev-parse --short "$REVREF" 2>/dev/null) || REV=unknown

# ---- nothing deployed
if ! ST=$("$PY" -m mlab status --json 2>&1); then
    echo "run-all: mlab status failed: $ST" >&2; exit 2
fi
if ! "$PY" -c 'import json,sys; d=json.loads(sys.argv[1]); sys.exit(1 if d.get("containers") or d.get("veths") else 0)' "$ST"; then
    echo "run-all: something is deployed; run \`mlab destroy --all\` first (only on a lab nobody is using): $ST" >&2
    exit 2
fi

mkdir -p "$FINAL/logs" || exit 2
STARTED=$(date -u +%Y-%m-%dT%H:%M:%SZ)
STAMP=$(date -u +%Y%m%dT%H%M%SZ)  # names this call's rerun logs: a later --only never overwrites them
RECORDS=$(mktemp)
trap 'rm -f "$RECORDS"' EXIT
FAILED=0
N=0
cd "$REPO" || exit 2
for item in $PLAN; do
    key=${item%%:*}; plat=${item#*:}
    if [ -n "$ONLY" ]; then case " $ONLY " in *" $key "*|*" $item "*) ;; *) continue ;; esac; fi
    N=$((N + 1))
    exp=$(resdir "$key")
    pdir="$FINAL/$exp/$plat"
    log="$FINAL/logs/${ONLY:+rerun-$STAMP-}$(printf %02d "$N")-$key-$plat.log"
    i=2; base=${log%.log}
    while [ -e "$log" ]; do log="$base-$i.log"; i=$((i + 1)); done  # never overwrite an earlier run's log
    before=$(ls -1 "$pdir" 2>/dev/null)
    args=("$key" --platform "$plat" --out "$FINAL")
    [ "$QUICK" = 1 ] && args+=(--quick)
    echo "run-all: $(date -u +%H:%M:%SZ) start $key on $plat"
    "$PY" -m mlab.exp "${args[@]}" >"$log" 2>&1
    rc=$?
    dir=""
    for d in $(ls -1 "$pdir" 2>/dev/null | sort -r); do
        case "
$before
" in *"
$d
"*) ;; *) dir="$pdir/$d"; break ;; esac
    done
    st=$("$PY" -c 'import json,sys; print(json.load(open(sys.argv[1])).get("status", "ok"))' "$dir/summary.json" 2>/dev/null) || st="no summary"
    echo "run-all: $(date -u +%H:%M:%SZ) done  $key on $plat rc=$rc status=$st ${dir:-no run dir}"
    # a partial run, or one with no summary, counts as failed: it needs its one rerun
    [ "$rc" = 0 ] && [ "$st" = ok ] || FAILED=1
    printf '%s\t%s\t%s\t%s\t%s\n' "$exp" "$plat" "$rc" "$dir" "$log" >>"$RECORDS"
    "$PY" -m mlab destroy --all >>"$log" 2>&1 || echo "run-all: mlab destroy --all failed after $key on $plat" >&2
done
FINISHED=$(date -u +%Y-%m-%dT%H:%M:%SZ)

"$PY" - "$FINAL" "$RECORDS" "$STARTED" "$FINISHED" "$REV" "$QUICK" "$ONLY" "$REPO" <<'EOF'
import json, os, sys
final, records, started, finished, rev, quick, only, repo = sys.argv[1:9]
def rel(p):
    if not p:
        return None
    p = os.path.abspath(p)
    r = os.path.relpath(p, repo)
    return p if r.startswith("..") else r.replace(os.sep, "/")
runs = []
for line in open(records, encoding="utf-8"):
    exp, plat, rc, d, log = line.rstrip("\n").split("\t")
    rec = {"exp": exp, "platform": plat, "rc": int(rc), "dir": rel(d), "log": rel(log),
           "status": None, "quick": None}
    s = os.path.join(d, "summary.json") if d else ""
    if s and os.path.isfile(s):
        try:
            data = json.load(open(s, encoding="utf-8"))
            rec["status"], rec["quick"] = data.get("status", "ok"), data.get("quick")
        except ValueError:
            rec["status"] = "unreadable summary"
    runs.append(rec)
path = os.path.join(final, "run-all.json")
head = {"started": started, "finished": finished, "git_rev": rev, "quick": quick == "1"}
if only and os.path.isfile(path):
    data = json.load(open(path, encoding="utf-8"))
    data.setdefault("reruns", []).append({**head, "only": only.split()})
    data["runs"] += [{**r, "rerun": True} for r in runs]
else:
    data = {**head, "runs": runs}
    if only:
        data["only"] = only.split()
tmp = path + ".tmp"
with open(tmp, "w", encoding="utf-8") as f:
    json.dump(data, f, indent=2)
    f.write("\n")
os.replace(tmp, path)
print("run-all: wrote " + rel(path))
EOF
[ $? = 0 ] || { echo "run-all: could not write run-all.json" >&2; exit 1; }
exit $FAILED
