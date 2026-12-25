#!/bin/bash
set -e
if [ -f "$HOME/.agent/env" ]; then
  set -a
  . "$HOME/.agent/env"
  set +a
fi
cd "$(dirname "$0")"
exec python3 -B -m phase1 "$@"
