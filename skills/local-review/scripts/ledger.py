#!/usr/bin/env python3
"""Deterministic bookkeeping for local-review (stdlib only, Python 3.11+).

Keeps judgment in the model and mechanics here, so the planner reads short
summaries instead of every worker's output.

Worker files the planner has workers write into WORKDIR (round N):
    rN-find-<angle>[-<shard>].json     finders: list of findings
    rN-refute-<judge>[-<k>].json       refuters: list of {id, stance, note, evidence, severity_adjust, conflicts_with}
    rN-owner-<angle>.json              owners: list of {id, decision, reason, amended}

Commands (each prints a short summary for the planner):
    init         WORKDIR --base SHA --target TEXT --panel a,b,c [--min-severity medium] [--head SHA]
    ingest       WORKDIR --round N --phase find|refute|owner
    route        WORKDIR --round N [--max-judges 2] [--batch 10]   -> rN-packet-refute-<judge>[-deep][-k].json
    triage       WORKDIR --round N                                 -> rN-packet-owner-*.json, tradeoffs
    resolve      WORKDIR ID --status confirmed|rejected|disputed --note TEXT   (planner arbitration)
    merge        WORKDIR DUP_ID --into KEEP_ID                     (duplicate the script missed)
    panel        WORKDIR --set a,b,c                               (change panel for next round)
    rev-start    WORKDIR --head SHA [--base SHA] [--delta-files ...] [--delta-patch PATH] [--author-json PATH]
    verify-ingest WORKDIR --rev R
    export-state WORKDIR [--out PATH] [--cycle N] [--max-cycles 3]
    import-state WORKDIR --state-json PATH
    status       WORKDIR [--round N]     counts, open items, convergence signal
    summary      WORKDIR                 one line per finding (brief for later rounds)
    report       WORKDIR [--out PATH]    draft report.md from the ledger
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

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
    "partially_fixed",
    "still_open",
    "regressed",
    "withdrawn",
    "disputed",
    "still_rejected",
}
PATH_TOKEN_RE = re.compile(
    r"(?<![A-Za-z0-9_./-])([A-Za-z0-9_./-]+\.[A-Za-z][A-Za-z0-9]{0,9})(?::\d+(?:-\d+)?)?(?![A-Za-z0-9_./-])"
)


# --------------------------------------------------------------------------- #
def load(wd: Path) -> dict:
    return json.loads((wd / "ledger.json").read_text(encoding="utf-8"))


def save(wd: Path, led: dict) -> None:
    tmp = wd / "ledger.json.tmp"
    tmp.write_text(json.dumps(led, indent=2) + "\n", encoding="utf-8")
    tmp.replace(wd / "ledger.json")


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
    if p.startswith(("a/", "b/")):
        p = p[2:]
    while p.startswith("./"):
        p = p[2:]
    return p


def parse_patch_files(patch_text: str) -> list[str]:
    """Extract normalized repo-relative paths from unified diff headers."""
    files: set[str] = set()
    for raw_line in patch_text.splitlines():
        if raw_line.startswith(("+++ ", "--- ")):
            target = raw_line[4:].split("\t", 1)[0].strip()
            if target and target != "/dev/null":
                files.add(norm_rel_path(target))
        elif raw_line.startswith("diff --git "):
            parts = raw_line[len("diff --git "):].split()
            if len(parts) >= 2:
                for p in (parts[0], parts[1]):
                    if p and p != "/dev/null":
                        files.add(norm_rel_path(p))
    return sorted(f for f in files if f)


def extract_cited_files(f: dict) -> set[str]:
    """Collect the finding's own file and any file paths cited in evidence/refutations."""
    out: set[str] = set()
    if f.get("file"):
        out.add(norm_rel_path(str(f["file"])))
    for rf in f.get("ref_files") or []:
        if rf:
            out.add(norm_rel_path(str(rf)))
    texts = [str(f.get("evidence", "")), str(f.get("resolution", ""))]
    for x in f.get("xref") or []:
        texts.append(str(x.get("evidence", "")))
        texts.append(str(x.get("note", "")))
    if isinstance(f.get("owner"), dict):
        texts.append(str(f["owner"].get("reason", "")))
    if isinstance(f.get("verification"), dict):
        texts.append(str(f["verification"].get("evidence", "")))
        texts.append(str(f["verification"].get("note", "")))
    for text in texts:
        for m in PATH_TOKEN_RE.finditer(text):
            tok = norm_rel_path(m.group(1))
            if tok and not tok.startswith("."):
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


