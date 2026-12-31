#!/bin/bash
# Installs PiOpsin on an existing Raspberry Pi OS (64-bit), or removes it.
#
#   sudo ./appliance/install.sh              install, and start at every boot
#   sudo ./appliance/install.sh --rt         also install and use the real-time kernel
#   sudo ./appliance/install.sh --protect    also make the system read-only, so that power can be cut at any time
#   sudo ./appliance/install.sh --unprotect  make the system writable again (needed before system updates)
#   sudo ./appliance/install.sh --remove
set -euo pipefail

here="$(cd "$(dirname "$0")" && pwd)"
target=/usr/lib/python3/dist-packages/piopsin
boot=/boot/firmware
rt=no protect=no action=install

fail() { echo "install.sh: $*" >&2; exit 1; }

for arg in "$@"; do
    case "$arg" in
        --rt) rt=yes ;;
        --protect) protect=yes ;;
        --unprotect) action=unprotect ;;
        --remove) action=remove ;;
        *) sed -n '2,8p' "$0"; exit 2 ;;
    esac
done
[ "$(id -u)" = 0 ] || fail "please run it with sudo"

is_overlay() { grep -q ' / overlay ' /proc/self/mounts; }

unprotect() {
    mount -o remount,rw "$boot"
    sed -i -E 's/ ?overlayroot=[^ ]*//' "$boot/cmdline.txt"
    sync
}

if [ "$action" = unprotect ]; then
    unprotect
    echo "Restart now (sudo reboot). After that the system is writable; do not cut the power without shutting down."
    exit 0
fi
is_overlay && fail "the system is protected; run '$0 --unprotect' and restart first"

if [ "$action" = remove ]; then
    systemctl disable --now piopsin.service piopsin-storage.service 2>/dev/null || true
    rm -rf "$target" /usr/bin/piopsin /etc/systemd/system/piopsin.service \
        /etc/systemd/system/piopsin-storage.service /etc/sysctl.d/90-piopsin.conf /etc/default/piopsin
    systemctl daemon-reload
    echo "Removed. Settings and frames in /var/lib/piopsin and /var/lib/piopsin-buffer were left alone."
    exit 0
fi

[ "$(uname -m)" = aarch64 ] || fail "a 64-bit system is needed"
[ -f "$boot/config.txt" ] || fail "this is not a Raspberry Pi OS (no $boot/config.txt)"
# shellcheck source=/dev/null
. /etc/os-release
case "${VERSION_CODENAME:-}" in
    trixie) ;;
    bookworm) echo "Note: TTL lines need the libgpiod of the next system version (trixie) and are off on this one." ;;
    *) echo "Note: ${PRETTY_NAME:-this system} has not been tried." ;;
esac

apt-get update
mapfile -t packages < "$here/packages"
apt-get install -y --no-install-recommends "${packages[@]}"

rm -rf "$target"
cp -r "$here/../src/piopsin" "$target"
find "$target" -name __pycache__ -prune -exec rm -rf {} +
python3 -m compileall -q "$target"
cp -r "$here/common/." /
mkdir -p /var/lib/piopsin /var/lib/piopsin-buffer
systemctl daemon-reload
sysctl -q --system || true
systemctl enable piopsin-storage.service piopsin.service

if [ "$rt" = yes ]; then
    apt-get install -y linux-image-rpi-v8-rt
    piopsin setup --kernel rt
fi

if [ "$protect" = yes ]; then
    apt-get install -y overlayroot
    if ! blkid -t LABEL=PIOPSIN-CFG >/dev/null; then
        # The system partition forgets everything at a restart. The boot partition does not.
        sed -i "s|^PIOPSIN_STATE=.*|PIOPSIN_STATE=$boot/piopsin|" /etc/default/piopsin
        mkdir -p "$boot/piopsin"
        cp -n /var/lib/piopsin/* "$boot/piopsin/" 2>/dev/null || true
    fi
    if ! blkid -t LABEL=PIOPSIN-BUF >/dev/null; then
        # A buffer "on storage" would really be in RAM, where it would only take room from the real one.
        sed -i "s|^PIOPSIN_BUFFER=.*|PIOPSIN_BUFFER=/nonexistent|" /etc/default/piopsin
        echo "Note: network outages are bridged from RAM only. For a longer buffer, format a USB drive with"
        echo "      sudo mkfs.ext4 -L PIOPSIN-BUF /dev/sdX1   and run this again."
    fi
    sed -i -E "s|^(\S+\s+$boot\s+vfat\s+)\S+|\1defaults,ro|" /etc/fstab
    # recurse=0: only the system partition is protected this way; the buffer must stay writable.
    grep -q overlayroot= "$boot/cmdline.txt" || sed -i '1s/$/ overlayroot=tmpfs:recurse=0/' "$boot/cmdline.txt"
fi

echo
echo "Installed. Restart to begin: sudo reboot"
echo "Then check the camera with: sudo piopsin doctor"
