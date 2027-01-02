#!/usr/bin/env python3
"""Deterministic bookkeeping for local-review (stdlib only, Python 3.11+).

Keeps judgment in the model and mechanics here, so the planner reads short
summaries instead of every worker's output.

Worker files the planner has workers write into WORKDIR (round N):
    rN-find-<angle>[-<shard>].json     finders: list of findings (optional "guide" field)
    rN-refute-<judge>[-<k>].json       refuters: list of {id, stance, note, evidence, severity_adjust, conflicts_with, guide?}
    rN-owner-<angle>.json              owners: list of {id, decision, reason, amended, guide?}

Commands (each prints a short summary for the planner):
    init         WORKDIR --base SHA --target TEXT --panel a,b,c [--min-severity medium] [--head SHA] [--model MODEL]
    record-run   WORKDIR (--role ROLE [...] | --batch JSON) [--round N] [--rev R]   (log spawned roles/models/costs)
    ingest       WORKDIR --round N --phase find|refute|owner
    route        WORKDIR --round N [--max-judges 2] [--batch 10]   -> rN-packet-refute-<judge>[-deep][-k].json
    triage       WORKDIR --round N                                 -> rN-packet-owner-*.json, tradeoffs
    resolve      WORKDIR ID --status confirmed|rejected|disputed --note TEXT   (planner arbitration)
    merge        WORKDIR DUP_ID --into KEEP_ID                     (duplicate the script missed)
    panel        WORKDIR --set a,b,c                               (change panel for next round)
    guide        WORKDIR list|add|edit|drop|mark-applied ...       (manage style/best-practice proposals)
    rev-start    WORKDIR --head SHA [--base SHA] [--delta-files ...] [--delta-patch PATH] [--author-json PATH] [--model MODEL]
    verify-ingest WORKDIR --rev R
    export-state WORKDIR [--out PATH] [--cycle N] [--max-cycles 10]
    import-state WORKDIR --state-json PATH
    status       WORKDIR [--round N]     counts, open items, convergence signal
    summary      WORKDIR                 one line per finding (brief for later rounds)
    report       WORKDIR [--out PATH]    draft report.md from the ledger
"""

from __future__ import annotations

import argparse
import contextlib
import json
import math
import os
import re
import sys
import tempfile
from pathlib import Path

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX fallback
    fcntl = None  # type: ignore[assignment]

SEVERITIES = ["nit", "low", "medium", "high", "critical"]
SEV = {s: i for i, s in enumerate(SEVERITIES)}

# Angles most likely to disagree with a finding from the key angle.
OPPOSING: dict[str, list[str]] = {
    "concurrency": ["correctness-reliability", "bug-hunter", "performance"],
    "correctness-reliability": ["bug-hunter", "tests", "api-compat"],
    "bug-hunter": ["correctness-reliability", "tests", "concurrency"],
    "security": ["correctness-reliability", "api-compat", "maintainability"],
    "performance": ["maintainability", "quality", "correctness-reliability", "concurrency"],
    "api-compat": ["maintainability", "correctness-reliability", "tests"],
    "tests": ["correctness-reliability", "maintainability", "bug-hunter"],
    "maintainability": ["style", "performance", "correctness-reliability"],
    "style": ["maintainability", "correctness-reliability"],
    "quality": ["correctness-reliability", "performance", "api-compat"],
}
GENERALISTS = ["correctness-reliability", "bug-hunter"]
LINE_WINDOW = 3
VALID_VERDICTS = {
    "fixed",
    "still_fixed",
    "partially_fixed",
    "still_open",
    "regressed",
    "withdrawn",
    "disputed",
    "still_rejected",
}
PATH_TOKEN_RE = re.compile(
    r"(?<![A-Za-z0-9_./-])(\.?[A-Za-z0-9_./-]+\.[A-Za-z][A-Za-z0-9]{0,9})(?::\d+(?:-\d+)?)?(?![A-Za-z0-9_./-])"
)
GUIDE_ACTIONS = ("propose", "corroborate", "clarify", "dispute", "supersede")
GUIDE_SCOPES = ("repo", "shared")
CTX_FACT_RE = re.compile(r"\bF-\d{3,}\b")


# --------------------------------------------------------------------------- #
@contextlib.contextmanager
def _ledger_lock(wd: Path):
    wd.mkdir(parents=True, exist_ok=True)
    lock_path = wd / ".ledger.lock"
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


def load(wd: Path) -> dict:
    return json.loads((wd / "ledger.json").read_text(encoding="utf-8"))


def save(wd: Path, led: dict) -> None:
    _atomic_write_text(wd / "ledger.json", json.dumps(led, indent=2) + "\n")


def read_json_list(p: Path) -> list[dict]:
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except json.JSONDecodeError as e:
        print(f"warning: {p.name} is not valid JSON ({e}); skipped", file=sys.stderr)
        return []
    if isinstance(data, dict):
        data = data.get("findings") or data.get("items") or [data]
    return [d for d in data if isinstance(d, dict)]


def sev(x: str | None) -> str:
    x = (x or "medium").lower()
    return x if x in SEV else "medium"


def words(s: str) -> set[str]:
    return {w for w in re.findall(r"[a-z0-9_]+", s.lower()) if len(w) > 2}


def norm_rel_path(raw: str) -> str:
    p = raw.strip().strip('"').strip("'")
    while p.startswith("./"):
        p = p[2:]
    return p


def _strip_diff_prefix(raw: str) -> str:
    p = raw.strip().strip('"').strip("'")
    if p.startswith(("a/", "b/")):
        p = p[2:]
    return norm_rel_path(p)


def parse_patch_files(patch_text: str) -> list[str]:
    """Extract normalized repo-relative paths from unified diff headers."""
    files: set[str] = set()
    for raw_line in patch_text.splitlines():
        if raw_line.startswith(("+++ ", "--- ")):
            target = raw_line[4:].split("\t", 1)[0].strip()
            if target and target != "/dev/null":
                files.add(_strip_diff_prefix(target))
        elif raw_line.startswith("diff --git "):
            parts = raw_line[len("diff --git "):].split()
            if len(parts) >= 2:
                for p in (parts[0], parts[1]):
                    if p and p != "/dev/null":
                        files.add(_strip_diff_prefix(p))
    return sorted(f for f in files if f)


def extract_cited_files(f: dict) -> set[str]:
    """Collect the finding's own file and any file paths cited in evidence/refutations."""
    out: set[str] = set()
    if f.get("file"):
        out.add(norm_rel_path(str(f["file"])))
    for rf in f.get("ref_files") or []:
        if rf:
            out.add(norm_rel_path(str(rf)))
    texts = [evidence_text(f.get("evidence")), str(f.get("resolution", ""))]
    for x in f.get("xref") or []:
        texts.append(evidence_text(x.get("evidence")))
        texts.append(str(x.get("note", "")))
    if isinstance(f.get("owner"), dict):
        texts.append(str(f["owner"].get("reason", "")))
    if isinstance(f.get("verification"), dict):
        texts.append(str(f["verification"].get("evidence", "")))
        texts.append(str(f["verification"].get("note", "")))
    for text in texts:
        for m in PATH_TOKEN_RE.finditer(text):
            tok = norm_rel_path(m.group(1))
            if not tok or tok in (".", "..") or tok.startswith("..") or tok.endswith("."):
                continue
            if tok.startswith(("/", "~")):
                continue
            if tok.startswith(".") and "/" not in tok and "." not in tok[1:]:
                continue
            out.add(tok)
    return out


def files_intersect(cited_files: set[str], delta_files: set[str]) -> bool:
    if not cited_files or not delta_files:
        return False
    for c in cited_files:
        cn = norm_rel_path(c)
        if cn in delta_files:
            return True
        if "/" not in cn and any(d == cn or d.endswith("/" + cn) for d in delta_files):
            return True
    return False


def rejection_reason(f: dict) -> str:
    if f.get("owner") and f["owner"].get("decision") == "retract":
        return f"retracted by owner: {f['owner'].get('reason', '')}"
    ref = "; ".join(f"refuted by {x['by']}: {x['note']}" for x in f.get("xref", []) if x["stance"] == "refute")
    return ref or f.get("resolution", "")


def stale_rejection_reason(f: dict) -> str:
    parts = [rejection_reason(f)]
    evs = [str(x.get("evidence", "")).strip() for x in f.get("xref", []) if x.get("stance") == "refute" and x.get("evidence")]
    if evs:
        parts.append("evidence: " + ", ".join(evs))
    res = (f.get("resolution") or "").strip()
    if res and res not in parts[0]:
        parts.append(res)
    return "; ".join(p for p in parts if p)


def same_issue(a: dict, b: dict, a_angle: str, b_angles: list[str]) -> bool:
    """Same file and (nearly) same line from a *different* angle is almost always the
    same issue; one finder reporting two items at one spot means two issues."""
    if a["file"] != b["file"]:
        return False
    dist = abs(int(a.get("line") or 0) - int(b.get("line") or 0))
    if dist > LINE_WINDOW:
        return False
    if dist <= 1 and a_angle not in b_angles:
        return True
    wa, wb = words(a["title"] + " " + a.get("scenario", "")), words(b["title"] + " " + b.get("scenario", ""))
    return bool(wa and wb) and len(wa & wb) / len(wa | wb) >= 0.3


def by_id(led: dict) -> dict[str, dict]:
    return {f["id"]: f for f in led["findings"]}


def line(f: dict) -> str:
    return f"{f['id']} [{f['status']}/{f['severity']}] {f['file']}:{f.get('line', '?')} {f['title']} ({', '.join(f['angles'])})"


def evidence_text(ev) -> str:
    if ev is None:
        return ""
    if isinstance(ev, str):
        return ev.strip()
    if isinstance(ev, list):
        return "; ".join(t for x in ev if (t := evidence_text(x)))
    return str(ev).strip()


def normalize_guide_signals(raw_guide) -> list[dict]:
    if not raw_guide:
        return []
    items = raw_guide if isinstance(raw_guide, list) else [raw_guide]
    out: list[dict] = []
    for g in items:
        if not isinstance(g, dict):
            continue
        action = str(g.get("action") or "").strip().lower()
        if action not in GUIDE_ACTIONS:
            continue
        scope = str(g.get("scope") or "repo").strip().lower()
        if scope not in GUIDE_SCOPES:
            scope = "repo"
        target = str(g.get("target") or "").strip()
        if action == "propose" and not target:
            target = "style"
        elif action != "propose" and not target:
            continue
        title = str(g.get("title") or "").strip()
        rule = str(g.get("rule") or g.get("message") or g.get("replacement") or "").strip()
        if action != "corroborate" and not rule:
            continue
        why = str(g.get("why") or "").strip()
        out.append({"action": action, "scope": scope, "target": target,
                    "title": title, "rule": rule, "why": why})
    return out


def _append_unique_signals(dest: list[dict], sigs: list[dict]) -> None:
    for s in sigs:
        if s not in dest:
            dest.append(s)


def _sig_dedup_key(s: dict) -> tuple[str, str, str, str]:
    if s["action"] == "corroborate":
        return ("corroborate", s["scope"], s["target"].lower(), "")
    norm_text = " ".join((s.get("title", "") + " " + s.get("rule", "")).lower().split())
    return (s["action"], s["scope"], s["target"].lower(), norm_text)


def _signal_survives(f: dict, sig: dict) -> bool:
    st = f["status"]
    if st == "merged":
        return False
    src = sig.get("source")
    act = sig.get("action")
    owner_dec = (f.get("owner") or {}).get("decision")
    if src == "find":
        return st in ("confirmed", "fixed")
    if src == "refute":
        if act in ("clarify", "dispute", "supersede"):
            if owner_dec == "uphold":
                return False
            if sig.get("stance") == "refute":
                return st == "rejected" or (owner_dec == "amend" and st in ("confirmed", "fixed"))
            if sig.get("stance") == "conflict":
                return st in ("confirmed", "fixed", "disputed")
            return False
        if act in ("propose", "corroborate"):
            return sig.get("stance") == "endorse" and st in ("confirmed", "fixed")
        return False
    if src == "owner":
        sig_dec = sig.get("decision") or owner_dec
        if act in ("clarify", "dispute", "supersede"):
            return (sig_dec == "retract" and st == "rejected") or (
                sig_dec in ("amend", "uphold") and st in ("confirmed", "fixed")
            )
        if act in ("propose", "corroborate"):
            return st in ("confirmed", "fixed")
        return False
    return False


