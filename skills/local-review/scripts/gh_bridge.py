#!/usr/bin/env python3
"""GitHub PR bridge and ETag polling watcher for local-review (stdlib only, Python 3.11+).

Note: This file is intentionally maintained as byte-identical regular-file copies at
`skills/local-review/scripts/gh_bridge.py` and `skills/address-feedback/scripts/gh_bridge.py`
because skill validation forbids symlinks inside `skills/`.

Coordinates cross-machine author <-> reviewer loops using hidden structured envelopes
in GitHub PR issue comments and conditional GET polling (`If-None-Match` / HTTP 304).

Commands:
    resolve-pr   [--pr NUM_OR_URL] [--repo OWNER/REPO] [--hostname HOST]
    fetch-state  [--pr NUM_OR_URL] [--repo OWNER/REPO] [--hostname HOST] [--allow-users ...] [--strict-users] [--out PATH]
    post-review  [--pr NUM_OR_URL] [--repo OWNER/REPO] [--hostname HOST] --report PATH --state-json PATH
    post-author  [--pr NUM_OR_URL] [--repo OWNER/REPO] [--hostname HOST] --responses-json PATH
                 --in-reply-to-rev R --in-reply-to-comment ID --head SHA [--prev-head SHA] [--summary TEXT]
    wait         [--pr NUM_OR_URL] [--repo OWNER/REPO] [--hostname HOST] --for review|author|push|any
                 [--after-comment ID] [--after-sha SHA] [--interval 15] [--timeout 3300]
                 [--settle 20] [--allow-users ...] [--strict-users] [--state-file PATH] [--out PATH]
    sync-head    [--pr NUM_OR_URL] [--repo OWNER/REPO] [--hostname HOST] [--remote origin] [--repo-dir .] [--allow-checkout]
"""

from __future__ import annotations

import argparse
import contextlib
import json
import math
import os
import re
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX fallback
    fcntl = None  # type: ignore[assignment]

PR_URL_RE = re.compile(r"https?://([A-Za-z0-9.-]+)/([^/]+/[^/]+)/pull/(\d+)(?:[/?#].*)?$")
PR_REF_RE = re.compile(r"^([^/#\s]+/[^/#\s]+)#(\d+)$")
HOSTNAME_RE = re.compile(r"^[A-Za-z0-9.-]+$")
NEXT_LINK_RE = re.compile(r'<([^>]+)>;\s*rel="next"')
HTTP_STATUS_RE = re.compile(r"^HTTP/\S+\s+(\d{3})")
TRUSTED_ASSOCIATIONS = {"OWNER", "MEMBER", "COLLABORATOR"}
VALID_AUTHOR_ACTIONS = {"fixed", "disagree", "wontfix", "needs_user"}
SHIP_VERDICT_ALIASES = frozenset({"ship", "ship_it", "approve", "approved", "lgtm"})
NEEDS_HUMAN_VERDICT_ALIASES = frozenset({"needs_human"})
_VERDICT_LEAD_TRIM = " \t\r\n\"'`\u201c\u201d\u2018\u2019*_\u2705\u2714\u2713\u2611\U0001f44d\U0001f680\ufe0f\u200d\ufffd"
_VERDICT_TRAIL_TRIM = _VERDICT_LEAD_TRIM + ".!,;:"
_VERDICT_SEP_RE = re.compile(r"[\s_-]+")
COMMENT_LIMIT = 64000


class GhError(Exception):
    def __init__(self, message: str, status: int | None = None, transient: bool = False) -> None:
        super().__init__(message)
        self.message = message
        self.status = status
        self.transient = transient


@contextlib.contextmanager
def _file_lock(lock_path: Path):
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+", encoding="utf-8") as lock_fh:
        if fcntl is not None:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            if fcntl is not None:
                fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.replace(tmp_path, path)
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


# --------------------------------------------------------------------------- #
# Envelope & comment formatting helpers
# --------------------------------------------------------------------------- #
def encode_envelope(kind: str, payload: dict[str, Any]) -> str:
    if kind not in ("review", "author"):
        raise ValueError(f"invalid envelope kind: {kind}")
    raw = json.dumps(payload, separators=(",", ":"), ensure_ascii=True)
    while "--" in raw:
        raw = raw.replace("--", "\\u002d\\u002d")
    return f"<!-- local-review:{kind}:v1\n{raw}\n-->"


_LIST_MARKER_RE = re.compile(r"^(?:[-*+]|\d+[.)])[ \t]+")


def _parse_line_container(line: str) -> tuple[int, str]:
    """Return (blockquote_depth, stripped_content_after_container_prefixes)."""
    s = line
    depth = 0
    while True:
        leading_spaces = len(s) - len(s.lstrip(" "))
        if leading_spaces <= 3 and s[leading_spaces:].startswith(">"):
            depth += 1
            s = s[leading_spaces + 1:]
            if s.startswith(" "):
                s = s[1:]
            continue
        break
    leading_spaces = len(s) - len(s.lstrip(" "))
    if leading_spaces <= 3:
        s = s[leading_spaces:]
        m = _LIST_MARKER_RE.match(s)
        if m:
            s = s[m.end():]
    else:
        # Allow list-item content indentation (4-7 spaces) for closed fenced examples inside lists (F29)
        s = s[leading_spaces:] if leading_spaces <= 7 else ""
    return depth, s


def _compute_fenced_ranges(text: str) -> list[tuple[int, int]]:
    """Return (start, end) byte ranges of properly closed outer markdown fenced code blocks."""
    ranges: list[tuple[int, int]] = []
    open_char: str | None = None
    open_len = 0
    open_depth = 0
    open_start = 0
    offset = 0
    for line in text.splitlines(keepends=True):
        depth, stripped = _parse_line_container(line)
        if open_char is not None and depth < open_depth:
            # Blockquote container ended: close the quoted fence at the previous line boundary (F27/F33).
            ranges.append((open_start, offset))
            open_char = None
            open_len = 0
            open_depth = 0
        if open_char is None:
            if stripped.startswith(("```", "~~~")):
                ch = stripped[0]
                run = len(stripped) - len(stripped.lstrip(ch))
                info = stripped[run:].rstrip("\r\n")
                # Backtick fence info strings cannot contain backticks (CommonMark)
                if run >= 3 and (ch != "`" or "`" not in info):
                    open_char = ch
                    open_len = run
                    open_depth = depth
                    open_start = offset
        else:
            if depth == open_depth and stripped.startswith(open_char):
                run = len(stripped) - len(stripped.lstrip(open_char))
                if run >= open_len and not stripped[run:].strip():
                    ranges.append((open_start, offset + len(line)))
                    open_char = None
                    open_len = 0
                    open_depth = 0
        offset += len(line)
    # Intentionally ignore unclosed top-level fences so a stray/truncated opener never hides a trailing envelope.
    return ranges


def _enclosing_range_end(pos: int, ranges: list[tuple[int, int]]) -> int | None:
    for s, e in ranges:
        if pos < s:
            return None
        if s <= pos < e:
            return e
    return None


def _parse_following_fenced_json(after: str) -> tuple[dict[str, Any], int] | None:
    stripped_leading = after.lstrip()
    leading_len = len(after) - len(stripped_leading)
    if not stripped_leading.startswith("```"):
        return None
    after_open = stripped_leading[3:]
    nl_idx = after_open.find("\n")
    if nl_idx == -1:
        return None
    lang = after_open[:nl_idx].strip().lower()
    if lang and lang != "json":
        return None
    body_start = nl_idx + 1
    body = after_open[body_start:]
    offset = 0
    close_span: tuple[int, int] | None = None
    for line in body.splitlines(keepends=True):
        s = line.lstrip(" \t")
        if s.startswith("```") and not s[3:].strip():
            close_span = (offset, offset + len(line))
            break
        offset += len(line)
    if close_span is None:
        return None
    json_end, consumed_end = close_span
    try:
        obj = json.loads(body[:json_end].strip())
    except (ValueError, RecursionError):
        return None
    if not isinstance(obj, dict):
        return None
    return obj, leading_len + 3 + body_start + consumed_end


