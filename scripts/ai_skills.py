#!/usr/bin/env python3
"""ai-skills: install shared skills from ai-common into your user environment.

Nothing is copied into project repos. One git checkout of ai-common is the
single source of truth; skills are exposed to every LLM tool via symlinks, so
a `git pull` updates every tool at once.

    ~/.agents/ai-common/                         git checkout (AI_COMMON_HOME)
    ~/.agents/skills/<name>  -> ../ai-common/skills/<name>     hub (open Agent Skills path:
                                                               Codex, Cursor, OpenCode, others)
    ~/.claude/skills/<name>  -> ../../.agents/skills/<name>    Claude Code
    ~/.gemini/skills/<name>  -> ../../.agents/skills/<name>    Gemini CLI
    ~/.gemini/config/skills/<name>, ~/.gemini/antigravity-cli/skills/<name>   Antigravity
    ~/.agents/ai-common.json                     your selection + targets + last update

Links are relative and computed from the *real* (symlink-resolved) parent dir,
so they stay correct even if e.g. ~/.claude is itself a dotfiles symlink.
Links ai-skills did not create, and real directories, are never touched.

Commands:
    install [--all | -s NAME ...] [--target T ...]   select skills and link them
    add -s NAME ...  /  remove -s NAME ...           change the selection
    update [--quiet] [--max-age SECONDS] [--strict]  git pull + relink (offline-safe; --strict fails on a failed pull)
    status                                           show skills, targets, link health
    autoupdate on|off                                Claude hook + OpenCode plugin + cron
    uninstall                                        remove all managed links and hooks

Zero runtime dependencies (Python 3.11+ stdlib).
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path

try:
    import fcntl
except ImportError:
    fcntl = None

# --------------------------------------------------------------------------- #
# Paths & defaults
# --------------------------------------------------------------------------- #
REPO_ROOT = Path(__file__).resolve().parent.parent  # the checkout this script lives in


def home() -> Path:
    return Path(os.environ.get("AI_SKILLS_HOME_DIR", Path.home()))


def agents_dir() -> Path:
    return home() / ".agents"


def hub_dir() -> Path:
    return agents_dir() / "skills"


def state_path() -> Path:
    return agents_dir() / "ai-common.json"


def lock_path() -> Path:
    return agents_dir() / "ai-common.lock"


def checkout() -> Path:
    """Where ai-common lives. ~/.agents/ai-common if present, else this script's repo."""
    env = os.environ.get("AI_COMMON_HOME")
    if env:
        return Path(env)
    default = agents_dir() / "ai-common"
    return default if default.exists() else REPO_ROOT


def skills_src() -> Path:
    return checkout() / "skills"


# Tool skill dirs that get a link to the hub. The hub itself (~/.agents/skills)
# already covers tools that read the open Agent Skills location.
# A target is linked by default only when its tool's home dir exists.
KNOWN_TARGETS: dict[str, str] = {
    "claude": ".claude/skills",
    "gemini": ".gemini/skills",
    "antigravity": ".gemini/config/skills",          # Antigravity IDE (global)
    "antigravity-cli": ".gemini/antigravity-cli/skills",
    "codex": ".codex/skills",     # opt-in: Codex already reads ~/.agents/skills
    "cursor": ".cursor/skills",   # opt-in: Cursor already reads ~/.agents/skills
}
# How to tell a tool is installed (any path exists). Default: the skills dir's parent.
# ~/.gemini alone is ambiguous: Antigravity creates it too.
DETECT: dict[str, tuple[str, ...]] = {
    "gemini": (".gemini/settings.json", ".gemini/skills"),
}
DEFAULT_TARGETS = ("claude", "gemini", "antigravity", "antigravity-cli")

NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
HOOK_MARK = "ai-skills update"
HOOK_CMD_RE = re.compile(r"ai-skills['\"]?\s+update\b")
OPENCODE_PLUGIN_MARK = "// Managed by ai-skills (ai-skills update)"
CRON_MARK = "# ai-skills autoupdate"


def log(msg: str, quiet: bool = False) -> None:
    if not quiet:
        print(msg)


def warn(msg: str) -> None:
    print(f"warning: {msg}", file=sys.stderr)


