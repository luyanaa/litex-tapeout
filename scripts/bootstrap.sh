#!/bin/sh
set -eu
cd "$(dirname "$0")/.."
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements.txt
python -m pip install git+https://github.com/litex-hub/pythondata-misc-tapcfg.git

# The vendored LiteX JTAGPHY needs create_jtag_domain=False for the TAP-owned
# TCK domain.  Keep the patch reviewable in-tree, but make a clean checkout
# apply it or fail loudly instead of producing a non-reproducible build.
patch="$(pwd)/patches/litex-jtag-phy-create-domain.patch"
if git -C deps/litex apply --check "$patch" 2>/dev/null; then
    git -C deps/litex apply "$patch"
elif git -C deps/litex apply --reverse --check "$patch" 2>/dev/null; then
    :
else
    echo "bootstrap: deps/litex is neither patched nor cleanly patchable" >&2
    exit 1
fi

python -m pytest