def parse_envelope(body: str) -> tuple[str, dict[str, Any]] | None:
    text = body or ""
    fenced_ranges = _compute_fenced_ranges(text)
    pos = 0
    n = len(text)
    last_inline: tuple[str, dict[str, Any]] | None = None
    last_fenced: tuple[str, dict[str, Any]] | None = None
    last_fenced_at_end = False
    skipped_fenced_marker = False
    while pos < n:
        start = text.find("<!--", pos)
        if start == -1:
            break
        range_end = _enclosing_range_end(start, fenced_ranges)
        if range_end is not None:
            if "local-review:" in text[start:range_end]:
                skipped_fenced_marker = True
            pos = range_end
            continue
        end = text.find("-->", start + 4)
        if end == -1:
            break
        inner = text[start + 4:end].lstrip()
        kind: str | None = None
        rest = ""
        for k in ("review", "author"):
            prefix = f"local-review:{k}:v1"
            if inner.startswith(prefix):
                after = inner[len(prefix):]
                if not after or after[0].isspace():
                    kind = k
                    rest = after.strip()
                break
        if kind is None:
            next_open = text.find("<!--", start + 4, end)
            pos = next_open if next_open != -1 else end + 3
            continue
        pos = end + 3
        if not rest:
            fenced = _parse_following_fenced_json(text[pos:])
            if fenced is not None:
                obj, consumed = fenced
                pos += consumed
                last_fenced = (kind, obj)
                last_fenced_at_end = not text[pos:].strip()
            else:
                print(
                    f"warning: malformed local-review:{kind}:v1 envelope (empty or missing fenced JSON); ignored",
                    file=sys.stderr,
                )
            continue
        try:
            obj = json.loads(rest)
        except (ValueError, RecursionError) as e:
            print(f"warning: malformed local-review:{kind}:v1 envelope ({e}); ignored", file=sys.stderr)
            continue
        if not isinstance(obj, dict):
            print(f"warning: non-object local-review:{kind}:v1 envelope; ignored", file=sys.stderr)
            continue
        last_inline = (kind, obj)
        last_fenced_at_end = False
    result = last_inline if last_inline is not None else last_fenced
    # F27/F28: if a marker + fenced JSON is the final content of the comment, always honour it.
    if last_fenced is not None and last_fenced_at_end:
        result = last_fenced
    if result is None and skipped_fenced_marker:
        print("warning: skipped local-review envelope inside a fenced code block; ignored", file=sys.stderr)
    return result


def _strip_html_comments(body: str) -> str:
    out: list[str] = []
    pos = 0
    n = len(body)
    while pos < n:
        start = body.find("<!--", pos)
        if start == -1:
            out.append(body[pos:])
            break
        out.append(body[pos:start])
        end = body.find("-->", start + 4)
        if end == -1:
            break
        pos = end + 3
    return "".join(out)


def is_trigger_comment(body: str) -> bool:
    stripped_comments = _strip_html_comments(body or "")
    in_fence = False
    fence_char = ""
    for raw_line in stripped_comments.splitlines():
        s = raw_line.strip()
        if not in_fence and (s.startswith("```") or s.startswith("~~~")):
            in_fence = True
            fence_char = s[:3]
            continue
        if in_fence:
            if s.startswith(fence_char):
                in_fence = False
                fence_char = ""
            continue
        low = s.lower()
        if low == "/local-review" or low.startswith(("/local-review ", "/local-review\t")):
            return True
    return False


def compose_comment(markdown_body: str, kind: str, payload: dict[str, Any], limit: int = COMMENT_LIMIT) -> str:
    env = encode_envelope(kind, payload)
    md = (markdown_body or "").rstrip()
    full = f"{md}\n\n{env}\n" if md else f"{env}\n"
    if len(full) <= limit:
        return full

    notice = "\n\n_(Report truncated to fit GitHub comment limit; see machine state below.)_"
    budget = limit - len(env) - 4 - len(notice)
    if budget <= 0:
        raise ValueError(f"envelope alone ({len(env)} chars) exceeds comment limit ({limit})")

    trimmed = md
    for marker in ("\n## Coverage", "\n## Rejected / retracted", "\n<details>"):
        idx = trimmed.find(marker)
        if idx != -1 and idx <= budget:
            trimmed = trimmed[:idx].rstrip()
            break
    if len(trimmed) > budget:
        cut = trimmed[:budget]
        nl = cut.rfind("\n")
        if nl > budget // 2:
            cut = cut[:nl]
        trimmed = cut.rstrip()

    out = f"{trimmed}{notice}\n\n{env}\n"
    if len(out) > limit:
        hard_budget = max(0, limit - len(env) - 4)
        out = f"{trimmed[:hard_budget].rstrip()}\n\n{env}\n"
    return out


# --------------------------------------------------------------------------- #
# Subprocess wrappers for gh and git
# --------------------------------------------------------------------------- #
def _is_transient_error(status: int | None, msg: str) -> bool:
    if status in (429, 500, 502, 503, 504):
        return True
    if status in (400, 401, 404, 422):
        return False
    low = msg.lower()
    if any(tok in low for tok in ("not logged into", "bad credentials", "token expired", "http 401", "http 404")):
        return False
    if status == 403 and "rate limit" not in low:
        return False
    if any(tok in low for tok in ("timed out", "timeout", "connection reset", "dial tcp", "eof", "temporary", "rate limit", "502", "503", "504")):
        return True
    return False


def _parse_http_response(raw_stdout: str) -> tuple[int, dict[str, str], str]:
    text = raw_stdout or ""
    while True:
        m = re.search(r"\r?\n\r?\n", text)
        if m:
            hdr_block = text[:m.start()]
            body = text[m.end():]
        else:
            hdr_block = text
            body = ""
        lines = [ln.rstrip("\r") for ln in hdr_block.splitlines() if ln.strip()]
        if not lines:
            return 0, {}, text
        sm = HTTP_STATUS_RE.match(lines[0].strip())
        if not sm:
            return 0, {}, text
        status = int(sm.group(1))
        headers: dict[str, str] = {}
        for ln in lines[1:]:
            if ":" in ln:
                k, v = ln.split(":", 1)
                headers[k.strip().lower()] = v.strip()
        if 300 <= status < 400 and status != 304 and body.lstrip().startswith("HTTP/"):
            text = body.lstrip()
            continue
        return status, headers, body


def _run_gh_api(args: list[str], stdin_data: str | None = None, *, hostname: str = "") -> subprocess.CompletedProcess[str]:
    cmd = ["gh", "api"]
    if hostname:
        cmd.extend(["--hostname", hostname])
    cmd.extend(args)
    return subprocess.run(
        cmd,
        input=stdin_data,
        capture_output=True,
        text=True,
        check=False,
    )


def gh_api_get(
    endpoint: str,
    etag: str | None = None,
    *,
    retries: int = 3,
    hostname: str = "",
) -> tuple[int, dict[str, str], Any]:
    args = ["-i", endpoint]
    if etag:
        args.extend(["-H", f"If-None-Match: {etag}"])

    last_err: GhError | None = None
    for attempt in range(retries):
        proc = _run_gh_api(args, hostname=hostname)
        status, headers, body = _parse_http_response(proc.stdout)
        if status == 304 or (not status and "HTTP 304" in proc.stderr):
            return 304, headers, None
        if status and 200 <= status < 300 and proc.returncode == 0:
            if not body.strip():
                return status, headers, None
            try:
                return status, headers, json.loads(body)
            except json.JSONDecodeError as e:
                raise GhError(f"invalid JSON from gh api ({endpoint}): {e}", status=status, transient=False) from e

        if not status and proc.returncode == 0 and proc.stdout.strip():
            try:
                return 200, headers, json.loads(proc.stdout)
            except json.JSONDecodeError:
                pass

        msg = proc.stderr.strip() or body.strip() or proc.stdout.strip() or f"gh api failed (rc={proc.returncode})"
        transient = _is_transient_error(status or None, msg)
        last_err = GhError(msg, status=status or None, transient=transient)
        if transient and attempt + 1 < retries:
            time.sleep(2 ** attempt)
            continue
        raise last_err
    assert last_err is not None
    raise last_err


