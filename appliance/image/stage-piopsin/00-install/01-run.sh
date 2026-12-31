#!/bin/bash -e
# Turns the minimal Raspberry Pi OS of the stages before into a camera.
source=/pi-gen/piopsin
[ -d "$source" ] || source="${BASE_DIR}/piopsin"

install -d "${ROOTFS_DIR}/usr/lib/python3/dist-packages"
cp -r "$source/src/piopsin" "${ROOTFS_DIR}/usr/lib/python3/dist-packages/"
cp -r "$source/appliance/common/." "$source/appliance/image-files/." "${ROOTFS_DIR}/"
install -m 755 "$source/appliance/image/piopsin.txt" "${ROOTFS_DIR}/boot/firmware/piopsin.txt"
install -d "${ROOTFS_DIR}/var/lib/piopsin" "${ROOTFS_DIR}/var/lib/piopsin-buffer"

on_chroot << EOF
set -e
python3 -m compileall -q /usr/lib/python3/dist-packages/piopsin

# The real-time kernel, and nothing on the header that would get in the way of the TTL lines.
python3 - << 'PY'
from pathlib import Path
from piopsin.server.system import edit_boot_config
path = Path("/boot/firmware/config.txt")
text = path.read_text().replace("dtparam=audio=on", "dtparam=audio=off")
text = text.rstrip("\n") + "\ndisable_splash=1\nboot_delay=0\n"
path.write_text(edit_boot_config(text, None, "off", "rt"))
PY

# Protected system. It forgets everything at a restart, so systemd would take every start for the first one after an
# update and do its long list of preparations again and again; the two conditions prevent that. Without "resize", which would let the system partition take the whole card.
sed -i -E 's/ ?console=serial0,[0-9]+//; s/ ?\bresize\b//; s/^ +//; 1s/\$/ quiet overlayroot=tmpfs:recurse=0 systemd.condition_first_boot=no systemd.condition_needs_update=no/' /boot/firmware/cmdline.txt
sed -i -E 's|^(\S+\s+/boot/firmware\s+vfat\s+)\S+|\1defaults,ro|' /etc/fstab

# The user exists for logging in on request (piopsin.txt); until then there is no way in.
passwd -l ${FIRST_USER_NAME}
echo "${FIRST_USER_NAME} ALL=(ALL) NOPASSWD: ALL" > /etc/sudoers.d/010-piopsin
chmod 440 /etc/sudoers.d/010-piopsin
rm -f /etc/ssh/ssh_host_*

systemctl enable piopsin-storage.service piopsin-identity.service piopsin.service systemd-networkd.service avahi-daemon.service
systemctl disable ssh.service
for unit in NetworkManager.service ModemManager.service apt-daily.timer apt-daily-upgrade.timer man-db.timer \
    e2scrub_all.timer fstrim.timer dpkg-db-backup.timer logrotate.timer rpi-eeprom-update.service \
    systemd-networkd-wait-online.service regenerate_ssh_host_keys.service userconfig.service \
    bluetooth.service hciuart.service triggerhappy.service systemd-firstboot.service systemd-remount-fs.service \
    cron.service e2scrub_reap.service wpa_supplicant.service; do
    systemctl mask "\$unit" 2>/dev/null || true
done
EOF
