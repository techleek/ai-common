import contextlib
import importlib.util
import io
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent

_ledger_spec = importlib.util.spec_from_file_location("ledger", ROOT / "skills/local-review/scripts/ledger.py")
ledger = importlib.util.module_from_spec(_ledger_spec)
_ledger_spec.loader.exec_module(ledger)

_guide_spec = importlib.util.spec_from_file_location("guide", ROOT / "skills/local-review/scripts/guide.py")
guide = importlib.util.module_from_spec(_guide_spec)
_guide_spec.loader.exec_module(guide)


class GuideTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.fake_home = self.tmp / "home"
        self.fake_home.mkdir()
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        self.wd = self.tmp / "wd"
        self.wd.mkdir()
        self.skill_dir = self.tmp / "ai-common" / "skills" / "local-review"
        (self.skill_dir / "references" / "style").mkdir(parents=True)
        (self.skill_dir / "references" / "style" / "README.md").write_text("# README\n")
        (self.skill_dir / "references" / "style" / "general.md").write_text(
            "# General\n\n### GEN-1 Keep diffs focused\nSmall commits. *Why:* easy revert.\n"
        )
        (self.skill_dir / "references" / "style" / "python.md").write_text(
            "# Python\n\n### PY-1 Type hints\nAnnotate public funcs. *Why:* clarity.\n"
            "\n### PY-7 Timezone-aware datetimes\nUse tz. *Why:* safety.\n"
        )
        self.env_patch = mock.patch.dict(os.environ, {"HOME": str(self.fake_home), "AI_COMMON_HOME": ""})
        self.env_patch.start()
        self.addCleanup(self.env_patch.stop)

    def run_ledger(self, *args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            ledger.main([args[0], str(self.wd), *args[1:]])
        return out.getvalue()

    def run_guide(self, *args):
        out = io.StringIO()
        err = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = guide.main(list(args))
        return rc, out.getvalue(), err.getvalue()

    def init_ledger(self):
        self.run_ledger("init", "--base", "abc123", "--target", "HEAD", "--panel", "bug-hunter,quality")

    def add_proposal(self, **kw):
        args = ["guide", "add", "--action", kw["action"], "--scope", kw.get("scope", "repo"),
                "--target", kw.get("target", "style")]
        for k in ("title", "rule", "why", "evidence", "findings", "tradeoff"):
            if kw.get(k):
                args += [f"--{k}", kw[k]]
        self.run_ledger(*args)

    def make_ctx_stub(self):
        ctx_path = self.repo / ".agents" / "skills" / "agent-context" / "scripts" / "ctx"
        ctx_path.parent.mkdir(parents=True, exist_ok=True)
        log_path = self.tmp / "ctx_calls.json"
        ctx_path.write_text(
            "#!/usr/bin/env python3\n"
            "import json, sys\n"
            "from pathlib import Path\n"
            f"lp = Path({str(log_path)!r})\n"
            "calls = json.loads(lp.read_text()) if lp.exists() else []\n"
            "calls.append(sys.argv[1:])\n"
            "lp.write_text(json.dumps(calls))\n"
            "print('Proposed stub thread #99')\n",
            encoding="utf-8",
        )
        ctx_path.chmod(0o755)
        return ctx_path, log_path

    def setup_ctx_repo(self):
        (self.repo / ".context" / "domains").mkdir(parents=True, exist_ok=True)
        (self.repo / ".context" / "config.toml").write_text(
            '[medium]\ntype = "local"\n[paths]\ntop_level_file = "AGENTS.md"\ndomains_dir = ".context/domains"\n'
        )
        (self.repo / ".context" / "domains" / "style.md").write_text(
            "# Domain: style\n\n- **[F-006]** Keep SKILL.md metadata one line. `[+1 | 2026-12-08]`\n"
        )
        (self.repo / "AGENTS.md").write_text("# Agents\n")
        return self.make_ctx_stub()

    def test_inspect_detects_guides_ctx_and_checkout_metadata(self):
        self.setup_ctx_repo()
        (self.repo / ".agents" / "review" / "style").mkdir(parents=True)
        (self.repo / ".agents" / "review" / "style" / "house.md").write_text(
            "# House\n\n### HOUSE-1 Log properly\nUse logging.\n\n### HOUSE-2 Old *(Retired)*\nRetired.\n"
        )
        (self.repo / "docs").mkdir()
        (self.repo / "docs" / "style-go.md").write_text("# Go\n\n### GO-1 Handle errors\nCheck err.\n")
        (self.repo / "CLAUDE.md").symlink_to("AGENTS.md")

        # Turn skill parent into a git checkout of ai-common
        ac_root = self.skill_dir.parent.parent
        (ac_root / "scripts").mkdir()
        (ac_root / "scripts" / "ai_skills.py").write_text("# stub\n")
        subprocess.run(["git", "-C", str(ac_root), "init", "-q", "-b", "main"], check=True)

        rc, out, _ = self.run_guide("inspect", "--repo", str(self.repo), "--skill-dir", str(self.skill_dir), "--json")
        self.assertEqual(rc, 0)
        info = json.loads(out)
        self.assertEqual([g["next_id"] for g in info["shared_guides"]], ["GEN-2", "PY-8"])
        self.assertEqual(info["repo_guides"][0]["ids"], ["HOUSE-1", "HOUSE-2"])
        self.assertEqual(info["repo_guides"][0]["retired_ids"], ["HOUSE-2"])
        self.assertEqual(info["repo_guides"][0]["next_id"], "HOUSE-3")
        self.assertEqual(info["docs_guides"][0]["ids"], ["GO-1"])
        self.assertTrue(info["ctx"]["configured"])
        self.assertTrue(info["ctx"]["bin"].endswith("scripts/ctx"))
        self.assertEqual(info["ctx"]["domains"][0]["fact_ids"], ["F-006"])
        self.assertTrue(info["ctx"]["domains"][0]["is_style"])
        self.assertEqual(info["ai_common"]["branch"], "main")
        self.assertTrue(info["ai_common"]["dirty"])

        # Non-git bare repo works cleanly too
        rc2, md_out, _ = self.run_guide("inspect", "--repo", str(self.repo), "--skill-dir", str(self.skill_dir))
        self.assertEqual(rc2, 0)
        self.assertIn("HOUSE-1, HOUSE-2", md_out)
        self.assertIn("`style` (1 facts, style)", md_out)

    def test_plan_and_apply_with_ctx_stub_and_anchors(self):
        _, log_path = self.setup_ctx_repo()
        (self.repo / "app").mkdir()
        (self.repo / "app" / "main.py").write_text("print('hi')\n")
        self.init_ledger()

        self.add_proposal(
            action="propose", scope="repo", target="style",
            title="Use mkstemp", rule="Prefer `app/main.py` pattern over `missing/gone.py`",
            why="Avoid races", evidence="app/main.py:12",
        )
        self.add_proposal(action="corroborate", scope="repo", target="F-006", rule="Confirmed F-006", evidence="app/main.py:1")
        self.add_proposal(action="clarify", scope="repo", target="F-006", rule="Only for top-level keys", evidence="app/main.py:2")
        self.add_proposal(action="dispute", scope="repo", target="F-006", rule="Outdated rule", evidence="app/main.py:3")
        self.add_proposal(action="supersede", scope="repo", target="F-006", rule="Use new YAML parser", evidence="app/main.py:4")

        rc, out, _ = self.run_guide(
            "plan", str(self.wd), "--repo", str(self.repo), "--skill-dir", str(self.skill_dir),
            "--session", "sid-123", "--json",
        )
        self.assertEqual(rc, 0)
        plan = json.loads(out)
        self.assertEqual(len(plan["items"]), 5)
        self.assertIn("missing/gone.py", plan["items"][0]["warnings"][0])
        for it in plan["items"]:
            self.assertEqual(it["backend"], "ctx")
            # --repo-root must precede subcommand
            self.assertEqual(it["argv"][1:3], ["--repo-root", str(self.repo.resolve())])
            self.assertIn("--agent", it["argv"])
            self.assertIn("local-review", it["argv"])
            self.assertIn("--session", it["argv"])
            self.assertIn("sid-123", it["argv"])
        self.assertEqual(plan["items"][0]["argv"][3], "propose")
        self.assertEqual(plan["items"][1]["argv"][3], "+1")
        self.assertEqual(plan["items"][2]["argv"][3], "clarify")
        self.assertEqual(plan["items"][3]["argv"][3], "dispute")
        self.assertEqual(plan["items"][4]["argv"][3], "supersede")

        # Dry run (without --execute) must NOT run ctx or change statuses
        rc_dry, dry_out, _ = self.run_guide(
            "apply", str(self.wd), "--repo", str(self.repo), "--skill-dir", str(self.skill_dir),
        )
        self.assertEqual(rc_dry, 0)
        self.assertIn("Dry-run plan", dry_out)
        self.assertFalse(log_path.exists())

        # Execute!
        rc_exec, exec_out, _ = self.run_guide(
            "apply", str(self.wd), "--repo", str(self.repo), "--skill-dir", str(self.skill_dir),
            "--session", "sid-123", "--execute",
        )
        self.assertEqual(rc_exec, 0)
        self.assertIn("applied G1 via ctx", exec_out)
        calls = json.loads(log_path.read_text())
        self.assertEqual(len(calls), 5)
        self.assertTrue(all(p["status"] == "applied" for p in ledger.load(self.wd)["guide_proposals"]))

        # Idempotent re-run skips already-applied proposals
        rc_re, re_out, _ = self.run_guide(
            "apply", str(self.wd), "--repo", str(self.repo), "--skill-dir", str(self.skill_dir), "--execute",
        )
        self.assertEqual(rc_re, 0)
        self.assertIn("No matching proposed guide updates", re_out)
        self.assertEqual(len(json.loads(log_path.read_text())), 5)

    def test_markdown_fallback_lifecycle_and_safety(self):
        # No ctx in repo -> pure Markdown fallback
        house = self.repo / ".agents" / "review" / "style" / "house.md"
        self.init_ledger()

        # 1. Propose creates missing house.md with HOUSE-1
        self.add_proposal(
            action="propose", scope="repo", target="style",
            title="Use logging", rule="Log via logging.getLogger(__name__)", why="Consistent levels",
        )
        rc, _, _ = self.run_guide("apply", str(self.wd), "--repo", str(self.repo), "--skill-dir", str(self.skill_dir), "--execute")
        self.assertEqual(rc, 0)
        self.assertTrue(house.is_file())
        self.assertIn("### HOUSE-1 Use logging", house.read_text())

        # Add a retired HOUSE-2 manually to test monotonic HOUSE-3 allocation
        house.write_text(
            house.read_text() + "\n### HOUSE-2 Legacy rule *(Retired)*\nRetired: old.\n",
            encoding="utf-8",
        )
        self.add_proposal(
            action="propose", scope="repo", target="house",
            title="Return int exit codes", rule="main() returns int", why="CI checks",
        )
        self.run_guide("apply", str(self.wd), "--repo", str(self.repo), "--skill-dir", str(self.skill_dir), "--execute")
        text = house.read_text()
        self.assertIn("### HOUSE-3 Return int exit codes", text)
        self.assertIn("### HOUSE-2 Legacy rule *(Retired)*", text)  # never renumbered

        # 2. Clarify HOUSE-1 without altering HOUSE-2 or HOUSE-3
        self.add_proposal(
            action="clarify", scope="repo", target="house.md#HOUSE-1",
            rule="Structured CLI stdout (--json) may use print()", why="Machine-readable output",
        )
        self.run_guide("apply", str(self.wd), "--repo", str(self.repo), "--skill-dir", str(self.skill_dir), "--execute")
        text = house.read_text()
        self.assertIn("### HOUSE-1 Use logging", text)
        self.assertIn("Clarification: Structured CLI stdout (--json) may use print(). *Why:* Machine-readable output.", text)

        # 3. Supersede HOUSE-3 in place, then supersede with --retire-old
        self.add_proposal(
            action="supersede", scope="repo", target="HOUSE-3",
            title="Return exit code int", rule="CLI entrypoints return int and raise SystemExit(main())",
        )
        self.run_guide("apply", str(self.wd), "--repo", str(self.repo), "--skill-dir", str(self.skill_dir), "--execute")
        text = house.read_text()
        self.assertIn("### HOUSE-3 Return exit code int", text)
        self.assertIn("raise SystemExit(main())", text)

        self.add_proposal(
            action="supersede", scope="repo", target="house.md#HOUSE-3",
            title="Use click exit codes", rule="Use framework exit helpers",
        )
        self.run_guide(
            "apply", str(self.wd), "--repo", str(self.repo), "--skill-dir", str(self.skill_dir),
            "--retire-old", "--execute",
        )
        text = house.read_text()
        self.assertIn("### HOUSE-3 Return exit code int *(Retired)*", text)
        self.assertIn("Retired: superseded by HOUSE-4.", text)
        self.assertIn("### HOUSE-4 Use click exit codes", text)

        # 4. Dispute marks *(Retired)* without renumbering
        self.add_proposal(
            action="dispute", scope="repo", target="HOUSE-4",
            rule="Not using click in stdlib tools",
        )
        self.run_guide("apply", str(self.wd), "--repo", str(self.repo), "--skill-dir", str(self.skill_dir), "--execute")
        text = house.read_text()
        self.assertIn("### HOUSE-4 Use click exit codes *(Retired)*", text)
        self.assertIn("Retired: Not using click in stdlib tools.", text)

        # 5. Corroborate on Markdown is a safe no-op
        before_corrob = house.read_text()
        self.add_proposal(action="corroborate", scope="repo", target="house.md#HOUSE-1")
        rc_c, out_c, _ = self.run_guide("apply", str(self.wd), "--repo", str(self.repo), "--skill-dir", str(self.skill_dir), "--execute")
        self.assertEqual(rc_c, 0)
        self.assertIn("skipped", out_c)
        self.assertEqual(house.read_text(), before_corrob)

        # 6. Existing docs/style.md editing
        docs_style = self.repo / "docs" / "style.md"
        docs_style.parent.mkdir(parents=True)
        docs_style.write_text("# Style\n\n### STYLE-1 Keep pure\nNo side effects.\n")
        self.add_proposal(action="clarify", scope="repo", target="docs/style.md#STYLE-1", rule="Logging is allowed")
        rc_d, _, _ = self.run_guide("apply", str(self.wd), "--repo", str(self.repo), "--skill-dir", str(self.skill_dir), "--execute")
        self.assertEqual(rc_d, 0)
        self.assertIn("Clarification: Logging is allowed.", docs_style.read_text())

        # 7. Path traversal & symlink rejection
        with self.assertRaises(ValueError):
            guide.apply_markdown_proposal(
                self.repo / ".agents" / "review" / "style",
                {"action": "propose", "scope": "repo", "target": "../escape", "title": "x", "rule": "y"},
            )
        outside = self.tmp / "outside.md"
        outside.write_text("# Outside\n")
        sym = self.repo / ".agents" / "review" / "style" / "sym.md"
        sym.symlink_to(outside)
        with self.assertRaises(ValueError):
            guide.apply_markdown_proposal(
                self.repo / ".agents" / "review" / "style",
                {"action": "propose", "scope": "repo", "target": "sym.md", "title": "x", "rule": "y"},
            )

    def test_shared_hygiene_and_worktree_branch_guardrails(self):
        (self.repo / "app").mkdir()
        (self.repo / "app" / "secret.py").write_text("TOKEN = 1\n")
        self.init_ledger()

        self.add_proposal(
            action="propose", scope="shared", target="python",
            title="Avoid mktemp",
            rule="Fix `app/secret.py` and /home/alice/tmp/x.py per F-006 using mkstemp",
            why="Avoid races",
        )
        self.add_proposal(
            action="propose", scope="shared", target="go",
            title="Check errors",
            rule="Always handle or explicitly annotate ignored errors",
            why="Silent failures hide bugs",
        )

        # Plan without --shared-root warns on hygiene and reports needs_shared_root
        rc, plan_out, _ = self.run_guide(
            "plan", str(self.wd), "--repo", str(self.repo), "--skill-dir", str(self.skill_dir), "--json",
        )
        self.assertEqual(rc, 0)
        plan = json.loads(plan_out)
        self.assertTrue(plan["items"][0]["needs_shared_root"])
        warnings_joined = " ".join(plan["items"][0]["warnings"])
        self.assertIn("absolute path", warnings_joined)
        self.assertIn("F-006", warnings_joined)
        self.assertIn("app/secret.py", warnings_joined)

        # Apply --execute without --shared-root must refuse and never modify SKILL_DIR
        py_before = (self.skill_dir / "references" / "style" / "python.md").read_text()
        rc_fail, _, err_fail = self.run_guide(
            "apply", str(self.wd), "--repo", str(self.repo), "--skill-dir", str(self.skill_dir), "--execute",
        )
        self.assertNotEqual(rc_fail, 0)
        self.assertIn("--shared-root", err_fail)
        self.assertEqual((self.skill_dir / "references" / "style" / "python.md").read_text(), py_before)

        # Create a shared git repo on main -> apply --execute must refuse
        wt = self.tmp / "shared-checkout"
        shutil.copytree(self.skill_dir.parent.parent, wt)
        subprocess.run(["git", "-C", str(wt), "init", "-q", "-b", "main"], check=True)
        subprocess.run(["git", "-C", str(wt), "add", "-A"], check=True)
        subprocess.run(["git", "-C", str(wt), "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init"], check=True)

        rc_main, _, err_main = self.run_guide(
            "apply", str(self.wd), "--repo", str(self.repo), "--skill-dir", str(self.skill_dir),
            "--shared-root", str(wt), "--execute",
        )
        self.assertNotEqual(rc_main, 0)
        self.assertIn("branch 'main'", err_main)

        # Switch shared checkout to a feature branch -> succeeds and allocates PY-8 + creates go.md with GO-1!
        subprocess.run(["git", "-C", str(wt), "checkout", "-qb", "style/test-updates"], check=True)
        rc_ok, ok_out, _ = self.run_guide(
            "apply", str(self.wd), "--repo", str(self.repo), "--skill-dir", str(self.skill_dir),
            "--shared-root", str(wt), "--execute",
        )
        self.assertEqual(rc_ok, 0)
        self.assertIn("added PY-8 to python.md", ok_out)
        self.assertIn("added GO-1 to go.md", ok_out)
        self.assertIn("### PY-8 Avoid mktemp", (wt / "skills/local-review/references/style/python.md").read_text())
        self.assertIn("### GO-1 Check errors", (wt / "skills/local-review/references/style/go.md").read_text())
        self.assertTrue(all(p["status"] == "applied" for p in ledger.load(self.wd)["guide_proposals"]))

    def test_empty_ids_apply_nothing(self):
        _, log_path = self.setup_ctx_repo()
        self.init_ledger()
        self.add_proposal(action="propose", scope="repo", target="style", title="R1", rule="Rule one")
        self.add_proposal(action="propose", scope="repo", target="house", title="R2", rule="Rule two")

        for empty_arg in ("", " , "):
            rc_p, _, err_p = self.run_guide(
                "plan", str(self.wd), "--repo", str(self.repo), "--skill-dir", str(self.skill_dir),
                "--ids", empty_arg,
            )
            self.assertNotEqual(rc_p, 0)
            self.assertIn("empty", err_p)

            rc_a, _, err_a = self.run_guide(
                "apply", str(self.wd), "--repo", str(self.repo), "--skill-dir", str(self.skill_dir),
                "--ids", empty_arg, "--scope", "repo", "--execute",
            )
            self.assertNotEqual(rc_a, 0)
            self.assertIn("empty", err_a)

        self.assertFalse(log_path.exists())
        self.assertFalse((self.repo / ".agents" / "review" / "style" / "house.md").exists())
        self.assertTrue(all(p["status"] == "proposed" for p in ledger.load(self.wd)["guide_proposals"]))

        # Unknown ID in selection fails before executing anything
        rc_miss, _, err_miss = self.run_guide(
            "apply", str(self.wd), "--repo", str(self.repo), "--skill-dir", str(self.skill_dir),
            "--ids", "G1,G99", "--execute",
        )
        self.assertNotEqual(rc_miss, 0)
        self.assertIn("G99", err_miss)
        self.assertFalse(log_path.exists())

        # Single-ID selection applies only G1, leaving G2 proposed
        rc_one, _, _ = self.run_guide(
            "apply", str(self.wd), "--repo", str(self.repo), "--skill-dir", str(self.skill_dir),
            "--ids", "G1", "--execute",
        )
        self.assertEqual(rc_one, 0)
        self.assertEqual(len(json.loads(log_path.read_text())), 1)
        by_gid = {p["id"]: p["status"] for p in ledger.load(self.wd)["guide_proposals"]}
        self.assertEqual(by_gid, {"G1": "applied", "G2": "proposed"})

    def test_batch_preflight_blocks_stale_target_and_checkpoints_partial_failures(self):
        house = self.repo / ".agents" / "review" / "style" / "house.md"
        house.parent.mkdir(parents=True)
        house.write_text("# House\n\n### HOUSE-1 Log properly\nUse logging.\n")
        self.init_ledger()
        self.add_proposal(action="propose", scope="repo", target="house", title="R2", rule="Return int")
        self.add_proposal(action="clarify", scope="repo", target="house.md#HOUSE-7", rule="Missing rule")

        rc_p, plan_out, _ = self.run_guide(
            "plan", str(self.wd), "--repo", str(self.repo), "--skill-dir", str(self.skill_dir), "--json",
        )
        self.assertEqual(rc_p, 0)
        plan = json.loads(plan_out)
        self.assertIn("Rule HOUSE-7 not found", plan["items"][1]["blocked"])

        # Refused before writing G1!
        rc_a, _, err_a = self.run_guide(
            "apply", str(self.wd), "--repo", str(self.repo), "--skill-dir", str(self.skill_dir), "--execute",
        )
        self.assertNotEqual(rc_a, 0)
        self.assertIn("HOUSE-7", err_a)
        self.assertNotIn("HOUSE-2", house.read_text())

        # Now test runtime failure on second item checkpoints first item so retry does not duplicate HOUSE-2
        self.run_ledger("guide", "drop", "G2", "--reason", "stale")
        self.add_proposal(action="propose", scope="repo", target="house", title="R3", rule="Third rule")
        orig_apply = guide.apply_markdown_proposal
        calls = {"n": 0}

        def flaky_apply(*args, **kwargs):
            calls["n"] += 1
            if calls["n"] == 2:
                raise OSError("disk full")
            return orig_apply(*args, **kwargs)

        with mock.patch.object(guide, "apply_markdown_proposal", side_effect=flaky_apply):
            rc_mid, _, err_mid = self.run_guide(
                "apply", str(self.wd), "--repo", str(self.repo), "--skill-dir", str(self.skill_dir), "--execute",
            )
        self.assertNotEqual(rc_mid, 0)
        self.assertIn("disk full", err_mid)
        by_gid = {p["id"]: p["status"] for p in ledger.load(self.wd)["guide_proposals"]}
        self.assertEqual(by_gid["G1"], "applied")
        self.assertEqual(by_gid["G3"], "proposed")

        # Retrying applies only G3 (HOUSE-3), never duplicating HOUSE-2!
        rc_retry, _, _ = self.run_guide(
            "apply", str(self.wd), "--repo", str(self.repo), "--skill-dir", str(self.skill_dir), "--execute",
        )
        self.assertEqual(rc_retry, 0)
        text = house.read_text()
        self.assertEqual(text.count("### HOUSE-2"), 1)
        self.assertEqual(text.count("### HOUSE-3"), 1)

    def test_fenced_code_blocks_and_empty_supersede_validation(self):
        house = self.repo / ".agents" / "review" / "style" / "house.md"
        house.parent.mkdir(parents=True)
        house.write_text(
            "# House\n\n"
            "### HOUSE-1 Shell example\n"
            "Avoid unsafe commands.\n\n"
            "```bash\n"
            "# shell comment inside fence\n"
            "### FAKE-9 Must not match heading\n"
            "echo ok\n"
            "```\n\n"
            "### HOUSE-2 Next rule\n"
            "Keep this intact.\n",
            encoding="utf-8",
        )
        parsed = guide.parse_style_file(house)
        self.assertEqual(parsed["ids"], ["HOUSE-1", "HOUSE-2"])

        self.init_ledger()
        self.add_proposal(
            action="supersede", scope="repo", target="house.md#HOUSE-1",
            title="Safe subprocesses", rule="Use argument lists without a shell", why="Prevent injection",
        )
        rc, _, _ = self.run_guide(
            "apply", str(self.wd), "--repo", str(self.repo), "--skill-dir", str(self.skill_dir), "--execute",
        )
        self.assertEqual(rc, 0)
        updated = house.read_text()
        self.assertIn("### HOUSE-1 Safe subprocesses\nUse argument lists without a shell. *Why:* Prevent injection.", updated)
        self.assertIn("### HOUSE-2 Next rule\nKeep this intact.", updated)
        self.assertNotIn("```", updated)

        # Malformed empty supersede in ledger is blocked in plan and rejected in apply_markdown_proposal
        led = ledger.load(self.wd)
        led["guide_proposals"].append({
            "id": "G9", "status": "proposed", "action": "supersede", "scope": "repo",
            "target": "house.md#HOUSE-2", "title": "Empty", "rule": "", "why": "",
            "evidence": "", "finding_ids": [], "sources": ["planner"], "tradeoff": "",
            "origin_key": "", "manual": True, "manual_edit": False, "manual_drop": False,
            "drop_reason": "", "applied_note": "",
        })
        ledger.save(self.wd, led)
        rc_p, plan_out, _ = self.run_guide(
            "plan", str(self.wd), "--repo", str(self.repo), "--skill-dir", str(self.skill_dir), "--json",
        )
        self.assertEqual(rc_p, 0)
        self.assertIn("non-empty rule/replacement", json.loads(plan_out)["items"][0]["blocked"])
        with self.assertRaises(ValueError):
            guide.apply_markdown_proposal(
                house.parent,
                {"action": "supersede", "scope": "repo", "target": "house.md#HOUSE-2", "title": "Empty", "rule": ""},
            )
        self.assertIn("Keep this intact.", house.read_text())

    def test_numeric_slug_zero_padded_ids_and_permissions(self):
        style_dir = self.repo / ".agents" / "review" / "style"
        style_dir.mkdir(parents=True)
        house = style_dir / "house.md"
        house.write_text("# House\n\n### HOUSE-01 Zero padded\nOriginal rule.\n", encoding="utf-8")
        house.chmod(0o644)

        parsed = guide.parse_style_file(house)
        self.assertEqual(parsed["ids"], ["HOUSE-01"])
        self.assertEqual(parsed["next_id"], "HOUSE-2")

        self.init_ledger()
        self.add_proposal(action="clarify", scope="repo", target="HOUSE-01", rule="Clarified zero padded")
        self.add_proposal(action="propose", scope="repo", target="3d", title="First 3D", rule="Check normals")
        self.add_proposal(action="propose", scope="repo", target="3d", title="Second 3D", rule="Check winding")

        old_umask = os.umask(0o077)
        self.addCleanup(os.umask, old_umask)
        rc, _, _ = self.run_guide(
            "apply", str(self.wd), "--repo", str(self.repo), "--skill-dir", str(self.skill_dir), "--execute",
        )
        self.assertEqual(rc, 0)
        self.assertEqual(house.stat().st_mode & 0o777, 0o644)
        self.assertIn("Clarification: Clarified zero padded.", house.read_text())
        threed = (style_dir / "3d.md").read_text()
        self.assertIn("### R3D-1 First 3D", threed)
        self.assertIn("### R3D-2 Second 3D", threed)

    def test_dot_paths_and_no_origin_secret_leak(self):
        (self.repo / ".context" / "domains").mkdir(parents=True)
        (self.repo / ".context" / "domains" / "skills.md").write_text("# skills\n")
        (self.repo / ".github" / "workflows").mkdir(parents=True)
        (self.repo / ".github" / "workflows" / "ci.yml").write_text("name: ci\n")

        self.assertEqual(
            guide.find_missing_repo_anchors("Check `.github/workflows/ci.yml` and `.github/workflows/nope.yml`", self.repo),
            [".github/workflows/nope.yml"],
        )
        warnings = guide.check_shared_hygiene(
            {"title": "Dot check", "rule": "Inspect .context/domains/skills.md and `.github/workflows/ci.yml`", "why": ""},
            self.repo,
        )
        joined = " ".join(warnings)
        self.assertIn(".context/domains/skills.md", joined)
        self.assertIn(".github/workflows/ci.yml", joined)

        ac_root = self.skill_dir.parent.parent
        (ac_root / "scripts").mkdir(exist_ok=True)
        (ac_root / "scripts" / "ai_skills.py").write_text("# stub\n")
        subprocess.run(["git", "-C", str(ac_root), "init", "-q", "-b", "main"], check=True)
        subprocess.run(
            ["git", "-C", str(ac_root), "remote", "add", "origin", "https://user:secret_token_xyz@github.com/o/r.git"],
            check=True,
        )
        self.init_ledger()
        rc_i, out_i, _ = self.run_guide(
            "inspect", "--repo", str(self.repo), "--skill-dir", str(self.skill_dir), "--json",
        )
        self.assertEqual(rc_i, 0)
        self.assertNotIn("secret_token_xyz", out_i)
        self.assertNotIn("remote", json.loads(out_i)["ai_common"])

        rc_p, out_p, _ = self.run_guide(
            "plan", str(self.wd), "--repo", str(self.repo), "--skill-dir", str(self.skill_dir), "--json",
        )
        self.assertEqual(rc_p, 0)
        self.assertNotIn("secret_token_xyz", out_p)

    def test_ctx_non_utf8_stderr_and_dryrun_noop_formatting(self):
        ctx_path, log_path = self.setup_ctx_repo()
        ctx_path.write_text(
            "#!/usr/bin/env python3\n"
            "import json, sys\n"
            "from pathlib import Path\n"
            f"lp = Path({str(log_path)!r})\n"
            "calls = json.loads(lp.read_text()) if lp.exists() else []\n"
            "calls.append(sys.argv[1:])\n"
            "lp.write_text(json.dumps(calls))\n"
            "sys.stderr.buffer.write(b'warn: \\xff\\xfe bad path\\n')\n"
            "print('Proposed #7')\n",
            encoding="utf-8",
        )
        ctx_path.chmod(0o755)
        self.init_ledger()
        self.add_proposal(action="propose", scope="repo", target="style", title="R1", rule="Rule one")
        rc, _, _ = self.run_guide(
            "apply", str(self.wd), "--repo", str(self.repo), "--skill-dir", str(self.skill_dir), "--execute",
        )
        self.assertEqual(rc, 0)
        self.assertEqual(ledger.load(self.wd)["guide_proposals"][0]["status"], "applied")

        # Retrying does not duplicate G1
        rc2, _, _ = self.run_guide(
            "apply", str(self.wd), "--repo", str(self.repo), "--skill-dir", str(self.skill_dir), "--execute",
        )
        self.assertEqual(rc2, 0)
        self.assertEqual(len(json.loads(log_path.read_text())), 1)

        # Dry-run formats plain-Markdown corroborate as no-op (not edit)
        (self.repo / ".agents" / "review" / "style").mkdir(parents=True)
        (self.repo / ".agents" / "review" / "style" / "house.md").write_text("# House\n\n### HOUSE-1 Log\nUse log.\n")
        self.add_proposal(action="corroborate", scope="repo", target="house.md#HOUSE-1")
        rc_dry, dry_out, _ = self.run_guide(
            "apply", str(self.wd), "--repo", str(self.repo), "--skill-dir", str(self.skill_dir), "--ids", "G2",
        )
        self.assertEqual(rc_dry, 0)
        self.assertIn("no-op", dry_out)
        self.assertNotIn(": edit ", dry_out)

    def test_indented_headings_and_four_space_code_blocks(self):
        house = self.repo / ".agents" / "review" / "style" / "house.md"
        house.parent.mkdir(parents=True)
        house.write_text(
            "### HOUSE-1 First\n"
            "old\n\n"
            "    ### FAKE-9 indented code\n\n"
            "  ### HOUSE-2 Second\n"
            "keep me\n",
            encoding="utf-8",
        )
        parsed = guide.parse_style_file(house)
        self.assertEqual(parsed["ids"], ["HOUSE-1", "HOUSE-2"])

        self.init_ledger()
        self.add_proposal(
            action="supersede", scope="repo", target="house.md#HOUSE-1",
            title="First", rule="new",
        )
        rc, _, _ = self.run_guide(
            "apply", str(self.wd), "--repo", str(self.repo), "--skill-dir", str(self.skill_dir), "--execute",
        )
        self.assertEqual(rc, 0)
        updated = house.read_text(encoding="utf-8")
        self.assertIn("### HOUSE-1 First\nnew.\n", updated)
        self.assertIn("  ### HOUSE-2 Second\nkeep me\n", updated)
        self.assertNotIn("FAKE-9", updated)


if __name__ == "__main__":
    unittest.main()
