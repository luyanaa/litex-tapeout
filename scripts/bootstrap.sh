#!/bin/sh
set -eu
cd "$(dirname "$0")/.."
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements.txt
python -m pip install git+https://github.com/litex-hub/pythondata-misc-tapcfg.git
python -m pytest
