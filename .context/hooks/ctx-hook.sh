#!/usr/bin/env bash
set -euo pipefail
shopt -s execfail
unset GIT_DIR GIT_WORK_TREE GIT_INDEX_FILE GIT_COMMON_DIR GIT_OBJECT_DIRECTORY GIT_ALTERNATE_OBJECT_DIRECTORIES GIT_NAMESPACE 2>/dev/null || true

_realpath() {
  local CDPATH=""
  [ $# -gt 0 ] && [ -n "$1" ] || return 1
  local target="$1"
  while [ "$target" != "/" ] && [ "${target%/}" != "$target" ]; do
    target="${target%/}"
  done
  if command -v realpath >/dev/null 2>&1; then
    if realpath -- "$target" 2>/dev/null; then
      return 0
    fi
  fi
  if command -v readlink >/dev/null 2>&1; then
    if readlink -f -- "$target" 2>/dev/null; then
      return 0
    fi
  fi
  local dir base depth=0
  while [ -L "$target" ]; do
    depth=$((depth + 1))
    if [ "$depth" -gt 40 ]; then
      return 1
    fi
    dir="$(dirname -- "$target" 2>/dev/null)" || return 1
    dir="$(cd -P -- "$dir" 2>/dev/null && pwd -P)" || return 1
    base="$(readlink -- "$target" 2>/dev/null)" || return 1
    case "$base" in
      /*) target="$base" ;;
      *)
        if [ "$dir" = "/" ]; then
          target="/$base"
        else
          target="$dir/$base"
        fi
        ;;
    esac
    while [ "$target" != "/" ] && [ "${target%/}" != "$target" ]; do
      target="${target%/}"
    done
  done
  if [ -d "$target" ]; then
    (cd -P -- "$target" 2>/dev/null && pwd -P)
  else
    dir="$(dirname -- "$target" 2>/dev/null)" || return 1
    dir="$(cd -P -- "$dir" 2>/dev/null && pwd -P)" || return 1
    base="${target##*/}"
    if [ "$dir" = "/" ]; then
      printf '/%s\n' "$base"
    else
      printf '%s/%s\n' "$dir" "$base"
    fi
  fi
}

_find_python311() {
  local cand
  for cand in python3 python3.15 python3.14 python3.13 python3.12 python3.11; do
    if command -v "$cand" >/dev/null 2>&1; then
      if "$cand" -I -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)' >/dev/null 2>&1; then
        printf '%s\n' "$cand"
        return 0
      fi
    fi
  done
  return 1
}

_hash_source() {
  local h=""
  if command -v sha256sum >/dev/null 2>&1; then
    h="$(printf '%s' "$1" | sha256sum 2>/dev/null | cut -c1-12)" || h=""
    if [[ "$h" =~ ^[0-9a-f]{12}$ ]]; then
      printf '%s\n' "$h"
      return 0
    fi
  fi
  if command -v shasum >/dev/null 2>&1; then
    h="$(printf '%s' "$1" | shasum -a 256 2>/dev/null | cut -c1-12)" || h=""
    if [[ "$h" =~ ^[0-9a-f]{12}$ ]]; then
      printf '%s\n' "$h"
      return 0
    fi
  fi
  if [ -n "${PY_BIN:-}" ]; then
    h="$("$PY_BIN" -I -c 'import hashlib, sys; print(hashlib.sha256(sys.argv[1].encode("utf-8")).hexdigest()[:12])' "$1" 2>/dev/null)" || h=""
    if [[ "$h" =~ ^[0-9a-f]{12}$ ]]; then
      printf '%s\n' "$h"
      return 0
    fi
  fi
  return 1
}

_is_agent_ctx_output() {
  case "${1:-}" in
    "agent-context "*|*$'\n'"agent-context "*) return 0 ;;
  esac
  return 1
}

