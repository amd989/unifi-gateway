#!/bin/sh
# The packages moved to https://packages.alejandro.md. This script runs the
# setup script there instead of adding the old repository.
set -e

BASE="https://packages.alejandro.md"
echo "unifi-gateway's packages moved to $BASE. Setting that up instead." >&2

# The old OpenWrt feed has no index, which would make the package list update
# in the new setup fail.
for f in /etc/opkg/customfeeds.conf /etc/apk/repositories; do
  if [ -f "$f" ]; then
    sed -i '/amd989\.github\.io\/unifi-gateway/d' "$f"
  fi
done

# Fetched first, so a failed download stops here rather than in the pipe.
SETUP="$(curl -fsSL "$BASE/setup.sh")"
sh -c "$SETUP"

# On apt and dnf the new setup retires the old source. On FreeBSD, point it at
# the new repository: pkg upgrades from the repository it installed from.
repo=/usr/local/etc/pkg/repos/unifi-gateway.conf
if [ -f "$repo" ]; then
  sed -i '' "s,https*://amd989\.github\.io/unifi-gateway/freebsd,$BASE/pkg," "$repo"
fi
