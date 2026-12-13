#!/usr/bin/env python3
"""Style & best-practice guide inspection, planning, and application for local-review.

Zero third-party dependencies (Python 3.11+ stdlib).

Subcommands:
    inspect  --repo REPO --skill-dir SKILL_DIR [--json]
    plan     WORKDIR --repo REPO --skill-dir SKILL_DIR [--ids G1,G2] [--scope repo|shared|all]
             [--backend auto|ctx|markdown] [--shared-root PATH] [--session SID] [--json]
    apply    WORKDIR --repo REPO --skill-dir SKILL_DIR [--ids G1,G2] [--scope repo|shared|all]
             [--backend auto|ctx|markdown] [--shared-root PATH] [--session SID]
             [--retire-old] [--execute] [--allow-main]
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import tomllib
from pathlib import Path

RULE_HEADING_RE = re.compile(r"^[ ]{0,3}###[ \t]+([A-Z][A-Z0-9_]*)-(\d+)\b(.*)$")
ANY_HEADING_RE = re.compile(r"^[ ]{0,3}#{1,6}(?:[ \t]+|$)")
FENCE_OPEN_RE = re.compile(r"^[ ]{0,3}(`{3,}|~{3,})(.*)$")
CTX_FACT_LINE_RE = re.compile(r"^\s*-\s+\*\*\[(F-\d{3,})\]\*\*")
CTX_FACT_ID_RE = re.compile(r"^F-\d{3,}$", re.IGNORECASE)
CTX_FACT_TEXT_RE = re.compile(r"\bF-\d{3,}\b")
AREA_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,47}$")
DOMAIN_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,47}$")
STYLE_DOMAIN_NAMES = {"style", "best-practices", "best_practices", "conventions", "review"}

PREFIX_BY_STEM = {
    "general": "GEN",
    "python": "PY",
    "house": "HOUSE",
    "shell": "SH",
    "bash": "SH",
    "typescript": "TS",
    "javascript": "JS",
    "go": "GO",
    "rust": "RS",
    "sql": "SQL",
}

BACKTICK_TOKEN_RE = re.compile(r"`([^`\n]+)`")
BARE_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_:/.-])((?:\.[A-Za-z0-9_-]+|[A-Za-z0-9_-]+)(?:/[A-Za-z0-9_.-]+)+\.[A-Za-z0-9]+)"
)
LINE_SUFFIX_RE = re.compile(r"(?:#L\d+(?:-L?\d+)?|:\d+(?::\d+)?)$")
ABS_PATH_RE = re.compile(
    r"(?:^|[\s`'\"(])(/(?:Users|home|tmp|var|etc|opt|usr|srv|mnt|Volumes|root|private)/[^\s`'\"')]+|[A-Za-z]:\\[^\s`'\"')]+)"
)

KNOWN_ROOT_FILES = {
    "Makefile",
    "Dockerfile",
    "pyproject.toml",
    "package.json",
    "Cargo.toml",
    "go.mod",
    "README.md",
}

KNOWN_EXTENSIONS = {
    ".py", ".pyi", ".ts", ".tsx", ".js", ".jsx", ".go", ".rs", ".java", ".kt",
    ".rb", ".php", ".c", ".cc", ".cpp", ".h", ".hpp", ".cs", ".swift", ".sql",
    ".sh", ".bash", ".toml", ".yaml", ".yml", ".json", ".md", ".proto",
    ".graphql", ".tf",
}


# --------------------------------------------------------------------------- #
def _load_ledger_mod():
    path = Path(__file__).resolve().with_name("ledger.py")
    spec = importlib.util.spec_from_file_location("local_review_ledger", path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Could not load ledger module from {path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _default_prefix(stem: str) -> str:
    low = stem.lower()
    if low in PREFIX_BY_STEM:
        return PREFIX_BY_STEM[low]
    cleaned = re.sub(r"[^A-Za-z0-9]", "", stem.upper())
    if not cleaned:
        return "RULE"
    if cleaned[0].isdigit():
        cleaned = f"R{cleaned}"
    return cleaned[:8]


def _fence_mask(lines: list[str]) -> list[bool]:
    mask = [False] * len(lines)
    in_fence = False
    fence_char = ""
    fence_len = 0
    for i, line in enumerate(lines):
        if not in_fence:
            m = FENCE_OPEN_RE.match(line)
            if m:
                fence_str, info = m.group(1), m.group(2)
                if not (fence_str[0] == "`" and "`" in info):
                    in_fence = True
                    fence_char = fence_str[0]
                    fence_len = len(fence_str)
                    mask[i] = True
        else:
            mask[i] = True
            if re.match(rf"^[ ]{{0,3}}{re.escape(fence_char)}{{{fence_len},}}[ \t]*$", line):
                in_fence = False
    return mask


def parse_style_file(path: Path) -> dict:
    ids: list[str] = []
    retired_ids: list[str] = []
    prefix_counts: dict[str, int] = {}
    max_num = 0
    if path.is_file():
        lines = path.read_text(encoding="utf-8").splitlines()
        in_fence = _fence_mask(lines)
        for idx, line in enumerate(lines):
            if in_fence[idx]:
                continue
            m = RULE_HEADING_RE.match(line)
            if not m:
                continue
            pref, num_str, tail = m.group(1), m.group(2), m.group(3) or ""
            num = int(num_str)
            rid = f"{pref}-{num_str}"
            ids.append(rid)
            if "(retired)" in tail.lower():
                retired_ids.append(rid)
            prefix_counts[pref] = prefix_counts.get(pref, 0) + 1
            if num > max_num:
                max_num = num
    prefix = max(prefix_counts, key=lambda k: prefix_counts[k]) if prefix_counts else _default_prefix(path.stem)
    return {
        "path": str(path),
        "name": path.name,
        "stem": path.stem,
        "prefix": prefix,
        "ids": ids,
        "retired_ids": retired_ids,
        "max_num": max_num,
        "next_id": f"{prefix}-{max_num + 1}",
    }


def _check_no_escaping_symlinks(target: Path, boundary: Path) -> None:
    b_res = boundary.resolve()
    rel = target.relative_to(boundary) if target.is_relative_to(boundary) else None
    if rel is not None:
        cur = boundary
        for part in rel.parts[:-1]:
            cur = cur / part
            if cur.is_symlink() and not cur.resolve().is_relative_to(b_res):
                raise ValueError(f"Symlink escapes boundary {boundary}: {cur}")
    if target.is_symlink():
        raise ValueError(f"Refusing to write through symlink: {target}")
    if target.exists() and not target.resolve().is_relative_to(b_res):
        raise ValueError(f"Path escapes boundary {boundary}: {target}")


def safe_resolve_under(root: Path, rel_name: str) -> Path:
    if not rel_name or "/" in rel_name or "\\" in rel_name or rel_name in (".", "..") or ".." in rel_name:
        raise ValueError(f"Unsafe style guide filename: {rel_name!r}")
    p = Path(rel_name)
    if p.is_absolute() or len(p.parts) != 1:
        raise ValueError(f"Unsafe style guide filename: {rel_name!r}")
    if root.is_symlink():
        raise ValueError(f"Refusing to write inside symlinked style directory: {root}")
    cand = root / rel_name
    _check_no_escaping_symlinks(cand, root)
    return cand


def atomic_write(path: Path, text: str) -> None:
    if path.is_symlink():
        raise ValueError(f"Refusing to write through symlink: {path}")
    if path.exists():
        mode = stat.S_IMODE(path.stat().st_mode)
    else:
        cur_umask = os.umask(0o022)
        os.umask(cur_umask)
        mode = 0o666 & ~cur_umask
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.chmod(tmp, mode)
        tmp.replace(path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def _strip_path_wrappers(raw: str) -> str:
    tok = raw.strip().lstrip(",;:()[]{}\"'").rstrip(".,;:()[]{}\"'")
    while tok.startswith("./"):
        tok = tok[2:]
    return tok


def _clean_candidate_path(raw: str, *, skip_context_dir: bool = True) -> str | None:
    token = _strip_path_wrappers(raw)
    if not token or " " in token or "\t" in token:
        return None
    if token.startswith(("http://", "https://", "git@", "/", "-", "<", "$")):
        return None
    if "://" in token or "*" in token or "<" in token or ">" in token:
        return None
    if token in {"owner/repo"}:
        return None
    token = LINE_SUFFIX_RE.sub("", token)
    while token.startswith("./"):
        token = token[2:]
    if not token or (skip_context_dir and token.startswith(".context/")):
        return None
    if token in KNOWN_ROOT_FILES:
        return token
    if "/" not in token:
        return None
    if Path(token).suffix.lower() in KNOWN_EXTENSIONS:
        return token
    return None


def find_missing_repo_anchors(text: str, repo: Path) -> list[str]:
    anchors: list[str] = []

    def _add(raw: str) -> None:
        cleaned = _clean_candidate_path(raw, skip_context_dir=True)
        if cleaned and cleaned not in anchors:
            anchors.append(cleaned)

    for m in BACKTICK_TOKEN_RE.finditer(text):
        _add(m.group(1))
    for m in BARE_PATH_RE.finditer(text):
        _add(m.group(1))
    return [a for a in anchors if not (repo / a).exists()]


def check_shared_hygiene(proposal: dict, repo: Path) -> list[str]:
    warnings: list[str] = []
    combined = " ".join(
        part for part in (proposal.get("title", ""), proposal.get("rule", ""), proposal.get("why", "")) if part
    )
    if not combined:
        return warnings

    abs_hits = [m.group(1) for m in ABS_PATH_RE.finditer(combined)]
    if abs_hits:
        warnings.append(f"contains absolute path(s): {', '.join(dict.fromkeys(abs_hits))}")

    fact_hits = list(dict.fromkeys(CTX_FACT_TEXT_RE.findall(combined)))
    if fact_hits:
        warnings.append(f"references repo fact ID(s): {', '.join(fact_hits)}")

    repo_paths: list[str] = []
    for m in BACKTICK_TOKEN_RE.finditer(combined):
        tok = LINE_SUFFIX_RE.sub("", _strip_path_wrappers(m.group(1)))
        while tok.startswith("./"):
            tok = tok[2:]
        if not tok or " " in tok or tok.startswith(("http://", "https://", "/", "<", "$")):
            continue
        if "/" in tok and Path(tok).suffix.lower() in KNOWN_EXTENSIONS and (repo / tok).exists():
            if tok not in repo_paths:
                repo_paths.append(tok)
        elif "/" not in tok and tok not in KNOWN_ROOT_FILES and Path(tok).suffix.lower() in KNOWN_EXTENSIONS:
            if (repo / tok).is_file() and tok not in repo_paths:
                repo_paths.append(tok)
    for m in BARE_PATH_RE.finditer(combined):
        cleaned = _clean_candidate_path(m.group(1), skip_context_dir=False)
        if cleaned and "/" in cleaned and (repo / cleaned).exists() and cleaned not in repo_paths:
            repo_paths.append(cleaned)
    if repo_paths:
        warnings.append(f"mentions repo-specific path(s): {', '.join(repo_paths)}")
    return warnings


def _run_git_read(root: Path, *args: str) -> str:
    try:
        proc = subprocess.run(
            ["git", "-C", str(root), *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        return proc.stdout.strip() if proc.returncode == 0 else ""
    except OSError:
        return ""


def _git_branch(root: Path) -> str:
    return (
        _run_git_read(root, "rev-parse", "--abbrev-ref", "HEAD")
        or _run_git_read(root, "symbolic-ref", "--short", "HEAD")
    )


def _detect_ai_common(skill_dir: Path) -> dict | None:
    cands: list[Path] = []
    try:
        cands.append(skill_dir.resolve().parent.parent)
    except OSError:
        pass
    env = os.environ.get("AI_COMMON_HOME")
    if env:
        cands.append(Path(env))
    cands.append(Path.home() / ".agents" / "ai-common")

    seen: set[Path] = set()
    for c in cands:
        try:
            rc = c.resolve()
        except OSError:
            rc = c
        if rc in seen:
            continue
        seen.add(rc)
        if (c / "scripts" / "ai_skills.py").is_file() and (c / ".git").exists():
            branch = _git_branch(c) or "unknown"
            dirty = bool(_run_git_read(c, "status", "--porcelain"))
            return {
                "path": str(c),
                "branch": branch,
                "dirty": dirty,
            }
    return None


def inspect_env(repo: Path, skill_dir: Path) -> dict:
    repo = repo.resolve()
    skill_dir = skill_dir.resolve()

    shared_dir = skill_dir / "references" / "style"
    shared_guides = [
        parse_style_file(p)
        for p in sorted(shared_dir.glob("*.md"))
        if p.name != "README.md"
    ] if shared_dir.is_dir() else []

    repo_style_dir = repo / ".agents" / "review" / "style"
    repo_guides = [
        parse_style_file(p)
        for p in sorted(repo_style_dir.glob("*.md"))
        if p.name != "README.md"
    ] if repo_style_dir.is_dir() else []

    docs_dir = repo / "docs"
    docs_guides = [
        parse_style_file(p)
        for p in sorted(docs_dir.glob("style*.md"))
    ] if docs_dir.is_dir() else []

    house_files: list[dict] = []
    for name in ("AGENTS.md", "CLAUDE.md", "CONTRIBUTING.md"):
        p = repo / name
        if p.exists() or p.is_symlink():
            house_files.append({
                "name": name,
                "path": str(p),
                "is_symlink": p.is_symlink(),
            })

    cfg_path = repo / ".context" / "config.toml"
    ctx_info: dict = {
        "configured": False,
        "config_path": str(cfg_path) if cfg_path.is_file() else "",
        "medium": "",
        "medium_repo": "",
        "top_level_file": "AGENTS.md",
        "domains_dir": ".context/domains",
        "bin": "",
        "domains": [],
    }
    if cfg_path.is_file():
        ctx_info["configured"] = True
        try:
            parsed = tomllib.loads(cfg_path.read_text(encoding="utf-8"))
            med = parsed.get("medium") or {}
            paths = parsed.get("paths") or {}
            ctx_info["medium"] = str(med.get("type") or "")
            ctx_info["medium_repo"] = str(med.get("repo") or "")
            ctx_info["top_level_file"] = str(paths.get("top_level_file") or "AGENTS.md")
            ctx_info["domains_dir"] = str(paths.get("domains_dir") or ".context/domains")
        except tomllib.TOMLDecodeError as exc:
            ctx_info["config_error"] = str(exc)

    pinned_ctx = repo / ".agents" / "skills" / "agent-context" / "scripts" / "ctx"
    if pinned_ctx.is_file() and os.access(pinned_ctx, os.X_OK):
        ctx_info["bin"] = str(pinned_ctx)
    else:
        which_ctx = shutil.which("ctx")
        if which_ctx:
            ctx_info["bin"] = which_ctx

    domains_dir = repo / ctx_info["domains_dir"]
    if domains_dir.is_dir():
        for dp in sorted(domains_dir.glob("*.md")):
            fids: list[str] = []
            for line in dp.read_text(encoding="utf-8").splitlines():
                m = CTX_FACT_LINE_RE.match(line)
                if m:
                    fids.append(m.group(1))
            stem = dp.stem.lower()
            ctx_info["domains"].append({
                "domain": stem,
                "path": str(dp),
                "fact_ids": fids,
                "is_style": stem in STYLE_DOMAIN_NAMES or stem.startswith(("style-", "style_")),
            })

    ai_common = _detect_ai_common(skill_dir)
    return {
        "repo": str(repo),
        "skill_dir": str(skill_dir),
        "shared_style_dir": str(shared_dir),
        "shared_guides": shared_guides,
        "repo_style_dir": str(repo_style_dir),
        "repo_guides": repo_guides,
        "docs_guides": docs_guides,
        "house_files": house_files,
        "ctx": ctx_info,
        "ai_common": ai_common,
        "gh_available": bool(shutil.which("gh")),
    }


def _format_inspect_markdown(info: dict) -> str:
    lines = ["## Style, house rules, and agent-context"]
    if info["house_files"]:
        hf = ", ".join(
            f"`{h['name']}`" + (" (symlink)" if h["is_symlink"] else "")
            for h in info["house_files"]
        )
        lines.append(f"- House rules: {hf}")
    else:
        lines.append("- House rules: none (`AGENTS.md`, `CLAUDE.md`, `CONTRIBUTING.md` absent)")

    if info["shared_guides"]:
        sg = ", ".join(
            f"`{g['name']}` ({', '.join(g['ids']) if g['ids'] else 'empty'}; next `{g['next_id']}`)"
            for g in info["shared_guides"]
        )
        lines.append(f"- Shared style guides (`{info['shared_style_dir']}`): {sg}")

    if info["repo_guides"] or info["docs_guides"]:
        rg = ", ".join(
            f"`{Path(g['path']).relative_to(info['repo'])}` ({', '.join(g['ids']) if g['ids'] else 'empty'}; next `{g['next_id']}`)"
            for g in (info["repo_guides"] + info["docs_guides"])
        )
        lines.append(f"- Repo style guides: {rg}")
    else:
        lines.append(f"- Repo Markdown style guides: none (`{info['repo_style_dir']}` absent)")

    ctx = info["ctx"]
    if ctx["configured"]:
        doms = ", ".join(
            f"`{d['domain']}` ({len(d['fact_ids'])} facts" + (", style" if d["is_style"] else "") + ")"
            for d in ctx["domains"]
        ) or "none yet"
        lines.append(
            f"- `agent-context` (`ctx`): configured (`{ctx['config_path']}`, medium `{ctx['medium'] or 'default'}`, "
            f"bin `{ctx['bin'] or 'not found'}`); domains: {doms}"
        )
    else:
        lines.append("- `agent-context` (`ctx`): not configured in this repo")

    ac = info["ai_common"]
    if ac:
        dirty = "dirty" if ac["dirty"] else "clean"
        lines.append(f"- `ai-common` checkout: `{ac['path']}` (branch `{ac['branch']}`, {dirty}); `gh` {'available' if info['gh_available'] else 'unavailable'}")
    else:
        lines.append(f"- `ai-common` checkout: not detected locally; `gh` {'available' if info['gh_available'] else 'unavailable'}")
    return "\n".join(lines)


# --------------------------------------------------------------------------- #
def _format_rule_body(rule: str, why: str = "") -> str:
    r = " ".join((rule or "").strip().split())
    if r and r[-1] not in ".!?":
        r += "."
    w = " ".join((why or "").strip().split())
    if w:
        if w[-1] not in ".!?":
            w += "."
        if "*why:*" not in r.lower() and "why:" not in r.lower():
            return f"{r} *Why:* {w}".strip()
    return r


def _split_target_spec(target: str) -> tuple[str, str | None]:
    t = (target or "").strip()
    if "#" in t:
        file_part, rule_id = t.split("#", 1)
        return file_part.strip(), rule_id.strip().upper() or None
    if re.fullmatch(r"[A-Z][A-Z0-9_]*-\d+", t, re.IGNORECASE):
        return "", t.upper()
    return t, None


def _resolve_markdown_target(
    style_dir: Path,
    proposal: dict,
    *,
    existing_file: Path | None = None,
) -> tuple[Path, str | None]:
    target = (proposal.get("target") or "").strip()
    file_part, rule_id = _split_target_spec(target)

    if existing_file is not None:
        if existing_file.is_symlink():
            raise ValueError(f"Refusing to write through symlink: {existing_file}")
        return existing_file, rule_id

    if rule_id and not file_part:
        if style_dir.is_dir():
            for md in sorted(style_dir.glob("*.md")):
                if md.name == "README.md":
                    continue
                parsed = parse_style_file(md)
                if rule_id in {rid.upper() for rid in parsed["ids"]}:
                    return safe_resolve_under(style_dir, md.name), rule_id
        raise ValueError(f"Rule {rule_id} not found in {style_dir}")

    slug_or_file = file_part or "style"
    if slug_or_file.lower().endswith(".md"):
        stem = slug_or_file[:-3]
        if stem.lower() == "readme":
            raise ValueError("Refusing to edit README.md as a rule file")
        if not AREA_SLUG_RE.match(stem):
            raise ValueError(f"Unsafe style guide filename: {slug_or_file!r}")
        return safe_resolve_under(style_dir, slug_or_file), rule_id

    slug = slug_or_file.lower()
    if slug == "style":
        slug = "general" if proposal.get("scope") == "shared" else "house"
    if not AREA_SLUG_RE.match(slug) or slug == "readme":
        raise ValueError(f"Unsafe style area slug: {slug_or_file!r}")
    return safe_resolve_under(style_dir, f"{slug}.md"), rule_id


def _find_rule_section(lines: list[str], rule_id: str) -> tuple[int, int, str]:
    target_up = rule_id.upper()
    in_fence = _fence_mask(lines)
    for i, line in enumerate(lines):
        if in_fence[i]:
            continue
        m = RULE_HEADING_RE.match(line)
        if not m:
            continue
        rid = f"{m.group(1)}-{m.group(2)}".upper()
        if rid != target_up:
            continue
        j = i + 1
        while j < len(lines) and (in_fence[j] or not ANY_HEADING_RE.match(lines[j])):
            j += 1
        return i, j, m.group(3) or ""
    raise ValueError(f"Rule {rule_id} not found")


def _validate_markdown_target(
    style_dir: Path,
    proposal: dict,
    *,
    boundary: Path,
    existing_file: Path | None = None,
) -> tuple[Path, str | None]:
    action = proposal["action"].lower()
    target_path, rule_id = _resolve_markdown_target(style_dir, proposal, existing_file=existing_file)
    _check_no_escaping_symlinks(target_path, boundary)
    if action != "corroborate" and not (proposal.get("rule") or "").strip():
        raise ValueError(f"Action {action!r} requires a non-empty rule/replacement")
    if action in ("clarify", "supersede", "dispute"):
        if not rule_id:
            raise ValueError(f"Action {action!r} on Markdown requires a rule ID target (e.g. house.md#HOUSE-1)")
        if not target_path.exists():
            raise ValueError(f"Style guide file not found: {target_path}")
        _find_rule_section(target_path.read_text(encoding="utf-8").splitlines(), rule_id)
    return target_path, rule_id


def apply_markdown_proposal(
    style_dir: Path,
    proposal: dict,
    *,
    existing_file: Path | None = None,
    retire_old: bool = False,
) -> tuple[Path, str]:
    action = proposal["action"].lower()
    boundary = style_dir if existing_file is None else existing_file.parent
    target_path, rule_id = _validate_markdown_target(
        style_dir, proposal, boundary=boundary, existing_file=existing_file,
    )

    if action == "corroborate":
        return target_path, "skipped (corroborate on plain Markdown is report-only)"

    if action == "propose":
        if target_path.exists():
            lines = target_path.read_text(encoding="utf-8").splitlines()
            parsed = parse_style_file(target_path)
            prefix, max_num = parsed["prefix"], parsed["max_num"]
        else:
            title_stem = target_path.stem.replace("-", " ").replace("_", " ").title()
            lines = [f"# {title_stem}"]
            prefix, max_num = _default_prefix(target_path.stem), 0
        new_id = f"{prefix}-{max_num + 1}"
        heading_title = " ".join((proposal.get("title") or new_id).strip().split())
        body = _format_rule_body(proposal["rule"], proposal.get("why", ""))
        while lines and not lines[-1].strip():
            lines.pop()
        lines.extend(["", f"### {new_id} {heading_title}", body])
        atomic_write(target_path, "\n".join(lines) + "\n")
        return target_path, f"added {new_id} to {target_path.name}"

    lines = target_path.read_text(encoding="utf-8").splitlines()
    start_idx, end_idx, tail = _find_rule_section(lines, rule_id)
    body_lines = lines[start_idx + 1 : end_idx]
    while body_lines and not body_lines[-1].strip():
        body_lines.pop()

    if action == "clarify":
        raw_rule = proposal["rule"].strip()
        if not raw_rule.lower().startswith("clarification:"):
            raw_rule = f"Clarification: {raw_rule}"
        clar_line = _format_rule_body(raw_rule, proposal.get("why", ""))
        new_body = body_lines + ([clar_line] if clar_line else [])
        out_lines = lines[: start_idx + 1] + new_body + [""] + lines[end_idx:]
        atomic_write(target_path, "\n".join(out_lines).rstrip() + "\n")
        return target_path, f"clarified {rule_id} in {target_path.name}"

    if action == "supersede":
        if retire_old:
            parsed = parse_style_file(target_path)
            new_id = f"{parsed['prefix']}-{parsed['max_num'] + 1}"
            heading_line = lines[start_idx]
            if "(retired)" not in tail.lower():
                heading_line = f"{heading_line} *(Retired)*"
            retired_note = f"Retired: superseded by {new_id}."
            out_lines = lines[:start_idx] + [heading_line, retired_note, ""] + lines[end_idx:]
            while out_lines and not out_lines[-1].strip():
                out_lines.pop()
            new_title = " ".join((proposal.get("title") or new_id).strip().split())
            new_body = _format_rule_body(proposal["rule"], proposal.get("why", ""))
            out_lines.extend(["", f"### {new_id} {new_title}", new_body])
            atomic_write(target_path, "\n".join(out_lines) + "\n")
            return target_path, f"retired {rule_id} -> {new_id} in {target_path.name}"

        heading_line = lines[start_idx]
        if proposal.get("title"):
            heading_line = f"### {rule_id} {' '.join(proposal['title'].strip().split())}"
        new_body = _format_rule_body(proposal["rule"], proposal.get("why", ""))
        out_lines = lines[:start_idx] + [heading_line, new_body, ""] + lines[end_idx:]
        atomic_write(target_path, "\n".join(out_lines).rstrip() + "\n")
        return target_path, f"superseded {rule_id} in place in {target_path.name}"

    if action == "dispute":
        heading_line = lines[start_idx]
        if "(retired)" not in tail.lower():
            heading_line = f"{heading_line} *(Retired)*"
        raw_rule = proposal["rule"].strip()
        if not raw_rule.lower().startswith("retired:"):
            raw_rule = f"Retired: {raw_rule}"
        retire_line = _format_rule_body(raw_rule, proposal.get("why", ""))
        new_body = body_lines + ([retire_line] if retire_line else [])
        out_lines = lines[:start_idx] + [heading_line] + new_body + [""] + lines[end_idx:]
        atomic_write(target_path, "\n".join(out_lines).rstrip() + "\n")
        return target_path, f"retired {rule_id} in {target_path.name}"

    raise ValueError(f"Unsupported Markdown guide action: {action!r}")


# --------------------------------------------------------------------------- #
def _find_docs_match(info: dict, repo: Path, target: str) -> Path | None:
    file_part, rule_id = _split_target_spec(target)
    if file_part:
        cand = (repo / file_part)
        for dg in info["docs_guides"]:
            dp = Path(dg["path"])
            if dp == cand.resolve() or dp.name == file_part:
                return dp
    if rule_id and not file_part:
        for dg in info["docs_guides"]:
            if rule_id.upper() in {rid.upper() for rid in dg["ids"]}:
                return Path(dg["path"])
    return None


def _build_ctx_argv(
    ctx_bin: str,
    repo: Path,
    proposal: dict,
    *,
    session: str = "",
) -> tuple[list[str], str]:
    action = proposal["action"]
    target = (proposal.get("target") or "").strip()
    evidence = (proposal.get("evidence") or "").strip()
    if not evidence:
        fids = proposal.get("finding_ids") or []
        evidence = ", ".join(fids) if fids else "local-review"

    base = [ctx_bin, "--repo-root", str(repo)]
    if action == "propose":
        slug = target.lower()
        domain = slug if (DOMAIN_SLUG_RE.match(slug) and not slug.endswith(".md")) else "style"
        fact_text = _format_rule_body(proposal["rule"], proposal.get("why", ""))
        argv = base + ["propose", "--domain", domain, "--fact", fact_text]
        if proposal.get("title"):
            argv += ["--title", proposal["title"]]
        if evidence:
            argv += ["--evidence", evidence]
        argv += ["--agent", "local-review"]
        if session:
            argv += ["--session", session]
        return argv, fact_text

    if action == "corroborate":
        msg = _format_rule_body(proposal.get("rule", ""), proposal.get("why", ""))
        argv = base + ["+1", target]
        if msg:
            argv += ["--message", msg]
        if evidence:
            argv += ["--evidence", evidence]
        argv += ["--agent", "local-review"]
        if session:
            argv += ["--session", session]
        return argv, msg

    if action in ("clarify", "dispute"):
        msg = _format_rule_body(proposal["rule"], proposal.get("why", ""))
        argv = base + [action, target, "--message", msg]
        if evidence:
            argv += ["--evidence", evidence]
        argv += ["--agent", "local-review"]
        if session:
            argv += ["--session", session]
        return argv, msg

    if action == "supersede":
        repl = _format_rule_body(proposal["rule"], proposal.get("why", ""))
        argv = base + ["supersede", target, "--replacement", repl]
        if evidence:
            argv += ["--evidence", evidence]
        argv += ["--agent", "local-review"]
        if session:
            argv += ["--session", session]
        return argv, repl

    raise ValueError(f"Unsupported ctx guide action: {action!r}")


def _worktree_hint(info: dict) -> str:
    ac = info.get("ai_common")
    if ac:
        return (
            f"WT=$(mktemp -d) && git -C {shlex.quote(ac['path'])} fetch origin main "
            f"&& git -C {shlex.quote(ac['path'])} worktree add -b style/local-review-updates \"$WT\" origin/main"
        )
    return (
        "WT=$(mktemp -d) && git clone --depth 1 https://github.com/techleek/ai-common.git \"$WT\" "
        "&& git -C \"$WT\" checkout -b style/local-review-updates"
    )


def _parse_ids_arg(raw_ids: str | None) -> list[str] | None:
    if raw_ids is None:
        return None
    parsed = [x.strip() for x in raw_ids.split(",") if x.strip()]
    if not parsed:
        raise ValueError("Explicit --ids selection is empty; pass one or more proposal IDs (e.g. --ids G1,G2) or omit --ids")
    return parsed


def build_plan(
    workdir: Path,
    repo: Path,
    skill_dir: Path,
    *,
    ids: list[str] | None = None,
    scope: str = "all",
    backend: str = "auto",
    shared_root: Path | None = None,
    session: str = "",
) -> dict:
    requested: list[str] = []
    wanted_ids: set[str] | None = None
    if ids is not None:
        requested = list(dict.fromkeys(i.strip().upper() for i in ids if i.strip()))
        if not requested:
            raise ValueError("Explicit ids selection is empty; pass non-empty IDs or ids=None")
        wanted_ids = set(requested)

    ledger = _load_ledger_mod()
    led = ledger.load(workdir)
    ledger.sync_guide_proposals(led)
    ledger.save(workdir, led)

    info = inspect_env(repo, skill_dir)
    repo_path = Path(info["repo"])
    items: list[dict] = []
    proposals = led.get("guide_proposals", [])
    by_id_all = {p["id"].upper(): p for p in proposals}
    selected_ids: set[str] = set()

    for p in proposals:
        if p.get("status") != "proposed":
            continue
        if wanted_ids is not None and p["id"].upper() not in wanted_ids:
            continue
        if scope != "all" and p.get("scope") != scope:
            continue
        selected_ids.add(p["id"].upper())

        pscope = p.get("scope", "repo")
        target = (p.get("target") or "").strip()
        action = p["action"].lower()
        warnings: list[str] = []

        if pscope == "repo":
            file_part, rule_id = _split_target_spec(target)
            is_ctx_fact = bool(CTX_FACT_ID_RE.match(target))
            is_explicit_md = bool(file_part.lower().endswith(".md") or rule_id or file_part.lower() == "house")
            ctx_ready = bool(info["ctx"]["configured"] and info["ctx"]["bin"])

            if backend == "ctx":
                if not ctx_ready:
                    items.append({
                        "id": p["id"],
                        "scope": pscope,
                        "action": action,
                        "target": target,
                        "backend": "ctx",
                        "blocked": "agent-context (`ctx`) is not configured/executable in this repo",
                        "warnings": [],
                    })
                    continue
                if not is_ctx_fact and action != "propose":
                    items.append({
                        "id": p["id"],
                        "scope": pscope,
                        "action": action,
                        "target": target,
                        "backend": "ctx",
                        "blocked": f"ctx action {action!r} requires a F-NNN fact ID target (got {target!r})",
                        "warnings": [],
                    })
                    continue
                use_ctx = True
            elif backend == "markdown":
                use_ctx = False
            else:
                use_ctx = ctx_ready and (is_ctx_fact or (action == "propose" and not is_explicit_md))

            if use_ctx:
                if action != "corroborate" and not (p.get("rule") or "").strip():
                    items.append({
                        "id": p["id"],
                        "scope": pscope,
                        "action": action,
                        "target": target,
                        "backend": "ctx",
                        "blocked": f"action {action!r} requires a non-empty rule/replacement",
                        "warnings": [],
                    })
                    continue
                argv, text_checked = _build_ctx_argv(info["ctx"]["bin"], repo_path, p, session=session)
                missing = find_missing_repo_anchors(text_checked + " " + p.get("evidence", ""), repo_path)
                if missing:
                    warnings.append(f"anchor path(s) not found in repo: {', '.join(missing)}")
                items.append({
                    "id": p["id"],
                    "scope": pscope,
                    "action": action,
                    "target": target,
                    "backend": "ctx",
                    "argv": argv,
                    "command": shlex.join(argv),
                    "warnings": warnings,
                })
            else:
                if is_ctx_fact:
                    items.append({
                        "id": p["id"],
                        "scope": pscope,
                        "action": action,
                        "target": target,
                        "backend": "markdown",
                        "blocked": f"target {target} is an agent-context fact ID, which requires ctx backend",
                        "warnings": [],
                    })
                    continue
                repo_style_dir = Path(info["repo_style_dir"])
                docs_match = _find_docs_match(info, repo_path, target)
                try:
                    tpath, _ = _validate_markdown_target(
                        repo_style_dir, p, boundary=repo_path, existing_file=docs_match,
                    )
                except ValueError as exc:
                    items.append({
                        "id": p["id"],
                        "scope": pscope,
                        "action": action,
                        "target": target,
                        "backend": "markdown",
                        "blocked": str(exc),
                        "warnings": [],
                    })
                    continue
                items.append({
                    "id": p["id"],
                    "scope": pscope,
                    "action": action,
                    "target": target,
                    "backend": "markdown",
                    "style_dir": str(repo_style_dir),
                    "existing_file": str(docs_match) if docs_match else None,
                    "target_path": str(tpath),
                    "noop": action == "corroborate",
                    "warnings": warnings,
                })
        else:
            warnings.extend(check_shared_hygiene(p, repo_path))
            if shared_root is None:
                items.append({
                    "id": p["id"],
                    "scope": "shared",
                    "action": action,
                    "target": target,
                    "backend": "shared-markdown",
                    "needs_shared_root": True,
                    "worktree_hint": _worktree_hint(info),
                    "warnings": warnings,
                })
                continue
            sroot = shared_root.resolve()
            sstyle = sroot / "skills" / "local-review" / "references" / "style"
            try:
                tpath, _ = _validate_markdown_target(sstyle, p, boundary=sroot)
            except ValueError as exc:
                items.append({
                    "id": p["id"],
                    "scope": "shared",
                    "action": action,
                    "target": target,
                    "backend": "shared-markdown",
                    "blocked": str(exc),
                    "warnings": warnings,
                })
                continue
            items.append({
                "id": p["id"],
                "scope": "shared",
                "action": action,
                "target": target,
                "backend": "shared-markdown",
                "shared_root": str(sroot),
                "style_dir": str(sstyle),
                "target_path": str(tpath),
                "noop": action == "corroborate",
                "warnings": warnings,
            })

    missing_ids: list[dict] = []
    for rid in requested:
        if rid in selected_ids:
            continue
        existing = by_id_all.get(rid)
        if existing is None:
            reason = "proposal ID not found"
        elif existing.get("status") != "proposed":
            reason = f"proposal status is {existing.get('status')!r}, not 'proposed'"
        elif scope != "all" and existing.get("scope") != scope:
            reason = f"proposal scope is {existing.get('scope')!r}, excluded by --scope {scope!r}"
        else:
            reason = "not eligible for selection"
        missing_ids.append({"id": rid, "reason": reason})

    return {"inspect": info, "items": items, "missing_ids": missing_ids}


def _verify_shared_root_safe(shared_root: Path, *, allow_main: bool) -> None:
    sroot = shared_root.resolve()
    style_dir = sroot / "skills" / "local-review" / "references" / "style"
    if not style_dir.is_dir():
        raise ValueError(f"--shared-root does not contain skills/local-review/references/style: {sroot}")
    if (sroot / ".git").exists():
        branch = _git_branch(sroot)
        if branch in ("main", "master", "HEAD") and not allow_main:
            raise ValueError(
                f"Refusing to modify shared style guides on branch {branch!r} in {sroot}; "
                "use a feature-branch worktree (git worktree add -b style/<slug> ...)"
            )
    home_checkout = Path.home() / ".agents" / "ai-common"
    if home_checkout.exists() and sroot == home_checkout.resolve() and not allow_main:
        branch = _git_branch(sroot) or "main"
        if branch in ("main", "master", "HEAD"):
            raise ValueError(f"Refusing to edit ~/.agents/ai-common directly on {branch!r}; use a worktree")


def _format_plan_item_lines(it: dict) -> list[str]:
    if it.get("blocked"):
        lines = [f"- {it['id']} [{it['scope']}/{it['action']}] BLOCKED: {it['blocked']}"]
    elif it.get("needs_shared_root"):
        lines = [
            f"- {it['id']} [shared/{it['action']}] target={it['target']} -> needs --shared-root worktree:",
            f"  {it['worktree_hint']}",
        ]
    elif it["backend"] == "ctx":
        lines = [f"- {it['id']} [repo/{it['action']}] via ctx: {it['command']}"]
    elif it.get("noop"):
        lines = [f"- {it['id']} [{it['scope']}/{it['action']}] via {it['backend']}: no-op ({it['target_path']})"]
    else:
        lines = [f"- {it['id']} [{it['scope']}/{it['action']}] via {it['backend']} -> {it['target_path']}"]
    for w in it.get("warnings", []):
        lines.append(f"  warning: {w}")
    return lines


def cmd_inspect(a: argparse.Namespace) -> int:
    info = inspect_env(Path(a.repo), Path(a.skill_dir))
    if a.json:
        print(json.dumps(info, indent=2))
    else:
        print(_format_inspect_markdown(info))
    return 0


def cmd_plan(a: argparse.Namespace) -> int:
    try:
        ids = _parse_ids_arg(a.ids)
        sroot = Path(a.shared_root) if a.shared_root else None
        plan = build_plan(
            Path(a.workdir),
            Path(a.repo),
            Path(a.skill_dir),
            ids=ids,
            scope=a.scope,
            backend=a.backend,
            shared_root=sroot,
            session=a.session,
        )
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    if a.json:
        print(json.dumps(plan, indent=2))
        return 1 if plan["missing_ids"] else 0
    if not plan["items"] and not plan["missing_ids"]:
        print("No matching proposed guide updates.")
        return 0
    for it in plan["items"]:
        for line in _format_plan_item_lines(it):
            print(line)
    if plan["missing_ids"]:
        for m in plan["missing_ids"]:
            print(f"- {m['id']} MISSING: {m['reason']}", file=sys.stderr)
        return 1
    return 0


def cmd_apply(a: argparse.Namespace) -> int:
    wd = Path(a.workdir)
    try:
        ids = _parse_ids_arg(a.ids)
        sroot = Path(a.shared_root) if a.shared_root else None
        plan = build_plan(
            wd,
            Path(a.repo),
            Path(a.skill_dir),
            ids=ids,
            scope=a.scope,
            backend=a.backend,
            shared_root=sroot,
            session=a.session,
        )
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    if plan["missing_ids"]:
        for m in plan["missing_ids"]:
            print(f"error: requested proposal {m['id']} not selected ({m['reason']})", file=sys.stderr)
        return 1

    items = plan["items"]
    if not items:
        print("No matching proposed guide updates.")
        return 0

    if not a.execute:
        print("Dry-run plan (pass --execute after user approval to apply):")
        for it in items:
            for line in _format_plan_item_lines(it):
                print(line)
        return 0

    for it in items:
        if it.get("blocked"):
            print(f"error: {it['id']} is blocked: {it['blocked']}", file=sys.stderr)
            return 1
        if it.get("needs_shared_root"):
            print(
                f"error: {it['id']} targets shared guide and requires --shared-root pointing to an ai-common feature worktree.\n"
                f"Create one first:\n  {it['worktree_hint']}",
                file=sys.stderr,
            )
            return 1

    if any(it["backend"] == "shared-markdown" for it in items) and sroot is not None:
        try:
            _verify_shared_root_safe(sroot, allow_main=a.allow_main)
        except ValueError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1

    ledger = _load_ledger_mod()
    led = ledger.load(wd)
    by_gid = {p["id"]: p for p in led.get("guide_proposals", [])}

    for it in items:
        prop = by_gid[it["id"]]
        if it["backend"] == "ctx":
            proc = subprocess.run(
                it["argv"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
            )
            if proc.returncode != 0:
                msg = proc.stderr.strip() or proc.stdout.strip() or f"exit code {proc.returncode}"
                print(f"error applying {it['id']} via ctx: {msg}", file=sys.stderr)
                return proc.returncode or 1
            out_line = (proc.stdout.strip().splitlines() or ["applied via ctx"])[0]
            prop["status"] = "applied"
            prop["applied_note"] = f"ctx: {out_line}"
            ledger.save(wd, led)
            print(f"applied {it['id']} via ctx: {out_line}")
        else:
            existing = Path(it["existing_file"]) if it.get("existing_file") else None
            try:
                tpath, note = apply_markdown_proposal(
                    Path(it["style_dir"]),
                    prop,
                    existing_file=existing,
                    retire_old=a.retire_old,
                )
            except (ValueError, OSError) as exc:
                print(f"error applying {it['id']}: {exc}", file=sys.stderr)
                return 1
            prop["status"] = "applied"
            prop["applied_note"] = f"{it['backend']}: {note} ({tpath})"
            ledger.save(wd, led)
            print(f"applied {it['id']}: {note} ({tpath})")

    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="guide.py", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("inspect", help="Inspect repo/shared style guides and agent-context.")
    p.add_argument("--repo", required=True)
    p.add_argument("--skill-dir", required=True)
    p.add_argument("--json", action="store_true")

    for name in ("plan", "apply"):
        p = sub.add_parser(name, help=f"{name.title()} guide updates from ledger.json.")
        p.add_argument("workdir")
        p.add_argument("--repo", required=True)
        p.add_argument("--skill-dir", required=True)
        p.add_argument("--ids", default=None)
        p.add_argument("--scope", choices=["repo", "shared", "all"], default="all")
        p.add_argument("--backend", choices=["auto", "ctx", "markdown"], default="auto")
        p.add_argument("--shared-root", default="")
        p.add_argument("--session", default="")
        if name == "plan":
            p.add_argument("--json", action="store_true")
        else:
            p.add_argument("--retire-old", action="store_true")
            p.add_argument("--execute", action="store_true")
            p.add_argument("--allow-main", action="store_true")

    a = ap.parse_args(argv)
    return int(globals()[f"cmd_{a.cmd}"](a))


if __name__ == "__main__":
    raise SystemExit(main())