def gh_api_post(endpoint: str, payload: dict[str, Any], *, hostname: str = "") -> dict[str, Any]:
    raw_in = json.dumps(payload)
    proc = _run_gh_api([endpoint, "-X", "POST", "--input", "-"], stdin_data=raw_in, hostname=hostname)
    if proc.returncode == 0:
        try:
            out = json.loads(proc.stdout)
            if isinstance(out, dict):
                return out
        except json.JSONDecodeError as e:
            raise GhError(f"invalid JSON from POST {endpoint}: {e}") from e
        raise GhError(f"unexpected response type from POST {endpoint}")
    msg = proc.stderr.strip() or proc.stdout.strip() or f"gh api POST failed (rc={proc.returncode})"
    transient = _is_transient_error(None, msg)
    raise GhError(msg, transient=transient)


def post_comment_idempotent(
    repo: str,
    number: int,
    body: str,
    op_id: str,
    *,
    hostname: str = "",
) -> dict[str, Any]:
    endpoint = f"repos/{repo}/issues/{number}/comments"
    try:
        return gh_api_post(endpoint, {"body": body}, hostname=hostname)
    except GhError as first_err:
        if not first_err.transient:
            raise
        try:
            _, _, _, comments = fetch_comments(repo, number, hostname=hostname)
        except GhError as rec_err:
            raise GhError(
                f"ambiguous POST failure ({first_err.message}); reconciliation failed ({rec_err.message}) — check PR before retrying",
                transient=False,
            ) from rec_err
        for c in reversed(comments):
            env = parse_envelope(str(c.get("body") or ""))
            if env and env[1].get("op_id") == op_id:
                return c
        return gh_api_post(endpoint, {"body": body}, hostname=hostname)


def _next_link(headers: dict[str, str], *, expected_host: str = "") -> str | None:
    link = headers.get("link", "")
    if not link:
        return None
    m = NEXT_LINK_RE.search(link)
    if not m:
        return None
    url = m.group(1)
    m_rel = re.match(r"^https?://([^/]+)/(.+)$", url)
    if not m_rel:
        return url
    link_host = m_rel.group(1).lower()
    rel_path = m_rel.group(2)
    exp = (expected_host or "github.com").lower()
    allowed_hosts = {"api.github.com", "github.com"} if exp == "github.com" else {exp, f"api.{exp}"}
    if link_host not in allowed_hosts:
        raise GhError(f"pagination link host '{link_host}' does not match expected host '{exp}'")
    if exp != "github.com" and rel_path.startswith("api/v3/"):
        rel_path = rel_path[len("api/v3/"):]
    return rel_path


def fetch_comments(
    repo: str,
    number: int,
    *,
    etag_url: str | None = None,
    etag: str | None = None,
    page_etags: dict[str, str] | None = None,
    hostname: str = "",
) -> tuple[bool, str | None, str | None, list[dict[str, Any]]]:
    """Fetch PR issue comments using ETag caching safely across single and multi-page PRs.

    Returns (modified, new_etag_url, new_etag, comments).
    When modified is False (HTTP 304), comments is empty and caller keeps cached comments.
    """
    base_url = f"repos/{repo}/issues/{number}/comments?per_page=100"

    prefetched_page1: tuple[dict[str, str], Any] | None = None
    if page_etags:
        all_unchanged = True
        saved_items = list(page_etags.items())
        for url, saved_etag in saved_items:
            if not saved_etag:
                all_unchanged = False
                break
            status, headers, data = gh_api_get(url, etag=saved_etag, hostname=hostname)
            if status == 304:
                continue
            all_unchanged = False
            if url == base_url and isinstance(data, list):
                if not _next_link(headers, expected_host=hostname):
                    new_etag = headers.get("etag")
                    page_etags.clear()
                    if isinstance(new_etag, str) and new_etag:
                        page_etags[base_url] = new_etag
                    return True, base_url, new_etag, data
                prefetched_page1 = (headers, data)
            break
        if all_unchanged:
            last_url, last_etag = saved_items[-1]
            return False, last_url, last_etag, []
    elif page_etags is None and etag_url and etag:
        status, headers, data = gh_api_get(etag_url, etag=etag, hostname=hostname)
        if status == 304:
            return False, etag_url, etag, []
        if etag_url == base_url and isinstance(data, list) and not _next_link(headers, expected_host=hostname):
            return True, base_url, headers.get("etag"), data

    all_comments: list[dict[str, Any]] = []
    cur_url: str | None = base_url
    last_url = base_url
    last_etag: str | None = None
    new_page_etags: dict[str, str] = {}
    all_pages_have_etags = True
    while cur_url:
        if cur_url == base_url and prefetched_page1 is not None:
            headers, data = prefetched_page1
            prefetched_page1 = None
        else:
            _, headers, data = gh_api_get(cur_url, hostname=hostname)
        if isinstance(data, list):
            all_comments.extend(c for c in data if isinstance(c, dict))
        last_url = cur_url
        last_etag = headers.get("etag")
        if isinstance(last_etag, str) and last_etag:
            new_page_etags[cur_url] = last_etag
        else:
            all_pages_have_etags = False
        cur_url = _next_link(headers, expected_host=hostname)
    if page_etags is not None:
        page_etags.clear()
        if all_pages_have_etags and new_page_etags:
            page_etags.update(new_page_etags)
    return True, last_url, last_etag, all_comments


def get_viewer(*, hostname: str = "") -> str:
    try:
        _, _, data = gh_api_get("user", retries=1, hostname=hostname)
        if isinstance(data, dict):
            return str(data.get("login") or "")
    except GhError:
        pass
    return ""


# --------------------------------------------------------------------------- #
# PR & repo resolution + trust filtering
# --------------------------------------------------------------------------- #
def validate_hostname(host: str | None) -> str:
    if not host:
        return ""
    h = host.strip().rstrip("/").lower()
    if not h or not HOSTNAME_RE.fullmatch(h):
        raise GhError(f"invalid GitHub hostname: {host}")
    return h


def _gh_env(hostname: str) -> dict[str, str] | None:
    if hostname:
        return {**os.environ, "GH_HOST": hostname}
    return None


