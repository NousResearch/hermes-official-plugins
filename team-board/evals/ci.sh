#!/usr/bin/env bash
# The storage and team tests run the plugin's real requests against Linear's published schema, which needs graphql-core.
set -euo pipefail
python -m pip install --quiet graphql-core==3.3.2
python -m pytest -q tests/test_store.py tests/test_team.py