# --------------------------------------------------------------------------- #
def cmd_init(a) -> None:
    wd = Path(a.workdir)
    wd.mkdir(parents=True, exist_ok=True)
    head = a.head or ""
    led = {"base": a.base, "head": head, "target": a.target, "min_severity": sev(a.min_severity),
           "panel": [p.strip() for p in a.panel.split(",") if p.strip()],
           "revision": 1,
           "revisions": [{"rev": 1, "base": a.base, "head": head, "prev_head": "", "delta_files": []}],
           "next_id": 1, "findings": [], "rounds": []}
    save(wd, led)
    print(f"ledger initialised in {wd}; panel: {', '.join(led['panel'])}")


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
            f = {"title": raw["title"].strip(), "file": raw["file"], "line": raw.get("line"),
                 "severity": sev(raw.get("severity")), "scenario": raw.get("scenario", ""),
                 "evidence": raw.get("evidence", ""), "suggested_fix": raw.get("suggested_fix", "")}
            dup = next((g for g in led["findings"] if g["round_found"] == rnd and g["status"] != "merged"
                        and same_issue(f, g, angle, g["angles"])), None)
            if dup:
                if angle not in dup["angles"]:
                    dup["angles"].append(angle)
                if SEV[f["severity"]] > SEV[dup["severity"]]:
                    dup["severity"] = f["severity"]
                merged += 1
                continue
            f.update(id=f"F{led['next_id']}", round_found=rnd, rev_found=rev, angles=[angle], status="pending",
                     xref=[], owner=None, resolution="", judges=[], verification=None, author_response=None)
            led["next_id"] += 1
            led["findings"].append(f)
            new += 1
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
            if stance in ("refute", "endorse", "conflict") and not (v.get("evidence") or "").strip():
                stance = "abstain"  # a stance without a citation does not count
            f["xref"].append({"by": judge, "stance": stance, "note": v.get("note", ""),
                              "evidence": v.get("evidence", ""), "severity_adjust": v.get("severity_adjust"),
                              "conflicts_with": v.get("conflicts_with")})
            n += 1
    print(f"round {rnd}: {n} judgments recorded")


def ingest_owner(wd: Path, led: dict, rnd: int) -> None:
    idx, counts = by_id(led), {}
    for p in sorted(wd.glob(f"r{rnd}-owner-*.json")):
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
            f["status"] = {"retract": "rejected", "uphold": "confirmed", "amend": "confirmed"}.get(d, "disputed")
            counts[f["status"]] = counts.get(f["status"], 0) + 1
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
    save(wd, led)
    print(line(f))


def cmd_merge(a) -> None:
    wd = Path(a.workdir)
    led = load(wd)
    idx = by_id(led)
    dup, keep = idx.get(a.id), idx.get(a.into)
    if not dup or not keep or dup is keep:
        sys.exit("merge needs two distinct existing finding IDs")
    for ang in dup["angles"]:
        if ang not in keep["angles"]:
            keep["angles"].append(ang)
    if SEV[dup["severity"]] > SEV[keep["severity"]]:
        keep["severity"] = dup["severity"]
    keep["xref"] += dup["xref"]
    dup["status"], dup["resolution"] = "merged", a.into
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


def cmd_rev_start(a) -> None:
    wd = Path(a.workdir)
    led = load(wd)
    prev_rev = led.get("revision", 1)
    new_rev = prev_rev + 1
    prev_head = led.get("head", "")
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
    revisions.append({
        "rev": new_rev,
        "base": led["base"],
        "head": a.head,
        "prev_head": prev_head,
        "delta_files": delta_list,
    })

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

    for old in wd.glob(f"rev{new_rev}-packet-verify*.json"):
        old.unlink()

    floor = SEV[led["min_severity"]]
    deep_items: list[dict] = []
    std_items: list[dict] = []
    for f in led["findings"]:
        st = f["status"]
        if st in ("merged", "fixed", "pending"):
            continue
        check_kind = None
        if st == "confirmed" and (SEV[f["severity"]] >= floor or f["id"] in responded_ids):
            check_kind = "verify"
        elif st == "disputed":
            check_kind = "verify"
        elif st == "rejected" and files_intersect(extract_cited_files(f), dfiles):
            check_kind = "stale_rejection"
        if not check_kind:
            continue

        item = {
            "id": f["id"],
            "check_kind": check_kind,
            "title": f["title"],
            "file": f["file"],
            "line": f.get("line"),
            "severity": f["severity"],
            "scenario": f.get("scenario", ""),
            "evidence": f.get("evidence", ""),
            "suggested_fix": f.get("suggested_fix", ""),
            "angles": f["angles"],
            "status": st,
            "resolution": stale_rejection_reason(f) if check_kind == "stale_rejection" else f.get("resolution", ""),
            "author_response": f.get("author_response"),
            "previous_verification": f.get("verification"),
        }
        is_deep = needs_deep_refuter(f) if check_kind == "stale_rejection" else needs_deep_verifier(f)
        (deep_items if is_deep else std_items).append(item)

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
    print("packets:\n  " + "\n  ".join(out) if out else "nothing to verify")
    if out:
        print("write each verifier's output to the packet name with 'packet-verify' -> 'verify'")


