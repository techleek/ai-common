import contextlib
import importlib.util
import io
import json
import shutil
import tempfile
import unittest
from pathlib import Path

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
            self.f("f7", line=7), self.f("f8", line=8),
        ])
        self.run_cmd("ingest", "--round", "1", "--phase", "find")
        for i in range(1, 7):
            self.run_cmd("resolve", f"F{i}", "--status", "confirmed", "--note", "open")
        self.run_cmd("resolve", "F7", "--status", "rejected", "--note", "guarded")
        self.run_cmd("resolve", "F8", "--status", "rejected", "--note", "guarded")
        self.run_cmd("rev-start", "--head", "h2", "--delta-files", "a.py")

        self.write("rev2-verify-deep.json", [
            {"id": "F1", "verdict": "fixed", "evidence": "a.py:1", "note": "fixed cleanly"},
            {"id": "F2", "verdict": "fixed", "evidence": "", "note": "forgot evidence"},  # -> still_open
        ])
        self.write("rev2-verify.json", [
            {"id": "F3", "verdict": "partially_fixed", "evidence": "a.py:3", "note": "one branch left"},
            {"id": "F4", "verdict": "withdrawn", "evidence": "a.py:4", "note": "caller checks it"},
            {"id": "F5", "verdict": "withdrawn", "evidence": "", "note": "no proof"},  # -> disputed
            {"id": "F6", "verdict": "disputed", "evidence": "a.py:6", "note": "intent unclear"},
            {"id": "F7", "verdict": "still_rejected", "evidence": "a.py:7", "note": "still guarded"},
            {"id": "F8", "verdict": "regressed", "evidence": "a.py:8", "note": "guard removed"},
        ])
        out = self.run_cmd("verify-ingest", "--rev", "2")
        self.assertIn("warning: F2 verdict 'fixed' lacks evidence", out)
        self.assertIn("warning: F5 verdict 'withdrawn' lacks evidence", out)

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
        self.write("r1-find-bug-hunter.json", [
            self.f("bug one", file="pkg/a.py", line=10, severity="high"),
            self.f("guarded thing", file="pkg/b.py", line=20, severity="medium"),
        ])
        self.run_cmd("ingest", "--round", "1", "--phase", "find")
        self.run_cmd("resolve", "F1", "--status", "confirmed", "--note", "confirmed")
        self.write("r1-refute-style.json", [
            {"id": "F2", "stance": "refute", "evidence": "pkg/guard.py:99", "note": "guarded"}
        ])
        self.run_cmd("ingest", "--round", "1", "--phase", "refute")
        self.run_cmd("resolve", "F2", "--status", "rejected", "--note", "guarded in pkg/guard.py:99")

        state_path = self.wd / "exported.json"
        self.run_cmd("export-state", "--out", str(state_path), "--cycle", "1", "--max-cycles", "3")
        state = json.loads(state_path.read_text())
        self.assertEqual(state["verdict"], "fix first")
        self.assertEqual(state["turn"], "author")
        self.assertIn("F2", state["rejected_files"])
        self.assertIn("pkg/guard.py", state["rejected_files"]["F2"]["ref_files"])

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
            # Delta touches pkg/guard.py -> F2 must surface as stale_rejection on machine 2!
            ledger.main(["rev-start", str(wd2), "--head", "head22", "--delta-files", "pkg/guard.py"])
            # New finding in round 2 must get ID F3 (not collide with F1/F2)
            (wd2 / "r2-find-bug-hunter.json").write_text(json.dumps([self.f("new bug", file="pkg/c.py")]))
            ledger.main(["ingest", str(wd2), "--round", "2", "--phase", "find"])

        pkt = json.loads((wd2 / "rev2-packet-verify.json").read_text())
        by_id = {p["id"]: p for p in pkt}
        self.assertEqual(by_id["F1"]["check_kind"], "verify")
        self.assertEqual(by_id["F2"]["check_kind"], "stale_rejection")
        led2 = json.loads((wd2 / "ledger.json").read_text())
        self.assertEqual(led2["findings"][-1]["id"], "F3")

        # Mark F1 fixed -> export-state reports ship / done
        (wd2 / "rev2-verify.json").write_text(json.dumps([
            {"id": "F1", "verdict": "fixed", "evidence": "pkg/a.py:10", "note": "fixed"},
            {"id": "F2", "verdict": "still_rejected", "evidence": "pkg/guard.py:99", "note": "ok"},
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


if __name__ == "__main__":
    unittest.main()
