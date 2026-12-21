#!/usr/bin/env bash
# Zip the KOReader plugin, ready to unzip into koreader/plugins/ on the Kindle.
#   scripts/build-plugin-zip.sh 1.2.3 [out-dir]      -> out-dir/kidshelf.koplugin-1.2.3.zip
# The version is written into the zipped _meta.lua only; the source file has none.
set -euo pipefail

version="${1:?usage: scripts/build-plugin-zip.sh <version> [out-dir]}"
[[ "$version" =~ ^[0-9A-Za-z.-]+$ ]] || { echo "bad version: $version" >&2; exit 1; }
out="${2:-dist}"
here="$(cd "$(dirname "$0")/.." && pwd)"
mkdir -p "$out"
zip_path="$(cd "$out" && pwd)/kidshelf.koplugin-$version.zip"

work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT
mkdir "$work/kidshelf.koplugin"
cp "$here"/kindle/kidshelf.koplugin/*.lua "$work/kidshelf.koplugin/"
awk -v v="$version" '{ print } /^return \{$/ { print "    version = \"" v "\"," }' \
  "$here/kindle/kidshelf.koplugin/_meta.lua" > "$work/kidshelf.koplugin/_meta.lua"
grep -q "version = \"$version\"" "$work/kidshelf.koplugin/_meta.lua" ||
  { echo "couldn't add the version to _meta.lua" >&2; exit 1; }

rm -f "$zip_path"
(cd "$work" && zip -qrX "$zip_path" kidshelf.koplugin)
echo "$zip_path"