def _fid_sort_key(fid: str) -> tuple[int, str]:
    m = re.fullmatch(r"F(\d+)", fid)
    return (int(m.group(1)), fid) if m else (10**9, fid)


def _finding_loc(f: dict) -> str:
    return f"{f['file']}:{f['line']}" if f.get("line") is not None else f["file"]


def sync_guide_proposals(led: dict) -> None:
    led.setdefault("next_guide_id", 1)
    proposals = led.setdefault("guide_proposals", [])
    groups: dict[str, dict] = {}
    finding_survivors: list[tuple[dict, list[dict]]] = []
    global_explicit_targets: set[str] = set()

    for f in led.get("findings", []):
        if f.get("status") == "merged":
            continue
        surviving: list[dict] = []
        for sig in f.get("guide_signals", []):
            if _signal_survives(f, sig):
                surviving.append(sig)
                if sig.get("target"):
                    global_explicit_targets.add(sig["target"].upper())
        finding_survivors.append((f, surviving))

    for f, surviving in finding_survivors:
        # Auto-corroborate existing agent-context [F-NNN] citations on confirmed/fixed findings,
        # unless any surviving explicit signal across findings already targets that F-NNN.
        if f.get("status") in ("confirmed", "fixed"):
            seen_fids: list[str] = []
            for fid in CTX_FACT_RE.findall(evidence_text(f.get("evidence"))):
                fid_up = fid.upper()
                if fid_up not in seen_fids:
                    seen_fids.append(fid_up)
            for fid_up in seen_fids:
                if fid_up in global_explicit_targets:
                    continue
                surviving.append({
                    "action": "corroborate",
                    "scope": "repo",
                    "target": fid_up,
                    "title": "",
                    "rule": f"Confirmed existing fact {fid_up} ({_finding_loc(f)})",
                    "why": "",
                    "source": "citation",
                    "by": ",".join(f.get("angles") or ["review"]),
                })

        for sig in surviving:
            okey = json.dumps(list(_sig_dedup_key(sig)), separators=(",", ":"))
            grp = groups.setdefault(okey, {"rep": sig, "findings": [], "sources": set(), "has_explicit": False})
            if sig.get("source") != "citation" and not grp["has_explicit"]:
                grp["rep"] = sig
                grp["has_explicit"] = True
            if f not in grp["findings"]:
                grp["findings"].append(f)
            grp["sources"].add(f"{sig.get('source', 'review')}:{sig.get('by', '')}".rstrip(":"))

    by_origin = {p.get("origin_key"): p for p in proposals if p.get("origin_key")}
    active_origins = set(groups.keys())

    for okey, grp in groups.items():
        rep = grp["rep"]
        fids = sorted({f["id"] for f in grp["findings"]}, key=_fid_sort_key)
        srcs = sorted(grp["sources"])
        ev = "; ".join(dict.fromkeys(_finding_loc(f) for f in grp["findings"]))
        if okey in by_origin:
            p = by_origin[okey]
            p["finding_ids"] = fids
            p["sources"] = srcs
            if p.get("manual_drop") or p.get("status") == "applied":
                continue
            if not p.get("manual_edit"):
                p["title"] = rep.get("title", "")
                p["rule"] = rep.get("rule", "")
                p["why"] = rep.get("why", "")
                p["evidence"] = ev
            if p.get("status") == "dropped":
                p["status"] = "proposed"
                p["drop_reason"] = ""
        else:
            gid = f"G{led['next_guide_id']}"
            led["next_guide_id"] += 1
            proposals.append({
                "id": gid,
                "status": "proposed",
                "action": rep["action"],
                "scope": rep["scope"],
                "target": rep["target"],
                "title": rep.get("title", ""),
                "rule": rep.get("rule", ""),
                "why": rep.get("why", ""),
                "evidence": ev,
                "finding_ids": fids,
                "sources": srcs,
                "tradeoff": "",
                "origin_key": okey,
                "manual": False,
                "manual_edit": False,
                "manual_drop": False,
                "drop_reason": "",
                "applied_note": "",
            })

    for p in proposals:
        if not p.get("manual") and p.get("status") == "proposed" and p.get("origin_key") not in active_origins:
            p["status"] = "dropped"
            p["drop_reason"] = "source finding(s) no longer qualify"


def guide_line(g: dict) -> str:
    refs = f" (from {', '.join(g['finding_ids'])})" if g.get("finding_ids") else ""
    summary = g.get("title") or g.get("rule") or g.get("target")
    if len(summary) > 80:
        summary = summary[:77] + "..."
    return f"{g['id']} [{g['status']}|{g['scope']}|{g['action']}] target={g['target']}{refs}: {summary}"


_MODEL_RE = re.compile(r"^[A-Za-z0-9._:/@-]{1,128}$")
_MODEL_AT_DATE_RE = re.compile(r"^[^@]+@\d{8}$")
_ROLE_TOKEN_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,47}$")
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
MAX_TELEMETRY_ROLES = 32
MAX_TELEMETRY_MODELS = 16


def _is_placeholder_model(raw: object) -> bool:
    if not isinstance(raw, str):
        return False
    return raw.strip().lower() in _PLACEHOLDER_MODELS


def _sanitize_model(raw: object) -> str | None:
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
        or not _MODEL_RE.match(s)
    ):
        return None
    return s


def _detect_env_model() -> str | None:
    for var in _MODEL_ENV_VARS:
        val = _sanitize_model(os.environ.get(var))
        if val:
            return val
    return None


def _planner_model_for_rev(led: dict, rev: int) -> str | None:
    for item in led.get("invocations") or []:
        if not isinstance(item, dict):
            continue
        if int(item.get("rev", rev) or rev) != rev:
            continue
        if _sanitize_role_token(item.get("role")) == "planner":
            m = _sanitize_model(item.get("model"))
            if m:
                return m
    return None


def _sanitize_role_token(raw: object) -> str | None:
    if not isinstance(raw, str):
        return None
    raw_s = raw.strip()
    if not raw_s or any(raw_s.startswith(p) for p in _SECRET_PREFIXES):
        return None
    s = raw_s.lower()
    if not _ROLE_TOKEN_RE.match(s):
        return None
    return s


def _sanitize_usd(raw: object) -> float | None:
    if raw is None or isinstance(raw, bool):
        return None
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(val) or val < 0.0 or val > 10000.0:
        return None
    return round(val, 6)


def _sanitize_nonneg_int(raw: object) -> int | None:
    if raw is None or isinstance(raw, bool):
        return None
    try:
        val = int(raw)
    except (TypeError, ValueError):
        return None
    if val < 0:
        return None
    return val


def _normalize_invocation(item: dict, *, default_rev: int, default_round: int | None = None) -> dict | None:
    if not isinstance(item, dict):
        return None
    role = _sanitize_role_token(item.get("role"))
    if not role:
        return None
    rev_val = _sanitize_nonneg_int(item.get("rev"))
    rev = rev_val if (rev_val is not None and rev_val >= 1) else default_rev
    out: dict = {"rev": rev, "role": role}
    rnd_val = _sanitize_nonneg_int(item.get("round"))
    if rnd_val is None and default_round is not None and default_round >= 1:
        rnd_val = default_round
    if rnd_val is not None and rnd_val >= 1:
        out["round"] = rnd_val
    angle = _sanitize_role_token(item.get("angle"))
    if angle:
        out["angle"] = angle
    tier = _sanitize_role_token(item.get("tier"))
    if tier:
        out["tier"] = tier
    model = _sanitize_model(item.get("model"))
    if model:
        out["model"] = model
    effort = _sanitize_role_token(item.get("effort"))
    if effort:
        out["effort"] = effort
    cnt = _sanitize_nonneg_int(item.get("count"))
    if cnt is not None and cnt > 1:
        out["count"] = cnt
    usd = _sanitize_usd(item.get("usd"))
    if usd is None:
        usd = _sanitize_usd(item.get("cost_usd"))
    if usd is not None:
        out["usd"] = usd
    inp = _sanitize_nonneg_int(item.get("input_tokens"))
    if inp is not None:
        out["input_tokens"] = inp
    out_tok = _sanitize_nonneg_int(item.get("output_tokens"))
    if out_tok is not None:
        out["output_tokens"] = out_tok
    cac = _sanitize_nonneg_int(item.get("cached_input_tokens"))
    if cac is None:
        cac = _sanitize_nonneg_int(item.get("cached_tokens"))
    if cac is not None:
        out["cached_input_tokens"] = cac
    return out


def _append_invocation(led: dict, item: dict, *, default_rev: int | None = None, default_round: int | None = None) -> dict | None:
    rev = default_rev if default_rev is not None else int(led.get("revision", 1) or 1)
    norm = _normalize_invocation(item, default_rev=rev, default_round=default_round)
    if norm is None:
        return None
    led.setdefault("invocations", []).append(norm)
    return norm


def _build_rev_telemetry(led: dict, rev: int) -> dict | None:
    raw = led.get("invocations")
    if not isinstance(raw, list) or not raw:
        return None
    scoped = [r for r in raw if isinstance(r, dict) and int(r.get("rev", rev) or rev) == rev]
    if not scoped:
        return None

    # Aggregate identical (role, angle, tier, model, effort) rows while preserving first-seen order.
    agg_order: list[tuple] = []
    agg: dict[tuple, dict] = {}
    models: list[str] = []
    seen_models: set[str] = set()
    planner_model: str | None = None

    for item in scoped:
        norm = _normalize_invocation(item, default_rev=rev)
        if norm is None:
            continue
        m = norm.get("model")
        if m:
            if norm["role"] == "planner" and planner_model is None:
                planner_model = m
            if m not in seen_models and len(models) < MAX_TELEMETRY_MODELS:
                seen_models.add(m)
                models.append(m)
        key = (
            norm["role"],
            norm.get("angle") or "",
            norm.get("tier") or "",
            m or "",
            norm.get("effort") or "",
            "usd" in norm,
            "input_tokens" in norm,
            "output_tokens" in norm,
            "cached_input_tokens" in norm,
        )
        if key not in agg:
            if len(agg_order) >= MAX_TELEMETRY_ROLES:
                continue
            row: dict = {"role": norm["role"]}
            for k in ("angle", "tier", "model", "effort"):
                if k in norm:
                    row[k] = norm[k]
            row["count"] = norm.get("count", 1)
            for k in ("usd", "input_tokens", "output_tokens", "cached_input_tokens"):
                if k in norm:
                    row[k] = norm[k]
            agg[key] = row
            agg_order.append(key)
        else:
            row = agg[key]
            row["count"] = row.get("count", 1) + norm.get("count", 1)
            if "usd" in norm:
                row["usd"] = round(float(row.get("usd", 0.0)) + float(norm["usd"]), 6)
            for k in ("input_tokens", "output_tokens", "cached_input_tokens"):
                if k in norm:
                    row[k] = int(row.get(k, 0)) + int(norm[k])

    roles_out: list[dict] = []
    for key in agg_order:
        row = dict(agg[key])
        if row.get("count", 1) <= 1:
            row.pop("count", None)
        roles_out.append(row)

    if not roles_out and not models:
        return None
    out: dict = {}
    if planner_model:
        out["planner_model"] = planner_model
    if models:
        out["models"] = models
    if roles_out:
        out["roles"] = roles_out
    return out


def _format_telemetry_line(telemetry: dict | None) -> str | None:
    if not isinstance(telemetry, dict):
        return None
    parts: list[str] = []
    models = telemetry.get("models") or []
    if models:
        parts.append("models: " + ", ".join(models))
    roles = telemetry.get("roles") or []
    if roles:
        role_bits: list[str] = []
        for r in roles:
            label = f"{r['role']}:{r['angle']}" if r.get("angle") else r["role"]
            cnt = r.get("count", 1)
            if cnt and cnt > 1:
                label += f" x{cnt}"
            extras: list[str] = []
            if r.get("model"):
                extras.append(r["model"])
            if r.get("usd") is not None:
                extras.append(f"${r['usd']:.4f}" if r["usd"] < 0.01 else f"${r['usd']:.2f}")
            if extras:
                label += f" ({', '.join(extras)})"
            role_bits.append(label)
        parts.append("roles: " + ", ".join(role_bits))
    return " · ".join(parts) if parts else None