def cmd_verify_ingest(a) -> None:
    wd = Path(a.workdir)
    led = load(wd)
    idx = by_id(led)
    counts: dict[str, int] = {}
    head = led.get("head", "")
    for p in sorted(wd.glob(f"rev{a.rev}-verify*.json")):
        for v in read_json_list(p):
            f = idx.get(str(v.get("id")))
            if not f:
                continue
            verdict = str(v.get("verdict") or "").lower().strip()
            if verdict not in VALID_VERDICTS:
                print(f"warning: unknown verdict '{verdict}' for {f['id']} in {p.name}; skipped", file=sys.stderr)
                continue
            evidence = str(v.get("evidence") or "").strip()
            note = str(v.get("note") or "").strip()
            if verdict == "fixed" and not evidence:
                print(f"warning: {f['id']} verdict 'fixed' lacks evidence; downgraded to 'still_open'", file=sys.stderr)
                verdict = "still_open"
            elif verdict == "withdrawn" and not evidence:
                print(f"warning: {f['id']} verdict 'withdrawn' lacks evidence; downgraded to 'disputed'", file=sys.stderr)
                verdict = "disputed"

            if verdict == "fixed":
                f["status"] = "fixed"
            elif verdict in ("partially_fixed", "still_open", "regressed"):
                f["status"] = "confirmed"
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
    save(wd, led)
    print(f"rev {a.rev}: verified -> " + (", ".join(f"{k} {v}" for k, v in sorted(counts.items())) or "none"))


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


def cmd_export_state(a) -> None:
    wd = Path(a.workdir)
    led = load(wd)
    rev = led.get("revision", 1)
    cycle = a.cycle if a.cycle is not None else rev
    verdict, turn = _compute_verdict_and_turn(led, cycle, a.max_cycles)
    revisions = led.get("revisions") or []
    prev_head = revisions[-1].get("prev_head", "") if revisions else ""

    findings_out = []
    rejected_files = {}
    for f in led["findings"]:
        if f["status"] == "merged":
            continue
        if f["status"] == "rejected":
            rejected_files[f["id"]] = {
                "title": f["title"],
                "file": f["file"],
                "line": f.get("line"),
                "severity": f["severity"],
                "angles": f["angles"],
                "reason": stale_rejection_reason(f),
                "ref_files": sorted(extract_cited_files(f)),
            }
            continue
        findings_out.append({
            "id": f["id"],
            "status": f["status"],
            "severity": f["severity"],
            "file": f["file"],
            "line": f.get("line"),
            "title": f["title"],
            "scenario": f.get("scenario", ""),
            "evidence": f.get("evidence", ""),
            "suggested_fix": f.get("suggested_fix", ""),
            "angles": f["angles"],
            "round_found": f.get("round_found", 1),
            "rev_found": f.get("rev_found", 1),
            "resolution": f.get("resolution", ""),
            "verification": f.get("verification"),
            "author_response": f.get("author_response"),
        })

    state = {
        "schema": 1,
        "kind": "review",
        "rev": rev,
        "base_sha": led["base"],
        "head_sha": led.get("head", ""),
        "prev_head_sha": prev_head,
        "target": led["target"],
        "min_severity": led["min_severity"],
        "panel": led["panel"],
        "verdict": verdict,
        "turn": turn,
        "cycle": cycle,
        "max_cycles": a.max_cycles,
        "next_id": led["next_id"],
        "findings": findings_out,
        "rejected_files": rejected_files,
    }
    text = json.dumps(state, indent=2) + "\n"
    if a.out:
        Path(a.out).write_text(text, encoding="utf-8")
        print(f"state exported to {a.out} (rev {rev}, verdict={verdict}, turn={turn})")
    else:
        print(text, end="")


def _unwrap_state(raw: dict) -> dict:
    if raw.get("kind") == "review" and "findings" in raw:
        return raw
    if isinstance(raw.get("payload"), dict) and raw["payload"].get("kind") == "review":
        return raw["payload"]
    latest = raw.get("latest_review")
    if isinstance(latest, dict) and isinstance(latest.get("payload"), dict) and latest["payload"].get("kind") == "review":
        return latest["payload"]
    sys.exit("state-json does not contain a valid local-review state payload")


