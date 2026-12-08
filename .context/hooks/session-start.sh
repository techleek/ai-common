#!/usr/bin/env bash
# DEPRECATED: legacy single-session script kept for compatibility; use .context/hooks/ctx-hook.sh.
set -euo pipefail
ROOT="$(git rev-parse --show-toplevel 2>/dev/null || pwd)"
if [ -x "$ROOT/.agents/skills/agent-context/scripts/ctx" ]; then
  "$ROOT/.agents/skills/agent-context/scripts/ctx" --repo-root "$ROOT" start >/dev/null
else
  ctx --repo-root "$ROOT" start >/dev/null
fi
