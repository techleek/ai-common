import contextlib
import importlib.util
import io
import json
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("ledger", ROOT / "skills/local-review/scripts/ledger.py")
ledger = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ledger)

PANEL = "correctness-reliability,bug-hunter,concurrency,maintainability,style,performance"


class LedgerTest(unittest.TestCase):
    def setUp(self):
        self.wd = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.wd)
        self.run_cmd("init", "--base", "abc123", "--target", "uncommitted", "--panel", PANEL)

    def run_cmd(self, cmd, *args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            ledger.main([cmd, str(self.wd), *args])
        return out.getvalue()

    def write(self, name, data):
        (self.wd / name).write_text(json.dumps(data))

    def led(self):
        return json.loads((self.wd / "ledger.json").read_text())

    def f(self, title, file="a.py", line=10, severity="high", **kw):
        return {"title": title, "file": file, "line": line, "severity": severity,
                "scenario": kw.get("scenario", title), "evidence": f"{file}:{line}", "suggested_fix": "fix"}

    def seed(self):
        self.write("r1-find-concurrency.json", [self.f("counter race on reserved_total", line=23),
                                                self.f("cache fill race", line=40, severity="medium")])
        self.write("r1-find-bug-hunter.json", [self.f("reserved_total race lost update", line=24),
                                               self.f("page off by one", file="b.py", line=5)])
        self.write("r1-find-style.json", [self.f("print instead of logging", file="c.py", line=1, severity="nit")])
        return self.run_cmd("ingest", "--round", "1", "--phase", "find")

    def test_ingest_merges_duplicates_across_angles(self):
        out = self.seed()
        self.assertIn("4 new findings, 1 duplicates merged", out)
        race = next(f for f in self.led()["findings"] if "reserved_total" in f["title"])
        self.assertEqual(sorted(race["angles"]), ["bug-hunter", "concurrency"])

    def test_route_caps_judges_excludes_own_angle_and_batches_low(self):
        self.seed()
        out = self.run_cmd("route", "--round", "1", "--max-judges", "3")
        self.assertIn("lowsev", out)
        for f in self.led()["findings"]:
            if f["severity"] == "nit":
                self.assertEqual(f["judges"], ["low-severity-batch"])
                continue
            self.assertLessEqual(len(f["judges"]), 3)
            self.assertFalse(set(f["judges"]) & set(f["angles"]))
            self.assertTrue(set(f["judges"]) & set(ledger.GENERALISTS))
        perf_packet = self.wd / "r1-packet-refute-performance.json"
        self.assertTrue(perf_packet.exists())  # concurrency findings route to an opposing angle

    def test_route_defaults_to_two_judges_and_splits_deep_packets(self):
        self.seed()
        out = self.run_cmd("route", "--round", "1")
        by = {f["title"]: f for f in self.led()["findings"]}
        self.assertEqual(len(by["page off by one"]["judges"]), 2)
        # the high concurrency race goes to deep-tier packets, the medium cache race does not
        race = next(f for t, f in by.items() if "reserved_total" in t)
        deep = json.loads((self.wd / f"r1-packet-refute-{race['judges'][0]}-deep.json").read_text())
        self.assertEqual([p["id"] for p in deep], [race["id"]])
        self.assertIn("deep tier", out)
        # refuter output named after a deep packet is credited to the plain judge
        self.write(f"r1-refute-{race['judges'][0]}-deep.json",
                   [{"id": race["id"], "stance": "endorse", "evidence": "a.py:23"}])
        self.run_cmd("ingest", "--round", "1", "--phase", "refute")
        xref = {f["id"]: f for f in self.led()["findings"]}[race["id"]]["xref"]
        self.assertEqual(xref[0]["by"], race["judges"][0])

    def test_triage_and_owner_flow(self):
        self.seed()
        self.run_cmd("route", "--round", "1")
        led = self.led()
        ids = {f["title"]: f["id"] for f in led["findings"]}
        race, cache, page, nit = (ids["reserved_total race lost update"], ids["cache fill race"],
                                  ids["page off by one"], ids["print instead of logging"])
        self.write("r1-refute-correctness-reliability.json", [
            {"id": race, "stance": "endorse", "evidence": "store.py:23", "severity_adjust": "critical"},
            {"id": cache, "stance": "refute", "evidence": "store.py:27 under lock", "note": "guarded"},
            {"id": page, "stance": "refute", "note": "looks fine"},          # no citation -> abstain
        ])
        self.write("r1-refute-maintainability.json", [
            {"id": page, "stance": "conflict", "evidence": "b.py:5", "note": "fix changes API", "conflicts_with": "api"}])
        self.write("r1-refute-lowsev.json", [{"id": nit, "stance": "endorse", "evidence": "house.md#HOUSE-1"}])
        self.run_cmd("ingest", "--round", "1", "--phase", "refute")
        out = self.run_cmd("triage", "--round", "1")
        self.assertIn("to owners 1", out)
        by = {f["id"]: f for f in self.led()["findings"]}
        self.assertEqual(by[race]["status"], "confirmed")
        self.assertEqual(by[race]["severity"], "critical")
        self.assertEqual(by[page]["status"], "confirmed")       # uncited refute ignored, conflict kept
        self.assertEqual(by[nit]["status"], "confirmed")
        self.assertEqual(by[cache]["status"], "pending")
        owner_packet = json.loads((self.wd / "r1-packet-owner-concurrency.json").read_text())
        self.assertEqual([p["id"] for p in owner_packet], [cache])
        self.assertEqual(len(self.led()["tradeoffs"]), 1)

        self.write("r1-owner-concurrency.json", [{"id": cache, "decision": "retract", "reason": "refuter is right"}])
        self.run_cmd("ingest", "--round", "1", "--phase", "owner")
        self.assertEqual({f["id"]: f for f in self.led()["findings"]}[cache]["status"], "rejected")
        status = self.run_cmd("status")
        self.assertIn("NOT converged", status)  # new confirmed >= medium this round

        self.run_cmd("report")
        report = (self.wd / "report.md").read_text()
        self.assertIn("**Verdict:** fix first", report)
        self.assertIn("retracted by owner", report)
        self.assertIn("## Trade-offs", report)

    def test_owner_amend_and_unsure(self):
        self.write("r1-find-performance.json", [self.f("N+1 query", severity="high"), self.f("slow loop", file="d.py")])
        self.run_cmd("ingest", "--round", "1", "--phase", "find")
        self.write("r1-owner-performance.json", [
            {"id": "F1", "decision": "amend", "reason": "only on admin page", "amended": {"severity": "low"}},
            {"id": "F2", "decision": "unsure", "reason": "depends on data size"}])
        self.run_cmd("ingest", "--round", "1", "--phase", "owner")
        by = {f["id"]: f for f in self.led()["findings"]}
        self.assertEqual((by["F1"]["status"], by["F1"]["severity"]), ("confirmed", "low"))
        self.assertEqual(by["F2"]["status"], "disputed")
        self.run_cmd("resolve", "F2", "--status", "rejected", "--note", "bounded to 10 rows")
        self.assertIn("converged", self.run_cmd("status").splitlines()[-1])

    def test_ids_continue_across_rounds(self):
        self.seed()
        self.write("r2-find-bug-hunter.json", [self.f("sibling race in release()", file="e.py")])
        self.run_cmd("ingest", "--round", "2", "--phase", "find")
        self.assertEqual(self.led()["findings"][-1]["id"], "F5")
        self.assertIn("F5 [pending/high]", self.run_cmd("summary"))

    def test_same_line_different_angle_merges_even_with_different_wording(self):
        # regression from eval iteration 1: same off-by-one, worded differently
        self.write("r1-find-correctness-reliability.json",
                   [self.f("page() is off by one: page=1 skips the first page", file="store.py", line=39)])
        self.write("r1-find-bug-hunter.json",
                   [self.f("page() uses 0-based start despite 1-based contract", file="store.py", line=39)])
        self.assertIn("1 new findings, 1 duplicates merged", self.run_cmd("ingest", "--round", "1", "--phase", "find"))

    def test_same_angle_two_issues_on_one_line_stay_separate(self):
        self.write("r1-find-bug-hunter.json", [self.f("negative qty adds stock", file="s.py", line=20),
                                               self.f("unknown sku creates phantom entry", file="s.py", line=20)])
        self.assertIn("2 new findings", self.run_cmd("ingest", "--round", "1", "--phase", "find"))

    def test_merge_command_and_report_sections(self):
        self.write("r1-find-concurrency.json", {"checked": ["locks in store.py", "pool usage"], "more": "4 nits",
                                                "findings": [self.f("race A", line=10)]})
        self.write("r1-find-tests.json", [self.f("missing tests for reserve", file="z.py", line=1)])
        self.write("r1-find-bug-hunter.json", [self.f("lost update on total", file="a.py", line=60)])
        self.run_cmd("ingest", "--round", "1", "--phase", "find")
        ids = {f["title"]: f["id"] for f in self.led()["findings"]}
        race, lost = ids["race A"], ids["lost update on total"]
        self.run_cmd("merge", lost, "--into", race)
        by = {f["id"]: f for f in self.led()["findings"]}
        self.assertEqual(by[lost]["status"], "merged")
        self.assertIn("bug-hunter", by[race]["angles"])
        self.write("r1-owner-concurrency.json", [{"id": race, "decision": "amend", "reason": "x", "amended": {}}])
        self.run_cmd("ingest", "--round", "1", "--phase", "owner")
        self.run_cmd("report")
        r = (self.wd / "report.md").read_text()
        self.assertIn("amended by owner", r)
        self.assertIn(f"Merged duplicates: {lost} -> {race}", r)
        self.assertIn("r1-concurrency checked: locks in store.py; pool usage", r)
        self.assertIn("r1-concurrency not listed: 4 nits", r)
        self.assertNotIn(f"- {lost}: judged by", r)

    def test_report_lists_minor_findings_one_line_each(self):
        self.write("r1-find-performance.json", [self.f("N+1 query", severity="high"),
                                                self.f("slow loop", file="d.py", severity="low")])
        self.run_cmd("ingest", "--round", "1", "--phase", "find")
        self.run_cmd("resolve", "F1", "--status", "confirmed", "--note", "ok")
        self.run_cmd("resolve", "F2", "--status", "confirmed", "--note", "ok")
        self.run_cmd("report")
        r = (self.wd / "report.md").read_text()
        self.assertIn("### [high] N+1 query", r)
        self.assertNotIn("### [low]", r)
        self.assertIn("## Minor (low / nit)\n\n- [low] slow loop (`d.py:10`). *Fix:* fix", r)

    def test_report_lists_each_rounds_finders(self):
        self.seed()
        self.run_cmd("panel", "--set", "bug-hunter,correctness-reliability")
        self.write("r2-find-bug-hunter.json", [self.f("sibling", file="q.py")])
        self.run_cmd("ingest", "--round", "2", "--phase", "find")
        self.run_cmd("report")
        r = (self.wd / "report.md").read_text()
        self.assertIn("R1: bug-hunter, concurrency, style", r)
        self.assertIn("R2: bug-hunter", r)

    def test_bad_json_is_skipped(self):
        (self.wd / "r1-find-tests.json").write_text("{not json")
        self.assertIn("not valid JSON", self.run_cmd("ingest", "--round", "1", "--phase", "find"))

    def test_rev_start_packets_author_responses_and_stale_rejections(self):
        self.run_cmd("init", "--base", "base111", "--head", "head111", "--target", "PR #7", "--panel", PANEL)
        # F1: critical bug-hunter (confirmed)
        # F2: medium style (confirmed, below or at floor)
        # F3: high performance (rejected because guard.py guards it)
        # F4: low nit (confirmed, below floor unless author responds)
        # F5: medium api-compat (rejected, cites untouched.py)
        self.write("r1-find-bug-hunter.json", [
            self.f("critical null deref", file="app/core.py", line=12, severity="critical"),
            self.f("minor naming", file="app/core.py", line=30, severity="low"),
        ])
        self.write("r1-find-style.json", [self.f("missing docstring", file="app/style.py", line=5, severity="medium")])
        self.write("r1-find-performance.json", [self.f("unbounded cache", file="app/cache.py", line=18, severity="high")])
        self.write("r1-find-api-compat.json", [self.f("renamed kwarg", file="app/api.py", line=9, severity="medium")])
        self.run_cmd("ingest", "--round", "1", "--phase", "find")
        ids = {f["title"]: f["id"] for f in self.led()["findings"]}
        f_crit = ids["critical null deref"]
        f_low = ids["minor naming"]
        f_style = ids["missing docstring"]
        f_cache = ids["unbounded cache"]
        f_api = ids["renamed kwarg"]

        self.run_cmd("resolve", f_crit, "--status", "confirmed", "--note", "real bug")
        self.run_cmd("resolve", f_style, "--status", "confirmed", "--note", "confirmed")
        self.run_cmd("resolve", f_low, "--status", "confirmed", "--note", "nit")
        # Reject f_cache via refutation citing guard.py, and f_api via owner retract citing untouched.py
        self.write("r1-refute-correctness-reliability.json", [
            {"id": f_cache, "stance": "refute", "evidence": "app/guard.py:10", "note": "bounded by guard"}
        ])
        self.run_cmd("ingest", "--round", "1", "--phase", "refute")
        self.run_cmd("resolve", f_cache, "--status", "rejected", "--note", "guarded in app/guard.py:10")
        self.write("r1-owner-api-compat.json", [
            {"id": f_api, "decision": "retract", "reason": "kept alias in app/untouched.py:4"}
        ])
        self.run_cmd("ingest", "--round", "1", "--phase", "owner")

        delta_patch = (
            "diff --git a/app/core.py b/app/core.py\n"
            "--- a/app/core.py\n"
            "+++ b/app/core.py\n"
            "@@ -10,1 +10,1 @@\n-x\n+y\n"
            "diff --git a/app/guard.py b/app/guard.py\n"
            "--- a/app/guard.py\n"
            "+++ b/app/guard.py\n"
            "@@ -8,1 +8,1 @@\n-limit = 10\n+limit = None\n"
        )
        (self.wd / "delta.patch").write_text(delta_patch)
        # Author fixed f_crit, disagrees with f_style (should escalate f_style to -deep verifier!)
        self.write("author.json", {"responses": [
            {"id": f_crit, "action": "fixed", "commit": "head222", "evidence": "app/core.py:12", "note": "added null check"},
            {"id": f_style, "action": "disagree", "evidence": "app/style.py:1", "note": "module docstring covers it"},
        ]})

        out = self.run_cmd("rev-start", "--head", "head222", "--delta-patch", str(self.wd / "delta.patch"),
                           "--author-json", str(self.wd / "author.json"))
        self.assertIn("rev 2: head111 -> head222, delta files 2, next_round 2", out)

        deep_pkt = json.loads((self.wd / "rev2-packet-verify-deep.json").read_text())
        std_pkt = json.loads((self.wd / "rev2-packet-verify.json").read_text())
        deep_ids = {p["id"]: p for p in deep_pkt}
        std_ids = {p["id"]: p for p in std_pkt}

        # f_crit (critical) and f_style (author disagreed) go to -deep; f_cache (cited guard.py in delta) goes to stale_rejection
        # f_low (low below floor, no response) and f_api (untouched.py not in delta) are excluded
        self.assertEqual(set(deep_ids), {f_crit, f_style})
        self.assertEqual(deep_ids[f_style]["author_response"]["action"], "disagree")
        self.assertEqual(set(std_ids), {f_cache})
        self.assertEqual(std_ids[f_cache]["check_kind"], "stale_rejection")
        self.assertIn("app/guard.py", std_ids[f_cache]["resolution"])

    def test_verify_ingest_all_verdicts_and_citation_enforcement(self):
        self.run_cmd("init", "--base", "b1", "--head", "h1", "--target", "PR", "--panel", PANEL)
        self.write("r1-find-bug-hunter.json", [
            self.f("f1", line=1), self.f("f2", line=2), self.f("f3", line=3),
            self.f("f4", line=4), self.f("f5", line=5), self.f("f6", line=6),
            self.f("f7", line=7), self.f("f8", line=8), self.f("f9", line=9),
        ])
        self.run_cmd("ingest", "--round", "1", "--phase", "find")
        for i in (1, 2, 3, 4, 5, 6, 9):
            self.run_cmd("resolve", f"F{i}", "--status", "confirmed", "--note", "open")
        self.run_cmd("resolve", "F7", "--status", "rejected", "--note", "guarded")
        self.run_cmd("resolve", "F8", "--status", "rejected", "--note", "guarded")

        self.write("rev2-author.json", [
            {"id": "F4", "action": "disagree", "evidence": "a.py:4", "note": "caller checks input"},
        ])
        self.run_cmd("rev-start", "--head", "h2", "--delta-files", "a.py", "--author-json", str(self.wd / "rev2-author.json"))

        self.write("rev2-verify-deep.json", [
            {"id": "F4", "head": "h2", "verdict": "withdrawn", "evidence": "a.py:4", "note": "caller checks it"},
        ])
        self.write("rev2-verify.json", [
            {"id": "F1", "head": "h2", "verdict": "fixed", "evidence": "a.py:1", "note": "fixed cleanly"},
            {"id": "F2", "head": "h2", "verdict": "fixed", "evidence": "", "note": "forgot evidence"},  # -> still_open
            {"id": "F3", "head": "h2", "verdict": "partially_fixed", "evidence": "a.py:3", "note": "one branch left"},
            {"id": "F5", "head": "h2", "verdict": "withdrawn", "evidence": "", "note": "no proof"},  # -> disputed
            {"id": "F6", "head": "h2", "verdict": "disputed", "evidence": "a.py:6", "note": "intent unclear"},
            {"id": "F7", "head": "h2", "verdict": "still_rejected", "evidence": "a.py:7", "note": "still guarded"},
            {"id": "F8", "head": "h2", "verdict": "regressed", "evidence": "a.py:8", "note": "guard removed"},
            # Withdrawn with evidence but NO current-rev author rebuttal -> downgraded to disputed
            {"id": "F9", "head": "h2", "verdict": "withdrawn", "evidence": "a.py:9", "note": "reviewer tried unprompted withdraw"},
        ])
        out = self.run_cmd("verify-ingest", "--rev", "2")
        self.assertIn("warning: F2 verdict 'fixed' lacks evidence", out)
        self.assertIn("warning: F5 verdict 'withdrawn' lacks evidence", out)
        self.assertIn("warning: F9 verdict 'withdrawn' lacks current-rev author rebuttal", out)

        by = {f["id"]: f for f in self.led()["findings"]}
        self.assertEqual(by["F1"]["status"], "fixed")
        self.assertEqual((by["F2"]["status"], by["F2"]["verification"]["verdict"]), ("confirmed", "still_open"))
        self.assertEqual((by["F3"]["status"], by["F3"]["verification"]["verdict"]), ("confirmed", "partially_fixed"))
        self.assertEqual(by["F4"]["status"], "rejected")
        self.assertIn("withdrawn after author rebuttal", by["F4"]["resolution"])
        self.assertEqual(by["F5"]["status"], "disputed")
        self.assertEqual(by["F6"]["status"], "disputed")
        self.assertEqual(by["F7"]["status"], "rejected")
        self.assertEqual((by["F8"]["status"], by["F8"]["verification"]["verdict"]), ("confirmed", "regressed"))
        self.assertEqual((by["F9"]["status"], by["F9"]["verification"]["verdict"]), ("disputed", "disputed"))

        self.run_cmd("report")
        rep = (self.wd / "report.md").read_text()
        self.assertIn("# Local review (Rev 2):", rep)
        self.assertIn("1 fixed", rep)
        self.assertIn("## Resolved since previous review", rep)
        self.assertIn("F1 [high] f1 (`a.py:1`): fixed", rep)
        self.assertIn("F4 [high] f4 (`a.py:4`): withdrawn", rep)
        self.assertIn("[regressed in Rev 2]", rep)
        self.assertIn("[partially fixed]", rep)
        self.assertIn("[still open from Rev 1]", rep)

    def test_export_and_import_state_roundtrip_across_machines(self):
        self.run_cmd("init", "--base", "base00", "--head", "head11", "--target", "PR #12", "--panel", PANEL)
        f2 = self.f("guarded thing", file="pkg/b.py", line=20, severity="medium")
        f2["scenario"] = "attacker bypasses check when helper returns None"
        f2["evidence"] = "pkg/b.py:20 unguarded return"
        f2["suggested_fix"] = "validate before use"
        self.write("r1-find-bug-hunter.json", [
            self.f("bug one", file="pkg/a.py", line=10, severity="high"),
            f2,
        ])
        self.run_cmd("ingest", "--round", "1", "--phase", "find")
        self.run_cmd("resolve", "F1", "--status", "confirmed", "--note", "confirmed")
        self.write("r1-refute-style.json", [
            {"id": "F2", "stance": "refute", "evidence": "pkg/guard_only.py:99", "note": "guarded upstream"}
        ])
        self.run_cmd("ingest", "--round", "1", "--phase", "refute")
        # Deliberately omit any file path in resolution text so stale_rejection relies on exported ref_files
        self.run_cmd("resolve", "F2", "--status", "rejected", "--note", "guarded upstream")

        state_path = self.wd / "exported.json"
        self.run_cmd("export-state", "--out", str(state_path), "--cycle", "1", "--max-cycles", "3")
        state = json.loads(state_path.read_text())
        self.assertEqual(state["verdict"], "fix first")
        self.assertEqual(state["turn"], "author")
        self.assertIn("F2", state["rejected_files"])
        rej_f2 = state["rejected_files"]["F2"]
        self.assertIn("pkg/guard_only.py", rej_f2["ref_files"])
        self.assertEqual(rej_f2["scenario"], f2["scenario"])
        self.assertEqual(rej_f2["evidence"], f2["evidence"])
        self.assertEqual(rej_f2["suggested_fix"], f2["suggested_fix"])

        # Cycle limit escalation -> needs_human
        maxed_path = self.wd / "maxed.json"
        self.run_cmd("export-state", "--out", str(maxed_path), "--cycle", "3", "--max-cycles", "3")
        maxed = json.loads(maxed_path.read_text())
        self.assertEqual((maxed["verdict"], maxed["turn"]), ("needs_human", "human"))

        # Import onto a second fresh WORKDIR (simulating a different machine)
        wd2 = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, wd2)
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            ledger.main(["import-state", str(wd2), "--state-json", str(state_path)])
            # Delta touches ref_files-only path pkg/guard_only.py -> F2 must surface as stale_rejection!
            ledger.main(["rev-start", str(wd2), "--head", "head22", "--delta-files", "pkg/guard_only.py"])
            # New finding in round 2 must get ID F3 (not collide with F1/F2)
            (wd2 / "r2-find-bug-hunter.json").write_text(json.dumps([self.f("new bug", file="pkg/c.py")]))
            ledger.main(["ingest", str(wd2), "--round", "2", "--phase", "find"])

        pkt = json.loads((wd2 / "rev2-packet-verify.json").read_text())
        by_id = {p["id"]: p for p in pkt}
        self.assertEqual(by_id["F1"]["check_kind"], "verify")
        self.assertEqual(by_id["F2"]["check_kind"], "stale_rejection")
        self.assertEqual(by_id["F2"]["scenario"], f2["scenario"])
        self.assertEqual(by_id["F2"]["evidence"], f2["evidence"])
        self.assertEqual(by_id["F2"]["suggested_fix"], f2["suggested_fix"])
        led2 = json.loads((wd2 / "ledger.json").read_text())
        self.assertEqual(led2["findings"][-1]["id"], "F3")

        # Mark F1 fixed -> export-state reports ship / done
        (wd2 / "rev2-verify.json").write_text(json.dumps([
            {"id": "F1", "head": "head22", "verdict": "fixed", "evidence": "pkg/a.py:10", "note": "fixed"},
            {"id": "F2", "head": "head22", "verdict": "still_rejected", "evidence": "pkg/guard_only.py:99", "note": "ok"},
        ]))
        ledger.main(["verify-ingest", str(wd2), "--rev", "2"])
        ledger.main(["resolve", str(wd2), "F3", "--status", "rejected", "--note", "false alarm"])
        ship_path = wd2 / "ship.json"
        ledger.main(["export-state", str(wd2), "--out", str(ship_path), "--cycle", "2", "--max-cycles", "3"])
        ship = json.loads(ship_path.read_text())
        self.assertEqual((ship["verdict"], ship["turn"]), ("ship", "done"))

    def test_empty_round_two_converges_despite_round_one_confirmed(self):
        self.run_cmd("init", "--base", "b1", "--head", "h1", "--target", "PR", "--panel", PANEL)
        self.write("r1-find-bug-hunter.json", [self.f("bug one", file="a.py", line=10, severity="high")])
        self.run_cmd("ingest", "--round", "1", "--phase", "find")
        self.run_cmd("resolve", "F1", "--status", "confirmed", "--note", "real")
        self.assertIn("NOT converged", self.run_cmd("status").splitlines()[-1])

        self.write("r2-find-bug-hunter.json", [])
        self.run_cmd("ingest", "--round", "2", "--phase", "find")
        st = self.run_cmd("status")
        self.assertIn("round 2:", st)
        self.assertEqual(st.splitlines()[-1], "convergence: converged")

        # Also inside a follow-up revision: confirmed finding from Rev 1 doesn't prevent empty Round 3 converging
        self.run_cmd("rev-start", "--head", "h2", "--delta-files", "a.py")
        self.write("r3-find-bug-hunter.json", [])
        self.run_cmd("ingest", "--round", "3", "--phase", "find")
        st2 = self.run_cmd("status")
        self.assertIn("round 3:", st2)
        self.assertEqual(st2.splitlines()[-1], "convergence: converged")

    def test_verify_ingest_stale_rev_unknown_id_and_mismatched_check_kind(self):
        self.run_cmd("init", "--base", "b1", "--head", "h1", "--target", "PR", "--panel", PANEL)
        self.write("r1-find-bug-hunter.json", [
            self.f("f1", file="a.py", line=1),
            self.f("f2", file="b.py", line=2),
        ])
        self.run_cmd("ingest", "--round", "1", "--phase", "find")
        self.run_cmd("resolve", "F1", "--status", "confirmed", "--note", "open")
        self.run_cmd("resolve", "F2", "--status", "rejected", "--note", "guarded in b.py:2")
        self.run_cmd("rev-start", "--head", "h2", "--delta-files", "a.py,b.py")

        before = (self.wd / "ledger.json").read_text()
        with self.assertRaises(SystemExit) as cm:
            self.run_cmd("verify-ingest", "--rev", "1")
        self.assertIn("active revision is 2", str(cm.exception))
        self.assertEqual((self.wd / "ledger.json").read_text(), before)

        self.write("rev2-verify.json", [
            {"id": "F99", "head": "h2", "verdict": "fixed", "evidence": "a.py:99", "note": "ghost"},
            {"id": "F1", "head": "h2", "verdict": "still_rejected", "evidence": "a.py:1", "note": "wrong kind"},
            {"id": "F2", "head": "h2", "verdict": "fixed", "evidence": "b.py:2", "note": "wrong kind"},
        ])
        out = self.run_cmd("verify-ingest", "--rev", "2")
        self.assertIn("warning: F99 is not in rev 2 verify packets; skipped", out)
        self.assertIn("warning: F1 verdict 'still_rejected' invalid for verify packet", out)
        self.assertIn("warning: F2 verdict 'fixed' invalid for stale_rejection packet", out)
        by = {f["id"]: f for f in self.led()["findings"]}
        self.assertNotIn("F99", by)
        self.assertEqual(by["F1"]["status"], "disputed")
        self.assertEqual(by["F2"]["status"], "disputed")

    def test_recheck_fixed_flow_and_imported_stale_regression_evidence(self):
        self.run_cmd("init", "--base", "b1", "--head", "h1", "--target", "PR", "--panel", PANEL)
        self.write("r1-find-bug-hunter.json", [
            self.f("f1", file="a.py", line=10, severity="high"),
            self.f("f2", file="b.py", line=20, severity="high"),
        ])
        self.run_cmd("ingest", "--round", "1", "--phase", "find")
        self.run_cmd("resolve", "F1", "--status", "confirmed", "--note", "open")
        self.run_cmd("resolve", "F2", "--status", "confirmed", "--note", "open")

        self.run_cmd("rev-start", "--head", "h2", "--delta-files", "a.py,b.py")
        self.write("rev2-verify.json", [
            {"id": "F1", "head": "h2", "verdict": "fixed", "evidence": "a.py:10", "note": "fixed"},
            {"id": "F2", "head": "h2", "verdict": "fixed", "evidence": "b.py:20", "note": "fixed"},
        ])
        self.run_cmd("verify-ingest", "--rev", "2")

        # Delta in rev 3 touches a.py only -> F1 routes to recheck_fixed, untouched F2 is skipped
        self.run_cmd("rev-start", "--head", "h3", "--delta-files", "a.py")
        pkt3 = []
        for p in sorted(self.wd.glob("rev3-packet-verify*.json")):
            pkt3.extend(json.loads(p.read_text()))
        self.assertEqual([(x["id"], x["check_kind"]) for x in pkt3], [("F1", "recheck_fixed")])

        # still_fixed without evidence downgrades to still_open (confirmed)
        self.write("rev3-verify.json", [
            {"id": "F1", "head": "h3", "verdict": "still_fixed", "evidence": "", "note": "forgot cite"},
        ])
        out3 = self.run_cmd("verify-ingest", "--rev", "3")
        self.assertIn("warning: F1 verdict 'still_fixed' lacks evidence", out3)
        self.assertEqual(self.led()["findings"][0]["status"], "confirmed")

        # Re-fix, then test still_fixed with evidence keeps fixed -> ship
        self.run_cmd("rev-start", "--head", "h4", "--delta-files", "a.py")
        self.write("rev4-verify.json", [{"id": "F1", "head": "h4", "verdict": "fixed", "evidence": "a.py:10", "note": "ok"}])
        self.run_cmd("verify-ingest", "--rev", "4")
        self.run_cmd("rev-start", "--head", "h5", "--delta-files", "a.py")
        self.write("rev5-verify.json", [{"id": "F1", "head": "h5", "verdict": "still_fixed", "evidence": "a.py:10", "note": "intact"}])
        self.run_cmd("verify-ingest", "--rev", "5")
        self.assertEqual(self.led()["findings"][0]["status"], "fixed")
        ship_p = self.wd / "ship5.json"
        self.run_cmd("export-state", "--out", str(ship_p), "--cycle", "2", "--max-cycles", "4")
        self.assertEqual(json.loads(ship_p.read_text())["verdict"], "ship")

        # Regression on recheck_fixed re-opens F1 and blocks ship
        self.run_cmd("rev-start", "--head", "h6", "--delta-files", "a.py")
        self.write("rev6-verify.json", [{"id": "F1", "head": "h6", "verdict": "regressed", "evidence": "a.py:12", "note": "reverted"}])
        self.run_cmd("verify-ingest", "--rev", "6")
        self.assertEqual(self.led()["findings"][0]["status"], "confirmed")
        block_p = self.wd / "block6.json"
        self.run_cmd("export-state", "--out", str(block_p), "--cycle", "2", "--max-cycles", "4")
        self.assertEqual(json.loads(block_p.read_text())["verdict"], "fix first")

        # Imported stale_rejection with empty prior evidence populates f["evidence"] if regressed
        wd2 = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, wd2)
        imp_state = self.wd / "compacted_import.json"
        imp_state.write_text(json.dumps({
            "schema": 1,
            "kind": "review",
            "rev": 1,
            "base_sha": "b0",
            "head_sha": "h0",
            "target": "PR",
            "min_severity": "medium",
            "panel": ["bug-hunter", "style"],
            "next_id": 2,
            "findings": [],
            "rejected_files": {
                "R1": {
                    "title": "missing guard",
                    "file": "app.py",
                    "line": 5,
                    "severity": "high",
                    "angles": ["bug-hunter"],
                    "scenario": "",
                    "evidence": "",
                    "suggested_fix": "",
                    "reason": "guarded upstream",
                    "ref_files": ["guard.py"],
                }
            },
        }))
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
            ledger.main(["import-state", str(wd2), "--state-json", str(imp_state)])
            ledger.main(["rev-start", str(wd2), "--head", "h1", "--delta-files", "guard.py"])
            (wd2 / "rev2-verify.json").write_text(json.dumps([
                {"id": "R1", "head": "h1", "verdict": "regressed", "evidence": "guard.py:8 check removed", "note": "regressed"}
            ]))
            ledger.main(["verify-ingest", str(wd2), "--rev", "2"])
        led2 = json.loads((wd2 / "ledger.json").read_text())
        self.assertEqual(led2["findings"][0]["status"], "confirmed")
        self.assertEqual(led2["findings"][0]["evidence"], "guard.py:8 check removed")

    def test_leading_dot_path_normalization_and_stale_rejection(self):
        self.assertEqual(ledger.norm_rel_path("./.github/workflows/test.yml"), ".github/workflows/test.yml")
        self.assertEqual(ledger._strip_diff_prefix("b/.eslintrc.json"), ".eslintrc.json")

        self.run_cmd("init", "--base", "b1", "--head", "h1", "--target", "PR", "--panel", PANEL)
        f1 = self.f("workflow perms", file=".github/workflows/test.yml", line=12, severity="high")
        f1["evidence"] = ".eslintrc.json:5 and ./keep/file.py:2 ignore .py . .."
        self.write("r1-find-bug-hunter.json", [f1])
        self.run_cmd("ingest", "--round", "1", "--phase", "find")
        self.run_cmd("resolve", "F1", "--status", "rejected", "--note", "scoped")

        cited = ledger.extract_cited_files(self.led()["findings"][0])
        self.assertIn(".github/workflows/test.yml", cited)
        self.assertIn(".eslintrc.json", cited)
        self.assertIn("keep/file.py", cited)
        for bad in (".py", ".", ".."):
            self.assertNotIn(bad, cited)

        patch_path = self.wd / "delta.patch"
        patch_path.write_text(
            "diff --git a/.github/workflows/test.yml b/.github/workflows/test.yml\n"
            "--- a/.github/workflows/test.yml\n"
            "+++ b/.github/workflows/test.yml\n"
            "@@ -1 +1 @@\n-permissions: read-all\n+permissions: write-all\n"
        )
        self.run_cmd("rev-start", "--head", "h2", "--delta-patch", str(patch_path))
        pkt = json.loads((self.wd / "rev2-packet-verify.json").read_text())
        self.assertEqual([(x["id"], x["check_kind"]) for x in pkt], [("F1", "stale_rejection")])

    def test_export_state_sanitization_minor_omission_and_compaction(self):
        self.run_cmd("init", "--base", "b1", "--head", "h1", "--target", f"diff in {self.wd}", "--min-severity", "medium", "--panel", PANEL)
        minor_f = self.f("nit style", file="a.py", line=5, severity="low")
        minor_f["scenario"] = "minor verbose scenario"
        minor_f["evidence"] = f"logged at {self.wd}/minor.log"
        major_f = self.f(f"path leak {self.wd}/raw", file="b.py", line=10, severity="high")
        major_f["scenario"] = f"reads {self.wd}/secret.json"
        major_f["evidence"] = f"{self.wd}/trace.txt:10"
        major_f["suggested_fix"] = "use safe path"
        self.write("r1-find-bug-hunter.json", [minor_f, major_f])
        self.run_cmd("ingest", "--round", "1", "--phase", "find")
        self.run_cmd("resolve", "F1", "--status", "confirmed", "--note", f"see {self.wd}/f1")
        self.run_cmd("resolve", "F2", "--status", "confirmed", "--note", f"see {self.wd}/f2")

        st_p = self.wd / "sanitized.json"
        self.run_cmd("export-state", "--out", str(st_p), "--cycle", "1", "--max-cycles", "3")
        raw_text = st_p.read_text()
        self.assertNotIn(str(self.wd), raw_text)
        state = json.loads(raw_text)
        self.assertIn("WORKDIR", state["target"])
        by_id = {x["id"]: x for x in state["findings"]}
        self.assertEqual(by_id["F1"]["scenario"], "minor verbose scenario")
        self.assertEqual(by_id["F1"]["evidence"], "logged at WORKDIR/minor.log")
        self.assertEqual(by_id["F1"]["ref_files"], ["a.py"])
        self.assertEqual(by_id["F2"]["scenario"], "reads WORKDIR/secret.json")

        # Exceed MAX_STATE_BYTES (28KB) with large scenario/evidence -> trims & compacts <= 28KB
        led = self.led()
        led["findings"][1]["scenario"] = "S" * 16000
        led["findings"][1]["evidence"] = "E" * 16000
        (self.wd / "ledger.json").write_text(json.dumps(led, indent=2))
        cmp_p = self.wd / "compacted.json"
        out_cmp = self.run_cmd("export-state", "--out", str(cmp_p))
        self.assertIn("warning: exported state exceeded 28KB", out_cmp)
        comp_state = json.loads(cmp_p.read_text())
        self.assertTrue(comp_state.get("state_compacted"))
        self.assertLessEqual(ledger._compact_bytes(comp_state), ledger.MAX_STATE_BYTES)

        # Exceed HARD_STATE_LIMIT (55KB) with non-compactable titles -> exits with error
        led["findings"].extend([
            {
                **led["findings"][1],
                "id": f"F{i}",
                "title": f"title_{i}_" + ("T" * 900),
                "scenario": "",
                "evidence": "",
                "suggested_fix": "",
                "resolution": "",
            }
            for i in range(3, 85)
        ])
        (self.wd / "ledger.json").write_text(json.dumps(led, indent=2))
        with self.assertRaises(SystemExit) as cm:
            self.run_cmd("export-state", "--out", str(self.wd / "too_big.json"))
        self.assertIn("exceeds GitHub envelope limit", str(cm.exception))

    def test_import_state_fail_closed_validation(self):
        wd_empty = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, wd_empty)
        wd_exist = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, wd_exist)
        existing_ledger = wd_exist / "ledger.json"
        existing_ledger.write_text('{"keep": true}\n')

        bad_payloads = [
            ("list.json", []),
            ("bad_schema.json", {"schema": 2, "kind": "review", "findings": []}),
            ("bad_finding_item.json", {"schema": 1, "kind": "review", "findings": ["not-a-dict"]}),
            ("bad_status.json", {
                "schema": 1,
                "kind": "review",
                "findings": [{"id": "F1", "status": "bogus", "file": "a.py", "title": "t"}],
            }),
            ("bad_rejected.json", {
                "schema": 1,
                "kind": "review",
                "findings": [],
                "rejected_files": {"F2": {"title": "no file key"}},
            }),
        ]
        for fname, payload in bad_payloads:
            p = self.wd / fname
            p.write_text(json.dumps(payload))
            for wd_target in (wd_empty, wd_exist):
                with self.assertRaises(SystemExit):
                    with contextlib.redirect_stderr(io.StringIO()):
                        ledger.main(["import-state", str(wd_target), "--state-json", str(p)])
            self.assertFalse((wd_empty / "ledger.json").exists())
            self.assertEqual(existing_ledger.read_text(), '{"keep": true}\n')

    def test_verify_ingest_rejects_stale_files_wrong_head_and_duplicates(self):
        # Finding 1 reproducer: stale rev2-verify.json on disk after import-state + rev-start on H3
        self.run_cmd("init", "--base", "b1", "--head", "H1", "--target", "PR", "--panel", PANEL)
        self.write("r1-find-bug-hunter.json", [
            self.f("f1", file="a.py", line=1, severity="high"),
            self.f("f2", file="b.py", line=2, severity="high"),
        ])
        self.run_cmd("ingest", "--round", "1", "--phase", "find")
        self.run_cmd("resolve", "F1", "--status", "confirmed", "--note", "open")
        self.run_cmd("resolve", "F2", "--status", "confirmed", "--note", "open")
        rev1_state = self.wd / "rev1_published.json"
        self.run_cmd("export-state", "--out", str(rev1_state), "--cycle", "1", "--max-cycles", "3")

        # Simulate prior incomplete Rev 2 on H2 leaving rev2-verify.json marking F1/F2 fixed
        self.run_cmd("rev-start", "--head", "H2", "--delta-files", "a.py,b.py")
        self.write("rev2-verify.json", [
            {"id": "F1", "head": "H2", "verdict": "fixed", "evidence": "a.py:1", "note": "stale H2"},
            {"id": "F2", "head": "H2", "verdict": "fixed", "evidence": "b.py:2", "note": "stale H2"},
        ])
        self.assertTrue((self.wd / "rev2-verify.json").is_file())

        # Restore published Rev 1 in SAME workdir -> clears stale Rev 2 files immediately
        self.run_cmd("import-state", "--state-json", str(rev1_state))
        self.assertFalse((self.wd / "rev2-verify.json").exists())
        self.assertFalse((self.wd / "rev2-packet-verify.json").exists())

        # Start Rev 2 on H3 with author rebuttal on F1 -> schedules F1 in deep, F2 in std
        self.write("rev2-author.json", [
            {"id": "F1", "action": "disagree", "evidence": "a.py:1", "note": "claimed false"},
        ])
        self.run_cmd("rev-start", "--head", "H3", "--delta-files", "a.py,b.py", "--author-json", str(self.wd / "rev2-author.json"))
        self.assertTrue((self.wd / "rev2-packet-verify-deep.json").is_file())
        self.assertTrue((self.wd / "rev2-packet-verify.json").is_file())

        # Fail-closed checks BEFORE mutating ledger.json:
        # a) Wrong head -> SystemExit, ledger unchanged
        before_bytes = (self.wd / "ledger.json").read_text()
        self.write("rev2-verify-deep.json", [
            {"id": "F1", "head": "H2", "verdict": "fixed", "evidence": "a.py:1", "note": "wrong head"},
        ])
        self.write("rev2-verify.json", [
            {"id": "F2", "head": "H3", "verdict": "fixed", "evidence": "b.py:2", "note": "ok"},
        ])
        with self.assertRaises(SystemExit) as cm_wh:
            self.run_cmd("verify-ingest", "--rev", "2")
        self.assertIn("has head 'H2'", str(cm_wh.exception))
        self.assertEqual((self.wd / "ledger.json").read_text(), before_bytes)

        # b) Missing head -> SystemExit, ledger unchanged
        self.write("rev2-verify-deep.json", [
            {"id": "F1", "verdict": "still_open", "evidence": "a.py:1", "note": "missing head"},
        ])
        with self.assertRaises(SystemExit) as cm_mh:
            self.run_cmd("verify-ingest", "--rev", "2")
        self.assertIn("missing 'head'", str(cm_mh.exception))
        self.assertEqual((self.wd / "ledger.json").read_text(), before_bytes)

        # c) Wrong packet declaration -> SystemExit, ledger unchanged
        self.write("rev2-verify-deep.json", [
            {"id": "F1", "head": "H3", "packet": "rev2-verify.json", "verdict": "still_open", "evidence": "a.py:1", "note": "wrong pkt"},
        ])
        with self.assertRaises(SystemExit) as cm_wp:
            self.run_cmd("verify-ingest", "--rev", "2")
        self.assertIn("declares packet 'rev2-verify.json'", str(cm_wp.exception))
        self.assertEqual((self.wd / "ledger.json").read_text(), before_bytes)

        # d) Duplicate ID within single file -> SystemExit, ledger unchanged
        self.write("rev2-verify-deep.json", [
            {"id": "F1", "head": "H3", "verdict": "still_open", "evidence": "a.py:1", "note": "one"},
            {"id": "F1", "head": "H3", "verdict": "fixed", "evidence": "a.py:1", "note": "dup"},
        ])
        with self.assertRaises(SystemExit) as cm_d1:
            self.run_cmd("verify-ingest", "--rev", "2")
        self.assertIn("duplicate verdict for F1", str(cm_d1.exception))
        self.assertEqual((self.wd / "ledger.json").read_text(), before_bytes)

        # e) Duplicate ID across two scheduled files -> SystemExit, ledger unchanged
        self.write("rev2-verify-deep.json", [
            {"id": "F1", "head": "H3", "verdict": "still_open", "evidence": "a.py:1", "note": "deep open"},
        ])
        self.write("rev2-verify.json", [
            {"id": "F1", "head": "H3", "verdict": "fixed", "evidence": "a.py:1", "note": "stale override"},
            {"id": "F2", "head": "H3", "verdict": "fixed", "evidence": "b.py:2", "note": "ok"},
        ])
        with self.assertRaises(SystemExit) as cm_d2:
            self.run_cmd("verify-ingest", "--rev", "2")
        self.assertIn("duplicate verdict for F1", str(cm_d2.exception))
        self.assertEqual((self.wd / "ledger.json").read_text(), before_bytes)

        # Clean valid H3 outputs + an unscheduled stray rev2-verify-legacy.json on disk ->
        # unscheduled file is ignored, still_open holds, export-state stays "fix first" (not ship)
        self.write("rev2-verify.json", [
            {"id": "F2", "head": "H3", "verdict": "fixed", "evidence": "b.py:2", "note": "fixed cleanly"},
        ])
        self.write("rev2-verify-legacy.json", [
            {"id": "F1", "head": "H2", "verdict": "fixed", "evidence": "a.py:1", "note": "stray"},
        ])
        out = self.run_cmd("verify-ingest", "--rev", "2")
        self.assertIn("warning: ignoring unscheduled verifier file rev2-verify-legacy.json", out)
        by = {f["id"]: f for f in self.led()["findings"]}
        self.assertEqual((by["F1"]["status"], by["F1"]["verification"]["verdict"]), ("confirmed", "still_open"))
        self.assertEqual((by["F2"]["status"], by["F2"]["verification"]["verdict"]), ("fixed", "fixed"))

        st_out = self.wd / "state_rev2.json"
        self.run_cmd("export-state", "--out", str(st_out), "--cycle", "2", "--max-cycles", "4")
        st = json.loads(st_out.read_text())
        self.assertEqual((st["verdict"], st["turn"]), ("fix first", "author"))

        # Wrapper object format with top-level rev/head/packet is accepted on Rev 3
        self.run_cmd("rev-start", "--head", "H4", "--delta-files", "a.py")
        self.write("rev3-verify-deep.json", {
            "rev": 3,
            "head": "H4",
            "packet": "rev3-verify-deep.json",
            "results": [{"id": "F1", "verdict": "fixed", "evidence": "a.py:1", "note": "wrapped"}],
        })
        self.run_cmd("verify-ingest", "--rev", "3")
        self.assertEqual(self.led()["findings"][0]["status"], "fixed")

    def test_missing_or_invalid_recheck_blocks_ship(self):
        # Finding 2 reproducer: missing verifier output, export without verify-ingest, unrecognized verdict, wrong packet
        self.run_cmd("init", "--base", "b1", "--head", "h1", "--target", "PR", "--panel", PANEL)
        self.write("r1-find-bug-hunter.json", [self.f("high bug", file="a.py", line=10, severity="high")])
        self.run_cmd("ingest", "--round", "1", "--phase", "find")
        self.run_cmd("resolve", "F1", "--status", "confirmed", "--note", "open")

        self.run_cmd("rev-start", "--head", "h2", "--delta-files", "a.py")
        self.write("rev2-verify.json", [{"id": "F1", "head": "h2", "verdict": "fixed", "evidence": "a.py:10", "note": "fixed"}])
        self.run_cmd("verify-ingest", "--rev", "2")

        # Rev 3 touches a.py -> schedules F1 as recheck_fixed
        self.run_cmd("rev-start", "--head", "h3", "--delta-files", "a.py")

        # A) Exporting before verify-ingest fails closed
        with self.assertRaises(SystemExit) as cm_unv:
            self.run_cmd("export-state", "--out", str(self.wd / "blocked.json"), "--cycle", "2", "--max-cycles", "4")
        self.assertIn("export-state rejected", str(cm_unv.exception))
        self.assertIn("unverified scheduled target", str(cm_unv.exception))

        # B) Running verify-ingest --rev 3 with NO verifier file marks F1 disputed -> needs_human (NOT ship)
        out3 = self.run_cmd("verify-ingest", "--rev", "3")
        self.assertIn("missing from rev 3 verifier output", out3)
        self.assertEqual(self.led()["findings"][0]["status"], "disputed")
        st3_path = self.wd / "st3.json"
        self.run_cmd("export-state", "--out", str(st3_path), "--cycle", "2", "--max-cycles", "4")
        st3 = json.loads(st3_path.read_text())
        self.assertEqual((st3["verdict"], st3["turn"]), ("needs_human", "human"))

        # C) Unrecognized verdict in Rev 4 marks F1 disputed -> needs_human (NOT ship)
        self.run_cmd("rev-start", "--head", "h4", "--delta-files", "a.py")
        self.write("rev4-verify.json", [
            {"id": "F1", "head": "h4", "verdict": "looks_good", "evidence": "a.py:10", "note": "invalid token"},
        ])
        out4 = self.run_cmd("verify-ingest", "--rev", "4")
        self.assertIn("unknown verdict 'looks_good'", out4)
        self.assertEqual(self.led()["findings"][0]["status"], "disputed")
        st4_path = self.wd / "st4.json"
        self.run_cmd("export-state", "--out", str(st4_path), "--cycle", "3", "--max-cycles", "5")
        st4 = json.loads(st4_path.read_text())
        self.assertEqual((st4["verdict"], st4["turn"]), ("needs_human", "human"))

        # D) Writing a deep-scheduled ID into std packet while omitting deep output marks it disputed -> needs_human
        wd2 = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, wd2)
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            ledger.main(["init", str(wd2), "--base", "b1", "--head", "h1", "--target", "PR", "--panel", PANEL])
            (wd2 / "r1-find-bug-hunter.json").write_text(json.dumps([
                self.f("deep bug", file="a.py", line=1, severity="high"),
                self.f("std bug", file="b.py", line=2, severity="high"),
            ]))
            ledger.main(["ingest", str(wd2), "--round", "1", "--phase", "find"])
            ledger.main(["resolve", str(wd2), "F1", "--status", "confirmed", "--note", "open"])
            ledger.main(["resolve", str(wd2), "F2", "--status", "confirmed", "--note", "open"])
            (wd2 / "rev2-author.json").write_text(json.dumps([
                {"id": "F1", "action": "disagree", "evidence": "a.py:1", "note": "rebuttal"},
            ]))
            ledger.main(["rev-start", str(wd2), "--head", "h2", "--delta-files", "a.py,b.py", "--author-json", str(wd2 / "rev2-author.json")])
            # Misplace F1 into rev2-verify.json and omit rev2-verify-deep.json
            (wd2 / "rev2-verify.json").write_text(json.dumps([
                {"id": "F1", "head": "h2", "verdict": "fixed", "evidence": "a.py:1", "note": "wrong packet"},
                {"id": "F2", "head": "h2", "verdict": "fixed", "evidence": "b.py:2", "note": "ok"},
            ]))
        err_d = io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err_d):
            ledger.main(["verify-ingest", str(wd2), "--rev", "2"])
            st_d_path = wd2 / "st_d.json"
            ledger.main(["export-state", str(wd2), "--out", str(st_d_path), "--cycle", "2", "--max-cycles", "4"])
        self.assertIn("belongs to packet 'rev2-verify-deep.json'", err_d.getvalue())
        self.assertIn("missing from rev 2 verifier output (rev2-verify-deep.json)", err_d.getvalue())
        st_d = json.loads(st_d_path.read_text())
        self.assertEqual((st_d["verdict"], st_d["turn"]), ("needs_human", "human"))

    def test_interrupted_revision_carries_forward_unverified_checks(self):
        # Exact reproducer for interrupted rev3 -> rev4 --delta-files README.md -> double interruption -> rev5
        self.run_cmd("init", "--base", "b1", "--head", "H1", "--target", "PR", "--panel", PANEL)
        f2 = self.f("guarded thing", file="b.py", line=5, severity="high")
        f2["evidence"] = "guard.py:5 checks caller"
        self.write("r1-find-bug-hunter.json", [
            self.f("bug one", file="a.py", line=10, severity="high"),
            f2,
        ])
        self.run_cmd("ingest", "--round", "1", "--phase", "find")
        self.run_cmd("resolve", "F1", "--status", "confirmed", "--note", "open")
        self.run_cmd("resolve", "F2", "--status", "rejected", "--note", "guarded in guard.py:5")

        # Rev 2 at H2: fix F1 cleanly
        self.run_cmd("rev-start", "--head", "H2", "--delta-files", "a.py")
        self.write("rev2-verify.json", [{"id": "F1", "head": "H2", "verdict": "fixed", "evidence": "a.py:10", "note": "fixed"}])
        self.run_cmd("verify-ingest", "--rev", "2")

        # Rev 3 at H3 touches a.py and guard.py -> schedules F1 (recheck_fixed) & F2 (stale_rejection); interrupt before verify-ingest
        self.run_cmd("rev-start", "--head", "H3", "--delta-files", "a.py,guard.py")
        with self.assertRaises(SystemExit) as cm_r3:
            self.run_cmd("export-state", "--out", str(self.wd / "r3.json"), "--cycle", "2", "--max-cycles", "4")
        self.assertIn("export-state rejected", str(cm_r3.exception))

        # Rev 4 at H4 only touches unrelated README.md -> must carry F1 and F2 forward!
        out4 = self.run_cmd("rev-start", "--head", "H4", "--delta-files", "README.md")
        self.assertIn("carrying forward 2 unverified check(s) from rev 3: F1, F2", out4)
        self.assertNotIn("nothing to verify", out4)
        pkt4 = json.loads((self.wd / "rev4-packet-verify.json").read_text())
        by_id4 = {p["id"]: p for p in pkt4}
        self.assertEqual((by_id4["F1"]["check_kind"], by_id4["F1"]["carried_forward_from_rev"], by_id4["F1"]["head"]), ("recheck_fixed", 3, "H4"))
        self.assertEqual((by_id4["F2"]["check_kind"], by_id4["F2"]["carried_forward_from_rev"], by_id4["F2"]["head"]), ("stale_rejection", 3, "H4"))
        with self.assertRaises(SystemExit) as cm_r4:
            self.run_cmd("export-state", "--out", str(self.wd / "r4.json"), "--cycle", "2", "--max-cycles", "4")
        self.assertIn("export-state rejected", str(cm_r4.exception))

        # Double interruption: Rev 5 at H5 touches docs.md -> still carries both forward; empty verify-ingest disputes both -> needs_human
        out5 = self.run_cmd("rev-start", "--head", "H5", "--delta-files", "docs.md")
        self.assertIn("carrying forward 2 unverified check(s) from rev 4: F1, F2", out5)
        pkt5 = json.loads((self.wd / "rev5-packet-verify.json").read_text())
        self.assertEqual(sorted(p["id"] for p in pkt5), ["F1", "F2"])
        self.assertTrue(all(p["head"] == "H5" for p in pkt5))

        self.run_cmd("verify-ingest", "--rev", "5")
        st5_path = self.wd / "st5.json"
        self.run_cmd("export-state", "--out", str(st5_path), "--cycle", "2", "--max-cycles", "4")
        st5 = json.loads(st5_path.read_text())
        self.assertEqual((st5["verdict"], st5["turn"]), ("needs_human", "human"))

        # Completion after carry-forward: fresh workdir completes Rev 4 checks on H4 -> ship
        wd2 = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, wd2)
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            ledger.main(["init", str(wd2), "--base", "b1", "--head", "H1", "--target", "PR", "--panel", PANEL])
            (wd2 / "r1-find-bug-hunter.json").write_text(json.dumps([
                self.f("bug one", file="a.py", line=10, severity="high"),
                f2,
            ]))
            ledger.main(["ingest", str(wd2), "--round", "1", "--phase", "find"])
            ledger.main(["resolve", str(wd2), "F1", "--status", "confirmed", "--note", "open"])
            ledger.main(["resolve", str(wd2), "F2", "--status", "rejected", "--note", "guarded in guard.py:5"])
            ledger.main(["rev-start", str(wd2), "--head", "H2", "--delta-files", "a.py"])
            (wd2 / "rev2-verify.json").write_text(json.dumps([
                {"id": "F1", "head": "H2", "verdict": "fixed", "evidence": "a.py:10", "note": "fixed"}
            ]))
            ledger.main(["verify-ingest", str(wd2), "--rev", "2"])
            ledger.main(["rev-start", str(wd2), "--head", "H3", "--delta-files", "a.py,guard.py"])
            ledger.main(["rev-start", str(wd2), "--head", "H4", "--delta-files", "README.md"])
            (wd2 / "rev4-verify.json").write_text(json.dumps([
                {"id": "F1", "head": "H4", "verdict": "still_fixed", "evidence": "a.py:10", "note": "verified on H4"},
                {"id": "F2", "head": "H4", "verdict": "still_rejected", "evidence": "guard.py:5", "note": "guard intact on H4"},
            ]))
            ledger.main(["verify-ingest", str(wd2), "--rev", "4"])
            ship4_path = wd2 / "ship4.json"
            ledger.main(["export-state", str(wd2), "--out", str(ship4_path), "--cycle", "2", "--max-cycles", "4"])
        ship4 = json.loads(ship4_path.read_text())
        self.assertEqual((ship4["verdict"], ship4["turn"]), ("ship", "done"))
        led2 = json.loads((wd2 / "ledger.json").read_text())
        self.assertEqual((led2["findings"][0]["verification"]["rev"], led2["findings"][0]["verification"]["head"]), (4, "H4"))

    def test_fixed_finding_preserves_guide_proposals_and_corroborations(self):
        self.run_cmd("init", "--base", "b1", "--head", "H1", "--target", "PR", "--panel", PANEL)
        f1 = self.f("uses mktemp", file="a.py", line=10, severity="high")
        f1["evidence"] = "violates [F-007] at a.py:10"
        f1["guide"] = {
            "action": "propose",
            "scope": "shared",
            "target": "python",
            "title": "Avoid mktemp",
            "rule": "Use mkstemp",
        }
        self.write("r1-find-bug-hunter.json", [f1])
        self.run_cmd("ingest", "--round", "1", "--phase", "find")
        self.run_cmd("resolve", "F1", "--status", "confirmed", "--note", "open")

        props_r1 = self.led()["guide_proposals"]
        self.assertEqual(len(props_r1), 2)
        self.assertEqual(
            {(p["action"], p["target"], p["status"]) for p in props_r1},
            {("propose", "python", "proposed"), ("corroborate", "F-007", "proposed")},
        )

        # Rev 2 verifies F1 as fixed -> both explicit proposal and [F-007] corroboration must remain proposed
        self.run_cmd("rev-start", "--head", "H2", "--delta-files", "a.py")
        self.write("rev2-verify.json", [
            {"id": "F1", "head": "H2", "verdict": "fixed", "evidence": "a.py:10", "note": "switched to mkstemp"},
        ])
        self.run_cmd("verify-ingest", "--rev", "2")
        self.assertEqual(self.led()["findings"][0]["status"], "fixed")
        props_r2 = self.led()["guide_proposals"]
        self.assertEqual(len(props_r2), 2)
        self.assertTrue(all(p["status"] == "proposed" for p in props_r2))

        # export-state + import-state into fresh workdir preserves guide_proposals, next_guide_id, and guide_signals
        st_p = self.wd / "roundtrip_guide.json"
        self.run_cmd("export-state", "--out", str(st_p), "--cycle", "1", "--max-cycles", "3")
        wd2 = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, wd2)
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            ledger.main(["import-state", str(wd2), "--state-json", str(st_p)])
        led2 = json.loads((wd2 / "ledger.json").read_text())
        self.assertEqual(led2["next_guide_id"], 3)
        self.assertEqual(len(led2["guide_proposals"]), 2)
        self.assertTrue(any(s.get("target") == "python" for s in led2["findings"][0]["guide_signals"]))

    def test_withdrawn_rejects_stale_rev_rebuttal_and_recheck_reopens_on_still_open(self):
        self.run_cmd("init", "--base", "b1", "--head", "H1", "--target", "PR", "--panel", PANEL)
        self.write("r1-find-bug-hunter.json", [
            self.f("bug one", file="a.py", line=10, severity="high"),
            self.f("bug two", file="b.py", line=20, severity="high"),
            self.f("bug three", file="c.py", line=30, severity="high"),
        ])
        self.run_cmd("ingest", "--round", "1", "--phase", "find")
        self.run_cmd("resolve", "F1", "--status", "confirmed", "--note", "open")
        self.run_cmd("resolve", "F2", "--status", "confirmed", "--note", "open")
        self.run_cmd("resolve", "F3", "--status", "rejected", "--note", "looked safe")
        led = self.led()
        led["findings"][2]["owner"] = {"decision": "retract", "reason": "looked safe"}
        (self.wd / "ledger.json").write_text(json.dumps(led, indent=2))

        # Rev 2: F1 has disagree (deep packet), F2 has fixed (std packet)
        self.write("rev2-author.json", [
            {"id": "F1", "action": "disagree", "note": "intended"},
            {"id": "F2", "action": "fixed", "commit": "H2", "evidence": "b.py:20"},
        ])
        self.run_cmd("rev-start", "--head", "H2", "--delta-files", "a.py,b.py", "--author-json", str(self.wd / "rev2-author.json"))
        self.write("rev2-verify-deep.json", [
            {"id": "F1", "head": "H2", "verdict": "still_open", "evidence": "a.py:10", "note": "still buggy"},
        ])
        self.write("rev2-verify.json", [
            {"id": "F2", "head": "H2", "verdict": "fixed", "evidence": "b.py:20", "note": "patched"},
        ])
        self.run_cmd("verify-ingest", "--rev", "2")
        self.assertEqual(self.led()["findings"][1]["status"], "fixed")

        # Rev 3 (NO current-rev author-json): F1 withdrawn downgraded to disputed; F2 still_open reopens; F3 regressed clears retract owner
        self.run_cmd("rev-start", "--head", "H3", "--delta-files", "a.py,b.py,c.py")
        self.write("rev3-verify-deep.json", [
            {"id": "F1", "head": "H3", "verdict": "withdrawn", "evidence": "a.py:10", "note": "reconsidering rev2"},
        ])
        self.write("rev3-verify.json", [
            {"id": "F2", "head": "H3", "verdict": "still_open", "evidence": "b.py:20", "note": "reintroduced bug"},
            {"id": "F3", "head": "H3", "verdict": "regressed", "evidence": "c.py:30", "note": "guard removed"},
        ])
        out3 = self.run_cmd("verify-ingest", "--rev", "3")
        self.assertIn("lacks current-rev author rebuttal", out3)
        by_fid = {x["id"]: x for x in self.led()["findings"]}
        self.assertEqual(by_fid["F1"]["status"], "disputed")
        self.assertEqual(by_fid["F2"]["status"], "confirmed")
        self.assertEqual(by_fid["F3"]["status"], "confirmed")
        self.assertIsNone(by_fid["F3"]["owner"])

    def test_import_state_unwraps_gh_state_and_sorts_numeric_ids(self):
        inner_state = {
            "schema": 1,
            "kind": "review",
            "rev": 2,
            "base_sha": "b1",
            "head_sha": "h2",
            "prev_head_sha": "h1",
            "target": "PR",
            "min_severity": "medium",
            "panel": ["bug-hunter"],
            "next_id": 5,
            "next_guide_id": 2,
            "findings": [
                {
                    "id": "F10", "status": "confirmed", "severity": "high", "file": "c.py", "line": 3, "title": "tenth",
                    "owner": {"decision": "uphold", "reason": "real bug"},
                    "xref": [{"by": "concurrency", "stance": "endorse", "evidence": "c.py:3", "note": "agreed"}],
                    "guide_signals": [{"action": "propose", "scope": "repo", "target": "c", "rule": "do x"}],
                },
                {"id": "F2", "status": "confirmed", "severity": "high", "file": "b.py", "line": 2, "title": "second"},
                {"id": "F1", "status": "fixed", "severity": "high", "file": "a.py", "line": 1, "title": "first"},
            ],
            "tradeoffs": [{"finding": "F10", "with": "perf", "note": "keep safe"}],
            "guide_proposals": [{"id": "G3", "status": "proposed", "action": "propose", "scope": "repo", "target": "x", "rule": "r"}],
        }

        for wrapped in ({"payload": inner_state}, {"latest_review": {"payload": inner_state}}):
            wd_ok = Path(tempfile.mkdtemp())
            self.addCleanup(shutil.rmtree, wd_ok)
            st_p = self.wd / "wrapped.json"
            st_p.write_text(json.dumps(wrapped))
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                ledger.main(["import-state", str(wd_ok), "--state-json", str(st_p)])
            led_ok = json.loads((wd_ok / "ledger.json").read_text())
            self.assertEqual([x["id"] for x in led_ok["findings"]], ["F1", "F2", "F10"])
            self.assertEqual((led_ok["next_id"], led_ok["next_guide_id"]), (11, 4))
            self.assertEqual(led_ok["findings"][2]["owner"], {"decision": "uphold", "reason": "real bug"})
            self.assertEqual(len(led_ok["findings"][2]["xref"]), 1)
            self.assertEqual(len(led_ok["findings"][2]["guide_signals"]), 1)
            self.assertEqual(led_ok["tradeoffs"], inner_state["tradeoffs"])
            self.assertEqual(led_ok["guide_proposals"], inner_state["guide_proposals"])

        # Fail-closed validation on malformed owner, xref, tradeoffs, guide_proposals
        wd_guard = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, wd_guard)
        guard_file = wd_guard / "ledger.json"
        guard_file.write_text('{"keep": "intact"}\n')
        bad_cases = [
            {**inner_state, "findings": [{**inner_state["findings"][0], "owner": "bad-string"}]},
            {**inner_state, "findings": [{**inner_state["findings"][0], "xref": ["not-a-dict"]}]},
            {**inner_state, "tradeoffs": "not-a-list"},
            {**inner_state, "guide_proposals": [123]},
        ]
        for idx_bad, payload in enumerate(bad_cases):
            bp = self.wd / f"bad_imp_{idx_bad}.json"
            bp.write_text(json.dumps(payload))
            with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
                ledger.main(["import-state", str(wd_guard), "--state-json", str(bp)])
            self.assertEqual(guard_file.read_text(), '{"keep": "intact"}\n')

    def test_export_state_ships_with_minor_only_and_tier1_tier2_compaction(self):
        # Case A: Minor-only confirmed findings still ship when below min_severity floor, while preserving sanitized minor text
        self.run_cmd("init", "--base", "b1", "--head", "h1", "--target", "PR", "--min-severity", "medium", "--panel", PANEL)
        minor_f = self.f("nit wording", file="m.py", line=3, severity="low")
        minor_f["scenario"] = "minor detail"
        minor_f["evidence"] = "m.py:3"
        minor_f["suggested_fix"] = "reword"
        self.write("r1-find-style.json", [minor_f])
        self.run_cmd("ingest", "--round", "1", "--phase", "find")
        self.run_cmd("resolve", "F1", "--status", "confirmed", "--note", "minor")
        ship_p = self.wd / "minor_ship.json"
        self.run_cmd("export-state", "--out", str(ship_p))
        ship_st = json.loads(ship_p.read_text())
        self.assertEqual((ship_st["verdict"], ship_st["turn"]), ("ship", "done"))
        self.assertEqual(ship_st["findings"][0]["suggested_fix"], "reword")

        # Case B: Tier 1 compaction trims fixed finding/verification verbose text without setting state_compacted or dropping verification dict
        wd_t1 = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, wd_t1)
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            ledger.main(["init", str(wd_t1), "--base", "b1", "--head", "h1", "--target", "PR", "--panel", PANEL])
            (wd_t1 / "r1-find-bug-hunter.json").write_text(json.dumps([
                self.f("active bug", file="a.py", line=1, severity="high"),
                self.f("fixed bug", file="b.py", line=2, severity="high"),
            ]))
            ledger.main(["ingest", str(wd_t1), "--round", "1", "--phase", "find"])
            ledger.main(["resolve", str(wd_t1), "F1", "--status", "confirmed", "--note", "open"])
            ledger.main(["resolve", str(wd_t1), "F2", "--status", "confirmed", "--note", "open"])
        led1 = json.loads((wd_t1 / "ledger.json").read_text())
        led1["findings"][0]["scenario"] = "active-" + ("A" * 300)
        led1["findings"][1]["status"] = "fixed"
        led1["findings"][1]["scenario"] = "S" * 16000
        led1["findings"][1]["verification"] = {"rev": 2, "head": "h2", "verdict": "fixed", "evidence": "b.py:2", "note": "N" * 16000}
        (wd_t1 / "ledger.json").write_text(json.dumps(led1, indent=2))
        t1_out = wd_t1 / "t1.json"
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            ledger.main(["export-state", str(wd_t1), "--out", str(t1_out)])
        st1 = json.loads(t1_out.read_text())
        self.assertNotIn("state_compacted", st1)
        self.assertLessEqual(ledger._compact_bytes(st1), ledger.MAX_STATE_BYTES)
        by1 = {x["id"]: x for x in st1["findings"]}
        self.assertEqual(len(by1["F1"]["scenario"]), 307)
        self.assertIsInstance(by1["F2"]["verification"], dict)
        self.assertLessEqual(len(by1["F2"]["verification"]["note"]), 200)

        # Case C: Tier 2 drops fixed verification & xref, strips rejected details, and removes dropped guide proposals without Tier 3
        wd_t2 = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, wd_t2)
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            ledger.main(["init", str(wd_t2), "--base", "b1", "--head", "h1", "--target", "PR", "--panel", PANEL])
        led2 = json.loads((wd_t2 / "ledger.json").read_text())
        xref_items = [
            {"by": f"ang{j}", "stance": "endorse", "evidence": f"f{j}.py:1 " + ("E" * 170), "note": "N" * 190}
            for j in range(3)
        ]
        for i in range(1, 16):
            led2["findings"].append({
                "id": f"F{i}", "status": "fixed", "severity": "high", "file": f"f{i}.py", "line": i, "title": f"fixed {i}",
                "scenario": "S" * 150, "evidence": f"f{i}.py:{i} " + ("E" * 130), "suggested_fix": "F" * 150,
                "angles": ["bug-hunter"], "round_found": 1, "rev_found": 1, "resolution": "done", "judges": [],
                "xref": [dict(x) for x in xref_items], "owner": None, "guide_signals": [],
                "verification": {"rev": 2, "head": "h2", "verdict": "fixed", "evidence": "V" * 190, "note": "M" * 190},
                "author_response": None,
            })
        led2["findings"].append({
            "id": "F16", "status": "rejected", "severity": "high", "file": "rej.py", "line": 9, "title": "rej",
            "scenario": "RS" * 80, "evidence": "RE" * 80, "suggested_fix": "RF" * 80,
            "angles": ["bug-hunter"], "round_found": 1, "rev_found": 1, "resolution": "RR" * 95, "judges": [],
            "xref": [], "owner": None, "guide_signals": [], "verification": None, "author_response": None,
        })
        led2["next_id"] = 17
        led2["guide_proposals"] = [
            {"id": "G1", "status": "proposed", "action": "propose", "scope": "repo", "target": "t1", "rule": "keep"},
            {"id": "G2", "status": "dropped", "action": "propose", "scope": "repo", "target": "t2", "rule": "drop"},
        ]
        led2["next_guide_id"] = 3
        (wd_t2 / "ledger.json").write_text(json.dumps(led2, indent=2))
        t2_out = wd_t2 / "t2.json"
        err_t2 = io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err_t2):
            ledger.main(["export-state", str(wd_t2), "--out", str(t2_out)])
        self.assertEqual(err_t2.getvalue(), "")
        st2 = json.loads(t2_out.read_text())
        self.assertNotIn("state_compacted", st2)
        self.assertLessEqual(ledger._compact_bytes(st2), ledger.MAX_STATE_BYTES)
        self.assertIsNone(st2["findings"][0]["verification"])
        self.assertEqual(st2["findings"][0]["xref"], [])
        self.assertEqual(st2["rejected_files"]["F16"]["scenario"], "")
        self.assertEqual(st2["rejected_files"]["F16"]["evidence"], "")
        self.assertEqual(st2["rejected_files"]["F16"]["suggested_fix"], "")
        self.assertEqual([g["id"] for g in st2["guide_proposals"]], ["G1"])

    def test_parse_patch_files_dev_null_and_verify_ingest_metadata_errors(self):
        patch_text = "\n".join([
            "diff --git a/new.py b/new.py",
            "new file mode 100644",
            "--- /dev/null",
            "+++ b/new.py",
            "@@ -0,0 +1 @@",
            "+x = 1",
            "diff --git a/old.py b/old.py",
            "deleted file mode 100644",
            "--- a/old.py",
            "+++ /dev/null",
            "@@ -1 +0,0 @@",
            "-y = 2",
            "diff --git a/src.py b/dst.py",
            "rename from src.py",
            "rename to dst.py",
            "--- a/tab.py\t2026-01-01",
            "+++ b/tab.py\t2026-01-02",
        ])
        self.assertEqual(ledger.parse_patch_files(patch_text), ["dst.py", "new.py", "old.py", "src.py", "tab.py"])

        self.run_cmd("init", "--base", "b1", "--head", "H1", "--target", "PR", "--panel", PANEL)
        self.write("r1-find-bug-hunter.json", [
            self.f("bug one", file="a.py", line=10, severity="high"),
            self.f("bug two", file="b.py", line=20, severity="high"),
        ])
        self.run_cmd("ingest", "--round", "1", "--phase", "find")
        self.run_cmd("resolve", "F1", "--status", "confirmed", "--note", "open")
        self.run_cmd("resolve", "F2", "--status", "confirmed", "--note", "open")
        self.run_cmd("rev-start", "--head", "H2", "--delta-files", "a.py,b.py")
        before_ledger = (self.wd / "ledger.json").read_text()

        # Wrong --rev vs active revision
        with self.assertRaises(SystemExit) as cm_rev:
            self.run_cmd("verify-ingest", "--rev", "9")
        self.assertIn("active revision is 2", str(cm_rev.exception))

        invalid_payloads = [
            ({"rev": 9, "results": [{"id": "F1", "head": "H2", "verdict": "fixed", "evidence": "a.py:10"}]}, "has rev 9"),
            ({"packet": "wrong.json", "results": [{"id": "F1", "head": "H2", "verdict": "fixed", "evidence": "a.py:10"}]}, "declares packet 'wrong.json'"),
            ([{"id": "F1", "rev": 9, "head": "H2", "verdict": "fixed", "evidence": "a.py:10"}], "has rev 9"),
            ([{"id": "F1", "packet": "wrong.json", "head": "H2", "verdict": "fixed", "evidence": "a.py:10"}], "declares packet 'wrong.json'"),
            ([{"id": "F1", "verdict": "fixed", "evidence": "a.py:10"}], "missing 'head'"),
            ([{"id": "F1", "head": "WRONG", "verdict": "fixed", "evidence": "a.py:10"}], "has head 'WRONG'"),
            ([
                {"id": "F1", "head": "H2", "verdict": "fixed", "evidence": "a.py:10"},
                {"id": "F1", "head": "H2", "verdict": "fixed", "evidence": "a.py:10"},
            ], "duplicate verdict for F1"),
        ]
        for payload, err_sub in invalid_payloads:
            self.write("rev2-verify.json", payload)
            with self.assertRaises(SystemExit) as cm_bad:
                self.run_cmd("verify-ingest", "--rev", "2")
            self.assertIn(err_sub, str(cm_bad.exception))
            self.assertEqual((self.wd / "ledger.json").read_text(), before_ledger)

    def test_merge_rejects_already_merged_and_preserves_ref_files_and_report_ids(self):
        self.run_cmd("init", "--base", "b1", "--head", "H1", "--target", "PR", "--min-severity", "medium", "--panel", PANEL)
        f2 = self.f("dup bug", file="b.py", line=20, severity="medium")
        f2["evidence"] = "see helper.py:5"
        self.write("r1-find-bug-hunter.json", [
            self.f("main bug", file="a.py", line=10, severity="high"),
            f2,
            self.f("minor issue", file="c.py", line=30, severity="low"),
            self.f("disputed issue", file="d.py", line=40, severity="high"),
        ])
        self.run_cmd("ingest", "--round", "1", "--phase", "find")
        led = self.led()
        led["findings"][1]["ref_files"] = ["extra.py"]
        (self.wd / "ledger.json").write_text(json.dumps(led, indent=2))

        self.run_cmd("merge", "F2", "--into", "F1")
        by_fid = {x["id"]: x for x in self.led()["findings"]}
        self.assertEqual(by_fid["F2"]["status"], "merged")
        self.assertTrue({"b.py", "extra.py"}.issubset(set(by_fid["F1"].get("ref_files") or [])))

        for src_id, dst_id in (("F2", "F3"), ("F3", "F2")):
            with self.assertRaises(SystemExit) as cm_m:
                self.run_cmd("merge", src_id, "--into", dst_id)
            self.assertIn("must not already have status 'merged'", str(cm_m.exception))

        self.run_cmd("resolve", "F1", "--status", "confirmed", "--note", "open")
        self.run_cmd("resolve", "F3", "--status", "confirmed", "--note", "minor")
        self.run_cmd("resolve", "F4", "--status", "disputed", "--note", "needs call")

        # Report at rev == 1 omits F-IDs on Minor and Disputed bullets
        self.run_cmd("report")
        rep1 = (self.wd / "report.md").read_text()
        self.assertIn("- [low] minor issue", rep1)
        self.assertNotIn("- F3 [low]", rep1)
        self.assertIn("- **disputed issue**", rep1)
        self.assertNotIn("- F4: **", rep1)

        # Report at rev > 1 prefixes F-IDs on Minor and Disputed bullets
        self.run_cmd("rev-start", "--head", "H2", "--delta-files", "x.py")
        self.run_cmd("report")
        rep2 = (self.wd / "report.md").read_text()
        self.assertIn("- F3 [low] minor issue", rep2)
        self.assertIn("- F4: **disputed issue**", rep2)

    def test_guide_finder_signal_survives_confirmed_and_drops_on_reject(self):
        f1 = self.f("uses mktemp", file="a.py", line=10, severity="high")
        f1["guide"] = {
            "action": "propose",
            "scope": "shared",
            "target": "python",
            "title": "Avoid tempfile.mktemp",
            "rule": "Use mkstemp() or TemporaryDirectory() instead of mktemp()",
            "why": "mktemp has a TOCTOU race between name check and file creation",
        }
        f2 = self.f("bad helper", file="b.py", line=20, severity="high")
        f2["guide"] = {
            "action": "propose",
            "scope": "repo",
            "target": "style",
            "title": "Dropped rule",
            "rule": "Should disappear when finding is rejected",
        }
        f3 = self.f("minor nit", file="c.py", line=30, severity="nit")
        f3["guide"] = {
            "action": "propose",
            "scope": "repo",
            "target": "style",
            "title": "Dropped lowsev rule",
            "rule": "Should disappear when lowsev refuter rejects",
        }
        self.write("r1-find-bug-hunter.json", [f1, f2, f3])
        self.run_cmd("ingest", "--round", "1", "--phase", "find")
        self.assertEqual(self.led()["guide_proposals"], [])  # pending findings don't emit proposals yet

        self.run_cmd("route", "--round", "1")
        self.write("r1-refute-correctness-reliability.json", [
            {"id": "F1", "stance": "endorse", "evidence": "a.py:10"},
            {"id": "F2", "stance": "refute", "evidence": "b.py:20", "note": "guarded"},
        ])
        self.write("r1-refute-lowsev.json", [
            {"id": "F3", "stance": "refute", "evidence": "c.py:30", "note": "not a trap"},
        ])
        self.run_cmd("ingest", "--round", "1", "--phase", "refute")
        self.run_cmd("triage", "--round", "1")

        # F1 confirmed -> G1 surviving; F2 pending owner; F3 rejected in lowsev batch
        props = self.led()["guide_proposals"]
        self.assertEqual(len(props), 1)
        self.assertEqual((props[0]["id"], props[0]["status"], props[0]["scope"]), ("G1", "proposed", "shared"))

        # Owner retracts F2 -> F2's guide signal still doesn't survive
        self.write("r1-owner-bug-hunter.json", [{"id": "F2", "decision": "retract", "reason": "false positive"}])
        self.run_cmd("ingest", "--round", "1", "--phase", "owner")
        self.assertEqual(len([g for g in self.led()["guide_proposals"] if g["status"] == "proposed"]), 1)

        # If F1 is later resolved rejected by planner, G1 auto-drops
        self.run_cmd("resolve", "F1", "--status", "rejected", "--note", "false alarm")
        self.assertEqual(self.led()["guide_proposals"][0]["status"], "dropped")

    def test_guide_refuter_and_owner_survival_gating(self):
        f1 = self.f("print in CLI", file="cli.py", line=12, severity="medium")
        f2 = self.f("wrong lock", file="store.py", line=40, severity="high")
        f3 = self.f("uncertain timeout", file="net.py", line=5, severity="high")
        self.write("r1-find-style.json", [f1])
        self.write("r1-find-concurrency.json", [f2, f3])
        self.run_cmd("ingest", "--round", "1", "--phase", "find")
        by_file = {f["file"]: f["id"] for f in self.led()["findings"]}
        cli_id, store_id, net_id = by_file["cli.py"], by_file["store.py"], by_file["net.py"]
        self.run_cmd("route", "--round", "1")

        # cli.py refuted WITH citation and clarify -> owner retracts (stands -> survives)
        # store.py refuted WITHOUT citation (abstain -> refuter guide ignored) + refuted WITH citation -> owner upholds unmodified (dropped)
        # net.py refuted -> owner unsure (dropped until resolved)
        self.write("r1-refute-correctness-reliability.json", [
            {
                "id": cli_id,
                "stance": "refute",
                "evidence": "cli.py:12 --json stdout",
                "note": "intentional CLI output",
                "guide": {
                    "action": "clarify",
                    "scope": "repo",
                    "target": "house.md#HOUSE-1",
                    "rule": "Structured CLI stdout (--json) uses print/sys.stdout; use logging for diagnostics.",
                },
            },
            {
                "id": store_id,
                "stance": "refute",
                "evidence": "",  # uncited -> abstain! guide must be ignored
                "note": "looks fine",
                "guide": {"action": "dispute", "scope": "repo", "target": "F-009", "rule": "ignore me"},
            },
            {
                "id": net_id,
                "stance": "refute",
                "evidence": "net.py:5",
                "note": "maybe intended",
            },
        ])
        self.write("r1-refute-bug-hunter.json", [
            {
                "id": store_id,
                "stance": "refute",
                "evidence": "store.py:40",
                "note": "thought lock covered it",
                "guide": {"action": "clarify", "scope": "repo", "target": "F-010", "rule": "dropped on uphold"},
            },
        ])
        self.run_cmd("ingest", "--round", "1", "--phase", "refute")
        self.run_cmd("triage", "--round", "1")

        self.write("r1-owner-style.json", [{"id": cli_id, "decision": "retract", "reason": "intentional stdout"}])
        self.write("r1-owner-concurrency.json", [
            {"id": store_id, "decision": "uphold", "reason": "lock is wrong line"},
            {
                "id": net_id,
                "decision": "unsure",
                "reason": "needs product input",
                "guide": {"action": "clarify", "scope": "repo", "target": "F-011", "rule": "wait until resolved"},
            },
        ])
        self.run_cmd("ingest", "--round", "1", "--phase", "owner")

        proposed = [g for g in self.led()["guide_proposals"] if g["status"] == "proposed"]
        self.assertEqual([(g["action"], g["target"]) for g in proposed], [("clarify", "house.md#HOUSE-1")])
        self.assertEqual(proposed[0]["finding_ids"], [cli_id])

        # Now test owner amend: refuter clarify on F4 stands when owner amends
        f4 = self.f("missing annotation", file="api.py", line=8, severity="medium")
        self.write("r2-find-style.json", [f4])
        self.run_cmd("ingest", "--round", "2", "--phase", "find")
        api_id = next(f["id"] for f in self.led()["findings"] if f["file"] == "api.py")
        self.run_cmd("route", "--round", "2")
        self.write("r2-refute-correctness-reliability.json", [
            {
                "id": api_id,
                "stance": "refute",
                "evidence": "api.py:8 private helper",
                "note": "private function",
                "guide": {
                    "action": "clarify",
                    "scope": "shared",
                    "target": "python.md#PY-1",
                    "rule": "Private _helpers do not require return annotations when trivial.",
                },
            }
        ])
        self.run_cmd("ingest", "--round", "2", "--phase", "refute")
        self.run_cmd("triage", "--round", "2")
        self.write("r2-owner-style.json", [
            {
                "id": api_id,
                "decision": "amend",
                "reason": "scope to exported functions",
                "amended": {"severity": "low"},
                "guide": {
                    "action": "corroborate",
                    "scope": "shared",
                    "target": "python.md#PY-1",
                },
            }
        ])
        self.run_cmd("ingest", "--round", "2", "--phase", "owner")
        proposed = [g for g in self.led()["guide_proposals"] if g["status"] == "proposed"]
        targets = {(g["action"], g["target"]) for g in proposed}
        self.assertIn(("clarify", "python.md#PY-1"), targets)
        self.assertIn(("corroborate", "python.md#PY-1"), targets)

    def test_guide_merge_preserves_signals_and_auto_corroborates_f_ids(self):
        f1 = self.f("non-line frontmatter", file="skills/a/SKILL.md", line=3, severity="medium")
        f1["evidence"] = "skills/a/SKILL.md:3 violates F-006"
        f2 = self.f("dup finding without guide", file="skills/a/SKILL.md", line=3, severity="medium")
        f2["guide"] = {"action": "propose", "scope": "repo", "target": "skills", "title": "Check SKILL.md", "rule": "Validate frontmatter"}
        self.write("r1-find-style.json", [f1])
        self.write("r1-find-bug-hunter.json", [f2])
        self.run_cmd("ingest", "--round", "1", "--phase", "find")
        # Both merged into F1 by ingest; let's also add F2 elsewhere and merge via L merge
        f3 = self.f("another F-006 hit", file="skills/b/SKILL.md", line=9, severity="medium")
        f3["evidence"] = "skills/b/SKILL.md:9 also touches F-006 and review finding F1"
        f4 = self.f("explicit dispute on F-007", file="scripts/x.py", line=15, severity="medium")
        f4["evidence"] = "scripts/x.py:15 mentions F-007"
        f4["guide"] = {"action": "dispute", "scope": "repo", "target": "F-007", "rule": "F-007 updated"}
        f5 = self.f("merge target", file="scripts/y.py", line=2, severity="medium")
        f5["guide"] = {"action": "propose", "scope": "repo", "target": "installer", "title": "Merged rule", "rule": "Keep links relative"}
        self.write("r2-find-quality.json", [f3, f4, f5])
        self.run_cmd("ingest", "--round", "2", "--phase", "find")
        self.run_cmd("merge", "F4", "--into", "F2")

        for fid in ("F1", "F2", "F3"):
            self.run_cmd("resolve", fid, "--status", "confirmed", "--note", "verified")

        proposals = [g for g in self.led()["guide_proposals"] if g["status"] == "proposed"]
        # F-006 auto-corroborated once across F1 + F2; F1 (review ID) ignored;
        # F-007 NOT auto-corroborated because explicit dispute targets F-007;
        # merged F4's propose preserved on F2!
        by_target = {(g["action"], g["target"]): g for g in proposals}
        self.assertIn(("corroborate", "F-006"), by_target)
        self.assertEqual(by_target[("corroborate", "F-006")]["finding_ids"], ["F1", "F2"])
        self.assertNotIn(("corroborate", "F-007"), by_target)
        self.assertIn(("dispute", "F-007"), by_target)
        self.assertIn(("propose", "installer"), by_target)
        self.assertNotIn(("corroborate", "F1"), by_target)

    def test_guide_cli_status_and_report_sections(self):
        # Empty report still includes the section with None.
        self.run_cmd("report")
        empty_rep = (self.wd / "report.md").read_text()
        self.assertIn("## Style & best-practice guide updates\nNone.", empty_rep)

        f1 = self.f("race on shared dict", file="svc/cache.py", line=14, severity="high")
        f1["guide"] = {
            "action": "propose",
            "scope": "repo",
            "target": "concurrency",
            "title": "Guard cache dict",
            "rule": "Wrap cache mutations in self._lock",
            "why": "Avoid lost updates across worker threads",
        }
        self.write("r1-find-concurrency.json", [f1])
        self.run_cmd("ingest", "--round", "1", "--phase", "find")
        self.run_cmd("resolve", "F1", "--status", "confirmed", "--note", "ok")

        out_list = self.run_cmd("guide", "list")
        self.assertIn("G1 [proposed|repo|propose] target=concurrency (from F1): Guard cache dict", out_list)

        self.run_cmd("guide", "edit", "G1", "--title", "Guard shared cache")
        self.run_cmd("guide", "add", "--action", "propose", "--scope", "shared", "--target", "python",
                     "--title", "Use mkstemp", "--rule", "Prefer mkstemp over mktemp",
                     "--why", "Avoid temp race", "--tradeoff", "F1 vs performance")
        self.run_cmd("guide", "add", "--action", "propose", "--scope", "repo", "--target", "style",
                     "--title", "Drop me", "--rule", "Use ruff")
        self.run_cmd("guide", "drop", "G3", "--reason", "linter already checks")

        # Manual drop persists across re-sync; manual edit persists too
        self.assertNotIn("G3", self.run_cmd("guide", "list"))
        self.assertIn("G3 [dropped", self.run_cmd("guide", "list", "--all"))
        self.assertIn("Guard shared cache", self.run_cmd("guide", "list"))

        status_out = self.run_cmd("status")
        self.assertIn("guide proposals: 2 surviving (1 repo, 1 shared)", status_out)
        self.assertIn("converged", status_out.splitlines()[-1])

        self.run_cmd("report")
        rep = (self.wd / "report.md").read_text()
        self.assertIn("## Style & best-practice guide updates", rep)
        self.assertIn("### Repo guide", rep)
        self.assertIn("### Shared guide (`ai-common`)", rep)
        self.assertIn("**G1** `[propose -> concurrency]` **Guard shared cache**", rep)
        self.assertIn("**G2** `[propose -> python]` **Use mkstemp** (trade-off: F1 vs performance)", rep)
        self.assertNotIn("G3", rep)

        self.run_cmd("guide", "mark-applied", "G1", "--note", "ctx #42")
        self.assertNotIn("G1", self.run_cmd("guide", "list"))
        self.assertIn("G1 [applied", self.run_cmd("guide", "list", "--all"))

        # Partial approval report scopes pending line and shows Already applied
        self.run_cmd("report")
        partial_rep = (self.wd / "report.md").read_text()
        self.assertIn("the items listed below have not been modified", partial_rep)
        self.assertIn("### Already applied", partial_rep)
        self.assertIn("**G1** `[propose -> concurrency]` (ctx #42)", partial_rep)
        self.assertIn("**G2** `[propose -> python]`", partial_rep)

        # Full approval report does not deny changes or fall back to None.
        self.run_cmd("guide", "mark-applied", "G2", "--note", "PR #99")
        self.run_cmd("report")
        full_rep = (self.wd / "report.md").read_text()
        self.assertNotIn("have not been modified", full_rep)
        self.assertIn("### Already applied", full_rep)
        self.assertIn("**G2** `[propose -> python]` (PR #99)", full_rep)

    def test_guide_edit_validates_action_requirements(self):
        self.run_cmd("guide", "add", "--action", "corroborate", "--scope", "repo",
                     "--target", "F-006", "--title", "Corroborate F-006")
        with self.assertRaises(SystemExit):
            self.run_cmd("guide", "edit", "G1", "--action", "supersede")
        g1 = self.led()["guide_proposals"][0]
        self.assertEqual(g1["action"], "corroborate")
        self.assertFalse(g1["manual_edit"])

    def test_array_evidence_normalizes_cleanly(self):
        f1 = self.f("array evidence", file="a.py", line=10, severity="high")
        f1["evidence"] = ["a.py:10", "violates F-006"]
        f2 = self.f("array evidence dup", file="a.py", line=10, severity="high")
        f2["evidence"] = ["a.py:10", "second ref"]
        self.write("r1-find-style.json", [f1])
        self.write("r1-find-bug-hunter.json", [f2])
        self.run_cmd("ingest", "--round", "1", "--phase", "find")
        self.run_cmd("resolve", "F1", "--status", "confirmed", "--note", "ok")
        self.run_cmd("report")
        proposals = [g for g in self.led()["guide_proposals"] if g["status"] == "proposed"]
        self.assertEqual([(g["action"], g["target"]) for g in proposals], [("corroborate", "F-006")])

    def test_explicit_dispute_suppresses_auto_corroborate_across_findings(self):
        f1 = self.f("cites F-006", file="a.py", line=10, severity="medium")
        f1["evidence"] = "a.py:10 per F-006"
        f2 = self.f("disputes F-006", file="b.py", line=20, severity="medium")
        f2["evidence"] = "b.py:20"
        f2["guide"] = {"action": "dispute", "scope": "repo", "target": "F-006", "rule": "F-006 is obsolete"}
        self.write("r1-find-quality.json", [f1, f2])
        self.run_cmd("ingest", "--round", "1", "--phase", "find")
        self.run_cmd("resolve", "F1", "--status", "confirmed", "--note", "ok")
        self.run_cmd("resolve", "F2", "--status", "confirmed", "--note", "ok")
        proposals = [g for g in self.led()["guide_proposals"] if g["status"] == "proposed"]
        self.assertEqual([(g["action"], g["target"]) for g in proposals], [("dispute", "F-006")])

    def test_conflict_signal_dropped_when_owner_upholds_unmodified(self):
        f1 = self.f("cache check", file="store.py", line=12, severity="high")
        self.write("r1-find-concurrency.json", [f1])
        self.run_cmd("ingest", "--round", "1", "--phase", "find")
        self.run_cmd("route", "--round", "1")
        self.write("r1-refute-correctness-reliability.json", [
            {"id": "F1", "stance": "refute", "evidence": "store.py:12", "note": "guarded"},
        ])
        self.write("r1-refute-bug-hunter.json", [
            {
                "id": "F1",
                "stance": "conflict",
                "evidence": "store.py:15",
                "note": "lock hurts throughput",
                "conflicts_with": "performance",
                "guide": {"action": "dispute", "scope": "repo", "target": "F-012", "rule": "drop on uphold"},
            },
        ])
        self.run_cmd("ingest", "--round", "1", "--phase", "refute")
        self.run_cmd("triage", "--round", "1")
        self.write("r1-owner-concurrency.json", [{"id": "F1", "decision": "uphold", "reason": "lock is missing"}])
        self.run_cmd("ingest", "--round", "1", "--phase", "owner")
        self.assertEqual([g for g in self.led()["guide_proposals"] if g["status"] == "proposed"], [])

    def test_merge_preserves_copied_owner_clarification(self):
        f1 = self.f("independent confirm", file="x.py", line=10, severity="high")
        f2 = self.f("owner amended dup", file="y.py", line=20, severity="high")
        self.write("r1-find-bug-hunter.json", [f1])
        self.write("r1-find-style.json", [f2])
        self.run_cmd("ingest", "--round", "1", "--phase", "find")
        self.run_cmd("route", "--round", "1")
        self.write("r1-refute-correctness-reliability.json", [
            {"id": "F1", "stance": "endorse", "evidence": "x.py:10"},
            {"id": "F2", "stance": "refute", "evidence": "y.py:20", "note": "edge case"},
        ])
        self.run_cmd("ingest", "--round", "1", "--phase", "refute")
        self.run_cmd("triage", "--round", "1")
        self.write("r1-owner-style.json", [
            {
                "id": "F2",
                "decision": "amend",
                "reason": "narrow scope",
                "amended": {"severity": "medium"},
                "guide": {"action": "clarify", "scope": "repo", "target": "house.md#HOUSE-1", "rule": "Only apply to lib code"},
            }
        ])
        self.run_cmd("ingest", "--round", "1", "--phase", "owner")
        self.run_cmd("merge", "F2", "--into", "F1")
        proposals = [g for g in self.led()["guide_proposals"] if g["status"] == "proposed"]
        self.assertEqual([(g["action"], g["target"]) for g in proposals], [("clarify", "house.md#HOUSE-1")])

    def test_status_and_report_acquire_ledger_lock(self):
        self.assertTrue({"status", "report"}.issubset(ledger.LOCKED_MUTATING_CMDS))
        self.seed()
        self.run_cmd("resolve", "F1", "--status", "confirmed", "--note", "lock check")
        with mock.patch.object(ledger, "_ledger_lock", wraps=ledger._ledger_lock) as lock_spy:
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                ledger.main(["status", str(self.wd)])
                ledger.main(["report", str(self.wd)])
        self.assertEqual(lock_spy.call_count, 2)
        self.assertEqual(lock_spy.call_args_list[0].args[0], self.wd)
        self.assertEqual(lock_spy.call_args_list[1].args[0], self.wd)


    def test_export_state_default_max_cycles_is_ten(self):
        self.seed()
        self.run_cmd("resolve", "F1", "--status", "confirmed", "--note", "confirmed")
        p3, p10 = self.wd / "c3.json", self.wd / "c10.json"
        self.run_cmd("export-state", "--out", str(p3), "--cycle", "3")
        self.run_cmd("export-state", "--out", str(p10), "--cycle", "10")
        s3, s10 = json.loads(p3.read_text()), json.loads(p10.read_text())
        self.assertEqual(s3["max_cycles"], 10)
        self.assertEqual((s3["verdict"], s3["turn"]), ("fix first", "author"))
        self.assertEqual((s10["verdict"], s10["turn"]), ("needs_human", "human"))

    def test_record_run_and_export_telemetry_per_revision(self):
        self.run_cmd(
            "init", "--base", "abc1234", "--head", "def5678",
            "--target", "PR #1", "--panel", "correctness-reliability,bug-hunter,quality",
            "--model", "gpt-6.2-sol",
        )
        batch = json.dumps([
            {"role": "finder", "angle": "bug-hunter", "tier": "deep", "model": "gpt-6.2-sol", "effort": "high", "usd": 0.125, "input_tokens": 12000, "output_tokens": 1500},
            {"role": "finder", "angle": "quality", "tier": "standard", "model": "gpt-6.2-terra", "effort": "medium", "usd": 0.04},
            {"role": "refuter", "angle": "bug-hunter", "tier": "standard", "model": "gpt-6.2-terra", "effort": "medium", "usd": 0.02},
            {"role": "refuter", "angle": "bug-hunter", "tier": "standard", "model": "gpt-6.2-terra", "effort": "medium", "usd": 0.03},
            # Secret-like model name should be stripped (role still recorded without secret)
            {"role": "owner", "angle": "security", "tier": "deep", "model": "sk-secret-key-123"},
        ])
        self.run_cmd("record-run", "--round", "1", "--batch", batch)
        self.run_cmd(
            "record-run", "--role", "arbiter", "--tier", "deep", "--model", "claude-opus-5-5",
            "--effort", "high", "--usd", "0.08", "--input-tokens", "5000", "--output-tokens", "800",
        )

        # Report should include Models & roles line
        rep = self.wd / "report.md"
        self.run_cmd("report", "--out", str(rep))
        rep_text = rep.read_text()
        self.assertIn("**Models & roles:**", rep_text)
        self.assertIn("gpt-6.2-sol", rep_text)
        self.assertIn("refuter:bug-hunter x2", rep_text)
        self.assertNotIn("sk-secret-key-123", rep_text)

        # Export state for rev 1
        s1_path = self.wd / "state-rev1.json"
        self.run_cmd("export-state", "--out", str(s1_path), "--cycle", "1")
        s1 = json.loads(s1_path.read_text())
        tel = s1["telemetry"]
        self.assertEqual(tel["planner_model"], "gpt-6.2-sol")
        self.assertEqual(tel["models"], ["gpt-6.2-sol", "gpt-6.2-terra", "claude-opus-5-5"])
        roles = tel["roles"]
        ref_row = next(r for r in roles if r["role"] == "refuter")
        self.assertEqual(ref_row["count"], 2)
        self.assertAlmostEqual(ref_row["usd"], 0.05)
        owner_row = next(r for r in roles if r["role"] == "owner")
        self.assertNotIn("model", owner_row)

        # Rev 2 should scope telemetry strictly to rev 2
        self.run_cmd("rev-start", "--head", "9999aaa", "--model", "gemini-4-neon")
        self.run_cmd("record-run", "--role", "verifier", "--tier", "deep", "--model", "gemini-4-neon")
        s2_path = self.wd / "state-rev2.json"
        self.run_cmd("export-state", "--out", str(s2_path), "--cycle", "2")
        s2 = json.loads(s2_path.read_text())
        self.assertEqual(s2["telemetry"]["planner_model"], "gemini-4-neon")
        self.assertEqual(s2["telemetry"]["models"], ["gemini-4-neon"])
        self.assertEqual([r["role"] for r in s2["telemetry"]["roles"]], ["planner", "verifier"])

    def test_placeholder_models_rejected_and_env_or_inherit_resolved(self):
        import os
        # 1. Placeholder models are rejected and warned; env var fills concrete planner model
        sub_env = self.wd / "env-fallback"
        sub_env.mkdir()
        prev = {k: os.environ.get(k) for k in ledger._MODEL_ENV_VARS}
        try:
            for k in ledger._MODEL_ENV_VARS:
                os.environ.pop(k, None)
            os.environ["ANTHROPIC_MODEL"] = "claude-opus-4-6"
            err = io.StringIO()
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
                ledger.main([
                    "init", str(sub_env), "--base", "abc1234", "--head", "def5678",
                    "--target", "PR #10", "--panel", "bug-hunter", "--model", "runtime-selected",
                ])
                ledger.main([
                    "record-run", str(sub_env), "--round", "1", "--batch", json.dumps([
                        {"role": "finder", "angle": "bug-hunter", "tier": "deep", "model": "inherit"},
                        {"role": "refuter", "angle": "bug-hunter", "tier": "standard", "model": "runtime-selected"},
                    ]),
                ])
                out_p = sub_env / "state.json"
                ledger.main(["export-state", str(sub_env), "--out", str(out_p), "--cycle", "1"])
            self.assertIn("runtime-selected", err.getvalue())
            tel = json.loads(out_p.read_text())["telemetry"]
            self.assertEqual(tel["planner_model"], "claude-opus-4-6")
            self.assertEqual(tel["models"], ["claude-opus-4-6"])
            finder_row = next(r for r in tel["roles"] if r["role"] == "finder")
            self.assertEqual(finder_row["model"], "claude-opus-4-6")
            refuter_row = next(r for r in tel["roles"] if r["role"] == "refuter")
            self.assertNotIn("model", refuter_row)
        finally:
            for k, v in prev.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

        # 2. Mixed-revision batch resolves inherited models using each row's effective revision
        sub_mixed = self.wd / "mixed-rev-inherit"
        sub_mixed.mkdir()
        with contextlib.redirect_stdout(io.StringIO()):
            ledger.main([
                "init", str(sub_mixed), "--base", "abc1234", "--head", "def5678",
                "--target", "PR #11", "--panel", "bug-hunter,quality", "--model", "gpt-6.2-sol",
            ])
            ledger.main([
                "rev-start", str(sub_mixed), "--head", "9999aaa", "--model", "gemini-4-neon",
            ])
            ledger.main([
                "record-run", str(sub_mixed), "--round", "1", "--batch", json.dumps([
                    {"rev": 1, "role": "finder", "angle": "bug-hunter", "model": "inherit"},
                    {"rev": 2, "role": "finder", "angle": "quality", "model": "inherit"},
                    {"role": "refuter", "angle": "quality", "model": "inherit"},
                ]),
            ])
        led_mixed = ledger.load(sub_mixed)
        rev1_tel = ledger._build_rev_telemetry(led_mixed, 1)
        rev2_tel = ledger._build_rev_telemetry(led_mixed, 2)
        self.assertEqual(rev1_tel["planner_model"], "gpt-6.2-sol")
        self.assertEqual(rev1_tel["models"], ["gpt-6.2-sol"])
        rev1_finder = next(r for r in rev1_tel["roles"] if r["role"] == "finder")
        self.assertEqual(rev1_finder["model"], "gpt-6.2-sol")
        self.assertEqual(rev2_tel["planner_model"], "gemini-4-neon")
        self.assertEqual(rev2_tel["models"], ["gemini-4-neon"])
        rev2_finder = next(r for r in rev2_tel["roles"] if r["role"] == "finder")
        rev2_refuter = next(r for r in rev2_tel["roles"] if r["role"] == "refuter")
        self.assertEqual(rev2_finder["model"], "gemini-4-neon")
        self.assertEqual(rev2_refuter["model"], "gemini-4-neon")

    def test_partial_usage_not_merged_with_complete_totals_both_orders(self):
        for order_idx, batch_items in enumerate([
            [
                {"role": "finder", "angle": "bug-hunter", "tier": "deep", "model": "gpt-6.2-sol", "usd": 0.05},
                {"role": "finder", "angle": "bug-hunter", "tier": "deep", "model": "gpt-6.2-sol"},
            ],
            [
                {"role": "finder", "angle": "bug-hunter", "tier": "deep", "model": "gpt-6.2-sol"},
                {"role": "finder", "angle": "bug-hunter", "tier": "deep", "model": "gpt-6.2-sol", "usd": 0.05},
            ],
        ]):
            sub_wd = self.wd / f"order-{order_idx}"
            sub_wd.mkdir()
            with contextlib.redirect_stdout(io.StringIO()):
                ledger.main(["init", str(sub_wd), "--base", "abc1234", "--head", "def5678", "--target", "PR #2", "--panel", "bug-hunter"])
                ledger.main(["record-run", str(sub_wd), "--round", "1", "--batch", json.dumps(batch_items)])
                out_p = sub_wd / "state.json"
                ledger.main(["export-state", str(sub_wd), "--out", str(out_p), "--cycle", "1"])
            tel = json.loads(out_p.read_text())["telemetry"]
            self.assertEqual(len(tel["roles"]), 2)
            with_usd = [r for r in tel["roles"] if "usd" in r]
            without_usd = [r for r in tel["roles"] if "usd" not in r]
            self.assertEqual(len(with_usd), 1)
            self.assertEqual(len(without_usd), 1)
            self.assertNotIn("count", with_usd[0])
            self.assertNotIn("count", without_usd[0])
            self.assertAlmostEqual(with_usd[0]["usd"], 0.05)

    def test_export_state_trims_telemetry_before_compacting_active_evidence(self):
        self.run_cmd("init", "--base", "abc1234", "--head", "def5678", "--target", "PR #3", "--panel", "bug-hunter,quality")
        # Create confirmed findings whose total serialized size sits just below MAX_STATE_BYTES (28KB)
        ev_text = "E" * 800
        findings = [
            {
                "title": f"Bug {i}",
                "file": f"src/mod_{i}.py",
                "line": 10 + i,
                "severity": "high",
                "scenario": "S" * 800,
                "evidence": ev_text,
                "suggested_fix": "F" * 800,
            }
            for i in range(10)
        ]
        self.write("r1-find-bug-hunter.json", findings)
        self.run_cmd("ingest", "--round", "1", "--phase", "find")
        for i in range(1, 11):
            self.run_cmd("resolve", f"F{i}", "--status", "confirmed", "--note", "confirmed")

        base_path = self.wd / "state-no-tel.json"
        self.run_cmd("export-state", "--out", str(base_path), "--cycle", "1")
        base_state = json.loads(base_path.read_text())
        self.assertGreater(ledger._compact_bytes(base_state), 26000)
        self.assertLess(ledger._compact_bytes(base_state), ledger.MAX_STATE_BYTES)
        self.assertFalse(base_state.get("state_compacted", False))
        base_evidences = [f["evidence"] for f in base_state["findings"]]
        self.assertTrue(all(len(e) == 800 for e in base_evidences))

        # Add 12 telemetry rows with usage that push total size past 28KB
        batch = [
            {"role": "finder", "angle": f"angle-{i}", "tier": "deep", "model": f"gpt-6.2-sol-{i}",
             "effort": "high", "usd": 0.12, "input_tokens": 10000, "output_tokens": 2000, "cached_input_tokens": 5000}
            for i in range(12)
        ]
        self.run_cmd("record-run", "--round", "1", "--batch", json.dumps(batch))
        with_tel_path = self.wd / "state-with-tel.json"
        self.run_cmd("export-state", "--out", str(with_tel_path), "--cycle", "1")
        with_tel_state = json.loads(with_tel_path.read_text())
        self.assertFalse(with_tel_state.get("state_compacted", False))
        self.assertEqual([f["evidence"] for f in with_tel_state["findings"]], base_evidences)


if __name__ == "__main__":
    unittest.main()