def _repo_from_git(cwd: str | None = None, *, hostname: str = "") -> str:
    proc = subprocess.run(
        ["gh", "repo", "view", "--json", "nameWithOwner"],
        cwd=cwd,
        env=_gh_env(hostname),
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode == 0:
        try:
            d = json.loads(proc.stdout)
            if d.get("nameWithOwner"):
                return str(d["nameWithOwner"])
        except json.JSONDecodeError:
            pass
    raise GhError("could not determine GitHub repository; pass --repo OWNER/REPO or a PR URL")


def resolve_pr_target(
    pr_arg: str | None,
    repo_arg: str | None,
    *,
    hostname: str | None = None,
    cwd: str | None = None,
) -> tuple[str, str, int]:
    cli_host = validate_hostname(hostname)
    default_host = cli_host or validate_hostname(os.environ.get("GH_HOST")) or "github.com"

    if pr_arg:
        s = pr_arg.strip()
        if m := PR_URL_RE.match(s):
            url_host = validate_hostname(m.group(1))
            if cli_host and url_host != cli_host:
                raise GhError(f"PR URL host '{url_host}' conflicts with --hostname '{cli_host}'")
            return url_host, m.group(2), int(m.group(3))
        if m := PR_REF_RE.match(s):
            return default_host, m.group(1), int(m.group(2))
        s_num = s[1:] if s.startswith("#") else s
        if s_num.isdigit():
            repo = repo_arg or _repo_from_git(cwd=cwd, hostname=default_host)
            return default_host, repo, int(s_num)
        raise GhError(
            f"unrecognized --pr format: {pr_arg} (expected number, #number, OWNER/REPO#number, or PR URL)"
        )

    args = ["gh", "pr", "view", "--json", "number,url"]
    if repo_arg:
        target_repo = f"{default_host}/{repo_arg}" if default_host and "/" in repo_arg and repo_arg.count("/") == 1 else repo_arg
        args.extend(["-R", target_repo])
    proc = subprocess.run(args, cwd=cwd, env=_gh_env(cli_host), capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise GhError(proc.stderr.strip() or "no open PR found for current branch; pass --pr")
    data = json.loads(proc.stdout)
    url = str(data.get("url") or "")
    if m := PR_URL_RE.match(url):
        url_host = validate_hostname(m.group(1))
        if cli_host and url_host != cli_host:
            raise GhError(f"PR URL host '{url_host}' conflicts with --hostname '{cli_host}'")
        return url_host, m.group(2), int(m.group(3))
    repo = repo_arg or _repo_from_git(cwd=cwd, hostname=default_host)
    return default_host, repo, int(data["number"])


def pr_summary(repo: str, pr: dict[str, Any], viewer: str = "", *, host: str = "github.com") -> dict[str, Any]:
    if pr.get("merged") or pr.get("merged_at"):
        state = "MERGED"
    else:
        state = str(pr.get("state") or "").upper()
    head = pr.get("head") or {}
    head_repo_obj = head.get("repo") or {}
    return {
        "host": host or "github.com",
        "repo": repo,
        "number": int(pr["number"]),
        "url": pr.get("html_url", ""),
        "state": state,
        "author": str((pr.get("user") or {}).get("login") or ""),
        "base_ref": str((pr.get("base") or {}).get("ref") or ""),
        "base_sha": str((pr.get("base") or {}).get("sha") or ""),
        "head_ref": str(head.get("ref") or ""),
        "head_sha": str(head.get("sha") or ""),
        "head_repo": str(head_repo_obj.get("full_name") or ""),
        "head_clone_url": str(head_repo_obj.get("clone_url") or ""),
        "head_ssh_url": str(head_repo_obj.get("ssh_url") or ""),
        "viewer": viewer,
    }


def is_trusted_comment(
    comment: dict[str, Any],
    *,
    role: str = "author",
    pr_author: str,
    viewer: str,
    allow_users: set[str],
    strict_users: bool,
) -> bool:
    login = str((comment.get("user") or {}).get("login") or "").lower()
    if not login:
        return False
    allow = {u.strip().lower() for u in allow_users if u.strip()}
    if strict_users:
        return login in allow
    if login in allow:
        return True
    if role in ("author", "trigger") and pr_author and login == pr_author.lower():
        return True
    if viewer and login == viewer.lower():
        return True
    assoc = str(comment.get("author_association") or "").upper()
    return assoc in TRUSTED_ASSOCIATIONS


def review_rev(payload: dict[str, Any]) -> Any:
    """Return review revision number, accepting ``cycle`` as an alias for ``rev``."""
    rev = payload.get("rev")
    return rev if rev is not None else payload.get("cycle")


def review_head_sha(payload: dict[str, Any]) -> str:
    """Return reviewed commit SHA, accepting ``head`` as an alias for ``head_sha``."""
    return str(payload.get("head_sha") or payload.get("head") or "")


def author_matches_review(author_entry: dict[str, Any], review_entry: dict[str, Any]) -> bool:
    if int(author_entry.get("comment_id") or 0) <= int(review_entry.get("comment_id") or 0):
        return False
    ap = author_entry.get("payload") or {}
    rp = review_entry.get("payload") or {}
    try:
        in_reply_rev = int(ap.get("in_reply_to_rev"))
        in_reply_cid = int(ap.get("in_reply_to_comment_id"))
        rev = int(review_rev(rp))
    except (TypeError, ValueError):
        return False
    return in_reply_rev == rev and in_reply_cid == int(review_entry["comment_id"])


def normalize_review_verdict(raw: Any) -> str:
    if not isinstance(raw, str):
        return ""
    text = raw.strip()
    if not text:
        return ""
    stripped = text.lstrip(_VERDICT_LEAD_TRIM).rstrip(_VERDICT_TRAIL_TRIM)
    if stripped:
        token = _VERDICT_SEP_RE.sub("_", stripped.lower())
        if token in SHIP_VERDICT_ALIASES:
            return "ship"
        if token in NEEDS_HUMAN_VERDICT_ALIASES:
            return "needs_human"
    return text.lower()


def compute_turn(
    pr_state: str,
    latest_review: dict[str, Any] | None,
    latest_author: dict[str, Any] | None,
    latest_trigger: dict[str, Any] | None,
    pr_head_sha: str = "",
) -> str:
    if pr_state != "OPEN":
        return "done"
    if latest_review is None:
        return "initial"
    rev_cid = int(latest_review["comment_id"])
    author_newer = latest_author is not None and author_matches_review(latest_author, latest_review)
    trig_newer = latest_trigger is not None and int(latest_trigger["comment_id"]) > rev_cid
    if author_newer or trig_newer:
        return "reviewer"
    payload = latest_review.get("payload") or {}
    reviewed_sha = review_head_sha(payload)
    if reviewed_sha and pr_head_sha and reviewed_sha != pr_head_sha:
        return "reviewer"
    rev_turn = str(payload.get("turn") or "").lower()
    if rev_turn in ("author", "done", "human", "reviewer"):
        return rev_turn
    verdict = normalize_review_verdict(payload.get("verdict"))
    if verdict == "ship":
        return "done"
    if verdict == "needs_human":
        return "human"
    return "author"


def analyze_comments(
    comments: list[dict[str, Any]],
    *,
    pr_author: str,
    viewer: str,
    allow_users: set[str],
    strict_users: bool,
) -> dict[str, Any]:
    latest_review: dict[str, Any] | None = None
    latest_author: dict[str, Any] | None = None
    latest_trigger: dict[str, Any] | None = None
    untrusted_skipped = 0
    stale_author_skipped = False

    for c in sorted(comments, key=lambda x: int(x.get("id") or 0)):
        body = str(c.get("body") or "")
        # Cheap literal check BEFORE trusting/parsing so malformed untrusted comments never parse
        if "local-review:" not in body and "/local-review" not in body.lower():
            continue
        cid = int(c.get("id") or 0)
        login = str((c.get("user") or {}).get("login") or "unknown")
        if not is_trusted_comment(
            c, role="author", pr_author=pr_author, viewer=viewer, allow_users=allow_users, strict_users=strict_users
        ):
            untrusted_skipped += 1
            print(f"warning: ignoring untrusted local-review comment {cid} from {login}", file=sys.stderr)
            continue

        env = parse_envelope(body)
        trig = is_trigger_comment(body)
        if not env and not trig:
            continue
        meta = {
            "comment_id": cid,
            "author": login,
            "created_at": c.get("created_at", ""),
            "html_url": c.get("html_url", ""),
        }
        if env:
            kind, payload = env
            if kind == "review":
                if not is_trusted_comment(
                    c, role="review", pr_author=pr_author, viewer=viewer, allow_users=allow_users, strict_users=strict_users
                ):
                    untrusted_skipped += 1
                    print(f"warning: ignoring unauthorized review verdict comment {cid} from {login}", file=sys.stderr)
                else:
                    raw_verdict = payload.get("verdict")
                    if isinstance(raw_verdict, str):
                        norm_verdict = normalize_review_verdict(raw_verdict)
                        if norm_verdict in ("ship", "needs_human") and raw_verdict != norm_verdict:
                            payload = {**payload, "verdict": norm_verdict}
                    latest_review = {**meta, "payload": payload}
                    latest_author = None
                    latest_trigger = None
                    stale_author_skipped = False
            elif kind == "author":
                cand = {**meta, "payload": payload}
                if latest_review is None or author_matches_review(cand, latest_review):
                    latest_author = cand
                else:
                    stale_author_skipped = True
        if trig:
            latest_trigger = {**meta, "body": body.strip()}

    return {
        "latest_review": latest_review,
        "latest_author": latest_author,
        "latest_trigger": latest_trigger,
        "untrusted_skipped": untrusted_skipped,
        "stale_author_skipped": stale_author_skipped,
    }


def _allow_set(allow_users_str: str | None) -> set[str]:
    if not allow_users_str:
        return set()
    return {u.strip() for u in allow_users_str.split(",") if u.strip()}


def _write_or_print(obj: dict[str, Any], out_path: str | None) -> None:
    text = json.dumps(obj, indent=2) + "\n"
    if out_path:
        _atomic_write_text(Path(out_path), text)
    print(text, end="")


# --------------------------------------------------------------------------- #
# Commands
# --------------------------------------------------------------------------- #
def cmd_resolve_pr(a: argparse.Namespace) -> int:
    host, repo, number = resolve_pr_target(a.pr, a.repo, hostname=getattr(a, "hostname", None))
    _, _, pr = gh_api_get(f"repos/{repo}/pulls/{number}", hostname=host)
    viewer = get_viewer(hostname=host)
    _write_or_print(pr_summary(repo, pr, viewer, host=host), None)
    return 0


def cmd_fetch_state(a: argparse.Namespace) -> int:
    host, repo, number = resolve_pr_target(a.pr, a.repo, hostname=getattr(a, "hostname", None))
    _, _, pr = gh_api_get(f"repos/{repo}/pulls/{number}", hostname=host)
    viewer = get_viewer(hostname=host)
    pr_info = pr_summary(repo, pr, viewer, host=host)
    _, _, _, comments = fetch_comments(repo, number, hostname=host)
    analyzed = analyze_comments(
        comments,
        pr_author=pr_info["author"],
        viewer=viewer,
        allow_users=_allow_set(a.allow_users),
        strict_users=a.strict_users,
    )
    turn = compute_turn(
        pr_info["state"],
        analyzed["latest_review"],
        analyzed["latest_author"],
        analyzed["latest_trigger"],
        pr_info["head_sha"],
    )
    out = {
        "pr": pr_info,
        "latest_review": analyzed["latest_review"],
        "latest_author": analyzed["latest_author"],
        "latest_trigger": analyzed["latest_trigger"],
        "turn": turn,
        "untrusted_skipped": analyzed["untrusted_skipped"],
        "stale_author_skipped": analyzed["stale_author_skipped"],
    }
    _write_or_print(out, a.out)
    return 0


def cmd_post_review(a: argparse.Namespace) -> int:
    report_text = Path(a.report).read_text(encoding="utf-8")
    state = json.loads(Path(a.state_json).read_text(encoding="utf-8"))
    if not isinstance(state, dict):
        sys.exit(f"{a.state_json}: expected a JSON object, got {type(state).__name__}")
    if state.get("kind") != "review":
        sys.exit(f"{a.state_json}: state-json must have kind == 'review'")
    for req in ("rev", "verdict", "turn", "head_sha", "base_sha"):
        if req not in state:
            sys.exit(f"{a.state_json}: missing required field: {req}")
    host, repo, number = resolve_pr_target(a.pr, a.repo, hostname=getattr(a, "hostname", None))
    op_id = uuid.uuid4().hex[:12]
    payload = {**state, "op_id": op_id}
    raw_verdict = payload.get("verdict")
    if isinstance(raw_verdict, str):
        norm_verdict = normalize_review_verdict(raw_verdict)
        if norm_verdict in ("ship", "needs_human") and raw_verdict != norm_verdict:
            payload["verdict"] = norm_verdict
    body = compose_comment(report_text, "review", payload)
    resp = post_comment_idempotent(repo, number, body, op_id, hostname=host)
    _write_or_print({
        "comment_id": resp["id"],
        "html_url": resp.get("html_url", ""),
        "rev": state["rev"],
        "verdict": payload["verdict"],
        "turn": state["turn"],
    }, None)
    return 0


def _load_responses(path: Path) -> list[dict[str, Any]]:
    raw = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(raw, dict) and isinstance(raw.get("responses"), list):
        items = raw["responses"]
    elif isinstance(raw, list):
        items = raw
    else:
        sys.exit("responses-json must be a JSON list or {\"responses\": [...]}")
    norm: list[dict[str, Any]] = []
    for i, item in enumerate(items):
        if not isinstance(item, dict):
            sys.exit(f"response #{i} must be an object")
        fid = str(item.get("id") or "").strip()
        action = str(item.get("action") or "").lower().strip()
        if not fid:
            sys.exit(f"response #{i} missing id")
        if action not in VALID_AUTHOR_ACTIONS:
            sys.exit(f"{fid}: invalid action '{action}' (expected {', '.join(sorted(VALID_AUTHOR_ACTIONS))})")
        evidence = str(item.get("evidence") or "").strip()
        note = str(item.get("note") or "").strip()
        if action in ("disagree", "wontfix", "needs_user") and not (note or evidence):
            sys.exit(f"{fid}: action '{action}' requires a non-empty note or evidence")
        norm.append({
            "id": fid,
            "action": action,
            "commit": str(item.get("commit") or "").strip(),
            "evidence": evidence,
            "note": note,
        })
    return norm


def _md_cell(text: str) -> str:
    return " ".join(text.replace("|", "\\|").splitlines()).strip()


_SECRET_PREFIXES = (
    "AIza",
    "sk-",
    "ghp_",
    "gho_",
    "ghs_",
    "ghu_",
    "ghr_",
    "github_pat_",
    "AKIA",
    "ASIA",
    "xox",
)
_PLACEHOLDER_MODELS = frozenset({
    "runtime-selected",
    "runtime_selected",
    "runtime",
    "default",
    "auto",
    "automatic",
    "inherit",
    "inherited",
    "session",
    "session-model",
    "session_model",
    "unknown",
    "unset",
    "none",
    "null",
    "n/a",
    "na",
    "tbd",
    "implicit",
    "same",
})
_INHERIT_MODEL_TOKENS = frozenset({
    "inherit",
    "inherited",
    "session",
    "session-model",
    "session_model",
    "same",
})
_MODEL_ENV_VARS = (
    "ANTHROPIC_MODEL",
    "CLAUDE_CODE_MODEL",
    "CLAUDE_MODEL",
    "OPENAI_MODEL",
    "CODEX_MODEL",
    "AGY_MODEL",
    "GEMINI_MODEL",
)
_ROLE_TOKEN_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,47}$")
_MODEL_TOKEN_RE = re.compile(r"^[A-Za-z0-9._:/@-]{1,128}$")
_MODEL_AT_DATE_RE = re.compile(r"^[^@]+@\d{8}$")
MAX_TELEMETRY_ROLES = 32
MAX_TELEMETRY_MODELS = 16


def _sanitize_model_name(raw: Any) -> str | None:
    if not isinstance(raw, str):
        return None
    s = raw.strip()
    low = s.lower()
    if (
        not s
        or s.startswith("-")
        or any(s.startswith(p) for p in _SECRET_PREFIXES)
        or low in _PLACEHOLDER_MODELS
        or "://" in s
        or low.startswith("arn:")
        or low.startswith("projects/")
        or "/projects/" in low
        or ("@" in s and not _MODEL_AT_DATE_RE.match(s))
        or not _MODEL_TOKEN_RE.match(s)
    ):
        return None
    return s


def _sanitize_role_token(raw: Any) -> str | None:
    if not isinstance(raw, str):
        return None
    s = raw.strip()
    if not s or any(s.startswith(p) for p in _SECRET_PREFIXES):
        return None
    low = s.lower()
    if not _ROLE_TOKEN_RE.match(low):
        return None
    return low


def _detect_env_model() -> tuple[str | None, str | None]:
    for key in _MODEL_ENV_VARS:
        m = _sanitize_model_name(os.environ.get(key))
        if m:
            return m, key
    return None, None


def _build_author_telemetry(raw_model: str | None, raw_roles_json: str | None) -> dict[str, Any] | None:
    raw_stripped = raw_model.strip() if isinstance(raw_model, str) else ""
    is_placeholder = bool(raw_stripped and raw_stripped.lower() in _PLACEHOLDER_MODELS)
    author_model = _sanitize_model_name(raw_stripped) if raw_stripped else None
    if raw_stripped and author_model is None:
        if is_placeholder:
            print(
                f"post-author: ignored placeholder --model {raw_stripped!r}; pass the actual concrete model ID (e.g. claude-opus-5-6, gpt-6.2-sol, gemini-4-neon)",
                file=sys.stderr,
            )
        else:
            print(
                f"post-author: warning: ignored invalid --model {raw_stripped!r}; not falling back to environment model",
                file=sys.stderr,
            )
    if author_model is None and (not raw_stripped or is_placeholder):
        env_model, env_var = _detect_env_model()
        if env_model:
            author_model = env_model
            print(
                f"post-author: using concrete model {env_model!r} from ${env_var} for author telemetry",
                file=sys.stderr,
            )
    models: list[str] = []
    seen_models: set[str] = set()

    def _add_model(m: str | None) -> None:
        if m and m not in seen_models and len(models) < MAX_TELEMETRY_MODELS:
            seen_models.add(m)
            models.append(m)

    _add_model(author_model)
    roles: list[dict[str, Any]] = []
    if raw_roles_json:
        parsed: Any = None
        try:
            parsed = json.loads(raw_roles_json)
        except (ValueError, RecursionError) as e:
            print(f"post-author: warning: ignoring invalid --roles JSON ({e})", file=sys.stderr)
            parsed = None
        if parsed is not None and not isinstance(parsed, list):
            print("post-author: warning: ignoring --roles (expected a JSON array)", file=sys.stderr)
            parsed = None
        for item in (parsed or [])[:MAX_TELEMETRY_ROLES]:
            if not isinstance(item, dict):
                continue
            role = _sanitize_role_token(item.get("role"))
            if not role:
                continue
            entry: dict[str, Any] = {"role": role}
            for field in ("angle", "tier", "effort"):
                val = _sanitize_role_token(item.get(field))
                if val:
                    entry[field] = val
            rm = item.get("model")
            if isinstance(rm, str) and rm.strip().lower() in _INHERIT_MODEL_TOKENS and author_model:
                clean_m = author_model
            else:
                clean_m = _sanitize_model_name(rm)
            if clean_m:
                entry["model"] = clean_m
                _add_model(clean_m)
            cnt = item.get("count")
            if isinstance(cnt, int) and not isinstance(cnt, bool) and cnt > 1:
                entry["count"] = cnt
            for tok_field, aliases in (
                ("input_tokens", ("input_tokens",)),
                ("output_tokens", ("output_tokens",)),
                ("cached_input_tokens", ("cached_input_tokens", "cached_tokens")),
            ):
                for alias in aliases:
                    tv = item.get(alias)
                    if isinstance(tv, int) and not isinstance(tv, bool) and tv >= 0:
                        entry[tok_field] = tv
                        break
            for raw_usd in (item.get("usd"), item.get("cost_usd")):
                if isinstance(raw_usd, (int, float)) and not isinstance(raw_usd, bool):
                    try:
                        f_usd = float(raw_usd)
                    except (OverflowError, ValueError, TypeError):
                        f_usd = float("nan")
                    if math.isfinite(f_usd) and 0.0 <= f_usd <= 10000.0:
                        entry["usd"] = round(f_usd, 6)
                        break
            roles.append(entry)

    if author_model and not any(r.get("role") in ("author", "planner") for r in roles):
        roles.insert(0, {"role": "author", "model": author_model, "count": 1})

    if not author_model and not models and not roles:
        return None
    tel: dict[str, Any] = {"models": models, "roles": roles}
    if author_model:
        tel["planner_model"] = author_model
    return tel


def _compose_author_comment_with_telemetry_fallback(md: str, payload: dict[str, Any], limit: int = COMMENT_LIMIT) -> str:
    """Compose an author comment, shedding optional telemetry before truncating the human table or failing limits."""
    def _fits_untruncated(p: dict[str, Any]) -> bool:
        env = encode_envelope("author", p)
        clean_md = (md or "").rstrip()
        full = f"{clean_md}\n\n{env}\n" if clean_md else f"{env}\n"
        return len(full) <= limit

    if _fits_untruncated(payload):
        return compose_comment(md, "author", payload, limit=limit)
    tel = payload.get("telemetry")
    if isinstance(tel, dict):
        trimmed_payload: dict[str, Any] | None = None
        if tel.get("roles"):
            trimmed_tel = {k: v for k, v in tel.items() if k != "roles"}
            trimmed_payload = {**payload, "telemetry": trimmed_tel}
            if _fits_untruncated(trimmed_payload):
                print("post-author: warning: comment exceeded size limit; omitting telemetry.roles", file=sys.stderr)
                return compose_comment(md, "author", trimmed_payload, limit=limit)
        stripped_payload = {k: v for k, v in payload.items() if k != "telemetry"}
        if _fits_untruncated(stripped_payload):
            print("post-author: warning: comment exceeded size limit; omitting optional telemetry", file=sys.stderr)
            return compose_comment(md, "author", stripped_payload, limit=limit)
        # F36: md alone forces truncation, so preserve roles-less planner_model/models if the envelope fits.
        if trimmed_payload is not None:
            try:
                print("post-author: warning: comment exceeded size limit; omitting telemetry.roles", file=sys.stderr)
                return compose_comment(md, "author", trimmed_payload, limit=limit)
            except ValueError:
                pass
        print("post-author: warning: comment exceeded size limit; omitting optional telemetry", file=sys.stderr)
        return compose_comment(md, "author", stripped_payload, limit=limit)
    return compose_comment(md, "author", payload, limit=limit)


def cmd_post_author(a: argparse.Namespace) -> int:
    responses = _load_responses(Path(a.responses_json))
    host, repo, number = resolve_pr_target(a.pr, a.repo, hostname=getattr(a, "hostname", None))
    op_id = uuid.uuid4().hex[:12]
    payload: dict[str, Any] = {
        "schema": 1,
        "kind": "author",
        "op_id": op_id,
        "in_reply_to_rev": a.in_reply_to_rev,
        "in_reply_to_comment_id": a.in_reply_to_comment,
        "head_sha": a.head,
        "prev_head_sha": a.prev_head or "",
        "summary": a.summary or "",
        "responses": responses,
    }
    telemetry = _build_author_telemetry(getattr(a, "model", None), getattr(a, "roles", None))
    if telemetry:
        payload["telemetry"] = telemetry
    lines = [
        f"## Author response to local-review Rev {a.in_reply_to_rev}",
        "",
        f"**Head commit:** `{a.head[:10]}`" + (f" (prev `{a.prev_head[:10]}`)" if a.prev_head else ""),
    ]
    if a.summary:
        lines.extend(["", a.summary.strip()])
    if responses:
        lines.extend(["", "| ID | Action | Commit | Details |", "|---|---|---|---|"])
        for r in responses:
            c = f"`{r['commit'][:10]}`" if r["commit"] else "-"
            details = " ".join(x for x in (_md_cell(r["note"]), f"({_md_cell(r['evidence'])})" if r["evidence"] else "") if x) or "-"
            lines.append(f"| {r['id']} | `{r['action']}` | {c} | {details} |")
    md = "\n".join(lines)
    body = _compose_author_comment_with_telemetry_fallback(md, payload)
    resp = post_comment_idempotent(repo, number, body, op_id, hostname=host)
    _write_or_print({
        "comment_id": resp["id"],
        "html_url": resp.get("html_url", ""),
        "in_reply_to_rev": a.in_reply_to_rev,
        "head_sha": a.head,
        "turn": "reviewer",
    }, None)
    return 0


def _str_or_none(val: Any) -> str | None:
    return val if isinstance(val, str) and val.strip() else None


def _load_wait_state(path: Path | None) -> dict[str, Any]:
    if not path:
        return {}
    lock_path = path.with_suffix(path.suffix + ".lock")
    with _file_lock(lock_path):
        if path.is_file():
            try:
                d = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(d, dict):
                    return d
            except json.JSONDecodeError:
                pass
    return {}


def _save_wait_state(path: Path | None, state: dict[str, Any]) -> None:
    if not path:
        return
    lock_path = path.with_suffix(path.suffix + ".lock")
    with _file_lock(lock_path):
        if path.is_file():
            try:
                prev = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(prev, dict):
                    prev_ac = int(prev.get("after_comment") or 0)
                    cur_ac = int(state.get("after_comment") or 0)
                    if prev_ac > cur_ac:
                        return
            except (OSError, json.JSONDecodeError, TypeError, ValueError):
                pass
        _atomic_write_text(path, json.dumps(state, indent=2) + "\n")


def _sync_author_head_lag(
    repo: str,
    number: int,
    expected_sha: str,
    current_pr: dict[str, Any],
    etag_pr: str | None,
    *,
    hostname: str = "",
    max_wait_s: float = 30.0,
) -> tuple[dict[str, Any], str | None]:
    if not expected_sha or current_pr.get("head_sha") == expected_sha:
        return current_pr, etag_pr
    deadline = time.monotonic() + max_wait_s
    pr_obj = current_pr
    while time.monotonic() < deadline:
        time.sleep(min(2.0, max(0.1, deadline - time.monotonic())))
        _, pr_hdrs, data = gh_api_get(f"repos/{repo}/pulls/{number}", hostname=hostname)
        if isinstance(data, dict):
            pr_obj = pr_summary(repo, data, current_pr.get("viewer", ""), host=hostname or current_pr.get("host", "github.com"))
            etag_pr = pr_hdrs.get("etag")
            if pr_obj["head_sha"] == expected_sha or pr_obj["state"] != "OPEN":
                return pr_obj, etag_pr
    print(
        f"warning: PR head ({pr_obj['head_sha'][:10]}) still differs from author comment head ({expected_sha[:10]}) after {max_wait_s:.0f}s",
        file=sys.stderr,
    )
    return pr_obj, etag_pr


def _eval_wait_review(
    after_comment: int,
    cached_pr: dict[str, Any],
    analyzed: dict[str, Any],
) -> tuple[int, dict[str, Any], int] | None:
    lr = analyzed["latest_review"]
    if not lr or int(lr["comment_id"]) <= after_comment:
        return None
    payload = lr["payload"]
    turn = compute_turn(
        cached_pr["state"],
        lr,
        analyzed["latest_author"],
        analyzed["latest_trigger"],
        cached_pr["head_sha"],
    )
    verdict = normalize_review_verdict(payload.get("verdict"))
    reviewed_sha = review_head_sha(payload)
    sha_moved = bool(reviewed_sha and cached_pr["head_sha"] and reviewed_sha != cached_pr["head_sha"])
    if turn == "author":
        ev = {
            "event": "review_ready",
            "turn": turn,
            "verdict": verdict,
            "rev": review_rev(payload),
            "comment_id": lr["comment_id"],
            "latest_review": lr,
            "pr": cached_pr,
        }
        return 0, ev, int(lr["comment_id"])
    if (verdict == "ship" or turn in ("done", "human")) and not sha_moved:
        ev = {
            "event": "terminal",
            "turn": turn,
            "verdict": verdict,
            "rev": review_rev(payload),
            "comment_id": lr["comment_id"],
            "latest_review": lr,
            "pr": cached_pr,
        }
        return 3, ev, int(lr["comment_id"])
    return None


def _eval_wait_author(
    repo: str,
    number: int,
    host: str,
    after_comment: int,
    cached_pr: dict[str, Any],
    analyzed: dict[str, Any],
    etag_pr: str | None,
) -> tuple[tuple[int, dict[str, Any], int] | None, dict[str, Any], str | None]:
    la = analyzed["latest_author"]
    lt = analyzed["latest_trigger"]
    lr = analyzed["latest_review"]
    la_cid = int(la["comment_id"]) if la and int(la["comment_id"]) > after_comment else 0
    if la_cid and lr is not None and not author_matches_review(la, lr):
        la_cid = 0
    lt_cid = int(lt["comment_id"]) if lt and int(lt["comment_id"]) > after_comment else 0
    if lt_cid and lr is not None and lt_cid <= int(lr["comment_id"]):
        lt_cid = 0
    if la_cid >= lt_cid and la_cid > 0 and la is not None:
        ap = la["payload"]
        exp_sha = str(ap.get("head_sha") or "")
        prev_sha = str(ap.get("prev_head_sha") or "")
        if exp_sha and exp_sha != prev_sha and cached_pr["head_sha"] != exp_sha:
            cached_pr, etag_pr = _sync_author_head_lag(
                repo, number, exp_sha, cached_pr, etag_pr, hostname=host
            )
        if cached_pr["state"] != "OPEN":
            ev = {"event": "pr_closed", "state": cached_pr["state"], "pr": cached_pr}
            return (3, ev, after_comment), cached_pr, etag_pr
        ev = {
            "event": "author_ready",
            "comment_id": la_cid,
            "head_sha": cached_pr["head_sha"],
            "latest_author": la,
            "pr": cached_pr,
        }
        return (0, ev, la_cid), cached_pr, etag_pr
    if lt_cid > 0 and lt is not None:
        ev = {
            "event": "trigger_ready",
            "comment_id": lt_cid,
            "head_sha": cached_pr["head_sha"],
            "latest_trigger": lt,
            "pr": cached_pr,
        }
        return (0, ev, lt_cid), cached_pr, etag_pr
    return None, cached_pr, etag_pr


def _eval_wait_push(
    after_sha: str | None,
    cached_pr: dict[str, Any],
    now: float,
    settle: float,
    pending_push_sha: str | None,
    pending_push_seen_at: float | None,
) -> tuple[dict[str, Any] | None, str | None, float | None]:
    cur_sha = cached_pr["head_sha"]
    if after_sha and cur_sha != after_sha:
        if pending_push_sha != cur_sha:
            pending_push_sha = cur_sha
            pending_push_seen_at = now
        assert pending_push_seen_at is not None
        if (now - pending_push_seen_at) >= settle:
            ev = {
                "event": "push_ready",
                "head_sha": cur_sha,
                "prev_sha": after_sha,
                "pr": cached_pr,
            }
            return ev, pending_push_sha, pending_push_seen_at
        return None, pending_push_sha, pending_push_seen_at
    return None, None, None


def cmd_wait(a: argparse.Namespace) -> int:
    host, repo, number = resolve_pr_target(a.pr, a.repo, hostname=getattr(a, "hostname", None))
    viewer = get_viewer(hostname=host)
    allow = _allow_set(a.allow_users)
    state_path = Path(a.state_file) if a.state_file else None
    ws = _load_wait_state(state_path)

    after_comment = a.after_comment if a.after_comment is not None else int(ws.get("after_comment") or 0)
    after_sha = a.after_sha if a.after_sha is not None else _str_or_none(ws.get("after_sha"))
    etag_pr: str | None = _str_or_none(ws.get("etag_pr"))
    etag_comments_url: str | None = _str_or_none(ws.get("etag_comments_url"))
    etag_comments: str | None = _str_or_none(ws.get("etag_comments"))
    raw_pe = ws.get("page_etags")
    page_etags: dict[str, str] = (
        {str(k): str(v) for k, v in raw_pe.items() if isinstance(k, str) and k.strip() and isinstance(v, str) and v.strip()}
        if isinstance(raw_pe, dict)
        else {}
    )
    if not page_etags and etag_comments_url and etag_comments:
        page_etags[etag_comments_url] = etag_comments

    cached_pr: dict[str, Any] | None = None
    cached_comments: list[dict[str, Any]] | None = None
    start = time.monotonic()
    last_change = start
    pending_push_sha: str | None = None
    pending_push_seen_at: float | None = None
    consecutive_errors = 0

    def persist_state(ac: int, asha: str | None) -> None:
        _save_wait_state(state_path, {
            "after_comment": ac,
            "after_sha": asha,
            "etag_pr": etag_pr,
            "etag_comments_url": etag_comments_url,
            "etag_comments": etag_comments,
            "page_etags": dict(page_etags),
        })

    while True:
        now = time.monotonic()
        try:
            st_pr, pr_hdrs, pr_raw = gh_api_get(f"repos/{repo}/pulls/{number}", etag=etag_pr, hostname=host)
            if st_pr != 304 and isinstance(pr_raw, dict):
                cached_pr = pr_summary(repo, pr_raw, viewer, host=host)
                etag_pr = pr_hdrs.get("etag")
                last_change = now
            elif cached_pr is None:
                _, pr_hdrs, pr_raw = gh_api_get(f"repos/{repo}/pulls/{number}", hostname=host)
                assert isinstance(pr_raw, dict)
                cached_pr = pr_summary(repo, pr_raw, viewer, host=host)
                etag_pr = pr_hdrs.get("etag")

            if after_sha is None:
                after_sha = cached_pr["head_sha"]

            if cached_pr["state"] != "OPEN":
                ev = {"event": "pr_closed", "state": cached_pr["state"], "pr": cached_pr}
                persist_state(after_comment, after_sha)
                _write_or_print(ev, a.out)
                return 3

            if a.for_event != "push":
                mod, new_curl, new_cetag, new_comments = fetch_comments(
                    repo, number, page_etags=page_etags, hostname=host
                )
                if mod:
                    cached_comments = new_comments
                    etag_comments_url = new_curl
                    etag_comments = new_cetag
                    last_change = now
                elif cached_comments is None and (etag_comments or page_etags):
                    page_etags.clear()
                    _, etag_comments_url, etag_comments, cached_comments = fetch_comments(
                        repo, number, page_etags=page_etags, hostname=host
                    )

            consecutive_errors = 0
        except GhError as e:
            if not e.transient:
                print(f"error: {e.message}", file=sys.stderr)
                return 1
            consecutive_errors += 1
            if consecutive_errors >= 3:
                print(f"error: repeated transient GitHub API errors: {e.message}", file=sys.stderr)
                return 1
            time.sleep(min(a.interval, 2 ** consecutive_errors))
            continue

        assert cached_pr is not None
        analyzed = analyze_comments(
            cached_comments or [],
            pr_author=cached_pr["author"],
            viewer=viewer,
            allow_users=allow,
            strict_users=a.strict_users,
        )

        if a.for_event == "review":
            res = _eval_wait_review(after_comment, cached_pr, analyzed)
            if res is not None:
                rc, ev, new_ac = res
                persist_state(new_ac, cached_pr["head_sha"])
                _write_or_print(ev, a.out)
                return rc

        if a.for_event in ("author", "any"):
            res, cached_pr, etag_pr = _eval_wait_author(
                repo, number, host, after_comment, cached_pr, analyzed, etag_pr
            )
            if res is not None:
                rc, ev, new_ac = res
                persist_state(new_ac, cached_pr["head_sha"])
                _write_or_print(ev, a.out)
                return rc

        if a.for_event in ("push", "any"):
            push_ev, pending_push_sha, pending_push_seen_at = _eval_wait_push(
                after_sha, cached_pr, now, a.settle, pending_push_sha, pending_push_seen_at
            )
            if push_ev is not None:
                persist_state(after_comment, cached_pr["head_sha"])
                _write_or_print(push_ev, a.out)
                return 0

        now = time.monotonic()
        elapsed = now - start
        if elapsed >= a.timeout:
            ev = {
                "event": "timeout",
                "elapsed_s": round(elapsed, 1),
                "pr": cached_pr,
            }
            persist_state(after_comment, after_sha)
            _write_or_print(ev, a.out)
            return 2

        idle = now - last_change
        interval = min(a.interval * 2, 45) if idle >= 600 else a.interval
        sleep_s = min(interval, max(0.05, a.timeout - elapsed))
        if pending_push_seen_at is not None:
            rem_settle = max(0.05, a.settle - (now - pending_push_seen_at))
            sleep_s = min(sleep_s, rem_settle)
        time.sleep(sleep_s)


def _run_git(repo_dir: str, args: list[str], *, check: bool = True) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(["git", "-C", repo_dir, *args], capture_output=True, text=True, check=False)
    if check and proc.returncode != 0:
        raise GhError(f"git {' '.join(args)} failed: {proc.stderr.strip() or proc.stdout.strip()}")
    return proc


def cmd_sync_head(a: argparse.Namespace) -> int:
    repo_dir = str(Path(a.repo_dir))
    host, repo, number = resolve_pr_target(a.pr, a.repo, hostname=getattr(a, "hostname", None), cwd=repo_dir)
    _, _, pr = gh_api_get(f"repos/{repo}/pulls/{number}", hostname=host)
    pr_info = pr_summary(repo, pr, host=host)

    base_ref = pr_info["base_ref"]
    if not base_ref or base_ref.startswith("-") or any(c.isspace() for c in base_ref):
        raise GhError(f"invalid PR base_ref: {base_ref!r}")

    if a.allow_checkout:
        st = _run_git(repo_dir, ["status", "--porcelain"])
        if st.stdout.strip():
            print("error: refusing --allow-checkout because working tree has uncommitted changes", file=sys.stderr)
            return 1

    tok = f"{os.getpid()}-{uuid.uuid4().hex[:8]}"
    head_ref_local = f"refs/local-review/tmp-{number}-head-{tok}"
    base_ref_local = f"refs/local-review/tmp-{number}-base-{tok}"
    try:
        _run_git(repo_dir, ["fetch", "--no-tags", "--", a.remote, f"+refs/pull/{number}/head:{head_ref_local}"])
        head_oid = _run_git(repo_dir, ["rev-parse", head_ref_local]).stdout.strip()

        if pr_info["head_sha"] and head_oid != pr_info["head_sha"]:
            _, _, pr2 = gh_api_get(f"repos/{repo}/pulls/{number}", hostname=host)
            pr2_info = pr_summary(repo, pr2, host=host)
            if pr2_info["head_sha"] != pr_info["head_sha"]:
                pr_info = pr2_info
                _run_git(repo_dir, ["fetch", "--no-tags", "--", a.remote, f"+refs/pull/{number}/head:{head_ref_local}"])
                head_oid = _run_git(repo_dir, ["rev-parse", head_ref_local]).stdout.strip()
            if pr_info["head_sha"] and head_oid != pr_info["head_sha"]:
                raise GhError(
                    f"remote '{a.remote}' fetched PR #{number} head {head_oid[:10]} != expected API head {pr_info['head_sha'][:10]} "
                    "(wrong remote in fork checkout? pass --remote)"
                )

        _run_git(repo_dir, ["fetch", "--no-tags", "--", a.remote, f"+refs/heads/{base_ref}:{base_ref_local}"])
        base_tip = _run_git(repo_dir, ["rev-parse", base_ref_local]).stdout.strip()

        mb_proc = _run_git(repo_dir, ["merge-base", base_tip, head_oid], check=False)
        if mb_proc.returncode == 0 and mb_proc.stdout.strip():
            merge_base = mb_proc.stdout.strip()
        else:
            print("warning: git merge-base failed (shallow history?); falling back to PR base_sha", file=sys.stderr)
            merge_base = pr_info["base_sha"]

        if a.allow_checkout:
            _run_git(repo_dir, ["checkout", "--detach", head_oid])
    finally:
        _run_git(repo_dir, ["update-ref", "-d", head_ref_local], check=False)
        _run_git(repo_dir, ["update-ref", "-d", base_ref_local], check=False)

    _write_or_print({
        "host": host,
        "repo": repo,
        "number": number,
        "head_sha": head_oid,
        "pr_head_sha": pr_info["head_sha"],
        "base_ref": base_ref,
        "base_sha": pr_info["base_sha"],
        "merge_base": merge_base,
        "checked_out": bool(a.allow_checkout),
    }, None)
    return 0


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="gh_bridge.py", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)

    def add_pr_args(p: argparse.ArgumentParser) -> None:
        p.add_argument("--pr", help="PR number, URL, or owner/repo#num (default: current branch PR)")
        p.add_argument("--repo", help="GitHub repository OWNER/REPO")
        p.add_argument("--hostname", help="GitHub hostname (default: github.com or PR URL host)")

    def add_trust_args(p: argparse.ArgumentParser) -> None:
        p.add_argument("--allow-users", help="Comma-separated additional trusted GitHub logins")
        p.add_argument("--strict-users", action="store_true", help="Trust ONLY logins listed in --allow-users")

    p = sub.add_parser("resolve-pr")
    add_pr_args(p)

    p = sub.add_parser("fetch-state")
    add_pr_args(p)
    add_trust_args(p)
    p.add_argument("--out", help="Write fetched JSON state to path")

    p = sub.add_parser("post-review")
    add_pr_args(p)
    p.add_argument("--report", required=True)
    p.add_argument("--state-json", required=True)

    p = sub.add_parser("post-author")
    add_pr_args(p)
    p.add_argument("--responses-json", required=True)
    p.add_argument("--in-reply-to-rev", type=int, required=True)
    p.add_argument("--in-reply-to-comment", type=int, required=True)
    p.add_argument("--head", required=True)
    p.add_argument("--prev-head", default="")
    p.add_argument("--summary", default="")
    p.add_argument("--model", default="", help="Concrete model ID used by the author session (e.g. claude-opus-4-6, gpt-6.2-sol)")
    p.add_argument("--roles", default="", help="Optional JSON array of spawned worker role telemetry objects")

    p = sub.add_parser("wait")
    add_pr_args(p)
    add_trust_args(p)
    p.add_argument("--for", dest="for_event", choices=["review", "author", "push", "any"], required=True)
    p.add_argument("--after-comment", type=int)
    p.add_argument("--after-sha")
    p.add_argument("--interval", type=float, default=15.0)
    p.add_argument("--timeout", type=float, default=3300.0)
    p.add_argument("--settle", type=float, default=20.0)
    p.add_argument("--state-file")
    p.add_argument("--out")

    p = sub.add_parser("sync-head")
    add_pr_args(p)
    p.add_argument("--remote", default="origin")
    p.add_argument("--repo-dir", default=".")
    p.add_argument("--allow-checkout", action="store_true")

    return ap


def main(argv: list[str] | None = None) -> int:
    ap = build_parser()
    a = ap.parse_args(argv)
    fn = globals()[f"cmd_{a.cmd.replace('-', '_')}"]
    try:
        return int(fn(a) or 0)
    except GhError as e:
        print(f"error: {e.message}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
