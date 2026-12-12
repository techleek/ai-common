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


if __name__ == "__main__":
    unittest.main()