_PY_UNSET_VARS=(PYTHONPATH PYTHONHOME PYTHONUSERBASE PYTHONSTARTUP PYTHONWARNINGS PYTHONINSPECT PYTHONPLATLIBDIR)
_PY_UNSET_ENV=(-u PYTHONPATH -u PYTHONHOME -u PYTHONUSERBASE -u PYTHONSTARTUP -u PYTHONWARNINGS -u PYTHONINSPECT -u PYTHONPLATLIBDIR)

_run_clean_py() {
  env "${_PY_UNSET_ENV[@]}" "$@"
}

# Why: shopt -s execfail prevents exec failure from aborting under set -e; save/restore _PY_UNSET_VARS
# so later fallback probes still see the caller's environment if exec fails.
_try_exec_clean() {
  local _had=() _old=() _i _v
  for _i in "${!_PY_UNSET_VARS[@]}"; do
    _v="${_PY_UNSET_VARS[$_i]}"
    if [ -n "${!_v+x}" ]; then
      _had[$_i]=1
      _old[$_i]="${!_v}"
    else
      _had[$_i]=0
      _old[$_i]=""
    fi
  done
  unset "${_PY_UNSET_VARS[@]}" 2>/dev/null || true
  set +e
  exec "$@"
  set -e
  for _i in "${!_PY_UNSET_VARS[@]}"; do
    if [ "${_had[$_i]}" -eq 1 ]; then
      export "${_PY_UNSET_VARS[$_i]}=${_old[$_i]}"
    fi
  done
  return 0
}

_hook_is_trusted_cache_venv() {
  local venv="$1"
  local parent="$2"
  local req_hash="${3:-}"
  local parent_real target rel_part
  [ -x "$venv/bin/ctx" ] && [ ! -d "$venv/bin/ctx" ] && [ -O "$venv/bin/ctx" ] || return 1
  if [ -L "$venv" ]; then
    target="$(_realpath "$venv" 2>/dev/null || true)"
    [ -n "$target" ] && [ -O "$target" ] || return 1
    if [ -n "$req_hash" ]; then
      [ -n "$parent" ] || return 1
      parent_real="$(_realpath "$parent" 2>/dev/null || true)"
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

# Why: Mirror scripts/ctx's _validate_cache_venv trust rules so ctx-hook.sh waits on .flock
# whenever scripts/ctx is creating or rebuilding PINNED_VENV (absent, incomplete user-owned dir,
# or a broken/unready ${SOURCE_HASH}.* symlink), without waiting on foreign symlinks or dirs.
_hook_can_wait_for_bootstrap() {
  local venv="$1"
  local parent="$2"
  local req_hash="$3"
  local parent_real target rel_part link_raw
  if [ ! -e "$venv" ] && [ ! -L "$venv" ]; then
    return 0
  fi
  if [ -L "$venv" ]; then
    if [ -e "$venv" ]; then
      parent_real="$(_realpath "$parent" 2>/dev/null || true)"
      target="$(_realpath "$venv" 2>/dev/null || true)"
      [ -n "$parent_real" ] && [ -n "$target" ] && [ -O "$target" ] || return 1
      case "$target" in
        "$parent_real/${req_hash}."*)
          rel_part="${target#${parent_real}/}"
          case "$rel_part" in
            */*) return 1 ;;
          esac
          return 0
          ;;
        *) return 1 ;;
      esac
    else
      link_raw="$(readlink "$venv" 2>/dev/null || true)"
      case "$link_raw" in
        */*|"") return 1 ;;
        "${req_hash}."*) return 0 ;;
        *) return 1 ;;
      esac
    fi
  fi
  [ -O "$venv" ] && { [ ! -x "$venv/bin/ctx" ] || [ -d "$venv/bin/ctx" ]; }
}

SELF_REAL="$(_realpath "$0" 2>/dev/null || printf '%s' "$0")"
ROOT="${SELF_REAL%/*}"
ROOT="${ROOT%/*}"
ROOT="${ROOT%/*}"
if [ -z "$ROOT" ]; then
  ROOT="/"