# --------------------------------------------------------------------------- #
# State
# --------------------------------------------------------------------------- #
def load_state() -> dict:
    p = state_path()
    if p.is_file():
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            warn(f"{p} is not valid JSON; starting fresh")
    return {"skills": [], "targets": None, "last_update": 0}


def atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    mode = stat.S_IMODE(path.stat().st_mode) if path.exists() else None
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        if mode is not None:
            os.chmod(tmp, mode)
        tmp.replace(path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


@contextlib.contextmanager
def state_lock():
    lp = lock_path()
    lp.parent.mkdir(parents=True, exist_ok=True)
    with lp.open("a+", encoding="utf-8") as f:
        if fcntl is not None:
            fcntl.flock(f.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            if fcntl is not None:
                fcntl.flock(f.fileno(), fcntl.LOCK_UN)


def save_state(state: dict) -> None:
    atomic_write(state_path(), json.dumps(state, indent=2, sort_keys=True) + "\n")


def active_targets(state: dict) -> dict[str, Path]:
    names = state.get("targets")
    if names is None:  # auto: default tools that are actually installed
        names = [t for t in DEFAULT_TARGETS
                 if any((home() / d).exists()
                        for d in DETECT.get(t, (str(Path(KNOWN_TARGETS[t]).parent),)))]
    out = {}
    for t in names:
        rel = KNOWN_TARGETS.get(t, t)  # unknown names are treated as a path relative to ~
        out[t] = home() / rel
    return out


# --------------------------------------------------------------------------- #
# Skill discovery & validation
# --------------------------------------------------------------------------- #
def parse_frontmatter(text: str) -> dict[str, str] | None:
    if not text.startswith("---\n"):
        return None
    end = text.find("\n---", 4)
    if end == -1:
        return None
    meta: dict[str, str] = {}
    for line in text[4:end].splitlines():
        if not line.strip() or line[0] in " \t#":
            continue
        key, sep, value = line.partition(":")
        if sep:
            meta[key.strip()] = value.strip().strip("\"'")
    return meta


def validate_skill(path: Path) -> list[str]:
    errs: list[str] = []
    if not NAME_RE.match(path.name):
        errs.append(f"{path.name}: directory name must be kebab-case [a-z0-9-], max 64 chars")
    md = path / "SKILL.md"
    if not md.is_file():
        return errs + [f"{path.name}: missing SKILL.md"]
    meta = parse_frontmatter(md.read_text(encoding="utf-8"))
    if meta is None:
        return errs + [f"{path.name}: SKILL.md must start with a --- frontmatter block"]
    if meta.get("name") != path.name:
        errs.append(f"{path.name}: frontmatter name {meta.get('name')!r} must equal directory name")
    desc = meta.get("description", "")
    if not desc:
        errs.append(f"{path.name}: frontmatter description is required")
    elif len(desc) > 1024:
        errs.append(f"{path.name}: description exceeds 1024 chars")
    for p in path.rglob("*"):
        if p.is_symlink():
            errs.append(f"{path.name}: symlinks are not allowed inside a skill ({p.relative_to(path)})")
    return errs


def available() -> dict[str, Path]:
    src = skills_src()
    if not src.is_dir():
        return {}
    return {p.name: p for p in sorted(src.iterdir())
            if p.is_dir() and not p.name.startswith((".", "_")) and (p / "SKILL.md").is_file()}


def selected(state: dict) -> list[str]:
    avail = available()
    sel = state.get("skills", [])
    names = list(avail) if sel == "*" else [n for n in sel if n in avail]
    return sorted(n for n in names if not validate_skill(avail[n]))


# --------------------------------------------------------------------------- #
# Symlinks
# --------------------------------------------------------------------------- #
def norm(p: Path) -> Path:
    """Canonical absolute form of a link *target*.

    Paths under $HOME are re-rooted on the real home but keep their logical
    components (so ~/.agents/ai-common stays an indirection that can be
    re-pointed); other paths are made absolute without resolving.
    """
    p = Path(os.path.abspath(p))
    h = Path(os.path.abspath(home()))
    if p.is_relative_to(h):
        return h.resolve() / p.relative_to(h)
    return p


def rel_link_target(link: Path, target: Path) -> str:
    """Relative path from the link's *real* parent dir to the target.

    The link's parent is fully resolved because that is what the OS resolves a
    relative link against; this keeps links correct when e.g. ~/.claude is a
    dotfiles symlink.
    """
    return os.path.relpath(norm(target), link.parent.resolve())


def _dest(link: Path) -> Path:
    return Path(os.path.normpath(link.parent.resolve() / os.readlink(link)))


def points_to(link: Path, target: Path) -> bool:
    """True if `link` is a symlink whose (possibly dangling) target is `target`."""
    return link.is_symlink() and _dest(link) in (norm(target), target.resolve())


def is_managed(link: Path, managed_root: Path) -> bool:
    """A symlink whose target lies directly in managed_root (even if dangling)."""
    return link.is_symlink() and _dest(link).parent in (norm(managed_root), managed_root.resolve())


def ensure_link(link: Path, target: Path, managed_root: Path, quiet: bool) -> bool:
    if points_to(link, target):
        return True
    if link.is_symlink() and not is_managed(link, managed_root):
        warn(f"{link} is a symlink not managed by ai-skills; leaving it alone")
        return False
    if link.exists() and not link.is_symlink():
        warn(f"{link} already exists as a real directory/file; leaving it alone")
        return False
    link.parent.mkdir(parents=True, exist_ok=True)
    if link.is_symlink():
        link.unlink()
    link.symlink_to(rel_link_target(link, target), target_is_directory=True)
    log(f"linked    {link} -> {os.readlink(link)}", quiet)
    return True


def prune(dir_: Path, managed_root: Path, keep: set[str], quiet: bool) -> None:
    if not dir_.is_dir():
        return
    for entry in dir_.iterdir():
        if entry.name not in keep and is_managed(entry, managed_root):
            entry.unlink()
            log(f"unlinked  {entry}", quiet)


def reconcile(state: dict, quiet: bool = False) -> int:
    names = selected(state)
    keep = set(names)
    src = skills_src()
    hub = hub_dir()
    rc = 0
    for n in names:
        if not ensure_link(hub / n, src / n, src, quiet):
            rc = 1
    prune(hub, src, keep, quiet)
    for tdir in active_targets(state).values():
        for n in names:
            if (hub / n).is_symlink() and points_to(hub / n, src / n):
                if not ensure_link(tdir / n, hub / n, hub, quiet):
                    rc = 1
        prune(tdir, hub, keep, quiet)
    return rc


# --------------------------------------------------------------------------- #
# Git
# --------------------------------------------------------------------------- #
def git(*args: str, timeout: int = 60) -> subprocess.CompletedProcess:
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0")
    return subprocess.run(["git", "-C", str(checkout()), *args], capture_output=True,
                          text=True, timeout=timeout, env=env)


def pull(quiet: bool) -> bool:
    if not (checkout() / ".git").exists():
        log(f"{checkout()} is not a git checkout; skipping pull", quiet)
        return True
    try:
        before = git("rev-parse", "HEAD").stdout.strip()
        r = git("pull", "--ff-only", "--quiet")
    except (OSError, subprocess.TimeoutExpired) as e:
        warn(f"git pull failed ({e}); keeping current skills")
        return False
    if r.returncode != 0:
        warn(f"git pull failed; keeping current skills: {r.stderr.strip()}")
        return False
    after = git("rev-parse", "HEAD").stdout.strip()
    if before != after:
        log(f"updated   ai-common {before[:7]} -> {after[:7]}", quiet)
    return True


# --------------------------------------------------------------------------- #
# Auto-update: Claude Code SessionStart hook + OpenCode plugin + cron
# --------------------------------------------------------------------------- #
def self_cmd() -> str:
    return shlex.quote(str(checkout() / "bin" / "ai-skills"))


def hook_command() -> str:
    # Background + no output: never slows or pollutes session start; throttled.
    return f"({self_cmd()} update --quiet --max-age 3600 >/dev/null 2>&1 &) # {HOOK_MARK}"


def claude_settings() -> Path:
    return home() / ".claude" / "settings.json"


def _is_ai_skills_hook(h: object) -> bool:
    if not isinstance(h, dict):
        return False
    cmd = h.get("command")
    return isinstance(cmd, str) and (HOOK_MARK in cmd or bool(HOOK_CMD_RE.search(cmd)))


def _read_claude_settings(p: Path) -> tuple[dict | None, str]:
    if not p.parent.is_dir():
        return None, "n/a"
    if p.is_symlink() and not p.exists():
        return None, "dangling"
    target = p.resolve() if p.is_symlink() else p
    if target.exists() and not target.is_file():
        return None, "non-file"
    if not target.is_file():
        return {}, "absent"
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None, "invalid"
    if not isinstance(data, dict):
        return None, "invalid"
    if "hooks" in data:
        hooks = data["hooks"]
        if not isinstance(hooks, dict):
            return None, "invalid"
        if "SessionStart" in hooks:
            ss = hooks["SessionStart"]
            if not isinstance(ss, list):
                return None, "invalid"
            for g in ss:
                if not isinstance(g, dict):
                    return None, "invalid"
                if "hooks" in g and not isinstance(g["hooks"], list):
                    return None, "invalid"
    return data, "ok"


def set_claude_hook(enable: bool) -> None:
    p = claude_settings()
    if not p.parent.is_dir():
        log("skip      Claude hook (~/.claude not found)")
        return
    with state_lock():
        data, status = _read_claude_settings(p)
        if status in ("dangling", "non-file", "invalid"):
            warn(f"{p} is {status}; leaving it alone")
            return
        assert data is not None
        target = p.resolve() if p.is_symlink() else p
        hooks = data.get("hooks")
        if not isinstance(hooks, dict):
            hooks = {}
            data["hooks"] = hooks
        groups = hooks.get("SessionStart")
        if not isinstance(groups, list):
            groups = []
            hooks["SessionStart"] = groups
        # drop any previous ai-skills hook
        for g in groups:
            if isinstance(g.get("hooks"), list):
                g["hooks"] = [h for h in g["hooks"] if not _is_ai_skills_hook(h)]
        groups[:] = [g for g in groups if g.get("hooks")]
        if enable:
            groups.append({"hooks": [{"type": "command", "command": hook_command()}]})
        if not groups:
            hooks.pop("SessionStart", None)
        if not hooks:
            data.pop("hooks", None)
        atomic_write(target, json.dumps(data, indent=2) + "\n")
        log(f"{'enabled' if enable else 'disabled':9} Claude Code SessionStart hook in {p}")


def opencode_config_dir() -> Path:
    xdg = os.environ.get("XDG_CONFIG_HOME", "")
    base = Path(xdg) if xdg and os.path.isabs(xdg) else home() / ".config"
    return base / "opencode"


def opencode_plugin() -> Path:
    return opencode_config_dir() / "plugins" / "ai-skills-autoupdate.js"


def opencode_installed() -> bool:
    return opencode_config_dir().is_dir() or (home() / ".opencode").is_dir()


def _is_owned_opencode_plugin(p: Path) -> bool:
    if p.is_symlink() or not p.is_file():
        return False
    try:
        return OPENCODE_PLUGIN_MARK in p.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return False


def opencode_plugin_source() -> str:
    bin_path = json.dumps(str(checkout() / "bin" / "ai-skills"))
    return f"""{OPENCODE_PLUGIN_MARK}. Do not edit manually.
import {{ Plugin }} from "@opencode/plugin"
import {{ spawn }} from "node:child_process"

const BIN = {bin_path}
let running = false

function runUpdate() {{
  if (running) return
  running = true
  try {{
    const child = spawn(BIN, ["update", "--quiet", "--max-age", "3600"], {{
      stdio: "ignore",
      detached: true,
    }})
    child.on("error", () => {{ running = false }})
    child.on("exit", () => {{ running = false }})
    child.unref()
  }} catch {{
    running = false
  }}
}}

export default Plugin.define({{
  id: "ai-skills-autoupdate",
  setup(ctx) {{
    const controller = new AbortController()
    runUpdate()
    void (async () => {{
      try {{
        for await (const event of ctx.event.subscribe({{
          types: ["session.created"],
          signal: controller.signal,
        }})) {{
          if (event?.type !== "session.created") continue
          runUpdate()
        }}
      }} catch (err) {{
        if (!controller.signal.aborted) {{
          console.error("[ai-skills-autoupdate] event subscription error:", err)
        }}
      }}
    }})()

    return () => controller.abort()
  }},
}})
"""


def set_opencode_plugin(enable: bool) -> None:
    p = opencode_plugin()
    installed = opencode_installed()
    if not installed and (enable or (not p.exists() and not p.is_symlink())):
        log(f"skip      OpenCode plugin ({opencode_config_dir()} or ~/.opencode not found)")
        return
    for ancestor in (opencode_config_dir(), p.parent):
        if (ancestor.exists() or ancestor.is_symlink()) and not ancestor.is_dir():
            warn(f"{ancestor} is not a directory; leaving OpenCode plugin alone")
            return
    with state_lock():
        exists = p.exists() or p.is_symlink()
        if exists and not _is_owned_opencode_plugin(p):
            warn(f"{p} is not managed by ai-skills; leaving it alone")
            return
        if enable:
            atomic_write(p, opencode_plugin_source())
            log(f"enabled   OpenCode auto-update plugin in {p}")
            return
        p.unlink(missing_ok=True)
        log(f"disabled  OpenCode auto-update plugin in {p}")


def _opencode_plugin_state(p: Path) -> str:
    for ancestor in (opencode_config_dir(), p.parent):
        if (ancestor.exists() or ancestor.is_symlink()) and not ancestor.is_dir():
            return "foreign"
    try:
        st = p.lstat()
    except FileNotFoundError:
        return "off" if opencode_installed() else "n/a"
    except OSError:
        return "foreign"
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        return "foreign"
    try:
        text = p.read_text(encoding="utf-8", errors="ignore")
    except FileNotFoundError:
        return "off" if opencode_installed() else "n/a"
    except OSError:
        return "foreign"
    return "on" if OPENCODE_PLUGIN_MARK in text else "foreign"


def _read_crontab() -> tuple[int, list[str]]:
    cur = subprocess.run(["crontab", "-l"], capture_output=True, text=True)
    return cur.returncode, (cur.stdout.splitlines() if cur.returncode == 0 else [])


def set_cron(enable: bool) -> None:
    if not shutil.which("crontab"):
        log("skip      cron (crontab not available)")
        return
    _, existing = _read_crontab()
    lines = [l for l in existing if CRON_MARK not in l]
    if enable:
        lines.append(f"23 * * * * {self_cmd()} update --quiet >/dev/null 2>&1 {CRON_MARK}")
    subprocess.run(["crontab", "-"], input="\n".join(lines) + "\n", text=True, check=True)
    log(f"{'enabled' if enable else 'disabled':9} hourly cron update")


# --------------------------------------------------------------------------- #
# Commands
# --------------------------------------------------------------------------- #
def cmd_install(args, state) -> int:
    with state_lock():
        state = load_state()
        if args.all:
            state["skills"] = "*"
        elif args.skills:
            unknown = [s for s in args.skills if s not in available()]
            if unknown:
                print(f"error: unknown skill(s): {', '.join(unknown)}", file=sys.stderr)
                return 2
            state["skills"] = sorted(set(args.skills))
        elif not state.get("skills"):
            state["skills"] = "*"
        if args.target:
            state["targets"] = args.target
        save_state(state)
        rc = reconcile(state)
        log(f"ok: {len(selected(state))} skill(s) linked; targets: hub, "
            + ", ".join(active_targets(state)))
        return rc


def cmd_add(args, state) -> int:
    with state_lock():
        state = load_state()
        if state.get("skills") == "*":
            log("all skills are already selected")
            return reconcile(state)
        unknown = [s for s in args.skills if s not in available()]
        if unknown:
            print(f"error: unknown skill(s): {', '.join(unknown)}", file=sys.stderr)
            return 2
        state["skills"] = sorted(set(state.get("skills", [])) | set(args.skills))
        save_state(state)
        return reconcile(state)


def cmd_remove(args, state) -> int:
    with state_lock():
        state = load_state()
        cur = list(available()) if state.get("skills") == "*" else state.get("skills", [])
        state["skills"] = sorted(set(cur) - set(args.skills))
        save_state(state)
        return reconcile(state)


def cmd_update(args, state) -> int:
    if args.max_age and time.time() - state.get("last_update", 0) < args.max_age:
        return 0
    with state_lock():
        state = load_state()
        if args.max_age and time.time() - state.get("last_update", 0) < args.max_age:
            return 0
        if not pull(args.quiet) and args.strict:
            return 1
        state["last_update"] = int(time.time())
        save_state(state)
        return reconcile(state, quiet=args.quiet)


def autoupdate_status() -> dict[str, str]:
    data, claude_file_st = _read_claude_settings(claude_settings())
    if claude_file_st == "n/a":
        claude_st = "n/a"
    elif claude_file_st in ("dangling", "non-file", "invalid"):
        claude_st = "invalid"
    else:
        assert data is not None
        hooks = data.get("hooks") or {}
        groups = hooks.get("SessionStart") or []
        has_hook = any(_is_ai_skills_hook(h) for g in groups for h in (g.get("hooks") or []))
        claude_st = "on" if has_hook else "off"

    opencode_st = _opencode_plugin_state(opencode_plugin())

    if not shutil.which("crontab"):
        cron_st = "n/a"
    else:
        rc, lines = _read_crontab()
        cron_st = "on" if rc == 0 and any(CRON_MARK in l for l in lines) else "off"

    return {"claude": claude_st, "opencode": opencode_st, "cron": cron_st}


def cmd_status(args, state) -> int:
    avail = available()
    sel = set(selected(state))
    print(f"checkout  : {checkout()}")
    if (checkout() / ".git").exists():
        r = git("log", "-1", "--format=%h %cr %s")
        print(f"revision  : {r.stdout.strip()}")
    print(f"selection : {'all' if state.get('skills') == '*' else ', '.join(state.get('skills', [])) or '(none)'}")
    targets = {"hub": hub_dir(), **active_targets(state)}
    print("targets   : " + ", ".join(f"{k}={v}" for k, v in targets.items()))
    print("autoupdate: " + ", ".join(f"{k}={v}" for k, v in autoupdate_status().items()))
    bad = 0
    for name, path in avail.items():
        errs = validate_skill(path)
        if errs:
            print(f"  INVALID  {name}: {'; '.join(errs)}")
            continue
        if name not in sel:
            print(f"  -        {name}")
            continue
        missing = [k for k, d in targets.items() if not (d / name / "SKILL.md").is_file()]
        bad += bool(missing)
        print(f"  {'BROKEN' if missing else 'ok':8} {name}" + (f" (not reachable via {', '.join(missing)})" if missing else ""))
    return 1 if bad else 0


def cmd_autoupdate(args, state) -> int:
    on = args.mode == "on"
    set_claude_hook(on)
    set_opencode_plugin(on)
    set_cron(on)
    return 0


def cmd_uninstall(args, state) -> int:
    with state_lock():
        state = load_state()
        state["skills"] = []
        reconcile(state)
        if state_path().exists():
            state_path().unlink()
    set_claude_hook(False)
    set_opencode_plugin(False)
    set_cron(False)
    log("ai-skills links and hooks removed (checkout left in place)")
    return 0


def cmd_list(args, state) -> int:
    for name, path in available().items():
        meta = parse_frontmatter((path / "SKILL.md").read_text(encoding="utf-8")) or {}
        print(f"{name:28} {meta.get('description', '')[:90]}")
    return 0


def cmd_validate(args, state) -> int:
    src = skills_src()
    dirs = [p for p in sorted(src.iterdir()) if p.is_dir() and not p.name.startswith((".", "_"))]
    errs = [e for p in dirs for e in validate_skill(p)]
    print("\n".join(errs) if errs else f"ok: {len(dirs)} skill(s) valid")
    return 1 if errs else 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="ai-skills", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("install", help="select skills and link them into your tools")
    g = p.add_mutually_exclusive_group()
    g.add_argument("--all", action="store_true", help="all skills, including ones added later")
    g.add_argument("-s", "--skill", dest="skills", action="append")
    p.add_argument("--target", action="append",
                   help=f"tool to link into ({', '.join(KNOWN_TARGETS)}, or a path under ~); repeatable")
    for name in ("add", "remove"):
        p = sub.add_parser(name)
        p.add_argument("-s", "--skill", dest="skills", action="append", required=True)
    p = sub.add_parser("update")
    p.add_argument("--quiet", action="store_true")
    p.add_argument("--max-age", type=int, default=0, help="skip if last update is newer than this (s)")
    p.add_argument("--strict", action="store_true",
                   help="exit 1 without relinking or recording last_update if the pull fails")
    p = sub.add_parser("autoupdate")
    p.add_argument("mode", choices=["on", "off"])
    for name in ("status", "uninstall", "list", "validate"):
        sub.add_parser(name)
    args = ap.parse_args(argv)
    state = load_state()
    return globals()[f"cmd_{args.cmd}"](args, state)


if __name__ == "__main__":
    raise SystemExit(main())
