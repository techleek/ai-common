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
_hook_realpath() {
  local target="$1"
  if command -v realpath >/dev/null 2>&1; then
    realpath -- "$target" 2>/dev/null && return 0
  fi
  if command -v readlink >/dev/null 2>&1; then
    readlink -f -- "$target" 2>/dev/null && return 0
  fi
  python3 -c 'import os, sys; print(os.path.realpath(sys.argv[1]))' "$target" 2>/dev/null
}

_hook_hash_source() {
  local src="$1" h=""
  if command -v sha256sum >/dev/null 2>&1; then
    h="$(printf '%s' "$src" | sha256sum 2>/dev/null | cut -c1-12)" || h=""
    if [[ "$h" =~ ^[0-9a-f]{12}$ ]]; then printf '%s\n' "$h"; return 0; fi
  fi
  if command -v shasum >/dev/null 2>&1; then
    h="$(printf '%s' "$src" | shasum -a 256 2>/dev/null | cut -c1-12)" || h=""
    if [[ "$h" =~ ^[0-9a-f]{12}$ ]]; then printf '%s\n' "$h"; return 0; fi
  fi
  python3 -I -c 'import hashlib, sys; print(hashlib.sha256(sys.argv[1].encode("utf-8")).hexdigest()[:12])' "$src" 2>/dev/null
}

_hook_read_install_source() {
  local wrapper="$ROOT/.agents/skills/agent-context/scripts/ctx" line default_src
  local prefix='INSTALL_SOURCE="${CTX_INSTALL_SOURCE:-'
  local suffix='}"'
  [ -f "$wrapper" ] || return 1
  if [ -n "${CTX_INSTALL_SOURCE:-}" ]; then
    printf '%s\n' "$CTX_INSTALL_SOURCE"
    return 0
  fi
  line="$(grep -m1 '^INSTALL_SOURCE=' "$wrapper" 2>/dev/null || true)"
  case "$line" in
    "$prefix"*"$suffix")
      default_src="${line#"$prefix"}"
      default_src="${default_src%"$suffix"}"
      [ -n "$default_src" ] && printf '%s\n' "$default_src" && return 0
      ;;
  esac
  return 1
}

_hook_is_trusted_cache_venv() {
  local venv="$1" parent="${2:-}" req_hash="${3:-}" parent_real target rel_part
  [ -x "$venv/bin/ctx" ] && [ ! -d "$venv/bin/ctx" ] && [ -O "$venv/bin/ctx" ] || return 1
  if [ -L "$venv" ]; then
    target="$(_hook_realpath "$venv" 2>/dev/null || true)"
    [ -n "$target" ] && [ -O "$target" ] || return 1
    if [ -n "$req_hash" ]; then
      [ -n "$parent" ] || return 1
      parent_real="$(_hook_realpath "$parent" 2>/dev/null || true)"
      [ -n "$parent_real" ] || return 1
      case "$target" in
        "$parent_real/${req_hash}."*)
          rel_part="${target#${parent_real}/}"
          case "$rel_part" in
            */*) return 1 ;;
          esac
          ;;
        *) return 1 ;;
      esac
    fi
  elif [ ! -O "$venv" ]; then
    return 1
  fi
  return 0
}

_hook_try_cache_venv() {
  local venv="$1" parent="${2:-}" req_hash="${3:-}"
  shift 3 || return 1
  [ -n "$venv" ] || return 1
  if _hook_is_trusted_cache_venv "$venv" "$parent" "$req_hash"; then
    if "$venv/bin/ctx" hook --help </dev/null >/dev/null 2>&1; then
      exec "$venv/bin/ctx" --repo-root "$ROOT" hook "$@"
    fi
  fi
  return 1
}

CACHE_ROOT="${CTX_CACHE_DIR:-}"
if [ -z "$CACHE_ROOT" ]; then
  if [ -n "${XDG_CACHE_HOME:-}" ]; then
    CACHE_ROOT="$XDG_CACHE_HOME/agent-context"
  elif [ -n "${HOME:-}" ]; then
    CACHE_ROOT="$HOME/.cache/agent-context"
  fi
fi
if [ -n "$CACHE_ROOT" ]; then
  while [ "$CACHE_ROOT" != "/" ] && [ "${CACHE_ROOT%/}" != "$CACHE_ROOT" ]; do
    CACHE_ROOT="${CACHE_ROOT%/}"
  done
  if [ ! -L "$CACHE_ROOT" ] && [ -d "$CACHE_ROOT" ] && [ -O "$CACHE_ROOT" ]; then
    HOOK_INSTALL_SRC="$(_hook_read_install_source || true)"
    HOOK_SOURCE_HASH=""
    if [ -n "$HOOK_INSTALL_SRC" ]; then
      HOOK_SOURCE_HASH="$(_hook_hash_source "$HOOK_INSTALL_SRC" || true)"
    fi
    # Match scripts/ctx cache layout: venvs/<source-hash> (strict direct-child symlink check).
    if [ -n "$HOOK_SOURCE_HASH" ] && [ ! -L "$CACHE_ROOT/venvs" ] && [ -d "$CACHE_ROOT/venvs" ] && [ -O "$CACHE_ROOT/venvs" ]; then
      _hook_try_cache_venv "$CACHE_ROOT/venvs/$HOOK_SOURCE_HASH" "$CACHE_ROOT/venvs" "$HOOK_SOURCE_HASH" "$@" || true
    fi
    # Fallback symlink written by scripts/ctx.
    _hook_try_cache_venv "$CACHE_ROOT/current-venv" "" "" "$@" || true
    # Legacy cache layout ($CACHE_ROOT/venv).
    _hook_try_cache_venv "$CACHE_ROOT/venv" "" "" "$@" || true
  fi
  # Legacy direct venv path via CTX_CACHE_DIR.
  if [ -n "${CTX_CACHE_DIR:-}" ]; then
    _hook_try_cache_venv "$CACHE_ROOT" "" "" "$@" || true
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