fi
SKILL_WRAPPER_REL=.agents/skills/agent-context/scripts/ctx
PY_BIN="$(_find_python311 || true)"

HARNESS="auto"
EVENT=""
expect_harness=0
expect_event=0
for arg in "$@"; do
  if [ "$expect_harness" -eq 1 ]; then
    HARNESS="$arg"
    expect_harness=0
    continue
  fi
  if [ "$expect_event" -eq 1 ]; then
    EVENT="$arg"
    expect_event=0
    continue
  fi
  case "$arg" in
    --harness=*)
      HARNESS="${arg#--harness=}"
      ;;
    --harness)
      expect_harness=1
      ;;
    --event=*)
      EVENT="${arg#--event=}"
      ;;
    --event)
      expect_event=1
      ;;
  esac
done

# Cache-layout contract (shared with .agents/skills/agent-context/scripts/ctx — keep in sync):
# 1. REPO_INSTALL_SOURCE parses the single-line INSTALL_SOURCE assignment without sourcing.
# 2. CACHE_ROOT is "$CTX_CACHE_DIR" or "${XDG_CACHE_HOME:-$HOME/.cache}/agent-context".
# 3. VENV_ROOT="$CACHE_ROOT/venvs", PINNED_VENV="$VENV_ROOT/$SOURCE_HASH" -> relative symlink "${SOURCE_HASH}.v.<suffix>".
# 4. Bootstrap lock path is _pin_flock="${PINNED_VENV}.flock".
# 5. Best-effort fallback symlink is "$TRUSTED_CACHE_ROOT/current-venv" -> "$PINNED_VENV".
# Resolve cache root (fail-open if invalid/untrusted) and extract pinned REPO_INSTALL_SOURCE.
TRUSTED_CACHE_ROOT=""
CACHE_ROOT=""
if [ -n "${CTX_CACHE_DIR:-}" ]; then
  case "$CTX_CACHE_DIR" in
    /*) CACHE_ROOT="$CTX_CACHE_DIR" ;;
  esac
else
  CACHE_BASE=""
  if [ -n "${XDG_CACHE_HOME:-}" ]; then
    case "$XDG_CACHE_HOME" in
      /*) CACHE_BASE="$XDG_CACHE_HOME" ;;
    esac
  fi
  if [ -z "$CACHE_BASE" ] && [ -n "${HOME:-}" ]; then
    case "$HOME" in
      /*) CACHE_BASE="$HOME/.cache" ;;
    esac
  fi
  if [ -n "$CACHE_BASE" ]; then
    CACHE_ROOT="${CACHE_BASE%/}/agent-context"
  fi
fi
if [ -n "$CACHE_ROOT" ]; then
  while [ "$CACHE_ROOT" != "/" ] && [ "${CACHE_ROOT%/}" != "$CACHE_ROOT" ]; do
    CACHE_ROOT="${CACHE_ROOT%/}"
  done
  if [ ! -L "$CACHE_ROOT" ] && { [ ! -e "$CACHE_ROOT" ] || [ -O "$CACHE_ROOT" ]; }; then
    TRUSTED_CACHE_ROOT="$CACHE_ROOT"
  fi
fi

# Why: Extract pinned INSTALL_SOURCE via pure line matching so hooks never source untrusted files;
# if syntax changes, emit a notice and fall back to PATH/Python/current-venv lookup.
_src_prefix='INSTALL_SOURCE="${CTX_INSTALL_SOURCE:-'
_src_suffix='}"'
REPO_INSTALL_SOURCE="${CTX_INSTALL_SOURCE:-}"
if [ -z "$REPO_INSTALL_SOURCE" ] && [ -r "$ROOT/$SKILL_WRAPPER_REL" ]; then
  _saw_src_line=0
  {
    while IFS= read -r _line; do
      case "$_line" in
        INSTALL_SOURCE=*)
          _saw_src_line=1
          _clean="${_line%%[[:space:]]#*}"
          _clean="${_clean%"${_clean##*[![:space:]]}"}"
          case "$_clean" in
            "$_src_prefix"*"$_src_suffix")
              REPO_INSTALL_SOURCE="${_clean#"$_src_prefix"}"
              REPO_INSTALL_SOURCE="${REPO_INSTALL_SOURCE%"$_src_suffix"}"
              ;;
          esac
          break
          ;;
      esac
    done < "$ROOT/$SKILL_WRAPPER_REL"
  } 2>/dev/null || true
  if [ "$_saw_src_line" -eq 1 ] && [ -z "$REPO_INSTALL_SOURCE" ]; then
    printf '[ctx-hook] notice: could not parse pinned INSTALL_SOURCE in %s\n' "$ROOT/$SKILL_WRAPPER_REL" >&2
  fi
fi
SOURCE_HASH=""
if [ -n "$REPO_INSTALL_SOURCE" ]; then
  SOURCE_HASH="$(_hash_source "$REPO_INSTALL_SOURCE" || true)"
fi

HOOK_LOCK_WAIT_SECS=30
case "${CTX_HOOK_LOCK_TIMEOUT:-}" in
  ""|*[!0-9]*) ;;
  *) HOOK_LOCK_WAIT_SECS="$CTX_HOOK_LOCK_TIMEOUT" ;;
esac

_pin_lock_timed_out=0
_pin_probe_err=""
_waited_lock=0
_pin_flock=""
PINNED_VENV=""

# 1. Repo-pinned user-owned cached skill venv (beats ambient PATH/python3 to avoid version skew)
if [ -n "$TRUSTED_CACHE_ROOT" ] && [ -n "$SOURCE_HASH" ]; then
  VENV_ROOT="$TRUSTED_CACHE_ROOT/venvs"
  if [ ! -L "$VENV_ROOT" ] && { [ ! -e "$VENV_ROOT" ] || [ -O "$VENV_ROOT" ]; }; then
    PINNED_VENV="$VENV_ROOT/$SOURCE_HASH"
    _pin_flock="${PINNED_VENV}.flock"
    # Why: Re-probe up to 3 times if PINNED_VENV rotates mid-probe (immutable symlink swap or legacy dir migration),
    # and wait once on LOCK_SH of .flock when scripts/ctx is actively bootstrapping.
    for _try in 1 2 3; do
      if _hook_is_trusted_cache_venv "$PINNED_VENV" "$VENV_ROOT" "$SOURCE_HASH"; then
        _before_is_link=0
        [ -L "$PINNED_VENV" ] && _before_is_link=1
        _before_real="$(_realpath "$PINNED_VENV" 2>/dev/null || true)"
        _exec_venv="$PINNED_VENV"
        if [ "$_before_is_link" -eq 1 ] && [ -n "$_before_real" ]; then
          _exec_venv="$_before_real"
        fi
        _probe_rc=0
        _probe_out="$(_run_clean_py "$_exec_venv/bin/ctx" hook --help </dev/null 2>&1)" || _probe_rc=$?
        if [ "$_probe_rc" -eq 0 ]; then
          _try_exec_clean "$_exec_venv/bin/ctx" --repo-root "$ROOT" hook "$@"
          _pin_probe_err="exec $_exec_venv/bin/ctx failed"
        else
          _pin_probe_err=""
          while IFS= read -r _err_line; do
            _err_line="${_err_line#"${_err_line%%[![:space:]]*}"}"
            if [ -n "$_err_line" ]; then
              _pin_probe_err="${_err_line:0:200}"
              break
            fi
          done <<< "$_probe_out"
          if [ -z "$_pin_probe_err" ]; then
            _pin_probe_err="hook --help exited $_probe_rc"
          fi
        fi
        _after_is_link=0
        [ -L "$PINNED_VENV" ] && _after_is_link=1
        _after_real="$(_realpath "$PINNED_VENV" 2>/dev/null || true)"
        if [ -e "$PINNED_VENV/bin/ctx" ] && [ "$_after_is_link" -eq "$_before_is_link" ] && [ "$_after_real" = "$_before_real" ]; then
          break
        fi
      else
        if [ "$_waited_lock" -eq 0 ] && [ -f "$_pin_flock" ] && [ ! -L "$_pin_flock" ] && [ -O "$_pin_flock" ] && \
           _hook_can_wait_for_bootstrap "$PINNED_VENV" "$VENV_ROOT" "$SOURCE_HASH"; then
          _waited_lock=1
          if command -v flock >/dev/null 2>&1; then
            flock -s -w "$HOOK_LOCK_WAIT_SECS" "$_pin_flock" true 2>/dev/null || _pin_lock_timed_out=1
          elif [ -n "$PY_BIN" ]; then
            "$PY_BIN" -I -c 'import fcntl, sys, time
end = time.monotonic() + float(sys.argv[2])
with open(sys.argv[1], "rb") as fh:
    while True:
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_SH | fcntl.LOCK_NB)
            break
        except BlockingIOError:
            if time.monotonic() >= end:
                raise SystemExit(1)
            time.sleep(0.05)
' "$_pin_flock" "$HOOK_LOCK_WAIT_SECS" 2>/dev/null || _pin_lock_timed_out=1
          fi
          if _hook_is_trusted_cache_venv "$PINNED_VENV" "$VENV_ROOT" "$SOURCE_HASH"; then
            _pin_lock_timed_out=0
            continue
          fi
          break
        else
          break
        fi
      fi
    done
  fi
fi

# 2. Installed ctx CLI on PATH (absolute dirs only, isolated from PYTHON* env vars; skip self-bootstrapping wrapper)
SEEN_REAL=":"
if [ -n "${PATH:-}" ]; then
  IFS=: read -ra PATH_DIRS <<< "$PATH"
  for dir in ${PATH_DIRS[@]+"${PATH_DIRS[@]}"}; do
    [ -z "$dir" ] && continue
    case "$dir" in
      /*) ;;
      *) continue ;;
    esac
    CANDIDATE="${dir%/}/ctx"
    if [ -x "$CANDIDATE" ] && [ ! -d "$CANDIDATE" ]; then
      CANDIDATE_REAL="$(_realpath "$CANDIDATE" 2>/dev/null || printf '%s' "$CANDIDATE")"
      case "$CANDIDATE_REAL" in
        */scripts/ctx) continue ;;
      esac
      case "$SEEN_REAL" in
        *":$CANDIDATE_REAL:"*) continue ;;
      esac
      SEEN_REAL="$SEEN_REAL$CANDIDATE_REAL:"
      _ver="$(_run_clean_py "$CANDIDATE" --version </dev/null 2>/dev/null)" || _ver=""
      if _is_agent_ctx_output "$_ver"; then
        if _run_clean_py "$CANDIDATE" hook --help </dev/null >/dev/null 2>&1; then
          _try_exec_clean "$CANDIDATE" --repo-root "$ROOT" hook "$@"
        fi
      fi
    fi
  done
