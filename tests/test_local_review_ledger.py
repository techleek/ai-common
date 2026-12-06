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


if __name__ == "__main__":
    unittest.main()
