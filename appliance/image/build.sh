#!/bin/bash
# Builds the ready-made SD card image with pi-gen, Raspberry Pi's own image builder, inside Docker.
# Needs Docker, about 15 GB of disk and an hour (much less on a 64-bit ARM computer).
#
#   NATIVE=yes ./build.sh     without Docker: as root, with the packages listed in pi-gen's "depends" installed
#   APT_PROXY=http://…        through a package cache
set -euo pipefail

here="$(cd "$(dirname "$0")" && pwd)"
repo="$(cd "$here/../.." && pwd)"
work="${WORK:-$here/work}"
pigen="${PIGEN_REF:-arm64}"

version="$(sed -n 's/^__version__ = "\(.*\)"/\1/p' "$repo/src/piopsin/__init__.py")"
rm -rf "$work/pi-gen"
mkdir -p "$work"
git clone --depth 1 --branch "$pigen" https://github.com/RPi-Distro/pi-gen.git "$work/pi-gen"
git -C "$work/pi-gen" log -1 --format='Building with pi-gen %H of %ci'

cp -r "$here/stage-piopsin" "$work/pi-gen/stage-piopsin"
sed 's/#.*//' "$repo/appliance/packages" | xargs >> "$work/pi-gen/stage-piopsin/00-install/00-packages-nr"
mkdir -p "$work/pi-gen/piopsin"
cp -r "$repo/src" "$repo/appliance" "$work/pi-gen/piopsin/"
rm -rf "$work/pi-gen/piopsin/appliance/image/work"

cat > "$work/pi-gen/config" <<EOF
IMG_NAME='piopsin-$version'
RELEASE='trixie'
STAGE_LIST='stage0 stage1 stage-piopsin'
DEPLOY_COMPRESSION='xz'
TARGET_HOSTNAME='piopsin'
FIRST_USER_NAME='piopsin'
FIRST_USER_PASS='$(head -c 24 /dev/urandom | base64 | tr -d "'")'
DISABLE_FIRST_BOOT_USER_RENAME=1
ENABLE_CLOUD_INIT=0
ENABLE_SSH=0
LOCALE_DEFAULT='C.UTF-8'
KEYBOARD_KEYMAP='us'
TIMEZONE_DEFAULT='Etc/UTC'
EOF
[ -z "${APT_PROXY:-}" ] || echo "APT_PROXY='$APT_PROXY'" >> "$work/pi-gen/config"

if [ "${NATIVE:-no}" = yes ]; then
    (cd "$work/pi-gen" && ./build.sh)
else
    (cd "$work/pi-gen" && ./build-docker.sh)
fi
mkdir -p "$here/deploy"
cp "$work/pi-gen/deploy/"*.img.xz "$here/deploy/"
(cd "$here/deploy" && sha256sum ./*.img.xz > SHA256SUMS)
ls -l "$here/deploy"
