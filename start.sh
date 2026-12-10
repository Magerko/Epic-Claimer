#!/usr/bin/env bash
# Epic-Claimer launcher for Linux and macOS. Russian text lives in app/launcher.py.
UV_VERSION="0.13.14"  # uv version to install when it is missing; keep in sync with docker/Dockerfile
cd -- "$(dirname -- "$0")" || { echo "Cannot open the program folder"; exit 1; }

ALIVE_FILE="$(mktemp 2>/dev/null || echo "")"
[ -n "$ALIVE_FILE" ] && export EPIC_CLAIMER_ALIVE="$ALIVE_FILE"

# Started from a file manager (parent is not a shell) with no arguments: keep the window open.
if [ -z "${EPIC_CLAIMER_PAUSE:-}" ] && [ "$#" -eq 0 ] && [ -t 0 ]; then
    parent="$(ps -o comm= -p "$PPID" 2>/dev/null | sed 's|.*/||; s|^-||')"
    case "$parent" in
        bash|zsh|sh|dash|fish|ksh|tcsh|csh|login|sshd|tmux*|screen*) ;;
        *) EPIC_CLAIMER_PAUSE=1 ;;
    esac
fi
export EPIC_CLAIMER_PAUSE="${EPIC_CLAIMER_PAUSE:-}"

pause_if_needed() {
    if [ -n "$EPIC_CLAIMER_PAUSE" ] && [ -t 0 ]; then
        read -r -p "Press Enter to close this window..." _
    fi
}

cleanup() { [ -n "$ALIVE_FILE" ] && rm -f "$ALIVE_FILE"; }

if [ -z "${EPIC_CLAIMER_HOME:-}" ]; then
    if [ "$(uname -s)" = "Darwin" ]; then
        EPIC_CLAIMER_HOME="$HOME/Library/Application Support/Epic-Claimer"
    else
        EPIC_CLAIMER_HOME="${XDG_DATA_HOME:-$HOME/.local/share}/epic-claimer"
    fi
fi
export EPIC_CLAIMER_HOME
export UV_PROJECT_ENVIRONMENT="${UV_PROJECT_ENVIRONMENT:-$EPIC_CLAIMER_HOME/venv}"

export PATH="$HOME/.local/bin:$HOME/.cargo/bin:$PATH"

if ! command -v uv >/dev/null 2>&1; then
    echo "uv (the Python package manager) was not found. Installing it from https://astral.sh/uv ..."
    if command -v curl >/dev/null 2>&1; then
        curl -LsSf https://astral.sh/uv/${UV_VERSION}/install.sh | sh
    elif command -v wget >/dev/null 2>&1; then
        wget -qO- https://astral.sh/uv/${UV_VERSION}/install.sh | sh
    else
        echo "Neither curl nor wget is available. Install one of them, or install uv by hand:"
        echo "https://docs.astral.sh/uv/getting-started/installation/"
        cleanup; pause_if_needed; exit 1
    fi
    export PATH="$HOME/.local/bin:$HOME/.cargo/bin:$PATH"
    if ! command -v uv >/dev/null 2>&1; then
        echo "Could not install uv. Check your internet connection and run this file again."
        cleanup; pause_if_needed; exit 1
    fi
fi

uv run --locked --no-dev app/launcher.py "$@"
RC=$?

# If the launcher never started (uv itself failed) it could not show its own pause.
if [ "$RC" -ne 0 ] && [ -n "$ALIVE_FILE" ] && [ ! -s "$ALIVE_FILE" ]; then
    pause_if_needed
fi
cleanup
exit "$RC"
