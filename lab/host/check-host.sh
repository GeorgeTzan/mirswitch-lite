#!/usr/bin/env bash
# Prints PASS/FAIL per host check; exits non-zero on any FAIL.
rc=0
check() { # name, command...
  local name=$1; shift
  if "$@" >/dev/null 2>&1; then echo "PASS $name"; else echo "FAIL $name"; rc=1; fi
}
root_fs_ge_400G() { [ "$(df -BG --output=size / | tail -1 | tr -dc 0-9)" -ge 400 ]; }
swap_ge_15G()     { [ "$(awk '/SwapTotal/{print $2}' /proc/meminfo)" -ge $((15*1024*1024)) ]; }
docker_ok()       { docker info; }
kvm_present()     { [ -c /dev/kvm ]; }
cpu_sse4_2()      { grep -qw sse4_2 /proc/cpuinfo; }
modules_loaded()  { local m; for m in ip_tables iptable_nat iptable_filter psample; do grep -qw "^$m" /proc/modules || return 1; done; }
python_venv()     { python3 -c 'import venv, ensurepip'; }
j2cli()           { command -v j2 && j2 --version; }

check root_fs_ge_400G root_fs_ge_400G
check swap_ge_15G swap_ge_15G
check docker_usable_without_sudo docker_ok
check kvm_present kvm_present
check cpu_sse4_2 cpu_sse4_2
check modules_loaded modules_loaded
check python_venv python_venv
check j2cli j2cli
exit $rc