# --------------------------------------------------------------------------- #
def cmd_init(a) -> None:
    wd = Path(a.workdir)
    with _ledger_lock(wd):
        head = a.head or ""
        led = {"base": a.base, "head": head, "target": a.target, "min_severity": sev(a.min_severity),
               "panel": [p.strip() for p in a.panel.split(",") if p.strip()],
               "revision": 1,
               "revisions": [{"rev": 1, "base": a.base, "head": head, "prev_head": "", "delta_files": []}],
               "next_id": 1, "next_guide_id": 1, "findings": [], "guide_proposals": [], "rounds": [],
               "invocations": []}
        raw_planner_model = getattr(a, "model", None)
        raw_stripped = raw_planner_model.strip() if isinstance(raw_planner_model, str) else ""
        is_placeholder = bool(raw_stripped and _is_placeholder_model(raw_stripped))
        planner_model = _sanitize_model(raw_stripped) if raw_stripped else None
        if raw_stripped and planner_model is None:
            if is_placeholder:
                print(
                    f"init: ignored placeholder --model {raw_stripped!r}; pass the actual concrete model ID (e.g. claude-opus-5-6, gpt-6.2-sol, gemini-4-neon)",
                    file=sys.stderr,
                )
            else:
                led["revisions"][0]["model_rejected"] = True
                print(
                    f"init: warning: ignored invalid --model {raw_stripped!r}; not falling back to environment model",
                    file=sys.stderr,
                )
        if planner_model is None and (not raw_stripped or is_placeholder):
            planner_model = _detect_env_model()
        if planner_model:
            _append_invocation(led, {"role": "planner", "model": planner_model}, default_rev=1)
        elif raw_planner_model:
            _append_invocation(led, {"role": "planner"}, default_rev=1)
        save(wd, led)
    print(f"ledger initialised in {wd}; panel: {', '.join(led['panel'])}")


def cmd_record_run(a: argparse.Namespace) -> None:
    wd = Path(a.workdir)
    led = load(wd)
    rev = a.rev if a.rev is not None else int(led.get("revision", 1) or 1)
    default_round = a.round
    items: list[dict] = []
    if a.batch:
        try:
            raw_batch = json.loads(a.batch)
        except json.JSONDecodeError as e:
            sys.exit(f"record-run: invalid --batch JSON: {e}")
        if not isinstance(raw_batch, list):
            sys.exit("record-run: --batch must be a JSON array of role objects")
        items.extend(raw_batch)
    if a.role:
        items.append({
            "role": a.role,
            "angle": a.angle,
            "tier": a.tier,
            "model": a.model,
            "effort": a.effort,
            "round": a.round,
            "rev": rev,
            "usd": a.usd,
            "input_tokens": a.input_tokens,
            "output_tokens": a.output_tokens,
            "cached_input_tokens": a.cached_tokens,
        })
    if not items:
        sys.exit("record-run: pass --role <role> or --batch '[...]'")

    added = 0
    current_rev = int(led.get("revision", 1) or 1)
    rejected_revs = {
        int(r.get("rev", 0) or 0)
        for r in (led.get("revisions") or [])
        if isinstance(r, dict) and r.get("model_rejected")
    }
    warned_placeholders: set[str] = set()
    for item in items:
        if isinstance(item, dict):
            raw_m = item.get("model")
            if isinstance(raw_m, str):
                low = raw_m.strip().lower()
                item_rev_val = _sanitize_nonneg_int(item.get("rev"))
                item_rev = item_rev_val if (item_rev_val is not None and item_rev_val >= 1) else rev
                item_planner_model = _planner_model_for_rev(led, item_rev)
                if item_planner_model is None and item_rev == current_rev and item_rev not in rejected_revs:
                    item_planner_model = _detect_env_model()
                if low in _INHERIT_MODEL_TOKENS and item_planner_model:
                    item = dict(item, model=item_planner_model)
                elif low in _PLACEHOLDER_MODELS and low not in warned_placeholders:
                    warned_placeholders.add(low)
                    print(
                        f"record-run: ignored placeholder model {raw_m.strip()!r}; pass the actual concrete model ID (e.g. claude-opus-4-6, claude-sonnet-4-6, gpt-6.2-sol, gemini-4-neon) or exact spawn model alias",
                        file=sys.stderr,
                    )
                elif (
                    _sanitize_role_token(item.get("role")) == "planner"
                    and raw_m.strip()
                    and not _is_placeholder_model(raw_m.strip())
                    and _sanitize_model(raw_m.strip()) is None
                ):
                    rejected_revs.add(item_rev)
                    for rev_entry in (led.get("revisions") or []):
                        if isinstance(rev_entry, dict) and int(rev_entry.get("rev", 0) or 0) == item_rev:
                            rev_entry["model_rejected"] = True
                    print(
                        f"record-run: warning: ignored invalid planner --model {raw_m.strip()!r}; not falling back to environment model",
                        file=sys.stderr,
                    )
        if _append_invocation(led, item, default_rev=rev, default_round=default_round) is not None:
            added += 1
    if added == 0:
        sys.exit("record-run: no valid invocations recorded (check role/model values)")
    save(wd, led)
    print(f"recorded {added} invocation(s) for rev {rev}")