fi

# 3. Current Python 3.11+ environment (isolated from cwd and env PYTHON* vars via -P -E and _PY_UNSET_ENV)
if [ -n "$PY_BIN" ]; then
  _ver="$(_run_clean_py "$PY_BIN" -P -E -m agent_context --version </dev/null 2>/dev/null)" || _ver=""
  if _is_agent_ctx_output "$_ver"; then
    if _run_clean_py "$PY_BIN" -P -E -m agent_context hook --help </dev/null >/dev/null 2>&1; then
      _try_exec_clean "$PY_BIN" -P -E -m agent_context --repo-root "$ROOT" hook "$@"
    fi
  fi
fi

# 4. User-owned fallback cached skill venvs (current-venv / legacy; no /tmp), isolated from PYTHON* env vars
if [ -n "$TRUSTED_CACHE_ROOT" ]; then
  if _hook_is_trusted_cache_venv "$TRUSTED_CACHE_ROOT/current-venv" "$TRUSTED_CACHE_ROOT"; then
    if _run_clean_py "$TRUSTED_CACHE_ROOT/current-venv/bin/ctx" hook --help </dev/null >/dev/null 2>&1; then
      _try_exec_clean "$TRUSTED_CACHE_ROOT/current-venv/bin/ctx" --repo-root "$ROOT" hook "$@"
    fi
  fi
  if [ -n "${CTX_CACHE_DIR:-}" ]; then
    if _hook_is_trusted_cache_venv "$TRUSTED_CACHE_ROOT" ""; then
      if _run_clean_py "$TRUSTED_CACHE_ROOT/bin/ctx" hook --help </dev/null >/dev/null 2>&1; then
        _try_exec_clean "$TRUSTED_CACHE_ROOT/bin/ctx" --repo-root "$ROOT" hook "$@"
      fi
    fi
  elif _hook_is_trusted_cache_venv "$TRUSTED_CACHE_ROOT/venv" "$TRUSTED_CACHE_ROOT"; then
    if _run_clean_py "$TRUSTED_CACHE_ROOT/venv/bin/ctx" hook --help </dev/null >/dev/null 2>&1; then
      _try_exec_clean "$TRUSTED_CACHE_ROOT/venv/bin/ctx" --repo-root "$ROOT" hook "$@"
    fi
  fi
