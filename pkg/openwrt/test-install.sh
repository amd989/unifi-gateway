#!/bin/sh
# Install an OpenWRT package on a real OpenWRT image, with its dependencies from the OpenWRT feeds,
# and check that the installed program starts.
#
# Usage: ./test-install.sh <package.ipk|package.apk> [image]
# PLATFORM sets docker's --platform, e.g. linux/aarch64_generic for the armsr-armv8 images.
set -e

PACKAGE="${1:?Usage: test-install.sh <package.ipk|package.apk> [image]}"
case "$PACKAGE" in
    *.ipk) IMAGE="${2:-openwrt/rootfs:x86-64-v24.10.8}" ;;
    *.apk) IMAGE="${2:-openwrt/rootfs:x86-64-v25.12.6}" ;;
    *) echo "not an .ipk or .apk: $PACKAGE" >&2; exit 1 ;;
esac
DIR="$(cd "$(dirname "$PACKAGE")" && pwd)"

docker run --rm -i --platform "${PLATFORM:-linux/amd64}" -v "$DIR:/pkg:ro" \
    -e FILE="/pkg/$(basename "$PACKAGE")" "$IMAGE" sh -e <<'EOF'
mkdir -p /var/lock /var/run /tmp
case "$FILE" in
*.ipk) opkg update >/dev/null; opkg install "$FILE"; remove="opkg remove" ;;
*.apk) apk update >/dev/null; apk add --allow-untrusted "$FILE"; remove="apk del" ;;
esac

echo "== installed files"
ls -ln /usr/bin/unifi-gateway /etc/init.d/unifi-gateway /etc/unifi-gateway/
[ -z "$(find /usr/lib/unifi-gateway /usr/bin/unifi-gateway /etc/unifi-gateway /etc/init.d/unifi-gateway ! -user 0)" ]
[ -x /usr/bin/unifi-gateway ] && [ -x /etc/init.d/unifi-gateway ]
[ -f /etc/unifi-gateway/unifi-gateway.conf ]    # created by the install script

echo "== the program starts"
unifi-gateway --help >/dev/null
cd /usr/lib/unifi-gateway
python3 - <<'PY'
import importlib, pathlib
for package in ('collectors', 'provisioners'):
    for path in sorted(pathlib.Path(package).glob('*.py')):
        importlib.import_module(package if path.stem == '__init__' else f'{package}.{path.stem}')
PY
# Not adopted yet, so it stops by itself after reading its config and the interfaces
UNIFI_GW_CONFIG=/etc/unifi-gateway/unifi-gateway.conf unifi-gateway run 2>&1 | tee /tmp/run.log
grep -q 'emulating UXG' /tmp/run.log
grep -q 'run set-adopt first' /tmp/run.log

echo "== removal"
cd / && $remove unifi-gateway >/dev/null
[ ! -e /usr/bin/unifi-gateway ]
echo "OK"
EOF
