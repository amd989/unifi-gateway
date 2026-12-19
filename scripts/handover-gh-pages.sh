#!/usr/bin/env bash
#
# Hands users of the old package repository (amd989.github.io/unifi-gateway,
# the gh-pages branch) over to packages.alejandro.md.
#
# GitHub Pages can't redirect package managers, and apt wouldn't accept a
# redirect anyway: it stops updating when a repository's Origin changes. So the
# old repository gets one last release, whose packages move the machine over.
#
# usage: handover-gh-pages.sh fetch <incoming-dir>
#        handover-gh-pages.sh publish <incoming-dir> <gh-pages-checkout>
#
# Needs curl, zstd, dpkg-deb, reprepro, createrepo_c and gpg. publish signs with
# the key named by SIGN_KEY.

set -euo pipefail

NEW_BASE="${NEW_BASE:-https://packages.alejandro.md}"
HERE="$(cd "$(dirname "$0")/.." && pwd)"

die() { echo "handover: $*" >&2; exit 1; }

# Take the packages exactly as the new repository serves them: the debs match
# the GitHub Release, and the rpms are signed, which the release's are not.
fetch() {
  local in="$1" arch path primary
  mkdir -p "$in/deb" "$in/rpm"

  for arch in amd64 arm64 armhf; do
    curl -fsSL "$NEW_BASE/deb/dists/stable/main/binary-$arch/Packages" -o "$in/Packages"
    path="$(awk '/^Package: /{p=($2=="unifi-gateway")} p && /^Filename: /{f=$2} END{print f}' "$in/Packages")"
    [ -n "$path" ] || die "unifi-gateway ($arch) is not in $NEW_BASE/deb"
    curl -fsSL "$NEW_BASE/deb/$path" -o "$in/deb/$(basename "$path")"
  done
  rm "$in/Packages"

  local version
  version="$(dpkg-deb -f "$(ls "$in"/deb/unifi-gateway_*_amd64.deb)" Version)"
  version="${version%-*}"

  curl -fsSL "$NEW_BASE/rpm/repodata/repomd.xml" -o "$in/repomd.xml"
  primary="$(grep -oE 'repodata/[^"]*-primary\.xml\.zst' "$in/repomd.xml" | head -n 1)" || true
  [ -n "$primary" ] || die "no primary.xml.zst in $NEW_BASE/rpm"
  curl -fsSL "$NEW_BASE/rpm/$primary" -o "$in/primary.zst"
  zstd -dcq "$in/primary.zst" | grep -oE 'packages/[^"]+\.rpm' > "$in/rpms"
  for path in $(grep -E "^packages/unifi-gateway-${version//./\\.}-[^-]+\.(x86_64|aarch64)\.rpm$" "$in/rpms") \
              $(grep -E '^packages/alejandro-md-release-' "$in/rpms" | sort -V | tail -n 1); do
    curl -fsSL "$NEW_BASE/rpm/$path" -o "$in/rpm/$(basename "$path")"
  done
  rm "$in/repomd.xml" "$in/primary.zst" "$in/rpms"
  [ "$(ls "$in"/rpm/*.rpm | wc -l)" -eq 3 ] || die "expected 3 rpms for $version, got: $(ls "$in/rpm")"

  echo "$version" > "$in/version"
}

publish() {
  local in="$1" site="$2" deb arch version f
  : "${SIGN_KEY:?set SIGN_KEY to the signing key fingerprint}"

  for deb in "$in"/deb/unifi-gateway_*.deb; do
    dpkg-deb --info "$deb" postinst | grep packages.alejandro.md >/dev/null ||
      die "$(basename "$deb") does not move users over. Release a version after 0.5.1 first."
  done

  # Origin and Label must stay as they were. apt stops updating from a
  # repository that changes them until the user accepts it by hand.
  mkdir "$site/conf"
  cat > "$site/conf/distributions" <<EOF
Origin: unifi-gateway
Label: unifi-gateway
Codename: stable
Architectures: amd64 arm64 armhf
Components: main
Description: UniFi Gateway Emulator packages
SignWith: $SIGN_KEY
EOF
  for deb in "$in"/deb/*.deb; do
    arch="$(dpkg-deb -f "$deb" Architecture)"
    version="$(dpkg-deb -f "$deb" Version)"
    if reprepro -b "$site" list stable unifi-gateway | grep -qxF "stable|main|$arch: unifi-gateway $version"; then
      echo "already published: $version ($arch)"
    else
      reprepro -b "$site" includedeb stable "$deb"
    fi
  done
  rm -r "$site/conf"

  # The 0.2.1 rpms were never signed, so dnf refused them. Start over.
  rm -rf "$site/rpm"
  mkdir -p "$site/rpm/packages"
  cp "$in"/rpm/*.rpm "$site/rpm/packages/"
  createrepo_c --quiet "$site/rpm"
  gpg --batch --yes --local-user "$SIGN_KEY" --armor --detach-sign "$site/rpm/repodata/repomd.xml"

  # Built by "pkg repo" on FreeBSD; see the handover workflow.
  if [ -d "$in/pkg" ]; then
    mkdir -p "$site/freebsd"
    cp "$in"/pkg/* "$site/freebsd/"
  fi

  # The old one-liners are quoted elsewhere, so every name keeps working.
  for f in setup-apt.sh setup-rpm.sh setup-pkg.sh setup-openwrt.sh setup-opkg.sh; do
    install -m 0755 "$HERE/gh-pages/setup.sh" "$site/$f"
  done
  cp "$HERE/gh-pages/index.html" "$site/index.html"
}

case "${1:-}" in
  fetch)   [ $# -eq 2 ] || die "usage: $0 fetch <incoming-dir>"; fetch "$2" ;;
  publish) [ $# -eq 3 ] || die "usage: $0 publish <incoming-dir> <gh-pages-checkout>"; publish "$2" "$3" ;;
  *) die "usage: $0 fetch|publish ..." ;;
esac
