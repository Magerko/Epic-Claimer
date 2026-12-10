#!/bin/bash
# Double-click entry for macOS (Terminal opens this file). Everything is done by start.sh.
cd -- "$(dirname -- "$0")" || exit 1
export EPIC_CLAIMER_PAUSE=1
exec bash ./start.sh "$@"