fi

# 5. Fail open if ctx with hook support is not installed in this environment
_fail_msg=""
if [ "$_pin_lock_timed_out" -eq 1 ]; then
  _fail_msg="[ctx-hook] warning: timed out after ${HOOK_LOCK_WAIT_SECS}s waiting for bootstrap lock ${_pin_flock}; session gate bypassed (run $ROOT/$SKILL_WRAPPER_REL --version)"
elif [ -n "$_pin_probe_err" ]; then
  _fail_msg="[ctx-hook] warning: cached pinned venv $PINNED_VENV failed health check ($_pin_probe_err); session gate bypassed (remove $PINNED_VENV or run $ROOT/$SKILL_WRAPPER_REL --version)"
else
  _fail_msg="[ctx-hook] warning: agent-context CLI (>=0.2.0) not found; session gate bypassed (run $ROOT/$SKILL_WRAPPER_REL --version or install agent-context)"
fi
printf '%s\n' "$_fail_msg" >&2
cat >/dev/null || true
case "$EVENT" in
  session_start|SessionStart)
    _json_msg=""
    if [ -n "$PY_BIN" ]; then
      _json_msg="$("$PY_BIN" -I -c 'import json, sys; print(json.dumps(sys.argv[1]))' "$_fail_msg" 2>/dev/null || true)"
    fi
    if [ -z "$_json_msg" ]; then
      _esc="${_fail_msg//\\/\\\\}"
      _esc="${_esc//\"/\\\"}"
      _esc="${_esc//$'\n'/\\n}"
      _esc="${_esc//$'\r'/\\r}"
      _esc="${_esc//$'\t'/\\t}"
      _json_msg="\"$_esc\""
    fi
    case "$HARNESS" in
      claude|codex)
        printf '{"systemMessage":%s,"hookSpecificOutput":{"hookEventName":"SessionStart","additionalContext":%s}}\n' "$_json_msg" "$_json_msg"
        ;;
      cursor)
        printf '{"additional_context":%s}\n' "$_json_msg"
        ;;
      *)
        printf '{"systemMessage":%s}\n' "$_json_msg"
        ;;
    esac
    ;;
  *)
    printf '{}\n'
    ;;
esac
