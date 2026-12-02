# mlab-mirswitch boot step, sourced as the first command of start_sonic.sh (bash).
#
# The fake ONIE step (mirswitch.env.onie) reads /etc/mirswitch/eeprom.bin, writes
# /host/machine.conf, links /usr/share/sonic/platform and puts the platform's BSP on
# sys.path. Its failure stops the boot here with its one line "mirsw-onie: <reason>"
# on stderr: there is no fallback platform.
#
# start_sonic.sh, start.sh and everything supervisord starts read $PLATFORM/$HWSKU, so
# they are exported from the EEPROM's platform. The image ENV leaves both empty, so a
# `docker exec` tool's device_info.get_platform() reads machine.conf instead.
PLATFORM="$(python3 -m mirswitch.env.onie)" || exit 1
HWSKU="$(awk '{print $1; exit}' "/usr/share/sonic/device/$PLATFORM/default_sku" 2>/dev/null)"
if [ -z "$HWSKU" ] || [ ! -d "/usr/share/sonic/device/$PLATFORM/$HWSKU" ]; then
    echo "mirsw-onie: no hwsku dir for platform $PLATFORM" >&2
    exit 1
fi
export PLATFORM HWSKU
