#!/usr/bin/env bash
set -euo pipefail

SELF_REAL="$(python3 -c 'import os, sys; print(os.path.realpath(sys.argv[1]))' "$0")"
ROOT="$(dirname "$(dirname "$(dirname "$SELF_REAL")")")"

HARNESS="auto"
expect_harness=0
for arg in "$@"; do
  if [ "$expect_harness" -eq 1 ]; then
    HARNESS="$arg"
    expect_harness=0
    continue
  fi
  case "$arg" in
    --harness=*)
      HARNESS="${arg#--harness=}"
      ;;
    --harness)
      expect_harness=1
      ;;
  esac
done

# 1. Source checkout development tree
if [ -f "$ROOT/src/agent_context/cli.py" ]; then
  if PYTHONPATH="$ROOT/src${PYTHONPATH:+:$PYTHONPATH}" python3 -m agent_context hook --help >/dev/null 2>&1; then
    PYTHONPATH="$ROOT/src${PYTHONPATH:+:$PYTHONPATH}" exec python3 -m agent_context --repo-root "$ROOT" hook "$@"
  fi
fi

# 2. Installed ctx CLI on PATH — skip the self-bootstrapping skill wrapper so hooks
# never trigger pip/venv network installs, and probe `hook --help` to avoid ConTeXt or pre-0.2 binaries.
if command -v ctx >/dev/null 2>&1; then
  CTX_BIN="$(command -v ctx)"
  CTX_REAL="$(python3 -c 'import os, sys; print(os.path.realpath(sys.argv[1]))' "$CTX_BIN" 2>/dev/null || true)"
  case "$CTX_REAL" in
    */.agents/skills/agent-context/scripts/ctx)
      ;;
    *)
      if "$CTX_BIN" hook --help >/dev/null 2>&1; then
        exec "$CTX_BIN" --repo-root "$ROOT" hook "$@"
      fi
      ;;
  esac
fi

# 3. Current Python environment
if python3 -m agent_context hook --help >/dev/null 2>&1; then
  exec python3 -m agent_context --repo-root "$ROOT" hook "$@"
fi

# 4. User-owned cached skill venv (never fall back to shared /tmp when HOME/XDG are unset)
CACHE_VENV="${CTX_CACHE_DIR:-}"
if [ -z "$CACHE_VENV" ]; then
  if [ -n "${XDG_CACHE_HOME:-}" ]; then
    CACHE_VENV="$XDG_CACHE_HOME/agent-context/venv"
  elif [ -n "${HOME:-}" ]; then
    CACHE_VENV="$HOME/.cache/agent-context/venv"
  fi
fi
if [ -n "$CACHE_VENV" ] && [ -x "$CACHE_VENV/bin/ctx" ] && [ -O "$CACHE_VENV/bin/ctx" ]; then
  if "$CACHE_VENV/bin/ctx" hook --help >/dev/null 2>&1; then
    exec "$CACHE_VENV/bin/ctx" --repo-root "$ROOT" hook "$@"
  fi
fi

# 5. Fail open if ctx with hook support is not installed in this environment
cat >/dev/null || true
case "$HARNESS" in
  antigravity)
    printf '{"decision":"allow"}\n'
    ;;
  cursor)
    printf '{"permission":"allow"}\n'
    ;;
  *)
    printf '{}\n'
    ;;
esac