def cmd_import_state(a) -> None:
    wd = Path(a.workdir)
    wd.mkdir(parents=True, exist_ok=True)
    raw = json.loads(Path(a.state_json).read_text(encoding="utf-8"))
    state = _unwrap_state(raw)

    findings: list[dict] = []
    for item in state.get("findings", []):
        findings.append({
            "id": item["id"],
            "status": item["status"],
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
            "xref": [],
            "owner": None,
            "resolution": item.get("resolution", ""),
            "judges": [],
            "verification": item.get("verification"),
            "author_response": item.get("author_response"),
        })

    for fid, info in (state.get("rejected_files") or {}).items():
        findings.append({
            "id": fid,
            "status": "rejected",
            "severity": sev(info.get("severity")),
            "file": info["file"],
            "line": info.get("line"),
            "title": info.get("title", ""),
            "scenario": "",
            "evidence": "",
            "suggested_fix": "",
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

    def id_key(f: dict) -> tuple[int, str]:
        m = re.fullmatch(r"F(\d+)", str(f["id"]))
        return (int(m.group(1)), str(f["id"])) if m else (10**9, str(f["id"]))

    findings.sort(key=id_key)
    max_num = max([int(m.group(1)) for f in findings if (m := re.fullmatch(r"F(\d+)", str(f["id"])))], default=0)
    next_id = max(int(state.get("next_id", 1)), max_num + 1)
    max_rnd = max([f["round_found"] for f in findings] or [1])
    panel = list(state.get("panel") or [])
    rev = int(state.get("rev", 1))
    base = state.get("base_sha", "")
    head = state.get("head_sha", "")
    prev_head = state.get("prev_head_sha", "")

    led = {
        "base": base,
        "head": head,
        "target": state.get("target", ""),
        "min_severity": sev(state.get("min_severity")),
        "panel": panel,
        "revision": rev,
        "revisions": [{"rev": rev, "base": base, "head": head, "prev_head": prev_head, "delta_files": []}],
        "next_id": next_id,
        "findings": findings,
        "rounds": [{"n": max_rnd, "panel": list(panel), "finders": []}],
    }
    save(wd, led)
    print(f"imported rev {rev} into {wd} ({len(findings)} findings, next_id=F{next_id})")


def cmd_status(a) -> None:
    led = load(Path(a.workdir))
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

    if rev == 1:
        out = [f"# Local review: {led['target']} (base {led['base'][:10]})", "",
               f"**Verdict:** {verdict} · {len(conf)} confirmed ({counts or 'none'}) · {len(disp)} disputed · {len(rej)} rejected/retracted",
               f"**Rounds:** {rounds} · Finders: {panels or ', '.join(led['panel'])}", "", "## Confirmed"]
    else:
        head_s = (led.get("head") or "")[:10]
        base_str = f"base {led['base'][:10]}" + (f", head {head_s}" if head_s else "")
        out = [f"# Local review (Rev {rev}): {led['target']} ({base_str})", "",
               f"**Verdict:** {verdict} · {len(conf)} confirmed ({counts or 'none'}) · {len(fixed)} fixed · {len(disp)} disputed · {len(rej)} rejected/retracted",
               f"**Rounds:** {rounds} · Finders: {panels or ', '.join(led['panel'])}", "", "## Confirmed"]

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
                "", f["scenario"], "", f"**Evidence:** {f['evidence']}", f"**Fix:** {f['suggested_fix']}"]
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
        out += [f"- [{f['severity']}] {f['title']} (`{f['file']}:{f.get('line', '?')}`). *Fix:* {f['suggested_fix']}"
                for f in minor]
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
    out += [f"- **{f['title']}** (`{f['file']}:{f.get('line', '?')}`): {f.get('resolution') or ''}" for f in disp] or ["None."]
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
    dest.write_text(text, encoding="utf-8")
    print(f"draft report written to {dest} (fill in trade-off recommendations and coverage notes)")


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="ledger.py", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("init"); p.add_argument("workdir"); p.add_argument("--base", required=True)
    p.add_argument("--target", required=True); p.add_argument("--panel", required=True)
    p.add_argument("--min-severity", default="medium"); p.add_argument("--head", default="")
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
    p.add_argument("--author-json")
    p = sub.add_parser("verify-ingest"); p.add_argument("workdir"); p.add_argument("--rev", type=int, required=True)
    p = sub.add_parser("export-state"); p.add_argument("workdir"); p.add_argument("--out")
    p.add_argument("--cycle", type=int); p.add_argument("--max-cycles", type=int, default=3)
    p = sub.add_parser("import-state"); p.add_argument("workdir"); p.add_argument("--state-json", required=True)
    p = sub.add_parser("status"); p.add_argument("workdir"); p.add_argument("--round", type=int)
    p = sub.add_parser("summary"); p.add_argument("workdir")
    p = sub.add_parser("report"); p.add_argument("workdir"); p.add_argument("--out")
    a = ap.parse_args(argv)
    globals()[f"cmd_{a.cmd.replace('-', '_')}"](a)


if __name__ == "__main__":
    main()
