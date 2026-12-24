#!/usr/bin/env bash
# Build dist/tpa.pyz: one file holding tpa_tui and its dependencies (textual).
# Run it on any machine with python3 and pip. Pi machines only need python3.
set -euo pipefail

cd "$(dirname "$0")/.."
BUILD="$(mktemp -d)"
trap 'rm -rf "$BUILD"' EXIT

python3 -m pip install --quiet --upgrade --target "$BUILD" --only-binary=:all: .

# The archive must be architecture independent, so fail on compiled modules.
if find "$BUILD" \( -name '*.so' -o -name '*.pyd' \) | grep -q .; then
  echo "Compiled extension found; the .pyz would not run on every Pi:" >&2
  find "$BUILD" \( -name '*.so' -o -name '*.pyd' \) >&2
  exit 1
fi

find "$BUILD" -name '__pycache__' -type d -prune -exec rm -rf {} +
rm -rf "$BUILD/bin"
mkdir -p dist
python3 -m zipapp "$BUILD" -o dist/tpa.pyz -p "/usr/bin/env python3" -c -m "tpa_tui.__main__:run"
echo "Built dist/tpa.pyz ($(du -h dist/tpa.pyz | cut -f1))"
