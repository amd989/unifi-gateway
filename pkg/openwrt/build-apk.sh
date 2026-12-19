#!/bin/sh
# Build an OpenWRT .apk (Alpine Package Keeper) from Python source files.
# For OpenWRT 25.12+ which uses apk instead of opkg.
# Ships pure Python — depends on python3 + python3-psutil + python3-cryptodome (PyCryptodome).
#
# Usage: ./build-apk.sh <version>
#
# OpenWRT uses apk-tools 3, whose packages are a binary format (ADB) that only `apk mkpkg` writes. The
# gzipped tars of apk-tools 2 are rejected. Runs in an Alpine container, so this needs Docker and no SDK.
set -e

VERSION="${1:?Usage: build-apk.sh <version>}"
# apk writes a pre-release as 1.2.0_rc1, not 1.2.0-rc1
APK_VERSION="$(echo "$VERSION" | sed 's/-/_/')-r0"
ALPINE_IMAGE="${ALPINE_IMAGE:-alpine:3.23}"
PKG_DIR="$(cd "$(dirname "$0")" && pwd)"
ROOT_DIR="$(cd "$PKG_DIR/../.." && pwd)"
WORK="$(mktemp -d)"

trap 'rm -rf "$WORK"' EXIT

# ── Data (installed files) ─────────────────────────────────────────
mkdir -p "$WORK/data/usr/bin"
mkdir -p "$WORK/data/usr/lib/unifi-gateway/collectors"
mkdir -p "$WORK/data/usr/lib/unifi-gateway/provisioners"
mkdir -p "$WORK/data/etc/init.d"
mkdir -p "$WORK/data/etc/unifi-gateway"

cp "$PKG_DIR/unifi-gateway.wrapper" "$WORK/data/usr/bin/unifi-gateway"
chmod 755 "$WORK/data/usr/bin/unifi-gateway"

for f in unifi_gateway.py unifi_protocol.py tools.py tlv.py daemon.py datacollector.py; do
    cp "$ROOT_DIR/$f" "$WORK/data/usr/lib/unifi-gateway/$f"
done
# Whole packages, not a list of files: a module left out here only fails once installed on the router
cp "$ROOT_DIR"/collectors/*.py "$WORK/data/usr/lib/unifi-gateway/collectors/"
cp "$ROOT_DIR"/provisioners/*.py "$WORK/data/usr/lib/unifi-gateway/provisioners/"

cp "$PKG_DIR/unifi-gateway.init" "$WORK/data/etc/init.d/unifi-gateway"
chmod 755 "$WORK/data/etc/init.d/unifi-gateway"
cp "$ROOT_DIR/conf/unifi-gateway.sample.conf" "$WORK/data/etc/unifi-gateway/unifi-gateway.sample.conf"

# Same modes whatever the checkout's umask
find "$WORK/data" -type d -exec chmod 755 {} +
find "$WORK/data" -type f -exec chmod 644 {} +
chmod 755 "$WORK/data/usr/bin/unifi-gateway" "$WORK/data/etc/init.d/unifi-gateway"

# ── Install scripts ────────────────────────────────────────────────
mkdir -p "$WORK/control"
cat > "$WORK/control/post-install" <<'EOF'
#!/bin/sh
if [ ! -f /etc/unifi-gateway/unifi-gateway.conf ]; then
    cp /etc/unifi-gateway/unifi-gateway.sample.conf /etc/unifi-gateway/unifi-gateway.conf
    echo "Created /etc/unifi-gateway/unifi-gateway.conf from sample — edit before starting!"
fi
/etc/init.d/unifi-gateway enable 2>/dev/null || true
echo "UniFi Gateway installed. Edit /etc/unifi-gateway/unifi-gateway.conf then run:"
echo "  /etc/init.d/unifi-gateway start"
EOF
chmod 755 "$WORK/control/post-install"

cat > "$WORK/control/pre-deinstall" <<'EOF'
#!/bin/sh
/etc/init.d/unifi-gateway stop 2>/dev/null || true
/etc/init.d/unifi-gateway disable 2>/dev/null || true
EOF
chmod 755 "$WORK/control/pre-deinstall"

# ── Assemble .apk ──────────────────────────────────────────────────
# The files are copied inside the container so they belong to root in the package
mkdir -p "$ROOT_DIR/dist"
docker run --rm -i -v "$WORK:/work:ro" -e VERSION="$APK_VERSION" "$ALPINE_IMAGE" sh -e > "$WORK/package.apk" <<'EOF'
cp -R /work/data /tmp/data
chown -R 0:0 /tmp/data
apk mkpkg \
    --info "name:unifi-gateway" \
    --info "version:$VERSION" \
    --info "description:UniFi Gateway Emulator — emulates a UniFi Gateway Lite to a UniFi Controller" \
    --info "arch:noarch" \
    --info "license:MIT" \
    --info "url:https://github.com/amd989/unifi-gateway" \
    --info "maintainer:amd989 <amd989@users.noreply.github.com>" \
    --info "depends:python3 python3-psutil python3-cryptodome" \
    --script "post-install:/work/control/post-install" \
    --script "pre-deinstall:/work/control/pre-deinstall" \
    --files /tmp/data \
    --output /tmp/package.apk >&2
cat /tmp/package.apk
EOF
[ -s "$WORK/package.apk" ] || { echo "apk mkpkg produced no package" >&2; exit 1; }
cp "$WORK/package.apk" "$ROOT_DIR/dist/unifi-gateway-${APK_VERSION}.apk"

echo "Package created: dist/unifi-gateway-${APK_VERSION}.apk"
