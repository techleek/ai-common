#!/usr/bin/env python3
"""Deterministic bookkeeping for local-review (stdlib only, Python 3.11+).

Keeps judgment in the model and mechanics here, so the planner reads short
summaries instead of every worker's output.

Worker files the planner has workers write into WORKDIR (round N):
    rN-find-<angle>[-<shard>].json     finders: list of findings
    rN-refute-<judge>[-<k>].json       refuters: list of {id, stance, note, evidence, severity_adjust, conflicts_with}
    rN-owner-<angle>.json              owners: list of {id, decision, reason, amended}

Commands (each prints a short summary for the planner):
    init     WORKDIR --base SHA --target TEXT --panel a,b,c [--min-severity medium]
    ingest   WORKDIR --round N --phase find|refute|owner
    route    WORKDIR --round N [--max-judges 2] [--batch 10]   -> rN-packet-refute-<judge>[-deep][-k].json
    triage   WORKDIR --round N                                 -> rN-packet-owner-*.json, tradeoffs
    resolve  WORKDIR ID --status confirmed|rejected|disputed --note TEXT   (planner arbitration)
    merge    WORKDIR DUP_ID --into KEEP_ID                     (duplicate the script missed)
    panel    WORKDIR --set a,b,c                               (change panel for next round)
    status   WORKDIR [--round N]     counts, open items, convergence signal
    summary  WORKDIR                 one line per finding (brief for later rounds)
    report   WORKDIR [--out PATH]    draft report.md from the ledger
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
    led = {"base": a.base, "target": a.target, "min_severity": sev(a.min_severity),
           "panel": [p.strip() for p in a.panel.split(",") if p.strip()],
           "next_id": 1, "findings": [], "rounds": []}
    save(wd, led)
    print(f"ledger initialised in {wd}; panel: {', '.join(led['panel'])}")


def ingest_find(wd: Path, led: dict, rnd: int) -> None:
    new, merged = 0, 0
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
            f.update(id=f"F{led['next_id']}", round_found=rnd, angles=[angle], status="pending",
                     xref=[], owner=None, resolution="", judges=[])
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


def cmd_status(a) -> None:
    led = load(Path(a.workdir))
    rnd = a.round or max([f["round_found"] for f in led["findings"]] or [0])
    by = {}
    for f in led["findings"]:
        by.setdefault(f["status"], []).append(f)
    floor = SEV[led["min_severity"]]
    new_conf = [f for f in by.get("confirmed", []) if f["round_found"] == rnd and SEV[f["severity"]] >= floor]
    open_disp = [f for f in by.get("disputed", []) if SEV[f["severity"]] >= floor]
    print(f"round {rnd}: " + ", ".join(f"{k} {len(v)}" for k, v in sorted(by.items())))
    print(f"new confirmed >= {led['min_severity']} this round: {len(new_conf)}; open disputes >= {led['min_severity']}: {len(open_disp)}")
    for f in open_disp + by.get("pending", []):
        print("  " + line(f))
    print("convergence: " + ("NOT converged (new confirmed findings or open disputes)" if new_conf or open_disp else "converged"))


def cmd_summary(a) -> None:
    for f in load(Path(a.workdir))["findings"]:
        print(line(f))


def cmd_report(a) -> None:
    wd = Path(a.workdir)
    led = load(wd)
    fs = sorted(led["findings"], key=lambda f: -SEV[f["severity"]])
    conf = [f for f in fs if f["status"] == "confirmed"]
    disp = [f for f in fs if f["status"] == "disputed"]
    rej = [f for f in fs if f["status"] == "rejected"]  # merged duplicates are listed separately
    counts = ", ".join(f"{sum(f['severity'] == s for f in conf)} {s}" for s in reversed(SEVERITIES) if any(f['severity'] == s for f in conf))
    floor = SEV[led["min_severity"]]
    verdict = ("fix first" if any(SEV[f["severity"]] >= max(floor, SEV["medium"]) for f in conf)
               else "needs discussion" if disp else "ship")
    rounds = max([f["round_found"] for f in led["findings"]] or [1])
    panels = " · ".join(f"R{r['n']}: {', '.join(r.get('finders') or r['panel'])}" for r in led.get("rounds", []))
    out = [f"# Local review: {led['target']} (base {led['base'][:10]})", "",
           f"**Verdict:** {verdict} · {len(conf)} confirmed ({counts or 'none'}) · {len(disp)} disputed · {len(rej)} rejected/retracted",
           f"**Rounds:** {rounds} · Finders: {panels or ', '.join(led['panel'])}", "", "## Confirmed"]
    major = [f for f in conf if SEV[f["severity"]] >= SEV["medium"]]
    minor = [f for f in conf if SEV[f["severity"]] < SEV["medium"]]
    for f in major:
        endorsed = sorted({x["by"] for x in f["xref"] if x["stance"] == "endorse"})
        out += [f"### [{f['severity']}] {f['title']} (`{f['file']}:{f.get('line', '?')}`)",
                f"*Found by:* {', '.join(f['angles'])}" + (f"; *endorsed by:* {', '.join(endorsed)}" if endorsed else "")
                + ({"uphold": "; *upheld by owner over refutation*", "amend": "; *amended by owner after refutation*"}
                   .get((f.get("owner") or {}).get("decision"), "")),
                "", f["scenario"], "", f"**Evidence:** {f['evidence']}", f"**Fix:** {f['suggested_fix']}", ""]
    if not major:
        out += ["None at medium or above.", ""]
    if minor:  # one line each: lows and nits are worth listing, not worth a page
        out += ["## Minor (low / nit)", ""]
        out += [f"- [{f['severity']}] {f['title']} (`{f['file']}:{f.get('line', '?')}`). *Fix:* {f['suggested_fix']}"
                for f in minor]
        out.append("")
    out += ["## Trade-offs"]
    live = {f["id"] for f in fs if f["status"] not in ("rejected", "merged")}
    out += [f"- **{t['finding']}** vs {t.get('with') or t['by']}: {t['note']} **Recommendation:** _planner to fill_"
            for t in led.get("tradeoffs", []) if t["finding"] in live] or ["None."]
    out += ["", "## Disputed (needs your call)"]
    out += [f"- **{f['title']}** (`{f['file']}:{f.get('line', '?')}`): {f.get('resolution') or ''}" for f in disp] or ["None."]
    out += ["", "## Rejected / retracted", f"<details><summary>{len(rej)} findings considered and dropped</summary>", ""]
    for f in rej:
        why = (f"retracted by owner: {f['owner']['reason']}" if f.get("owner") and f["owner"]["decision"] == "retract"
               else "; ".join(f"refuted by {x['by']}: {x['note']}" for x in f["xref"] if x["stance"] == "refute")
               or f.get("resolution", ""))
        out.append(f"- {f['title']} (`{f['file']}:{f.get('line', '?')}`): {why}")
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
    p.add_argument("--min-severity", default="medium")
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
    p = sub.add_parser("status"); p.add_argument("workdir"); p.add_argument("--round", type=int)
    p = sub.add_parser("summary"); p.add_argument("workdir")
    p = sub.add_parser("report"); p.add_argument("workdir"); p.add_argument("--out")
    a = ap.parse_args(argv)
    globals()[f"cmd_{a.cmd}"](a)


if __name__ == "__main__":
    main()
