#!/usr/bin/env bash
# Idempotent host provisioning for the MirSwitch-lite lab VM. Run: sudo bash lab/host/setup-host.sh
set -euo pipefail
[ "$(id -u)" -eq 0 ] || { echo "run as root (sudo)" >&2; exit 1; }

LAB_USER=${LAB_USER:-${SUDO_USER:-lab}}
changed=0
did() { echo ">> $*"; changed=1; }

# 1. Grow root LV to use all free space in the VG (growpart/pvresize only if needed).
LV=/dev/ubuntu-vg/ubuntu-lv
PV=/dev/sda3
if command -v growpart >/dev/null && [ -b /dev/sda ]; then
  if growpart --dry-run /dev/sda 3 >/dev/null 2>&1; then did "growpart sda3"; growpart /dev/sda 3; fi
fi
pv_size=$(pvs --noheadings --units b --nosuffix -o pv_size "$PV" | tr -d " ")
part_size=$(blockdev --getsize64 "$PV")
# PV is smaller than its partition (beyond LVM metadata overhead): grow it.
if [ "$part_size" -gt $((pv_size + 16*1024*1024)) ]; then
  did "pvresize $PV"; pvresize "$PV"
fi
if [ "$(vgs --noheadings --units b --nosuffix -o vg_free ubuntu-vg | tr -d ' ')" != "0" ]; then
  did "lvextend -r $LV"; lvextend -r -l +100%FREE "$LV"
fi

# 2. Packages.
pkgs=(docker.io python3-venv python3-pip make automake autoconf iproute2 bridge-utils cloud-guest-utils ethtool)
missing=()
for p in "${pkgs[@]}"; do dpkg -s "$p" >/dev/null 2>&1 || missing+=("$p"); done
if [ ${#missing[@]} -gt 0 ]; then
  did "apt install ${missing[*]}"
  export DEBIAN_FRONTEND=noninteractive
  apt-get update -q
  apt-get install -y -q "${missing[@]}"
fi

# 3. Docker enabled + user in docker group.
if ! systemctl is-enabled --quiet docker || ! systemctl is-active --quiet docker; then
  did "enable docker"; systemctl enable --now docker
fi
if ! id -nG "$LAB_USER" | tr ' ' '\n' | grep -qx docker; then
  did "add $LAB_USER to docker group"; usermod -aG docker "$LAB_USER"
fi

# 4. j2cli in a venv, symlinked to /usr/local/bin/j2.
# j2cli imports pkg_resources, which needs setuptools<81 in the venv.
if ! /opt/j2cli/bin/j2 --version >/dev/null 2>&1; then
  did "install j2cli venv"
  python3 -m venv /opt/j2cli
  /opt/j2cli/bin/pip install -q j2cli 'setuptools<81'
  # j2cli 0.3.10 uses imp.load_source, removed in Python 3.12: provide a tiny shim.
  cat > "$(/opt/j2cli/bin/python -c 'import sysconfig;print(sysconfig.get_paths()["purelib"])')/imp.py" <<'PY'
import importlib.util
import importlib.machinery


def load_source(name, path):
    loader = importlib.machinery.SourceFileLoader(name, path)
    spec = importlib.util.spec_from_loader(name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod
PY
fi
if [ "$(readlink /usr/local/bin/j2 2>/dev/null)" != /opt/j2cli/bin/j2 ]; then
  did "symlink j2"; ln -sf /opt/j2cli/bin/j2 /usr/local/bin/j2
fi

# 5. Kernel modules: loaded now and at boot.
# psample: start_sonic_vpp.sh modprobes it (and drop_monitor, built into this
# kernel) before starting docker-sonic-vpp; mlab starts the container directly.
conf=/etc/modules-load.d/mirswitch.conf
want=$'ip_tables\niptable_nat\niptable_filter\npsample'
if [ "$(cat "$conf" 2>/dev/null)" != "$want" ]; then
  did "write $conf"; printf '%s\n' "$want" > "$conf"
fi
for m in ip_tables iptable_nat iptable_filter psample; do
  grep -qw "^$m" /proc/modules || { did "modprobe $m"; modprobe "$m"; }
done

# 6. 16 GB swapfile.
if ! swapon --show=NAME --noheadings | grep -qx /swapfile; then
  did "create /swapfile 16G"
  if [ ! -f /swapfile ]; then
    fallocate -l 16G /swapfile
    chmod 600 /swapfile
    mkswap /swapfile >/dev/null
  fi
  swapon /swapfile
fi
grep -q '^/swapfile ' /etc/fstab || { did "fstab swapfile"; echo '/swapfile none swap sw 0 0' >> /etc/fstab; }

[ "$changed" -eq 0 ] && echo "no changes"
exit 0
