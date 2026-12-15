#!/usr/bin/env bash
PY=${PYTHON3_BIN:-$(command -v python3 2>/dev/null || echo /usr/bin/python3)}
exec "$PY" -B "$(dirname "$0")/review_fanout.py" "$@"