def ingest_find(wd: Path, led: dict, rnd: int) -> None:
    new, merged = 0, 0
    rev = led.get("revision", 1)
    led.setdefault("coverage", {})
    rounds = led.setdefault("rounds", [])
    if not any(r["n"] == rnd for r in rounds):
        rounds.append({"n": rnd, "panel": list(led["panel"]), "finders": []})
    entry = next(r for r in rounds if r["n"] == rnd)
    for p in sorted(wd.glob(f"r{rnd}-find-*.json")):
        finder = p.stem.split("-find-", 1)[1]
        if finder not in entry["finders"]:
            entry["finders"].append(finder)
        try:
            doc = json.loads(p.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            doc = None
        if isinstance(doc, dict) and doc.get("checked"):
            led["coverage"][f"r{rnd}-{finder}"] = doc["checked"]
        if isinstance(doc, dict) and doc.get("more"):
            led["coverage"][f"r{rnd}-{finder} not listed"] = doc["more"]
        for raw in read_json_list(p):
            if not raw.get("file") or not raw.get("title"):
                continue
            angle = raw.get("angle") or p.stem.split("-find-", 1)[1]
            sigs = [s | {"source": "find", "by": angle, "round": rnd}
                    for s in normalize_guide_signals(raw.get("guide"))]
            f = {"title": raw["title"].strip(), "file": raw["file"], "line": raw.get("line"),
                 "severity": sev(raw.get("severity")), "scenario": raw.get("scenario", ""),
                 "evidence": evidence_text(raw.get("evidence")), "suggested_fix": raw.get("suggested_fix", "")}
            dup = next((g for g in led["findings"] if g["round_found"] == rnd and g["status"] != "merged"
                        and same_issue(f, g, angle, g["angles"])), None)
            if dup:
                if angle not in dup["angles"]:
                    dup["angles"].append(angle)
                if SEV[f["severity"]] > SEV[dup["severity"]]:
                    dup["severity"] = f["severity"]
                ev = evidence_text(f.get("evidence"))
                if ev:
                    cur = evidence_text(dup.get("evidence"))
                    dup["evidence"] = ev if not cur else (cur if ev in cur else f"{cur}; {ev}")
                _append_unique_signals(dup.setdefault("guide_signals", []), sigs)
                merged += 1
                continue
            f.update(id=f"F{led['next_id']}", round_found=rnd, rev_found=rev, angles=[angle], status="pending",
                     xref=[], owner=None, resolution="", judges=[], verification=None, author_response=None,
                     guide_signals=sigs)
            led["next_id"] += 1
            led["findings"].append(f)
            new += 1
    sync_guide_proposals(led)
    print(f"round {rnd}: {new} new findings, {merged} duplicates merged")


def ingest_refute(wd: Path, led: dict, rnd: int) -> None:
    idx, n = by_id(led), 0
    for p in sorted(wd.glob(f"r{rnd}-refute-*.json")):
        judge = re.sub(r"(-deep)?(-\d+)?$", "", p.stem.split("-refute-", 1)[1])
        for v in read_json_list(p):
            f = idx.get(str(v.get("id")))
            if not f:
                continue
            stance = (v.get("stance") or "abstain").lower()
            ev = evidence_text(v.get("evidence"))
            if stance in ("refute", "endorse", "conflict") and not ev:
                stance = "abstain"  # a stance without a citation does not count
            f["xref"].append({"by": judge, "stance": stance, "note": v.get("note", ""),
                              "evidence": ev, "severity_adjust": v.get("severity_adjust"),
                              "conflicts_with": v.get("conflicts_with")})
            if stance != "abstain" and v.get("guide"):
                sigs = [s | {"source": "refute", "by": judge, "stance": stance, "round": rnd}
                        for s in normalize_guide_signals(v.get("guide"))]
                _append_unique_signals(f.setdefault("guide_signals", []), sigs)
            n += 1
    print(f"round {rnd}: {n} judgments recorded")


def ingest_owner(wd: Path, led: dict, rnd: int) -> None:
    idx, counts = by_id(led), {}
    for p in sorted(wd.glob(f"r{rnd}-owner-*.json")):
        owner_angle = p.stem.split("-owner-", 1)[1]
        for v in read_json_list(p):
            f = idx.get(str(v.get("id")))
            if not f:
                continue
            d = (v.get("decision") or "unsure").lower()
            f["owner"] = {"decision": d, "reason": v.get("reason", "")}
            if d == "amend" and isinstance(v.get("amended"), dict):
                for k in ("title", "severity", "scenario", "suggested_fix", "line"):
                    if k in v["amended"]:
                        f[k] = sev(v["amended"][k]) if k == "severity" else v["amended"][k]
            if v.get("guide"):
                sigs = [s | {"source": "owner", "by": owner_angle, "decision": d, "round": rnd}
                        for s in normalize_guide_signals(v.get("guide"))]
                _append_unique_signals(f.setdefault("guide_signals", []), sigs)
            f["status"] = {"retract": "rejected", "uphold": "confirmed", "amend": "confirmed"}.get(d, "disputed")
            counts[f["status"]] = counts.get(f["status"], 0) + 1
    sync_guide_proposals(led)
    print(f"round {rnd}: owner decisions -> " + (", ".join(f"{k} {v}" for k, v in counts.items()) or "none"))


def cmd_ingest(a) -> None:
    wd = Path(a.workdir)
    led = load(wd)
    {"find": ingest_find, "refute": ingest_refute, "owner": ingest_owner}[a.phase](wd, led, a.round)
    save(wd, led)


DEEP_REFUTE_ANGLES = {"concurrency", "security"}


def needs_deep_refuter(f: dict) -> bool:
    """Critical findings, and concurrency or security findings at high or above (runtime.md)."""
    return f["severity"] == "critical" or (SEV[f["severity"]] >= SEV["high"] and bool(DEEP_REFUTE_ANGLES & set(f["angles"])))


def needs_deep_verifier(f: dict) -> bool:
    return needs_deep_refuter(f) or (f.get("author_response") or {}).get("action") == "disagree"


def judges_for(f: dict, led: dict, max_judges: int) -> list[str]:
    panel = [p for p in led["panel"] if p not in f["angles"]]
    picks: list[str] = []

    def add(x: str) -> None:
        if x in panel and x not in picks and len(picks) < max_judges:
            picks.append(x)

    # 1) a generalist always looks; 2) reviewers with findings in the same file (conflict source);
    # 3) the angles most likely to disagree.
    for g in GENERALISTS:
        if g not in f["angles"]:
            add(g)
            break
    for g in led["findings"]:
        if g["id"] != f["id"] and g["file"] == f["file"] and g["status"] != "rejected":
            for ang in g["angles"]:
                add(ang)
    for ang in f["angles"]:
        for o in OPPOSING.get(ang, []):
            add(o)
    for p in panel:  # fill from anyone left
        add(p)
    return picks


def cmd_route(a) -> None:
    wd = Path(a.workdir)
    led = load(wd)
    floor = SEV[led["min_severity"]]
    packets: dict[str, list[dict]] = {}
    low: list[dict] = []
    for f in led["findings"]:
        if f["status"] != "pending" or f["round_found"] != a.round:
            continue
        brief = {k: f[k] for k in ("id", "title", "file", "line", "severity", "scenario", "evidence", "suggested_fix", "angles")}
        if SEV[f["severity"]] < floor:
            low.append(brief)
            f["judges"] = ["low-severity-batch"]
            continue
        # critical findings get one extra judge; in the evals a third judge changed 1 verdict in 38
        f["judges"] = judges_for(f, led, a.max_judges + (f["severity"] == "critical"))
        tier = "-deep" if needs_deep_refuter(f) else ""  # keep serious findings out of standard packets
        for j in f["judges"]:
            packets.setdefault(j + tier, []).append(brief)
    for old in wd.glob(f"r{a.round}-packet-refute-*.json"):
        old.unlink()
    out = []
    for judge, items in sorted(packets.items()):
        for k in range(0, len(items), a.batch):
            name = f"r{a.round}-packet-refute-{judge}" + (f"-{k // a.batch + 1}" if len(items) > a.batch else "") + ".json"
            (wd / name).write_text(json.dumps(items[k:k + a.batch], indent=2) + "\n")
            out.append(f"{name} ({len(items[k:k + a.batch])}{', deep tier' if judge.endswith('-deep') else ''})")
    if low:
        (wd / f"r{a.round}-packet-refute-lowsev.json").write_text(json.dumps(low, indent=2) + "\n")
        out.append(f"r{a.round}-packet-refute-lowsev.json ({len(low)}, one fast judge)")
    save(wd, led)
    print("packets:\n  " + "\n  ".join(out) if out else "nothing to route")
    print("write each refuter's output to the packet name with 'packet-refute' -> 'refute'")


def cmd_triage(a) -> None:
    wd = Path(a.workdir)
    led = load(wd)
    owners: dict[str, list[dict]] = {}
    tradeoffs, counts = [], {"confirmed": 0, "rejected": 0, "to_owner": 0, "planner_check": 0}
    for f in led["findings"]:
        if f["status"] != "pending" or f["round_found"] != a.round:
            continue
        stances = [x["stance"] for x in f["xref"]]
        refutes = [x for x in f["xref"] if x["stance"] == "refute"]
        for x in f["xref"]:
            if x["stance"] == "conflict":
                tradeoffs.append({"finding": f["id"], "by": x["by"], "with": x.get("conflicts_with"), "note": x["note"]})
        if f["judges"] == ["low-severity-batch"]:
            f["status"] = "rejected" if refutes else "confirmed"
            f["resolution"] = "low severity: judged in batch, not owner-reviewed"
            counts[f["status"]] += 1
        elif refutes:
            owners.setdefault(f["angles"][0], []).append(
                {k: f[k] for k in ("id", "title", "file", "line", "severity", "scenario", "evidence", "suggested_fix")}
                | {"refutations": refutes, "endorsements": [x for x in f["xref"] if x["stance"] == "endorse"]})
            counts["to_owner"] += 1
        elif "endorse" in stances or "conflict" in stances:
            f["status"] = "confirmed"
            ups = [x["severity_adjust"] for x in f["xref"] if x["stance"] == "endorse" and x.get("severity_adjust") in SEV]
            if ups and max(SEV[u] for u in ups) > SEV[f["severity"]]:
                f["severity"] = max(ups, key=lambda u: SEV[u])
            counts["confirmed"] += 1
        else:  # nobody could judge it
            f["status"] = "disputed"
            f["resolution"] = "no judge could assess; planner to check the evidence"
            counts["planner_check"] += 1
    for old in wd.glob(f"r{a.round}-packet-owner-*.json"):
        old.unlink()
    for angle, items in owners.items():
        (wd / f"r{a.round}-packet-owner-{angle}.json").write_text(json.dumps(items, indent=2) + "\n")
    led.setdefault("tradeoffs", [])
    led["tradeoffs"] += [t for t in tradeoffs if t not in led["tradeoffs"]]
    sync_guide_proposals(led)
    save(wd, led)
    print(f"round {a.round}: confirmed {counts['confirmed']}, rejected {counts['rejected']}, "
          f"to owners {counts['to_owner']} ({', '.join(f'{k}:{len(v)}' for k, v in owners.items()) or '-'}), "
          f"planner check {counts['planner_check']}, trade-offs {len(tradeoffs)}")


def cmd_resolve(a) -> None:
    wd = Path(a.workdir)
    led = load(wd)
    f = by_id(led).get(a.id)
    if not f:
        sys.exit(f"no finding {a.id}")
    f["status"], f["resolution"] = a.status, a.note
    if a.severity:
        f["severity"] = sev(a.severity)
    sync_guide_proposals(led)
    save(wd, led)
    print(line(f))


def cmd_merge(a) -> None:
    wd = Path(a.workdir)
    led = load(wd)
    idx = by_id(led)
    dup, keep = idx.get(a.id), idx.get(a.into)
    if not dup or not keep or dup is keep:
        sys.exit("merge needs two distinct existing finding IDs")
    if dup.get("status") == "merged" or keep.get("status") == "merged":
        sys.exit(f"cannot merge {a.id} into {a.into}: both findings must not already have status 'merged'")
    for ang in dup["angles"]:
        if ang not in keep["angles"]:
            keep["angles"].append(ang)
    if SEV[dup["severity"]] > SEV[keep["severity"]]:
        keep["severity"] = dup["severity"]
    keep["xref"] += dup["xref"]
    refs = list(keep.get("ref_files") or [])
    for rf in list(dup.get("ref_files") or []) + ([dup["file"]] if dup.get("file") else []):
        if rf and rf not in refs:
            refs.append(rf)
    if refs:
        keep["ref_files"] = refs
    ev = evidence_text(dup.get("evidence"))
    if ev:
        cur = evidence_text(keep.get("evidence"))
        keep["evidence"] = ev if not cur else (cur if ev in cur else f"{cur}; {ev}")
    _append_unique_signals(keep.setdefault("guide_signals", []), dup.get("guide_signals", []))
    dup["status"], dup["resolution"] = "merged", a.into
    sync_guide_proposals(led)
    save(wd, led)
    print(f"{a.id} merged into {a.into}: " + line(keep))


def cmd_panel(a) -> None:
    wd = Path(a.workdir)
    led = load(wd)
    led["panel"] = [p.strip() for p in a.set.split(",") if p.strip()]
    save(wd, led)
    print(f"panel: {', '.join(led['panel'])}")


def _extract_author_responses(data: object) -> list[dict]:
    if isinstance(data, list):
        return [x for x in data if isinstance(x, dict)]
    if isinstance(data, dict):
        if isinstance(data.get("responses"), list):
            return [x for x in data["responses"] if isinstance(x, dict)]
        if isinstance(data.get("payload"), dict) and isinstance(data["payload"].get("responses"), list):
            return [x for x in data["payload"]["responses"] if isinstance(x, dict)]
        latest = data.get("latest_author")
        if isinstance(latest, dict):
            payload = latest.get("payload")
            if isinstance(payload, dict) and isinstance(payload.get("responses"), list):
                return [x for x in payload["responses"] if isinstance(x, dict)]
    return []


def cmd_rev_start(a: argparse.Namespace) -> None:
    wd = Path(a.workdir)
    led = load(wd)
    prev_rev = led.get("revision", 1)
    new_rev = prev_rev + 1
    prev_head = led.get("head", "")
    prev_unverified = set(_unverified_targets(led))
    if a.base:
        led["base"] = a.base
    led["head"] = a.head
    led["revision"] = new_rev

    dfiles: set[str] = set()
    if a.delta_files:
        dfiles.update(norm_rel_path(x) for x in a.delta_files.split(",") if x.strip())
    if a.delta_patch:
        dfiles.update(parse_patch_files(Path(a.delta_patch).read_text(encoding="utf-8")))
    delta_list = sorted(x for x in dfiles if x)

    revisions = led.setdefault("revisions", [])
    if not revisions:
        revisions.append({"rev": 1, "base": led["base"], "head": prev_head, "prev_head": "", "delta_files": []})
    rev_entry: dict = {
        "rev": new_rev,
        "base": led["base"],
        "head": a.head,
        "prev_head": prev_head,
        "delta_files": delta_list,
    }
    revisions.append(rev_entry)
    raw_planner_model = getattr(a, "model", None)
    raw_stripped = raw_planner_model.strip() if isinstance(raw_planner_model, str) else ""
    is_placeholder = bool(raw_stripped and _is_placeholder_model(raw_stripped))
    planner_model = _sanitize_model(raw_stripped) if raw_stripped else None
    if raw_stripped and planner_model is None:
        if is_placeholder:
            print(
                f"rev-start: ignored placeholder --model {raw_stripped!r}; pass the actual concrete model ID (e.g. claude-opus-5-6, gpt-6.2-sol, gemini-4-neon)",
                file=sys.stderr,
            )
        else:
            rev_entry["model_rejected"] = True
            print(
                f"rev-start: warning: ignored invalid --model {raw_stripped!r}; not falling back to environment model",
                file=sys.stderr,
            )
    if planner_model is None and (not raw_stripped or is_placeholder):
        planner_model = _detect_env_model()
    if planner_model:
        _append_invocation(led, {"role": "planner", "model": planner_model}, default_rev=new_rev)
    elif raw_planner_model:
        _append_invocation(led, {"role": "planner"}, default_rev=new_rev)

    responded_ids: set[str] = set()
    if a.author_json:
        raw_author = json.loads(Path(a.author_json).read_text(encoding="utf-8"))
        idx = by_id(led)
        for resp in _extract_author_responses(raw_author):
            fid = str(resp.get("id", ""))
            f = idx.get(fid)
            if not f:
                continue
            f["author_response"] = {
                "rev": new_rev,
                "action": str(resp.get("action", "")).lower().strip(),
                "commit": resp.get("commit", ""),
                "evidence": resp.get("evidence", ""),
                "note": resp.get("note", ""),
            }
            responded_ids.add(fid)

    _clear_verify_artifacts(wd, min_rev=new_rev)

    floor = SEV[led["min_severity"]]
    deep_items: list[dict] = []
    std_items: list[dict] = []
    for f in led["findings"]:
        st = f["status"]
        if st in ("merged", "pending"):
            continue
        check_kind = None
        if st == "confirmed" and (SEV[f["severity"]] >= floor or f["id"] in responded_ids or f["id"] in prev_unverified):
            check_kind = "verify"
        elif st == "disputed":
            check_kind = "verify"
        elif st == "fixed" and (files_intersect(extract_cited_files(f), dfiles) or f["id"] in responded_ids or f["id"] in prev_unverified):
            check_kind = "recheck_fixed"
        elif st == "rejected" and (files_intersect(extract_cited_files(f), dfiles) or f["id"] in prev_unverified):
            check_kind = "stale_rejection"
        if not check_kind:
            continue

        is_deep = needs_deep_refuter(f) if check_kind in ("stale_rejection", "recheck_fixed") else needs_deep_verifier(f)
        out_name = f"rev{new_rev}-verify-deep.json" if is_deep else f"rev{new_rev}-verify.json"
        item = {
            "id": f["id"],
            "rev": new_rev,
            "head": a.head,
            "packet": out_name,
            "check_kind": check_kind,
            "title": f["title"],
            "file": f["file"],
            "line": f.get("line"),
            "severity": f["severity"],
            "scenario": f.get("scenario", ""),
            "evidence": evidence_text(f.get("evidence")),
            "suggested_fix": f.get("suggested_fix", ""),
            "angles": f["angles"],
            "status": st,
            "resolution": stale_rejection_reason(f) if check_kind == "stale_rejection" else f.get("resolution", ""),
            "author_response": f.get("author_response"),
            "previous_verification": f.get("verification"),
        }
        if f["id"] in prev_unverified:
            item["carried_forward_from_rev"] = prev_rev
        (deep_items if is_deep else std_items).append(item)

    carried = sorted(item["id"] for item in deep_items + std_items if item["id"] in prev_unverified)
    if carried:
        rev_entry["carried_forward"] = carried

    rev_entry["verify_targets"] = {item["id"]: item["check_kind"] for item in deep_items + std_items}
    verify_packets: dict[str, list[str]] = {}
    if deep_items:
        verify_packets[f"rev{new_rev}-verify-deep.json"] = [item["id"] for item in deep_items]
    if std_items:
        verify_packets[f"rev{new_rev}-verify.json"] = [item["id"] for item in std_items]
    rev_entry["verify_packets"] = verify_packets

    out = []
    if deep_items:
        name = f"rev{new_rev}-packet-verify-deep.json"
        (wd / name).write_text(json.dumps(deep_items, indent=2) + "\n", encoding="utf-8")
        out.append(f"{name} ({len(deep_items)}, deep tier)")
    if std_items:
        name = f"rev{new_rev}-packet-verify.json"
        (wd / name).write_text(json.dumps(std_items, indent=2) + "\n", encoding="utf-8")
        out.append(f"{name} ({len(std_items)})")

    next_round = max(
        [r["n"] for r in led.get("rounds", [])] + [f.get("round_found", 0) for f in led["findings"]] + [0]
    ) + 1
    save(wd, led)
    print(f"rev {new_rev}: {prev_head[:10] or '-'} -> {a.head[:10]}, delta files {len(delta_list)}, next_round {next_round}")
    if carried:
        print(f"carrying forward {len(carried)} unverified check(s) from rev {prev_rev}: {', '.join(carried)}")
    print("packets:\n  " + "\n  ".join(out) if out else "nothing to verify")
    if out:
        print("write each verifier's output to the packet name with 'packet-verify' -> 'verify'")


VERIFY_FILE_RE = re.compile(r"^rev(\d+)-(?:packet-)?verify.*\.json$")


def _clear_verify_artifacts(wd: Path, *, min_rev: int) -> None:
    if not wd.is_dir():
        return
    for p in wd.iterdir():
        if not p.is_file():
            continue
        m = VERIFY_FILE_RE.match(p.name)
        if m and int(m.group(1)) >= min_rev:
            p.unlink()


def _parse_rev_int(val: object, label: str, fname: str) -> int:
    if isinstance(val, bool):
        sys.exit(f"verify-ingest rejected: invalid {label} {val!r} in {fname}")
    try:
        return int(val)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        sys.exit(f"verify-ingest rejected: invalid {label} {val!r} in {fname}")


def _parse_verify_file(p: Path) -> tuple[dict[str, object], list[dict]]:
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except json.JSONDecodeError as e:
        sys.exit(f"verify-ingest rejected: {p.name} is not valid JSON ({e})")
    if isinstance(raw, list):
        return {}, raw
    if isinstance(raw, dict):
        entries = None
        for key in ("results", "verdicts", "findings", "items"):
            if key in raw:
                entries = raw[key]
                break
        if isinstance(entries, list):
            meta = {k: raw[k] for k in ("rev", "head", "packet") if k in raw}
            return meta, entries
    sys.exit(f"verify-ingest rejected: {p.name} must be a JSON list or an object with a 'results' list")


ALLOWED_BY_CHECK_KIND = {
    "verify": {"fixed", "partially_fixed", "still_open", "regressed", "withdrawn", "disputed"},
    "stale_rejection": {"still_rejected", "regressed"},
    "recheck_fixed": {"still_fixed", "fixed", "regressed", "partially_fixed", "still_open"},
}


def cmd_verify_ingest(a: argparse.Namespace) -> None:
    wd = Path(a.workdir)
    led = load(wd)
    active_rev = led.get("revision", 1)
    if a.rev != active_rev:
        sys.exit(f"verify-ingest --rev {a.rev} rejected: active revision is {active_rev}")

    rev_entry: dict | None = None
    for r in reversed(led.get("revisions") or []):
        if r.get("rev") == a.rev:
            rev_entry = r
            break
    expected_head = str((rev_entry or {}).get("head") or led.get("head") or "").strip()

    verify_targets: dict[str, str] | None = None
    verify_packets: dict[str, set[str]] | None = None
    if rev_entry and isinstance(rev_entry.get("verify_targets"), dict):
        verify_targets = {str(k): str(v) for k, v in rev_entry["verify_targets"].items()}
    if rev_entry and isinstance(rev_entry.get("verify_packets"), dict):
        verify_packets = {str(k): {str(x) for x in (v or [])} for k, v in rev_entry["verify_packets"].items()}

    if verify_targets is None or verify_packets is None:
        legacy_targets: dict[str, str] = {}
        legacy_packets: dict[str, set[str]] = {}
        for pkt in sorted(wd.glob(f"rev{a.rev}-packet-verify*.json")):
            out_name = pkt.name.replace("-packet-verify", "-verify")
            fids = legacy_packets.setdefault(out_name, set())
            for item in read_json_list(pkt):
                if item.get("id") and item.get("check_kind"):
                    fid = str(item["id"])
                    legacy_targets[fid] = str(item["check_kind"])
                    fids.add(fid)
        if verify_targets is None:
            verify_targets = legacy_targets
        if verify_packets is None:
            verify_packets = legacy_packets

    id_to_packet = {fid: fname for fname, fids in verify_packets.items() for fid in fids}

    # Pass 1: validate every scheduled output file read-only before mutating ledger.json
    warnings: list[str] = []
    for p in sorted(wd.glob(f"rev{a.rev}-verify*.json")):
        if p.name not in verify_packets:
            warnings.append(f"warning: ignoring unscheduled verifier file {p.name}")

    seen_ids: dict[str, str] = {}
    validated: list[tuple[str, str, dict]] = []
    for fname, expected_ids in sorted(verify_packets.items()):
        p = wd / fname
        if not p.is_file():
            continue
        meta, entries = _parse_verify_file(p)
        if meta.get("rev") is not None:
            file_rev = _parse_rev_int(meta["rev"], "rev", fname)
            if file_rev != a.rev:
                sys.exit(f"verify-ingest rejected: {fname} has rev {file_rev} (expected {a.rev})")
        if meta.get("packet"):
            file_pkt = str(meta["packet"]).strip()
            if file_pkt != fname:
                sys.exit(f"verify-ingest rejected: {fname} declares packet '{file_pkt}' (expected '{fname}')")
        top_head = str(meta.get("head") or "").strip()

        for v in entries:
            if not isinstance(v, dict):
                sys.exit(f"verify-ingest rejected: non-object entry in {fname}")
            fid = str(v.get("id") or "").strip()
            if fid and fid in seen_ids:
                sys.exit(f"verify-ingest rejected: duplicate verdict for {fid} (in {seen_ids[fid]} and {fname})")
            if fid:
                seen_ids[fid] = fname
            if v.get("rev") is not None:
                entry_rev = _parse_rev_int(v["rev"], f"rev for {fid or '?'}", fname)
                if entry_rev != a.rev:
                    sys.exit(f"verify-ingest rejected: {fname} entry {fid or '?'} has rev {entry_rev} (expected {a.rev})")
            if v.get("packet"):
                entry_pkt = str(v["packet"]).strip()
                if entry_pkt != fname:
                    sys.exit(f"verify-ingest rejected: {fname} entry {fid or '?'} declares packet '{entry_pkt}' (expected '{fname}')")
            if fid not in verify_targets:
                warnings.append(f"warning: {fid or '?'} is not in rev {a.rev} verify packets; skipped")
                continue
            if fid not in expected_ids:
                warnings.append(f"warning: {fid} in {fname} belongs to packet '{id_to_packet.get(fid, '?')}'; skipped")
                continue
            if expected_head:
                entry_head = str(v.get("head") or top_head or "").strip()
                if not entry_head:
                    sys.exit(f"verify-ingest rejected: {fname} entry {fid} missing 'head' (expected '{expected_head}')")
                if entry_head != expected_head:
                    sys.exit(f"verify-ingest rejected: {fname} entry {fid} has head '{entry_head}' (expected '{expected_head}')")
            validated.append((fname, fid, v))

    # Pass 2: apply validated verdicts and mark missing targets disputed
    idx = by_id(led)
    counts: dict[str, int] = {}
    ingested_ids: set[str] = set()
    head = led.get("head", "")

    for fname, fid, v in validated:
        f = idx.get(fid)
        if not f:
            continue
        ingested_ids.add(fid)
        check_kind = verify_targets[fid]
        raw_verdict = str(v.get("verdict") or "").lower().strip()
        evidence = str(v.get("evidence") or "").strip()
        note = str(v.get("note") or "").strip()
        verdict = raw_verdict

        if raw_verdict not in VALID_VERDICTS:
            warnings.append(f"warning: unknown verdict '{raw_verdict}' for {fid} in {fname}; marked 'disputed' for adjudication")
            verdict = "disputed"
            f["status"] = "disputed"
            f["resolution"] = f"unrecognized verifier verdict '{raw_verdict}' for {check_kind}; needs adjudication"
        else:
            allowed = ALLOWED_BY_CHECK_KIND.get(check_kind)
            if allowed is not None and verdict not in allowed:
                warnings.append(
                    f"warning: {fid} verdict '{raw_verdict}' invalid for {check_kind} packet; marked 'disputed' for adjudication"
                )
                verdict = "disputed"
                f["status"] = "disputed"
                f["resolution"] = f"invalid verifier verdict '{raw_verdict}' for {check_kind}; needs adjudication"
            else:
                if verdict in ("fixed", "still_fixed") and not evidence:
                    warnings.append(f"warning: {fid} verdict '{verdict}' lacks evidence; downgraded to 'still_open'")
                    verdict = "still_open"
                elif verdict == "withdrawn":
                    ar = f.get("author_response")
                    has_rebuttal = isinstance(ar, dict) and ar.get("rev") == a.rev and ar.get("action") in ("disagree", "wontfix")
                    if not evidence:
                        warnings.append(f"warning: {fid} verdict 'withdrawn' lacks evidence; downgraded to 'disputed'")
                        verdict = "disputed"
                    elif not has_rebuttal:
                        warnings.append(f"warning: {fid} verdict 'withdrawn' lacks current-rev author rebuttal; downgraded to 'disputed'")
                        verdict = "disputed"

                if verdict in ("fixed", "still_fixed"):
                    f["status"] = "fixed"
                elif verdict in ("partially_fixed", "still_open", "regressed"):
                    f["status"] = "confirmed"
                    if verdict == "regressed":
                        if not evidence_text(f.get("evidence")) and evidence:
                            f["evidence"] = evidence
                        if (
                            check_kind == "stale_rejection"
                            and isinstance(f.get("owner"), dict)
                            and f["owner"].get("decision") == "retract"
                        ):
                            f["owner"] = None
                elif verdict == "withdrawn":
                    f["status"] = "rejected"
                    f["resolution"] = f"withdrawn after author rebuttal: {note}" if note else "withdrawn after author rebuttal"
                elif verdict == "disputed":
                    f["status"] = "disputed"
                    if note:
                        f["resolution"] = note
                elif verdict == "still_rejected":
                    f["status"] = "rejected"

        f["verification"] = {
            "rev": a.rev,
            "head": head,
            "verdict": verdict,
            "evidence": evidence,
            "note": note,
        }
        counts[verdict] = counts.get(verdict, 0) + 1

    for fid in sorted(verify_targets):
        if fid in ingested_ids:
            continue
        f = idx.get(fid)
        if not f:
            continue
        check_kind = verify_targets[fid]
        pkt_name = id_to_packet.get(fid, "?")
        warnings.append(
            f"warning: {fid} ({check_kind}) missing from rev {a.rev} verifier output ({pkt_name}); marked 'disputed' for adjudication"
        )
        f["status"] = "disputed"
        f["resolution"] = f"missing verifier result for {check_kind} in rev {a.rev}; needs adjudication"
        f["verification"] = {
            "rev": a.rev,
            "head": head,
            "verdict": "disputed",
            "evidence": "",
            "note": f"missing verifier result for {check_kind}",
        }
        counts["disputed"] = counts.get("disputed", 0) + 1

    for w in warnings:
        print(w, file=sys.stderr)

    sync_guide_proposals(led)
    save(wd, led)
    print(f"rev {a.rev}: verified -> " + (", ".join(f"{k} {v}" for k, v in sorted(counts.items())) or "none"))


def _unverified_targets(led: dict) -> list[str]:
    rev = led.get("revision", 1)
    head = str(led.get("head") or "")
    rev_entry = next((r for r in reversed(led.get("revisions") or []) if r.get("rev") == rev), None)
    vt = (rev_entry or {}).get("verify_targets")
    if not isinstance(vt, dict) or not vt:
        return []
    idx = by_id(led)
    missing: list[str] = []
    for fid in sorted(vt):
        f = idx.get(str(fid))
        if not f or f.get("status") == "merged":
            continue
        ver = f.get("verification")
        if (
            not isinstance(ver, dict)
            or ver.get("rev") != rev
            or str(ver.get("head") or "") != head
            or ver.get("verdict") not in VALID_VERDICTS
        ):
            missing.append(str(fid))
    return missing


def _compute_verdict_and_turn(led: dict, cycle: int, max_cycles: int) -> tuple[str, str]:
    floor = SEV[led["min_severity"]]
    major_open = [
        f for f in led["findings"]
        if f["status"] == "confirmed" and SEV[f["severity"]] >= max(floor, SEV["medium"])
    ]
    open_disp = [f for f in led["findings"] if f["status"] == "disputed"]
    if not major_open and not open_disp:
        return "ship", "done"
    if (not major_open and open_disp) or (cycle >= max_cycles):
        return "needs_human", "human"
    return "fix first", "author"


MAX_STATE_BYTES = 28000
HARD_STATE_LIMIT = 55000


def _trunc(text: str, n: int) -> str:
    if len(text) <= n:
        return text
    return text[:max(0, n - 3)] + "..."


def _compact_bytes(state: dict) -> int:
    return len(json.dumps(state, separators=(",", ":"), ensure_ascii=True).encode("utf-8"))


def cmd_export_state(a: argparse.Namespace) -> None:
    wd = Path(a.workdir)
    led = load(wd)
    rev = led.get("revision", 1)
    unverified = _unverified_targets(led)
    if unverified:
        sys.exit(
            f"export-state rejected: rev {rev} has unverified scheduled target(s) for head "
            f"{led.get('head', '')[:10] or '-'}: {', '.join(unverified)}; run verify-ingest first"
        )
    cycle = a.cycle if a.cycle is not None else rev
    verdict, turn = _compute_verdict_and_turn(led, cycle, a.max_cycles)
    revisions = led.get("revisions") or []
    prev_head = revisions[-1].get("prev_head", "") if revisions else ""
    floor = SEV[led["min_severity"]]

    wd_prefixes = sorted({str(wd.resolve()), str(wd)}, key=len, reverse=True)

    def san(val: object) -> str:
        s = str(val or "")
        for pref in wd_prefixes:
            if pref:
                s = s.replace(pref, "WORKDIR")
        return s

    def clean_ref_files(f: dict) -> list[str]:
        def _keep(rf: str) -> str:
            if not rf or rf.startswith(("/", "~")) or any(rf == p or rf.startswith(p + "/") for p in wd_prefixes):
                return ""
            c = san(rf)
            if not c or c == "WORKDIR" or c.startswith("WORKDIR/"):
                return ""
            return c

        return sorted({c for rf in extract_cited_files(f) if (c := _keep(rf))})

    def san_owner(ow: object) -> dict | None:
        if not isinstance(ow, dict):
            return None
        return {
            "decision": str(ow.get("decision") or ""),
            "reason": san(ow.get("reason", "")),
        }

    def san_xref(xr: object) -> list[dict]:
        if not isinstance(xr, list):
            return []
        out_xr: list[dict] = []
        for x in xr:
            if not isinstance(x, dict):
                continue
            out_xr.append({
                "by": str(x.get("by") or ""),
                "stance": str(x.get("stance") or ""),
                "evidence": san(evidence_text(x.get("evidence"))),
                "note": san(x.get("note", "")),
            })
        return out_xr

    def san_signals(gs: object) -> list[dict]:
        if not isinstance(gs, list):
            return []
        out_gs: list[dict] = []
        for s in gs:
            if not isinstance(s, dict):
                continue
            item_s = dict(s)
            for key in ("title", "rule", "why", "evidence"):
                if key in item_s and isinstance(item_s[key], str):
                    item_s[key] = san(item_s[key])
            out_gs.append(item_s)
        return out_gs

    def san_proposals(gps: object) -> list[dict]:
        if not isinstance(gps, list):
            return []
        out_gp: list[dict] = []
        for g in gps:
            if not isinstance(g, dict):
                continue
            item_g = dict(g)
            for key in ("title", "rule", "why", "evidence", "tradeoff", "drop_reason", "applied_note"):
                if key in item_g and isinstance(item_g[key], str):
                    item_g[key] = san(item_g[key])
            out_gp.append(item_g)
        return out_gp

    def san_tradeoffs(trs: object) -> list[dict]:
        if not isinstance(trs, list):
            return []
        out_tr: list[dict] = []
        for t in trs:
            if not isinstance(t, dict):
                continue
            item_t = dict(t)
            if isinstance(item_t.get("note"), str):
                item_t["note"] = san(item_t["note"])
            out_tr.append(item_t)
        return out_tr

    findings_out = []
    rejected_files = {}
    for f in led["findings"]:
        if f["status"] == "merged":
            continue
        if f["status"] == "rejected":
            rejected_files[f["id"]] = {
                "title": san(f["title"]),
                "file": f["file"],
                "line": f.get("line"),
                "severity": f["severity"],
                "angles": f["angles"],
                "scenario": san(f.get("scenario", "")),
                "evidence": san(evidence_text(f.get("evidence"))),
                "suggested_fix": san(f.get("suggested_fix", "")),
                "reason": san(stale_rejection_reason(f)),
                "ref_files": clean_ref_files(f),
            }
            continue
        ver = f.get("verification")
        san_ver = None
        if isinstance(ver, dict):
            san_ver = {
                "rev": ver.get("rev"),
                "head": ver.get("head", ""),
                "verdict": ver.get("verdict", ""),
                "evidence": san(ver.get("evidence", "")),
                "note": san(ver.get("note", "")),
            }
        ar = f.get("author_response")
        san_ar = None
        if isinstance(ar, dict):
            san_ar = {
                "rev": ar.get("rev"),
                "action": ar.get("action", ""),
                "commit": ar.get("commit", ""),
                "evidence": san(ar.get("evidence", "")),
                "note": san(ar.get("note", "")),
            }
        findings_out.append({
            "id": f["id"],
            "status": f["status"],
            "severity": f["severity"],
            "file": f["file"],
            "line": f.get("line"),
            "title": san(f["title"]),
            "scenario": san(f.get("scenario", "")),
            "evidence": san(evidence_text(f.get("evidence"))),
            "suggested_fix": san(f.get("suggested_fix", "")),
            "angles": f["angles"],
            "round_found": f.get("round_found", 1),
            "rev_found": f.get("rev_found", 1),
            "resolution": san(f.get("resolution", "")),
            "ref_files": clean_ref_files(f),
            "owner": san_owner(f.get("owner")),
            "xref": san_xref(f.get("xref")),
            "guide_signals": san_signals(f.get("guide_signals")),
            "verification": san_ver,
            "author_response": san_ar,
        })

    state = {
        "schema": 1,
        "kind": "review",
        "rev": rev,
        "base_sha": led["base"],
        "head_sha": led.get("head", ""),
        "prev_head_sha": prev_head,
        "target": san(led["target"]),
        "min_severity": led["min_severity"],
        "panel": led["panel"],
        "verdict": verdict,
        "turn": turn,
        "cycle": cycle,
        "max_cycles": a.max_cycles,
        "next_id": led["next_id"],
        "next_guide_id": led.get("next_guide_id", 1),
        "findings": findings_out,
        "rejected_files": rejected_files,
        "tradeoffs": san_tradeoffs(led.get("tradeoffs")),
        "guide_proposals": san_proposals(led.get("guide_proposals")),
    }
    telemetry = _build_rev_telemetry(led, rev)
    if telemetry:
        state["telemetry"] = telemetry

    if _compact_bytes(state) > MAX_STATE_BYTES and "telemetry" in state:
        # Preserve active finding evidence before optional telemetry.
        slim_tel = {k: v for k, v in state["telemetry"].items() if k in ("planner_model", "models") and v}
        if slim_tel:
            state["telemetry"] = slim_tel
        else:
            state.pop("telemetry", None)
    if _compact_bytes(state) > MAX_STATE_BYTES and "telemetry" in state:
        state.pop("telemetry", None)

    if _compact_bytes(state) > MAX_STATE_BYTES:
        for item in state["findings"]:
            if item["status"] == "fixed":
                if isinstance(item.get("verification"), dict):
                    item["verification"]["note"] = _trunc(item["verification"].get("note", ""), 200)
                    item["verification"]["evidence"] = _trunc(item["verification"].get("evidence", ""), 200)
                for key in ("scenario", "evidence", "suggested_fix"):
                    item[key] = _trunc(item.get(key, ""), 200)
                for x in item.get("xref") or []:
                    if isinstance(x, dict):
                        x["note"] = _trunc(x.get("note", ""), 200)
                        x["evidence"] = _trunc(x.get("evidence", ""), 200)
        for info in state["rejected_files"].values():
            for key in ("reason", "scenario", "evidence", "suggested_fix"):
                info[key] = _trunc(info.get(key, ""), 200)

    if _compact_bytes(state) > MAX_STATE_BYTES:
        for item in state["findings"]:
            if item["status"] == "fixed":
                item["verification"] = None
                item["xref"] = []
        for info in state["rejected_files"].values():
            info["scenario"] = ""
            info["evidence"] = ""
            info["suggested_fix"] = ""
            info["reason"] = _trunc(info.get("reason", ""), 160)
        state["guide_proposals"] = [g for g in state["guide_proposals"] if g.get("status") != "dropped"]

    if _compact_bytes(state) > MAX_STATE_BYTES:
        state["state_compacted"] = True
        print("warning: exported state exceeded 28KB; trimmed active finding details", file=sys.stderr)
        for item in state["findings"]:
            if item["status"] != "fixed":
                for key in ("scenario", "evidence", "suggested_fix", "resolution"):
                    item[key] = _trunc(item.get(key, ""), 240)
                for x in item.get("xref") or []:
                    if isinstance(x, dict):
                        x["note"] = _trunc(x.get("note", ""), 120)

    sz = _compact_bytes(state)
    if sz > HARD_STATE_LIMIT:
        sys.exit(f"export-state failed: serialized state ({sz} bytes) exceeds GitHub envelope limit ({HARD_STATE_LIMIT} bytes)")

    text = json.dumps(state, indent=2) + "\n"
    if a.out:
        _atomic_write_text(Path(a.out), text)
        print(f"state exported to {a.out} (rev {rev}, verdict={verdict}, turn={turn})")
    else:
        print(text, end="")


ALLOWED_IMPORT_STATUSES = {"confirmed", "fixed", "disputed", "rejected"}


def _unwrap_state(raw: object, src: str = "state-json") -> dict:
    if not isinstance(raw, dict):
        sys.exit(f"{src}: expected a JSON object, got {type(raw).__name__}")
    if raw.get("kind") == "review" and "findings" in raw:
        return raw
    payload = raw.get("payload")
    if isinstance(payload, dict) and payload.get("kind") == "review":
        return payload
    latest = raw.get("latest_review")
    if isinstance(latest, dict):
        lpayload = latest.get("payload")
        if isinstance(lpayload, dict) and lpayload.get("kind") == "review":
            return lpayload
    sys.exit(f"{src}: does not contain a valid local-review state payload")


def _validate_dict_list(val: object, field_name: str, src: str) -> list[dict]:
    if val is None:
        return []
    if not isinstance(val, list) or not all(isinstance(x, dict) for x in val):
        sys.exit(f"{src}: '{field_name}' must be a JSON list of objects")
    return [dict(x) for x in val]


def cmd_import_state(a: argparse.Namespace) -> None:
    wd = Path(a.workdir)
    raw = json.loads(Path(a.state_json).read_text(encoding="utf-8"))
    state = _unwrap_state(raw, src=str(a.state_json))
    if state.get("schema") != 1:
        sys.exit(f"{a.state_json}: unsupported or missing schema {state.get('schema')!r} (expected 1)")

    raw_findings = state.get("findings")
    if not isinstance(raw_findings, list):
        sys.exit(f"{a.state_json}: 'findings' must be a JSON list")

    findings: list[dict] = []
    for i, item in enumerate(raw_findings):
        if not isinstance(item, dict):
            sys.exit(f"{a.state_json}: finding #{i} must be an object")
        for req in ("id", "status", "file", "title"):
            if not item.get(req) or not isinstance(item.get(req), str):
                sys.exit(f"{a.state_json}: finding #{i} missing valid string '{req}'")
        st = item["status"]
        if st not in ALLOWED_IMPORT_STATUSES:
            sys.exit(f"{a.state_json}: finding {item['id']} has unsupported status {st!r}")
        owner_val = item.get("owner")
        if owner_val is not None and not isinstance(owner_val, dict):
            sys.exit(f"{a.state_json}: finding {item['id']} 'owner' must be an object or null")
        xref_list = _validate_dict_list(item.get("xref"), f"finding {item['id']}.xref", str(a.state_json))
        sig_list = _validate_dict_list(
            item.get("guide_signals"), f"finding {item['id']}.guide_signals", str(a.state_json)
        )
        findings.append({
            "id": item["id"],
            "status": st,
            "severity": sev(item.get("severity")),
            "file": item["file"],
            "line": item.get("line"),
            "title": item["title"],
            "scenario": item.get("scenario", ""),
            "evidence": item.get("evidence", ""),
            "suggested_fix": item.get("suggested_fix", ""),
            "angles": list(item.get("angles") or []),
            "round_found": int(item.get("round_found", 1)),
            "rev_found": int(item.get("rev_found", 1)),
            "xref": xref_list,
            "owner": dict(owner_val) if isinstance(owner_val, dict) else None,
            "resolution": item.get("resolution", ""),
            "judges": [],
            "ref_files": list(item.get("ref_files") or []),
            "guide_signals": sig_list,
            "verification": item.get("verification"),
            "author_response": item.get("author_response"),
        })

    rej_map = state.get("rejected_files") or {}
    if not isinstance(rej_map, dict):
        sys.exit(f"{a.state_json}: 'rejected_files' must be a JSON object")
    for fid, info in rej_map.items():
        if not isinstance(info, dict) or not info.get("file"):
            sys.exit(f"{a.state_json}: rejected_files[{fid!r}] must be an object with 'file'")
        findings.append({
            "id": fid,
            "status": "rejected",
            "severity": sev(info.get("severity")),
            "file": info["file"],
            "line": info.get("line"),
            "title": info.get("title", ""),
            "scenario": info.get("scenario", ""),
            "evidence": info.get("evidence", ""),
            "suggested_fix": info.get("suggested_fix", ""),
            "angles": list(info.get("angles") or []),
            "round_found": 1,
            "rev_found": 1,
            "xref": [],
            "owner": None,
            "resolution": info.get("reason", ""),
            "judges": [],
            "ref_files": list(info.get("ref_files") or []),
            "verification": None,
            "author_response": None,
        })

    imported_tradeoffs = _validate_dict_list(state.get("tradeoffs"), "tradeoffs", str(a.state_json))
    imported_proposals = _validate_dict_list(state.get("guide_proposals"), "guide_proposals", str(a.state_json))

    def id_key(f: dict) -> tuple[int, str]:
        m = re.fullmatch(r"F(\d+)", str(f["id"]))
        return (int(m.group(1)), str(f["id"])) if m else (10**9, str(f["id"]))

    findings.sort(key=id_key)
    max_num = max([int(m.group(1)) for f in findings if (m := re.fullmatch(r"F(\d+)", str(f["id"])))], default=0)
    next_id = max(int(state.get("next_id", 1)), max_num + 1)
    max_gnum = max(
        [int(m.group(1)) for g in imported_proposals if (m := re.fullmatch(r"G(\d+)", str(g.get("id", ""))))],
        default=0,
    )
    next_guide_id = max(int(state.get("next_guide_id", 1)), max_gnum + 1)
    max_rnd = max([f["round_found"] for f in findings] or [1])
    panel = list(state.get("panel") or [])
    rev = int(state.get("rev", 1))
    base = state.get("base_sha", "")
    head = state.get("head_sha", "")
    prev_head = state.get("prev_head_sha", "")

    with _ledger_lock(wd):
        led = {
            "base": base,
            "head": head,
            "target": state.get("target", ""),
            "min_severity": sev(state.get("min_severity")),
            "panel": panel,
            "revision": rev,
            "revisions": [{"rev": rev, "base": base, "head": head, "prev_head": prev_head, "delta_files": []}],
            "next_id": next_id,
            "next_guide_id": next_guide_id,
            "findings": findings,
            "tradeoffs": imported_tradeoffs,
            "guide_proposals": imported_proposals,
            "rounds": [{"n": max_rnd, "panel": list(panel), "finders": []}],
        }
        save(wd, led)
        _clear_verify_artifacts(wd, min_rev=rev + 1)
    print(f"imported rev {rev} into {wd} ({len(findings)} findings, next_id=F{next_id})")


def _validate_guide_fields(action: str, scope: str, target: str, rule: str, *, verb: str) -> None:
    if action not in GUIDE_ACTIONS:
        sys.exit(f"guide {verb} invalid action {action!r}")
    if scope not in GUIDE_SCOPES:
        sys.exit(f"guide {verb} invalid scope {scope!r}")
    if not target:
        sys.exit(f"guide {verb} requires --target")
    if action != "corroborate" and not rule:
        sys.exit(f"guide {verb} --action {action} requires --rule")


def cmd_guide(a: argparse.Namespace) -> None:
    wd = Path(a.workdir)
    led = load(wd)
    led.setdefault("next_guide_id", 1)
    proposals = led.setdefault("guide_proposals", [])
    if a.guide_cmd == "list":
        sync_guide_proposals(led)
        save(wd, led)
        items = proposals if a.all else [p for p in proposals if p["status"] == "proposed"]
        if not items:
            print("no guide proposals")
            return
        for g in items:
            print(guide_line(g))
        return

    if a.guide_cmd == "add":
        action = a.action.strip().lower()
        scope = a.scope.strip().lower()
        target = (a.target or "").strip()
        if action == "propose" and not target:
            target = "style"
        rule = (a.rule or "").strip()
        _validate_guide_fields(action, scope, target, rule, verb="add")
        fids = [x.strip() for x in (a.findings or "").split(",") if x.strip()]
        gid = f"G{led['next_guide_id']}"
        led["next_guide_id"] += 1
        g = {
            "id": gid,
            "status": "proposed",
            "action": action,
            "scope": scope,
            "target": target,
            "title": (a.title or "").strip(),
            "rule": rule,
            "why": (a.why or "").strip(),
            "evidence": (a.evidence or "").strip(),
            "finding_ids": fids,
            "sources": ["planner"],
            "tradeoff": (a.tradeoff or "").strip(),
            "origin_key": "",
            "manual": True,
            "manual_edit": False,
            "manual_drop": False,
            "drop_reason": "",
            "applied_note": "",
        }
        proposals.append(g)
        save(wd, led)
        print(guide_line(g))
        return

    g = next((p for p in proposals if p["id"] == a.id), None)
    if not g:
        sys.exit(f"no guide proposal {a.id}")

    if a.guide_cmd == "edit":
        cand = dict(g)
        for attr in ("action", "scope", "target", "title", "rule", "why", "evidence", "tradeoff"):
            val = getattr(a, attr, None)
            if val is not None:
                cand[attr] = val.strip().lower() if attr in ("action", "scope") else val.strip()
        if cand["action"] == "propose" and not cand["target"]:
            cand["target"] = "style"
        _validate_guide_fields(cand["action"], cand["scope"], cand["target"], cand["rule"], verb="edit")
        g.update(cand)
        g["manual_edit"] = True
        save(wd, led)
        print(guide_line(g))
    elif a.guide_cmd == "drop":
        g["status"] = "dropped"
        g["manual_drop"] = True
        g["drop_reason"] = a.reason.strip()
        save(wd, led)
        print(guide_line(g))
    elif a.guide_cmd == "mark-applied":
        g["status"] = "applied"
        g["applied_note"] = (a.note or "").strip()
        save(wd, led)
        print(guide_line(g))


def cmd_status(a: argparse.Namespace) -> None:
    wd = Path(a.workdir)
    led = load(wd)
    before = json.dumps(led.get("guide_proposals", []), sort_keys=True)
    sync_guide_proposals(led)
    if json.dumps(led.get("guide_proposals", []), sort_keys=True) != before:
        save(wd, led)
    rev = led.get("revision", 1)
    rnd = a.round or max([r["n"] for r in led.get("rounds", [])] + [f["round_found"] for f in led["findings"]] or [0])
    by = {}
    for f in led["findings"]:
        by.setdefault(f["status"], []).append(f)
    floor = SEV[led["min_severity"]]
    new_conf = [f for f in by.get("confirmed", []) if f["round_found"] == rnd and SEV[f["severity"]] >= floor]
    open_disp = [f for f in by.get("disputed", []) if SEV[f["severity"]] >= floor]
    if rev > 1:
        print(f"rev {rev} (head {led.get('head', '')[:10] or '-'})")
    print(f"round {rnd}: " + ", ".join(f"{k} {len(v)}" for k, v in sorted(by.items())))
    print(f"new confirmed >= {led['min_severity']} this round: {len(new_conf)}; open disputes >= {led['min_severity']}: {len(open_disp)}")
    for f in open_disp + by.get("pending", []):
        print("  " + line(f))
    proposed_guides = [g for g in led.get("guide_proposals", []) if g["status"] == "proposed"]
    if proposed_guides:
        repo_n = sum(g["scope"] == "repo" for g in proposed_guides)
        shared_n = sum(g["scope"] == "shared" for g in proposed_guides)
        print(f"guide proposals: {len(proposed_guides)} surviving ({repo_n} repo, {shared_n} shared)")
    print("convergence: " + ("NOT converged (new confirmed findings or open disputes)" if new_conf or open_disp else "converged"))


def cmd_summary(a) -> None:
    for f in load(Path(a.workdir))["findings"]:
        print(line(f))


def _rev_finding_tag(f: dict, rev: int) -> str:
    v = f.get("verification") or {}
    if v.get("rev") == rev:
        vd = v.get("verdict")
        if vd == "regressed":
            return f"[regressed in Rev {rev}]"
        if vd == "partially_fixed":
            return "[partially fixed]"
        if vd == "still_open":
            return f"[still open from Rev {f.get('rev_found', 1)}]"
    if f.get("rev_found", 1) == rev:
        return f"[new in Rev {rev}]"
    return f"[still open from Rev {f.get('rev_found', 1)}]"


def cmd_report(a) -> None:
    wd = Path(a.workdir)
    led = load(wd)
    rev = led.get("revision", 1)
    sync_guide_proposals(led)
    save(wd, led)
    fs = sorted(led["findings"], key=lambda f: -SEV[f["severity"]])
    conf = [f for f in fs if f["status"] == "confirmed"]
    fixed = [f for f in fs if f["status"] == "fixed"]
    disp = [f for f in fs if f["status"] == "disputed"]
    rej = [f for f in fs if f["status"] == "rejected"]  # merged duplicates are listed separately
    counts = ", ".join(f"{sum(f['severity'] == s for f in conf)} {s}" for s in reversed(SEVERITIES) if any(f['severity'] == s for f in conf))
    floor = SEV[led["min_severity"]]
    verdict = ("fix first" if any(SEV[f["severity"]] >= max(floor, SEV["medium"]) for f in conf)
               else "needs discussion" if disp else "ship")
    rounds = max([f["round_found"] for f in led["findings"]] or [1])
    panels = " · ".join(f"R{r['n']}: {', '.join(r.get('finders') or r['panel'])}" for r in led.get("rounds", []))

    telemetry_line = _format_telemetry_line(_build_rev_telemetry(led, rev))
    if rev == 1:
        out = [f"# Local review: {led['target']} (base {led['base'][:10]})", "",
               f"**Verdict:** {verdict} · {len(conf)} confirmed ({counts or 'none'}) · {len(disp)} disputed · {len(rej)} rejected/retracted",
               f"**Rounds:** {rounds} · Finders: {panels or ', '.join(led['panel'])}"]
    else:
        head_s = (led.get("head") or "")[:10]
        base_str = f"base {led['base'][:10]}" + (f", head {head_s}" if head_s else "")
        out = [f"# Local review (Rev {rev}): {led['target']} ({base_str})", "",
               f"**Verdict:** {verdict} · {len(conf)} confirmed ({counts or 'none'}) · {len(fixed)} fixed · {len(disp)} disputed · {len(rej)} rejected/retracted",
               f"**Rounds:** {rounds} · Finders: {panels or ', '.join(led['panel'])}"]
    if telemetry_line:
        out.append(f"**Models & roles:** {telemetry_line}")
    out += ["", "## Confirmed"]

    major = [f for f in conf if SEV[f["severity"]] >= SEV["medium"]]
    minor = [f for f in conf if SEV[f["severity"]] < SEV["medium"]]
    for f in major:
        endorsed = sorted({x["by"] for x in f["xref"] if x["stance"] == "endorse"})
        if rev == 1:
            hdr = f"### [{f['severity']}] {f['title']} (`{f['file']}:{f.get('line', '?')}`)"
        else:
            hdr = f"### [{f['severity']}] {f['id']}: {f['title']} (`{f['file']}:{f.get('line', '?')}`) {_rev_finding_tag(f, rev)}"
        out += [hdr,
                f"*Found by:* {', '.join(f['angles'])}" + (f"; *endorsed by:* {', '.join(endorsed)}" if endorsed else "")
                + ({"uphold": "; *upheld by owner over refutation*", "amend": "; *amended by owner after refutation*"}
                   .get((f.get("owner") or {}).get("decision"), "")),
                "", f["scenario"], "", f"**Evidence:** {evidence_text(f.get('evidence'))}", f"**Fix:** {f['suggested_fix']}"]
        if rev > 1 and isinstance(f.get("verification"), dict):
            v = f["verification"]
            v_bits = [v.get("verdict", "")]
            if v.get("note"):
                v_bits.append(v["note"])
            if v.get("evidence"):
                v_bits.append(f"({v['evidence']})")
            out.append(f"**Latest check (Rev {v.get('rev', rev)}):** " + " — ".join(b for b in v_bits if b))
        out.append("")
    if not major:
        out += ["None at medium or above.", ""]
    if minor:  # one line each: lows and nits are worth listing, not worth a page
        out += ["## Minor (low / nit)", ""]
        out += [
            f"- {f['id'] + ' ' if rev > 1 else ''}[{f['severity']}] {f['title']} (`{f['file']}:{f.get('line', '?')}`). *Fix:* {f['suggested_fix']}"
            for f in minor
        ]
        out.append("")
    if rev > 1:
        withdrawn = [f for f in rej if (f.get("verification") or {}).get("verdict") == "withdrawn"]
        out += ["## Resolved since previous review", ""]
        resolved_lines = []
        for f in fixed:
            v = f.get("verification") or {}
            detail = " ".join(x for x in (v.get("note", ""), f"({v['evidence']})" if v.get("evidence") else "") if x)
            resolved_lines.append(
                f"- {f['id']} [{f['severity']}] {f['title']} (`{f['file']}:{f.get('line', '?')}`): fixed"
                + (f" — {detail}" if detail else "")
            )
        for f in withdrawn:
            v = f.get("verification") or {}
            detail = " ".join(x for x in (v.get("note", ""), f"({v['evidence']})" if v.get("evidence") else "") if x)
            resolved_lines.append(
                f"- {f['id']} [{f['severity']}] {f['title']} (`{f['file']}:{f.get('line', '?')}`): withdrawn"
                + (f" — {detail}" if detail else "")
            )
        out += resolved_lines or ["None."]
        out.append("")

    out += ["## Trade-offs"]
    live = {f["id"] for f in fs if f["status"] not in ("rejected", "merged", "fixed")}
    out += [f"- **{t['finding']}** vs {t.get('with') or t['by']}: {t['note']} **Recommendation:** _planner to fill_"
            for t in led.get("tradeoffs", []) if t["finding"] in live] or ["None."]
    out += ["", "## Disputed (needs your call)"]
    out += [
        f"- {f['id'] + ': ' if rev > 1 else ''}**{f['title']}** (`{f['file']}:{f.get('line', '?')}`): {f.get('resolution') or ''}"
        for f in disp
    ] or ["None."]
    out += ["", "## Style & best-practice guide updates"]
    guides = [g for g in led.get("guide_proposals", []) if g["status"] == "proposed"]
    applied = [g for g in led.get("guide_proposals", []) if g["status"] == "applied"]
    if not guides and not applied:
        out += ["None."]
    else:
        if guides:
            out += ["*Pending proposals from converged findings; the items listed below have not been modified or submitted yet.*"]
            for scope_key, heading in (("repo", "### Repo guide"), ("shared", "### Shared guide (`ai-common`)")):
                scoped = [g for g in guides if g["scope"] == scope_key]
                if not scoped:
                    continue
                out += ["", heading]
                for g in scoped:
                    parts = [f"- **{g['id']}** `[{g['action']} -> {g['target']}]`"]
                    if g.get("title"):
                        parts.append(f"**{g['title']}**")
                    meta_bits = []
                    if g.get("finding_ids"):
                        meta_bits.append(f"from {', '.join(g['finding_ids'])}")
                    if g.get("tradeoff"):
                        meta_bits.append(f"trade-off: {g['tradeoff']}")
                    if meta_bits:
                        parts.append(f"({'; '.join(meta_bits)})")
                    head = " ".join(parts)
                    body_bits = []
                    if g.get("rule"):
                        body_bits.append(g["rule"].strip())
                    if g.get("why"):
                        why_txt = g["why"].strip()
                        if not why_txt.startswith("*Why:*"):
                            why_txt = f"*Why:* {why_txt}"
                        body_bits.append(why_txt)
                    out.append(f"{head}: {' '.join(body_bits)}" if body_bits else head)
        if applied:
            out += ["", "### Already applied"] if guides else ["### Already applied"]
            for g in applied:
                note = f" ({g['applied_note']})" if g.get("applied_note") else ""
                out.append(f"- **{g['id']}** `[{g['action']} -> {g['target']}]`{note}")
    out += ["", "## Rejected / retracted", f"<details><summary>{len(rej)} findings considered and dropped</summary>", ""]
    for f in rej:
        out.append(f"- {f['title']} (`{f['file']}:{f.get('line', '?')}`): {rejection_reason(f)}")
    merged = [f for f in fs if f["status"] == "merged"]
    if merged:
        out += ["", "Merged duplicates: " + ", ".join(f"{f['id']} -> {f['resolution']}" for f in merged)]
    out += ["", "</details>", "", "## Coverage"]
    for k, v in led.get("coverage", {}).items():
        label = k if k.endswith("not listed") else f"{k} checked"
        out.append(f"- {label}: {'; '.join(v) if isinstance(v, list) else v}")
    for f in fs:
        if f["status"] == "merged":
            continue
        out.append(f"- {f['id']}: judged by {', '.join(f['judges']) or '-'}" + (f"; owner: {f['owner']['decision']}" if f.get("owner") else ""))
    text = "\n".join(out) + "\n"
    dest = Path(a.out) if a.out else wd / "report.md"
    _atomic_write_text(dest, text)
    print(f"draft report written to {dest} (fill in trade-off recommendations and coverage notes)")


LOCKED_MUTATING_CMDS = {
    "record-run", "ingest", "route", "triage", "resolve", "merge", "panel",
    "rev-start", "verify-ingest", "guide", "status", "report",
}


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="ledger.py", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("init"); p.add_argument("workdir"); p.add_argument("--base", required=True)
    p.add_argument("--target", required=True); p.add_argument("--panel", required=True)
    p.add_argument("--min-severity", default="medium"); p.add_argument("--head", default="")
    p.add_argument("--model")
    p = sub.add_parser("record-run"); p.add_argument("workdir")
    p.add_argument("--role"); p.add_argument("--angle"); p.add_argument("--tier")
    p.add_argument("--model"); p.add_argument("--effort")
    p.add_argument("--round", type=int); p.add_argument("--rev", type=int)
    p.add_argument("--usd", type=float); p.add_argument("--input-tokens", type=int)
    p.add_argument("--output-tokens", type=int); p.add_argument("--cached-tokens", type=int)
    p.add_argument("--batch")
    p = sub.add_parser("ingest"); p.add_argument("workdir"); p.add_argument("--round", type=int, required=True)
    p.add_argument("--phase", choices=["find", "refute", "owner"], required=True)
    p = sub.add_parser("route"); p.add_argument("workdir"); p.add_argument("--round", type=int, required=True)
    p.add_argument("--max-judges", type=int, default=2); p.add_argument("--batch", type=int, default=10)
    p = sub.add_parser("triage"); p.add_argument("workdir"); p.add_argument("--round", type=int, required=True)
    p = sub.add_parser("resolve"); p.add_argument("workdir"); p.add_argument("id")
    p.add_argument("--status", choices=["confirmed", "rejected", "disputed"], required=True)
    p.add_argument("--note", required=True); p.add_argument("--severity")
    p = sub.add_parser("merge"); p.add_argument("workdir"); p.add_argument("id"); p.add_argument("--into", required=True)
    p = sub.add_parser("panel"); p.add_argument("workdir"); p.add_argument("--set", required=True)
    p = sub.add_parser("rev-start"); p.add_argument("workdir"); p.add_argument("--head", required=True)
    p.add_argument("--base"); p.add_argument("--delta-files"); p.add_argument("--delta-patch")
    p.add_argument("--author-json"); p.add_argument("--model")
    p = sub.add_parser("verify-ingest"); p.add_argument("workdir"); p.add_argument("--rev", type=int, required=True)
    p = sub.add_parser("export-state"); p.add_argument("workdir"); p.add_argument("--out")
    p.add_argument("--cycle", type=int); p.add_argument("--max-cycles", type=int, default=10)
    p = sub.add_parser("import-state"); p.add_argument("workdir"); p.add_argument("--state-json", required=True)
    pg = sub.add_parser("guide"); pg.add_argument("workdir")
    gsub = pg.add_subparsers(dest="guide_cmd", required=True)
    gp = gsub.add_parser("list"); gp.add_argument("--all", action="store_true")
    gp = gsub.add_parser("add")
    gp.add_argument("--action", choices=GUIDE_ACTIONS, required=True)
    gp.add_argument("--scope", choices=GUIDE_SCOPES, default="repo")
    gp.add_argument("--target", default="")
    gp.add_argument("--title", default=""); gp.add_argument("--rule", default="")
    gp.add_argument("--why", default=""); gp.add_argument("--evidence", default="")
    gp.add_argument("--findings", default=""); gp.add_argument("--tradeoff", default="")
    gp = gsub.add_parser("edit"); gp.add_argument("id")
    gp.add_argument("--action", choices=GUIDE_ACTIONS); gp.add_argument("--scope", choices=GUIDE_SCOPES)
    gp.add_argument("--target"); gp.add_argument("--title"); gp.add_argument("--rule")
    gp.add_argument("--why"); gp.add_argument("--evidence"); gp.add_argument("--tradeoff")
    gp = gsub.add_parser("drop"); gp.add_argument("id"); gp.add_argument("--reason", required=True)
    gp = gsub.add_parser("mark-applied"); gp.add_argument("id"); gp.add_argument("--note", default="")
    p = sub.add_parser("status"); p.add_argument("workdir"); p.add_argument("--round", type=int)
    p = sub.add_parser("summary"); p.add_argument("workdir")
    p = sub.add_parser("report"); p.add_argument("workdir"); p.add_argument("--out")
    a = ap.parse_args(argv)
    fn = globals()[f"cmd_{a.cmd.replace('-', '_')}"]
    if a.cmd in LOCKED_MUTATING_CMDS:
        with _ledger_lock(Path(a.workdir)):
            fn(a)
    else:
        fn(a)


if __name__ == "__main__":
    main()
