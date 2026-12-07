#!/bin/sh
# Rebuild wheels/ (offline package bundle for the Docker build).
# Run on a machine WITH internet access, Linux x86_64 + Python 3.12 (or inside
# `docker run --rm -v "$PWD":/src -w /src python:3.12-slim sh scripts/make_wheelhouse.sh`).
set -e
rm -rf wheels /tmp/wh-venv
python3 -m venv /tmp/wh-venv
. /tmp/wh-venv/bin/activate
pip install -q setuptools "pandas==2.3.3"
pip install -q ".[web,indicators]"
pip freeze --exclude fund-monitor | grep -v '^fund' > /tmp/wh-req.txt
mkdir -p wheels
pip wheel -q -r /tmp/wh-req.txt -w wheels
cp /tmp/wh-req.txt wheels/requirements.txt
echo "wheels/: $(ls wheels | wc -l) files"
