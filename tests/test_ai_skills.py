import contextlib
import importlib.util
import io
import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("ai_skills", ROOT / "scripts" / "ai_skills.py")
ai = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ai)


def make_skill(root: Path, name: str, body: str = "body\n") -> None:
    d = root / "skills" / name
    d.mkdir(parents=True, exist_ok=True)
    (d / "SKILL.md").write_text(f"---\nname: {name}\ndescription: {name} skill.\n---\n\n{body}")


def git(cwd, *args):
    subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True,
                   env=dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t",
                            GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t"))


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.home = self.tmp / "home"
        (self.home / ".claude").mkdir(parents=True)   # Claude installed, Gemini not
        self.src = self.tmp / "src"
        make_skill(self.src, "alpha")
        make_skill(self.src, "beta")
        self.env = {"AI_SKILLS_HOME_DIR": str(self.home), "AI_COMMON_HOME": str(self.src)}
        old = {k: os.environ.get(k) for k in (*self.env, "XDG_CONFIG_HOME")}
        os.environ.update(self.env)
        os.environ.pop("XDG_CONFIG_HOME", None)
        self.addCleanup(lambda: [os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)
                                 for k, v in old.items()])
        orig_which = ai.shutil.which
        p = mock.patch.object(ai.shutil, "which",
                              side_effect=lambda name, *a, **kw: None if name == "crontab" else orig_which(name, *a, **kw))
        p.start()
        self.addCleanup(p.stop)

    def run_cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = ai.main([str(a) for a in argv])
        return rc, out.getvalue() + err.getvalue()

    def hub(self, name=""):
        return self.home / ".agents/skills" / name

    def claude(self, name=""):
        return self.home / ".claude/skills" / name


class LinkTests(Base):
    def test_real_repo_skills_validate(self):
        os.environ["AI_COMMON_HOME"] = str(ROOT)
        rc, out = self.run_cli("validate")
        self.assertEqual(rc, 0, out)

    def test_install_all_links_hub_and_installed_tools_only(self):
        rc, out = self.run_cli("install", "--all")
        self.assertEqual(rc, 0, out)
        for n in ("alpha", "beta"):
            self.assertTrue((self.hub(n) / "SKILL.md").is_file())
            self.assertTrue((self.claude(n) / "SKILL.md").is_file())
            self.assertEqual(os.readlink(self.claude(n)), f"../../.agents/skills/{n}")
            self.assertFalse(os.path.isabs(os.readlink(self.hub(n))))
        self.assertFalse((self.home / ".gemini").exists())
        self.assertEqual(self.run_cli("status")[0], 0)

    def test_links_survive_symlinked_tool_dir(self):
        # dotfiles style: ~/.claude -> ~/dotfiles/claude
        shutil.rmtree(self.home / ".claude")
        (self.home / "dotfiles/claude").mkdir(parents=True)
        (self.home / ".claude").symlink_to("dotfiles/claude")
        self.run_cli("install", "--all")
        self.assertTrue((self.claude("alpha") / "SKILL.md").is_file())
        rc, out = self.run_cli("install", "--all")  # idempotent, no relink churn
        self.assertNotIn("linked    ", out)

    def test_hub_goes_through_checkout_indirection(self):
        os.environ.pop("AI_COMMON_HOME")
        (self.home / ".agents").mkdir()
        (self.home / ".agents/ai-common").symlink_to(self.src)
        self.run_cli("install", "--all")
        self.assertEqual(os.readlink(self.hub("alpha")), "../ai-common/skills/alpha")
        # re-pointing the checkout switches every tool at once, no relink needed
        other = self.tmp / "other"
        make_skill(other, "alpha", body="other-checkout\n")
        (self.home / ".agents/ai-common").unlink()
        (self.home / ".agents/ai-common").symlink_to(other)
        self.assertIn("other-checkout", (self.claude("alpha") / "SKILL.md").read_text())

    def test_antigravity_detected_when_installed(self):
        (self.home / ".gemini/config").mkdir(parents=True)
        self.run_cli("install", "--all")
        link = self.home / ".gemini/config/skills/alpha"
        self.assertEqual(os.readlink(link), "../../../.agents/skills/alpha")
        self.assertTrue((link / "SKILL.md").is_file())
        self.assertFalse((self.home / ".gemini/skills").exists())             # Gemini CLI dir absent
        self.assertFalse((self.home / ".gemini/antigravity-cli").exists())    # CLI not installed

    def test_explicit_targets(self):
        self.run_cli("install", "--all", "--target", "claude", "--target", "gemini", "--target", ".foo/skills")
        self.assertTrue((self.home / ".gemini/skills/alpha/SKILL.md").is_file())
        self.assertTrue((self.home / ".foo/skills/alpha/SKILL.md").is_file())

    def test_subset_add_remove(self):
        self.run_cli("install", "-s", "beta")
        self.assertFalse(self.hub("alpha").exists())
        self.run_cli("add", "-s", "alpha")
        self.assertTrue(self.claude("alpha").exists())
        self.run_cli("remove", "-s", "beta")
        self.assertFalse(self.hub("beta").is_symlink())
        self.assertFalse(self.claude("beta").is_symlink())

    def test_all_picks_up_new_and_prunes_deleted_skills(self):
        self.run_cli("install", "--all")
        make_skill(self.src, "gamma")
        shutil.rmtree(self.src / "skills/beta")
        self.run_cli("update")
        self.assertTrue((self.claude("gamma") / "SKILL.md").is_file())
        self.assertFalse(self.hub("beta").is_symlink())
        self.assertFalse(self.claude("beta").is_symlink())

    def test_content_edits_visible_without_relink(self):
        self.run_cli("install", "--all")
        make_skill(self.src, "alpha", body="v2\n")
        self.assertIn("v2", (self.claude("alpha") / "SKILL.md").read_text())

    def test_foreign_entries_untouched(self):
        self.claude().mkdir(parents=True)
        (self.claude("alpha")).mkdir()                       # user's own skill dir
        (self.claude("mine")).symlink_to(self.tmp)           # user's own link
        rc, out = self.run_cli("install", "--all")
        self.assertEqual(rc, 1)
        self.assertIn("leaving it alone", out)
        self.assertFalse(self.claude("alpha").is_symlink())
        self.assertTrue(self.claude("mine").is_symlink())
        self.run_cli("uninstall")
        self.assertTrue(self.claude("mine").is_symlink())
        self.assertTrue(self.claude("alpha").is_dir())

    def test_invalid_skill_not_linked(self):
        (self.src / "skills/bad").mkdir()
        (self.src / "skills/bad/SKILL.md").write_text("---\nname: wrong\ndescription: x\n---\n")
        self.run_cli("install", "--all")
        self.assertFalse(self.hub("bad").exists())


class HookTests(Base):
    def test_claude_hook_merges_and_removes_cleanly(self):
        settings = self.home / ".claude/settings.json"
        existing = {"model": "x", "hooks": {"SessionStart": [{"hooks": [{"type": "command", "command": "echo hi"}]}]}}
        settings.write_text(json.dumps(existing))
        ai.set_claude_hook(True)
        ai.set_claude_hook(True)  # idempotent
        data = json.loads(settings.read_text())
        cmds = [h["command"] for g in data["hooks"]["SessionStart"] for h in g["hooks"]]
        self.assertEqual(len(cmds), 2)
        self.assertIn("echo hi", cmds)
        self.assertTrue(any("ai-skills" in c and "update" in c for c in cmds))
        ai.set_claude_hook(False)
        self.assertEqual(json.loads(settings.read_text()), existing)

    def test_claude_hook_preserves_symlink_mode_and_removes_cleanly(self):
        target = self.tmp / "dotfiles-settings.json"
        target.write_text('{"model": "y"}\n', encoding="utf-8")
        target.chmod(0o644)
        settings = self.home / ".claude/settings.json"
        settings.symlink_to(target)
        ai.set_claude_hook(True)
        self.assertTrue(settings.is_symlink())
        self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o644)
        self.assertIn("SessionStart", json.loads(target.read_text(encoding="utf-8")).get("hooks", {}))
        ai.set_claude_hook(False)
        self.assertTrue(settings.is_symlink())
        self.assertEqual(json.loads(target.read_text(encoding="utf-8")), {"model": "y"})

    def test_claude_hook_guards_corrupt_malformed_and_non_file(self):
        settings = self.home / ".claude/settings.json"
        # Dangling symlink
        settings.symlink_to(self.tmp / "missing-settings.json")
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            ai.set_claude_hook(True)
        self.assertIn("leaving it alone", err.getvalue())
        self.assertTrue(settings.is_symlink())
        settings.unlink()

        # Directory at settings.json
        settings.mkdir()
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            ai.set_claude_hook(True)
        self.assertIn("leaving it alone", err.getvalue())
        self.assertTrue(settings.is_dir())
        settings.rmdir()

        # Corrupt JSON, non-UTF8 bytes, and malformed JSON shapes
        bad_payloads = [
            ("invalid json", b"{bad json"),
            ("non-utf8", b"\xff\xfe"),
            ("list root", b"[]"),
            ("null hooks", b'{"hooks": null}'),
            ("null SessionStart", b'{"hooks": {"SessionStart": null}}'),
            ("bad group", b'{"hooks": {"SessionStart": [123]}}'),
        ]
        for label, raw in bad_payloads:
            with self.subTest(label=label):
                settings.write_bytes(raw)
                err = io.StringIO()
                with contextlib.redirect_stderr(err):
                    ai.set_claude_hook(True)
                self.assertIn("leaving it alone", err.getvalue())
                self.assertEqual(settings.read_bytes(), raw)

        # Valid JSON with null command in an unrelated hook is handled safely without crashing
        settings.write_text('{"hooks": {"SessionStart": [{"hooks": [{"command": null}]}]}}', encoding="utf-8")
        ai.set_claude_hook(True)
        self.assertEqual(ai.autoupdate_status()["claude"], "on")
        ai.set_claude_hook(False)
        self.assertEqual(ai.autoupdate_status()["claude"], "off")

    def test_claude_hook_with_space_in_checkout_path(self):
        spaced = self.tmp / "checkout with spaces"
        spaced.mkdir()
        os.environ["AI_COMMON_HOME"] = str(spaced)
        ai.set_claude_hook(True)
        ai.set_claude_hook(True)  # idempotent, does not duplicate
        data = json.loads((self.home / ".claude/settings.json").read_text(encoding="utf-8"))
        self.assertEqual(len(data["hooks"]["SessionStart"]), 1)
        self.assertEqual(ai.autoupdate_status()["claude"], "on")
        ai.set_claude_hook(False)
        self.assertEqual(ai.autoupdate_status()["claude"], "off")

    def test_status_reports_autoupdate_state(self):
        # Neither OpenCode nor cron present; Claude dir exists without settings.json
        rc, out = self.run_cli("status")
        self.assertEqual(rc, 0, out)
        self.assertIn("autoupdate: claude=off, opencode=n/a, cron=n/a", out)
        self.assertIn("checkout  :", out)

        # No ~/.claude directory -> claude=n/a
        shutil.rmtree(self.home / ".claude")
        self.assertEqual(ai.autoupdate_status()["claude"], "n/a")
        (self.home / ".claude").mkdir()

        # Malformed settings / dangling symlink -> claude=invalid
        settings = self.home / ".claude/settings.json"
        settings.write_text('{"hooks": null}', encoding="utf-8")
        self.assertEqual(ai.autoupdate_status()["claude"], "invalid")
        settings.unlink()
        settings.symlink_to(self.tmp / "missing")
        self.assertEqual(ai.autoupdate_status()["claude"], "invalid")
        settings.unlink()

        # OpenCode on / off / foreign, Claude on, cron on / off
        (self.home / ".config/opencode").mkdir(parents=True)
        ai.set_claude_hook(True)
        ai.set_opencode_plugin(True)
        with mock.patch.object(ai.shutil, "which", return_value="/usr/bin/crontab"):
            with mock.patch.object(ai, "_read_crontab", return_value=(0, [f"23 * * * * cmd {ai.CRON_MARK}"])):
                rc, out = self.run_cli("status")
                self.assertEqual(rc, 0, out)
                self.assertIn("autoupdate: claude=on, opencode=on, cron=on", out)
            with mock.patch.object(ai, "_read_crontab", return_value=(1, [])):
                ai.set_opencode_plugin(False)
                rc, out = self.run_cli("status")
                self.assertEqual(rc, 0, out)
                self.assertIn("autoupdate: claude=on, opencode=off, cron=off", out)
        (self.home / ".config/opencode/plugins/ai-skills-autoupdate.js").write_text("// foreign\n", encoding="utf-8")
        self.assertEqual(ai.autoupdate_status()["opencode"], "foreign")

    def test_opencode_plugin_skips_when_not_installed(self):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            ai.set_opencode_plugin(True)
        self.assertIn("skip", out.getvalue())
        self.assertFalse((self.home / ".config/opencode").exists())

    def test_opencode_plugin_writes_and_removes_cleanly(self):
        (self.home / ".config/opencode").mkdir(parents=True)
        plugin = self.home / ".config/opencode/plugins/ai-skills-autoupdate.js"
        ai.set_opencode_plugin(True)
        ai.set_opencode_plugin(True)  # idempotent
        self.assertTrue(plugin.is_file())
        text = plugin.read_text(encoding="utf-8")
        self.assertIn(ai.OPENCODE_PLUGIN_MARK, text)
        self.assertIn(str(self.src / "bin" / "ai-skills"), text)
        self.assertIn('event?.type !== "session.created"', text)
        self.assertIn("!controller.signal.aborted", text)
        self.assertLess(text.index("let running = false"), text.index("export default Plugin.define"))
        ai.set_opencode_plugin(False)
        self.assertFalse(plugin.exists())

    def test_opencode_plugin_detected_via_dot_opencode_dir(self):
        (self.home / ".opencode").mkdir(parents=True)
        plugin = self.home / ".config/opencode/plugins/ai-skills-autoupdate.js"
        ai.set_opencode_plugin(True)
        self.assertTrue(plugin.is_file())
        ai.set_opencode_plugin(False)
        self.assertFalse(plugin.exists())

    def test_opencode_plugin_respects_xdg_config_home(self):
        xdg = self.tmp / "xdg-cfg"
        (xdg / "opencode").mkdir(parents=True)
        os.environ["XDG_CONFIG_HOME"] = str(xdg)
        plugin = xdg / "opencode/plugins/ai-skills-autoupdate.js"
        ai.set_opencode_plugin(True)
        self.assertTrue(plugin.is_file())
        self.assertFalse((self.home / ".config/opencode").exists())
        ai.set_opencode_plugin(False)
        self.assertFalse(plugin.exists())
        # relative XDG_CONFIG_HOME is ignored per XDG spec
        os.environ["XDG_CONFIG_HOME"] = "relative/cfg"
        (self.home / ".config/opencode").mkdir(parents=True)
        ai.set_opencode_plugin(True)
        self.assertTrue((self.home / ".config/opencode/plugins/ai-skills-autoupdate.js").is_file())

    def test_opencode_plugin_escapes_special_chars_in_path(self):
        (self.home / ".config/opencode").mkdir(parents=True)
        tricky = self.tmp / 'dir with "quotes" \\ and spaces'
        tricky.mkdir()
        os.environ["AI_COMMON_HOME"] = str(tricky)
        ai.set_opencode_plugin(True)
        text = (self.home / ".config/opencode/plugins/ai-skills-autoupdate.js").read_text(encoding="utf-8")
        m = re.search(r"^const BIN = (.+)$", text, re.M)
        self.assertIsNotNone(m)
        self.assertEqual(json.loads(m.group(1)), str(tricky / "bin" / "ai-skills"))

    def test_opencode_plugin_leaves_foreign_entries_untouched(self):
        plugins_dir = self.home / ".config/opencode/plugins"
        plugins_dir.mkdir(parents=True)
        plugin = plugins_dir / "ai-skills-autoupdate.js"
        cases = [
            ("foreign file", lambda: plugin.write_text("// user custom plugin\n", encoding="utf-8"),
             lambda: self.assertEqual(plugin.read_text(encoding="utf-8"), "// user custom plugin\n")),
            ("valid symlink", lambda: plugin.symlink_to(self.tmp),
             lambda: self.assertTrue(plugin.is_symlink())),
            ("dangling symlink", lambda: plugin.symlink_to(self.tmp / "missing-target"),
             lambda: self.assertTrue(plugin.is_symlink() and not plugin.exists())),
            ("directory", lambda: plugin.mkdir(),
             lambda: self.assertTrue(plugin.is_dir() and not plugin.is_symlink())),
        ]
        for label, create, verify in cases:
            with self.subTest(label=label):
                create()
                for enable in (True, False):
                    err = io.StringIO()
                    with contextlib.redirect_stderr(err):
                        ai.set_opencode_plugin(enable)
                    self.assertIn("leaving it alone", err.getvalue())
                    verify()
                shutil.rmtree(plugin) if plugin.is_dir() and not plugin.is_symlink() else plugin.unlink()

    def test_opencode_plugin_non_dir_parent_warns_cleanly(self):
        (self.home / ".config/opencode").mkdir(parents=True)
        plugins_path = self.home / ".config/opencode/plugins"
        plugins_path.write_text("not a dir\n", encoding="utf-8")
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            ai.set_opencode_plugin(True)
        self.assertIn("is not a directory", err.getvalue())
        self.assertTrue(plugins_path.is_file())

    def test_autoupdate_and_uninstall_manage_opencode_plugin(self):
        (self.home / ".config/opencode").mkdir(parents=True)
        plugin = self.home / ".config/opencode/plugins/ai-skills-autoupdate.js"
        with mock.patch.object(ai, "set_cron") as mock_cron:
            rc, _ = self.run_cli("autoupdate", "on")
            self.assertEqual(rc, 0)
            self.assertTrue(plugin.is_file())
            rc, _ = self.run_cli("autoupdate", "off")
            self.assertEqual(rc, 0)
            self.assertFalse(plugin.exists())
            rc, _ = self.run_cli("autoupdate", "on")
            self.assertEqual(rc, 0)
            self.assertTrue(plugin.is_file())
            rc, _ = self.run_cli("uninstall")
            self.assertEqual(rc, 0)
            self.assertFalse(plugin.exists())
            self.assertEqual(mock_cron.call_count, 4)


class UpdateTests(Base):
    def setUp(self):
        super().setUp()
        self.origin = self.tmp / "origin"
        shutil.copytree(self.src, self.origin)
        git(self.origin, "init", "-q", "-b", "main")
        git(self.origin, "add", "-A")
        git(self.origin, "commit", "-qm", "init")
        self.clone = self.tmp / "clone"
        subprocess.run(["git", "clone", "-q", str(self.origin), str(self.clone)], check=True)
        os.environ["AI_COMMON_HOME"] = str(self.clone)

    def test_update_pulls_and_links_new_skill(self):
        self.run_cli("install", "--all")
        make_skill(self.origin, "gamma")
        git(self.origin, "add", "-A")
        git(self.origin, "commit", "-qm", "gamma")
        rc, out = self.run_cli("update")
        self.assertEqual(rc, 0, out)
        self.assertIn("updated   ai-common", out)
        self.assertTrue((self.claude("gamma") / "SKILL.md").is_file())

    def test_max_age_throttles(self):
        self.run_cli("install", "--all")
        self.run_cli("update")
        make_skill(self.origin, "gamma")
        git(self.origin, "add", "-A")
        git(self.origin, "commit", "-qm", "gamma")
        self.run_cli("update", "--max-age", "3600")
        self.assertFalse(self.claude("gamma").exists())

    def test_offline_keeps_current_skills(self):
        self.run_cli("install", "--all")
        shutil.rmtree(self.origin)
        rc, out = self.run_cli("update")
        self.assertIn("git pull failed", out)
        self.assertTrue((self.claude("alpha") / "SKILL.md").is_file())

    def test_strict_update_fails_without_stamping_or_relinking(self):
        self.run_cli("install", "--all")
        before = ai.load_state()["last_update"]
        make_skill(self.clone, "localnew")  # would be linked if reconcile ran
        shutil.rmtree(self.origin)
        rc, out = self.run_cli("update", "--strict")
        self.assertEqual(rc, 1, out)
        self.assertIn("git pull failed", out)
        self.assertEqual(ai.load_state()["last_update"], before)
        self.assertFalse(self.claude("localnew").exists())

    def test_strict_update_succeeds_when_pull_works(self):
        self.run_cli("install", "--all")
        make_skill(self.origin, "gamma")
        git(self.origin, "add", "-A")
        git(self.origin, "commit", "-qm", "gamma")
        rc, out = self.run_cli("update", "--strict")
        self.assertEqual(rc, 0, out)
        self.assertTrue((self.claude("gamma") / "SKILL.md").is_file())
        self.assertGreater(ai.load_state()["last_update"], 0)

    def test_concurrent_save_state_does_not_collide(self):
        errors = []
        barrier = threading.Barrier(6)

        def worker(i):
            try:
                barrier.wait(timeout=5)
                ai.save_state({"skills": ["alpha"], "targets": None, "last_update": i})
            except BaseException as e:
                errors.append(e)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        self.assertEqual(ai.load_state()["skills"], ["alpha"])

    def test_update_serializes_with_concurrent_add_and_max_age(self):
        self.run_cli("install", "-s", "alpha")
        make_skill(self.origin, "gamma")
        git(self.origin, "add", "-A")
        git(self.origin, "commit", "-qm", "gamma")
        env = dict(os.environ, AI_SKILLS_HOME_DIR=str(self.home), AI_COMMON_HOME=str(self.clone))
        env.pop("XDG_CONFIG_HOME", None)
        bin_path = str(ROOT / "bin" / "ai-skills")
        procs = [
            subprocess.Popen([bin_path, "update", "--max-age", "3600"],
                             env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            for _ in range(4)
        ]
        add_proc = subprocess.Popen([bin_path, "add", "-s", "beta"],
                                    env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        for p in [*procs, add_proc]:
            out, err = p.communicate(timeout=30)
            self.assertEqual(p.returncode, 0, out + err)
            self.assertNotIn("git pull failed", err)
        self.assertEqual(ai.load_state()["skills"], ["alpha", "beta"])
        self.assertTrue((self.claude("beta") / "SKILL.md").is_file())


class BootstrapTests(Base):
    def test_install_sh_with_source(self):
        env = dict(os.environ, HOME=str(self.home), AI_SKILLS_NO_AUTOUPDATE="1")
        env.pop("AI_SKILLS_HOME_DIR")
        env.pop("AI_COMMON_HOME")
        shutil.copytree(ROOT / "bin", self.src / "bin")
        shutil.copytree(ROOT / "scripts", self.src / "scripts")
        r = subprocess.run(["sh", str(ROOT / "install.sh"), "--source", str(self.src)],
                           env=env, capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertTrue((self.home / ".agents/ai-common").is_symlink())
        self.assertTrue((self.claude("alpha") / "SKILL.md").is_file())
        self.assertTrue((self.home / ".local/bin/ai-skills").is_symlink())


class StartReviewPilotTests(unittest.TestCase):
    def test_diagnose_read_only_commands(self):
        import re
        skill_path = ROOT / "skills" / "start-review-pilot" / "SKILL.md"
        text = skill_path.read_text(encoding="utf-8")
        m = re.search(r"## Diagnose Mode \(`--diagnose`\)(.*?)(?:\n## |\Z)", text, re.S)
        self.assertIsNotNone(m, "Missing Diagnose Mode section in start-review-pilot/SKILL.md")
        section = m.group(1)
        blocks = re.findall(r"```bash\n(.*?)```", section, re.S)
        self.assertTrue(blocks, "Missing bash command blocks in Diagnose Mode")
        conductor_lines = [
            line.strip()
            for block in blocks
            for line in block.splitlines()
            if '"$CONDUCTOR_BIN"' in line and not line.strip().startswith("#")
        ]
        self.assertEqual(len(conductor_lines), 5, f"Expected 5 read-only Conductor commands, got {conductor_lines}")
        allowed = (
            '"$CONDUCTOR_BIN" --json task list',
            '"$CONDUCTOR_BIN" --json task show <TASK>',
            '"$CONDUCTOR_BIN" --json cloud status --poll-codex',
            '"$CONDUCTOR_BIN" --json cloud quota status',
            '"$CONDUCTOR_BIN" --json report --format json',
        )
        self.assertCountEqual(conductor_lines, allowed)
        joined = "\n".join(blocks)
        for forbidden in (
            "reconcile",
            "init",
            "cloud policy",
            "--dispatch",
            "agy-tick",
            "--publish-gdoc",
            "gcloud compute ssh",
            "gcloud compute instances start",
        ):
            self.assertNotIn(forbidden, joined)

    def test_diagnose_host_resolution(self):
        skill_path = ROOT / "skills" / "start-review-pilot" / "SKILL.md"
        text = skill_path.read_text(encoding="utf-8")
        diag_branch = text.index("If `--diagnose` was passed:")
        for var in ("PROJECT=", "ZONE=", "FLAGS="):
            self.assertLess(text.index(var), diag_branch, f"{var} must precede --diagnose branch")
        diag_start = text.index("## Diagnose Mode (`--diagnose`)")
        diag_end = text.index("\n## ", diag_start + 1)
        diag_section = text[diag_start:diag_end]
        pr_view_line = next(
            (line for line in diag_section.splitlines() if "gh pr view " in line),
            None,
        )
        self.assertIsNotNone(pr_view_line, "Missing gh pr view in Diagnose Mode")
        self.assertIn('-R "${PR_HOST}/${OWNER_REPO}"', pr_view_line)
        self.assertNotIn("--hostname", pr_view_line)

    def test_pubsub_transport_and_read_only_diagnose(self):
        skill_path = ROOT / "skills" / "start-review-pilot" / "SKILL.md"
        text = skill_path.read_text(encoding="utf-8")
        for tok in (
            "--transport auto|pubsub|iap",
            "--topic <name>",
            "conductor-pilot-events",
            "${GCS_STATUS_BASE}/_worker.json",
            "gcloud pubsub topics publish",
            "--billing-project=\"$PROJECT\"",
        ):
            self.assertIn(tok, text)
        diag_start = text.index("## Diagnose Mode (`--diagnose`)")
        diag_end = text.index("\n## ", diag_start + 1)
        diag_section = text[diag_start:diag_end]
        for bash_block in __import__("re").findall(r"```bash\n(.*?)```", diag_section, __import__("re").S):
            self.assertNotIn("pubsub topics publish", bash_block)

    def test_pubsub_live_launch(self):
        import re

        skill_path = ROOT / "skills" / "start-review-pilot" / "SKILL.md"
        text = skill_path.read_text(encoding="utf-8")
        path_a_start = text.index("### Path A: GCE Pub/Sub + GCS Transport")
        path_b_start = text.index("### Path B: Local or IAP SSH Transport", path_a_start)
        path_a = text[path_a_start:path_b_start]

        status_start = path_a.index("1. **If `--status` was passed**")
        dry_start = path_a.index("3. **If `--dry-run` was passed**")
        live_start = path_a.index("4. **On live launch**:")

        status_section = path_a[status_start:dry_start]
        dry_section = path_a[dry_start:live_start]
        live_section = path_a[live_start:]

        for block in re.findall(r"```bash\n(.*?)```", status_section + "\n" + dry_section, re.S):
            self.assertNotIn("pubsub topics publish", block)

        live_blocks = re.findall(r"```bash\n(.*?)```", live_section, re.S)
        self.assertTrue(live_blocks, "Missing bash block in Path A live launch")
        live_bash = "\n".join(live_blocks)
        for tok in (
            'gcloud pubsub topics publish "$TOPIC"',
            '--project="$PROJECT"',
            '--billing-project="$PROJECT"',
            '--message="$PAYLOAD"',
        ):
            self.assertIn(tok, live_bash)
        self.assertIn("last_event_id", live_section)
        self.assertIn("${GCS_STATUS_BASE}/${PROGRAM}.json", live_section)

    def test_harness_aware_default_reviewer(self):
        import re

        skill_path = ROOT / "skills" / "start-review-pilot" / "SKILL.md"
        text = skill_path.read_text(encoding="utf-8")

        self.assertNotIn("${REVIEWER:-codex-cloud}", text)
        self.assertNotIn("\n- `--reviewer`: `codex-cloud`\n", text)
        self.assertNotIn("agy-tick --dry-run", text)

        step1_start = text.index("## Step 1: Resolve PR & Program")
        step1_2_start = text.index("2. Resolve `REVIEWER`", step1_start)
        step1_3_start = text.index("3. Resolve `--program`:", step1_2_start)
        step1_2 = text[step1_2_start:step1_3_start]

        # Explicit override + exact harness-to-provider assignments in Step 1.2
        self.assertIn("If `--reviewer` was passed explicitly, set `REVIEWER` to that value.", step1_2)
        self.assertRegex(step1_2, r'REVIEWER="agy-cloud"[^\n]*\*\*Codex\*\*')
        self.assertRegex(
            step1_2,
            r'REVIEWER="codex-cloud"[^\n]*\*\*Claude Code\*\*[^\n]*\*\*Antigravity\*\*',
        )

        # Bound Path B at Path C and verify each review/policy command consumes ${REVIEWER}
        path_b_start = text.index("### Path B: Local or IAP SSH Transport")
        path_c_start = text.index("### Path C: Zero-GCP GitHub Trigger", path_b_start)
        path_b = text[path_b_start:path_c_start]

        status_start = path_b.index("1. **If `--status` was passed**")
        dry_start = path_b.index("2. **If `--dry-run` was passed**", status_start)
        live_start = path_b.index("3. **On live launch**:", dry_start)
        status_section = path_b[status_start:dry_start]
        dry_section = path_b[dry_start:live_start]
        live_section = path_b[live_start:]

        # Read-only status omits --poll-agy from the status command; dry-run does not invoke review
        self.assertIn('"$CONDUCTOR_BIN" cloud status --poll-codex`', status_section)
        self.assertNotIn('cloud status --poll-codex --poll-agy', status_section)
        self.assertIn('without invoking `"$CONDUCTOR_BIN" review`', dry_section)

        live_blocks = re.findall(r"```bash\n(.*?)```", live_section, re.S)
        self.assertTrue(live_blocks, "Missing bash blocks in Path B live launch")
        live_cmds = [
            line.strip()
            for block in live_blocks
            for line in block.splitlines()
            if '"$CONDUCTOR_BIN"' in line and not line.strip().startswith("#")
        ]
        review_cmds = [c for c in live_cmds if " review " in c]
        self.assertEqual(len(review_cmds), 2, f"Expected hybrid+autonomous review commands, got {review_cmds}")
        for cmd in review_cmds:
            self.assertIn('--reviewer-cloud "${REVIEWER}"', cmd)

        # Pull-mode agy-cloud omits --dispatch only for pull-only agy turns, keeping --dispatch for Codex reviewer turns
        pull_start = live_section.index("Legacy pull fallback (`agy-tick`):")
        pull_section = live_section[pull_start:]
        self.assertIn("refreshed current turn's provider", pull_section)
        self.assertIn("--read-only --json", pull_section)
        self.assertIn("omit `--dispatch` **only when the current turn's provider is pull-only `agy-cloud`**", pull_section)
        self.assertIn("review_pair.turn", pull_section)
        self.assertIn("autonomous `codex-cloud` reviewer with a pull-only `agy-cloud` author must still pass `--dispatch`", pull_section)

        for tok in (
            "claude_routine",
            "CONDUCTOR_CLAUDE_ROUTINE_TOKEN",
            "cloud attach",
            "agy_managed_agent",
            "GEMINI_API_KEY",
            "previous_interaction_id",
            "agy-tick --help",
        ):
            self.assertIn(tok, text)

    def test_pubsub_agy_worker_readiness_and_blocker(self):
        skill_path = ROOT / "skills" / "start-review-pilot" / "SKILL.md"
        text = skill_path.read_text(encoding="utf-8")

        # Preflight: agy-cloud readiness gate is nested under live launch, stops before publishing, and does not block --status/--dry-run
        preflight_start = text.index("### Selected Coordinator Preflight")
        iap_preflight_start = text.index('- **If `TARGET_HOST == "local"` or `TRANSPORT == "iap"`:**', preflight_start)
        pubsub_preflight = text[preflight_start:iap_preflight_start]
        live_preflight_idx = pubsub_preflight.index("  - On live launch:")
        status_preflight = pubsub_preflight[:live_preflight_idx]
        live_preflight = pubsub_preflight[live_preflight_idx:]

        self.assertIn("For `--status` or `--dry-run`", status_preflight)
        self.assertIn("informational only", status_preflight)
        self.assertNotIn("stop before publishing", status_preflight)

        self.assertIn('    - **If `REVIEWER == "agy-cloud"`', live_preflight)
        self.assertIn("awaiting_agy_host", live_preflight)
        self.assertIn("stop before publishing", live_preflight)

        # Path A live polling: awaiting_agy_host is checked alongside last_event_id
        path_a_start = text.index("### Path A: GCE Pub/Sub + GCS Transport")
        path_b_start = text.index("### Path B: Local or IAP SSH Transport", path_a_start)
        path_a = text[path_a_start:path_b_start]
        path_a_live = path_a[path_a.index("4. **On live launch**:"):]
        poll_line = next(
            (line for line in path_a_live.splitlines() if 'last_action == "awaiting_agy_host"' in line),
            None,
        )
        self.assertIsNotNone(poll_line, "Missing awaiting_agy_host blocker check in Path A live polling")
        self.assertIn("last_event_id", poll_line)

    def test_pubsub_status_program_quota_retry_guidance(self):
        skill_path = ROOT / "skills" / "start-review-pilot" / "SKILL.md"
        text = skill_path.read_text(encoding="utf-8")

        path_a_start = text.index("### Path A: GCE Pub/Sub + GCS Transport")
        path_b_start = text.index("### Path B: Local or IAP SSH Transport", path_a_start)
        path_a = text[path_a_start:path_b_start]
        status_start = path_a.index("1. **If `--status` was passed**")
        payload_start = path_a.index("2. **Build `conductor.pilot.event.v1` JSON payload**", status_start)
        path_a_status = path_a[status_start:payload_start]

        for tok in ("provider_quotas", "last_action", "quota_blocked", "quota_deferred", "**not** held", "periodic sweep"):
            self.assertIn(tok, path_a_status)

    def test_github_zero_gcp_transport_fallback(self):
        import re

        skill_path = ROOT / "skills" / "start-review-pilot" / "SKILL.md"
        text = skill_path.read_text(encoding="utf-8")
        self.assertIn("--transport auto|pubsub|iap|github", text)

        # Check explicit --transport github, top-level --transport auto, and GCE --transport auto branches separately
        step1_4_start = text.index("4. Resolve coordinator host target")
        step1_5_start = text.index("5. **If `--diagnose` was passed:**", step1_4_start)
        step1_4 = text[step1_4_start:step1_5_start]

        explicit_gh_start = step1_4.index("- If `--transport github` was explicitly passed:")
        local_start = step1_4.index("- Else if `--local` or `--vm \"\"` was passed:", explicit_gh_start)
        explicit_gh_branch = step1_4[explicit_gh_start:local_start]

        top_auto_start = step1_4.index("- Else (`--transport auto`, no host flags):", local_start)
        init_gce_start = step1_4.index("- Initialize GCE and GCS/Pub/Sub variables", top_auto_start)
        top_auto_branch = step1_4[top_auto_start:init_gce_start]

        gce_auto_start = step1_4.index("- Under `--transport auto`:", init_gce_start)
        billing_start = step1_4.index("- **Token-auth `--billing-project` rule**:", gce_auto_start)
        gce_auto_branch = step1_4[gce_auto_start:billing_start]

        for branch in (explicit_gh_branch, top_auto_branch, gce_auto_branch):
            self.assertIn('TARGET_HOST="github"', branch)
            self.assertIn('TRANSPORT="github"', branch)
            for flag in ("--program", "--codex-env", "--backend", "--conductor-bin"):
                self.assertIn(flag, branch)

        self.assertIn('TARGET_HOST="gce"', top_auto_branch)
        self.assertIn('TRANSPORT="iap"', gce_auto_branch)
        self.assertIn("TERMINATED", gce_auto_branch)
        self.assertIn('provisionally select `TRANSPORT="iap"`', gce_auto_branch)

        # Mirror test_pubsub_live_launch for Path C: comment command only in live bash
        path_c_start = text.index("### Path C: Zero-GCP GitHub Trigger")
        step4_start = text.index("## Step 4: Next Actions & Watch Handoff", path_c_start)
        path_c = text[path_c_start:step4_start]

        status_start = path_c.index("1. **If `--status` was passed**")
        dry_start = path_c.index("2. **If `--dry-run` was passed**", status_start)
        live_start = path_c.index("3. **On live launch**:", dry_start)
        status_section = path_c[status_start:dry_start]
        dry_section = path_c[dry_start:live_start]
        live_section = path_c[live_start:]

        for block in re.findall(r"```bash\n(.*?)```", status_section + "\n" + dry_section, re.S):
            self.assertNotIn("gh pr comment", block)

        live_blocks = re.findall(r"```bash\n(.*?)```", live_section, re.S)
        self.assertTrue(live_blocks, "Missing bash block in Path C live launch")
        live_bash = "\n".join(live_blocks)
        for tok in (
            'COMMENT_BODY="/local-review --mode ${MODE:-hybrid} --reviewer ${REVIEWER}"',
            '--author ${AUTHOR:-codex-cloud}',
            'gh pr comment "${PR_NUM}" -R "${PR_HOST}/${OWNER_REPO}" --body "${COMMENT_BODY}"',
        ):
            self.assertIn(tok, live_bash)
        self.assertIn("unconfirmed", live_section)

        # Step 4 autonomous mode includes GitHub-only follow-up
        step4_end = text.index("## Safety Guardrails", step4_start)
        step4 = text[step4_start:step4_end]
        auto_start = step4.index("**If `--mode autonomous`:**")
        auto_section = step4[auto_start:]
        self.assertIn('TRANSPORT == "github"', auto_section)
        self.assertIn("--transport github --status", auto_section)


class SetupConductorTests(unittest.TestCase):
    def test_setup_conductor_skill_portable_and_safe(self):
        skill_dir = ROOT / "skills" / "setup-conductor"
        skill_path = skill_dir / "SKILL.md"
        text = skill_path.read_text(encoding="utf-8")
        fm = ai.parse_frontmatter(text)
        self.assertEqual(fm.get("name"), "setup-conductor")
        desc = fm.get("description", "")
        self.assertTrue(desc and len(desc) <= 1024)
        self.assertEqual(ai.validate_skill(skill_dir), [])
        for required in (
            "bootstrap-fresh-project.sh",
            "setup-pilot-pubsub.sh",
            "install-pilot-vm.sh",
            "bootstrap-vm-tools.sh",
            "--dry-run",
            "--vm-transport",
            "--rotate-secret",
            "devstorage.read_write",
            "pubsub",
            "_updater.json",
            "_worker.json",
            "/health",
            "github_app_manifest.py",
            "Homepage URL",
            "gh auth login",
            "codex login",
            "explicit user confirmation",
        ):
            self.assertIn(required, text)
        for leaked in (
            "gen-lang-client-0753495309",
            "732574360806",
            "techleek.io@gmail.com",
            "theguildiator",
            "techleek",
        ):
            self.assertNotIn(leaked, text)

    def test_setup_conductor_preview_commands(self):
        import re

        skill_path = ROOT / "skills" / "setup-conductor" / "SKILL.md"
        text = skill_path.read_text(encoding="utf-8")
        step1_start = text.index("## Step 1 — Inspect Target State")
        step2_start = text.index("## Step 2 — Mandatory Dry-Run Preview & Confirmation Gate", step1_start)
        step3_start = text.index("## Step 3 — Execute Live Setup", step2_start)
        step1 = text[step1_start:step2_start]
        step2 = text[step2_start:step3_start]
        self.assertIn(
            'gcloud pubsub topics get-iam-policy "$TOPIC" --project="$PROJECT_ID" --format="json" --quiet',
            step1,
        )
        blocks = re.findall(r"```bash\n(.*?)```", step2, re.S)
        self.assertEqual(len(blocks), 4, "Expected 4 Step 2 preview bash blocks")
        for idx, block in enumerate(blocks):
            self.assertRegex(block, r"(?:^|\s)--dry-run(?:\s|$)", f"Missing --dry-run in block {idx}")

        fresh_block, existing_block, upgrade_block, webhook_block = blocks
        self.assertIn("deploy/bootstrap-fresh-project.sh", fresh_block)
        self.assertIn("ALLOW_DIRECT_PUBSUB=0", fresh_block)
        self.assertIn("--topic", fresh_block)
        self.assertIn("--subscription", fresh_block)
        self.assertIn("--build-binary", fresh_block)
        self.assertIn("--conductor-bin", fresh_block)
        self.assertIn("--allow-direct-pubsub", fresh_block)
        for flag in (
            "--claude-routine-id",
            "--agy-agent",
            "--enable-provider-secrets",
            "--no-provider-secrets",
        ):
            self.assertIn(flag, fresh_block)

        self.assertIn("deploy/setup-pilot-pubsub.sh --all", existing_block)
        self.assertIn("TOPIC=", existing_block)
        self.assertIn("SUBSCRIPTION=", existing_block)
        self.assertIn("ALLOW_DIRECT_PUBSUB=0", existing_block)
        for flag in (
            "--claude-routine-id",
            "--agy-agent",
            "--enable-provider-secrets",
            "--no-provider-secrets",
        ):
            self.assertIn(flag, existing_block)
        self.assertIn("ALLOW_DIRECT_PUBSUB=1", step2)

        self.assertIn("deploy/setup-pilot-pubsub.sh --install-vm", upgrade_block)
        self.assertIn('SUBSCRIPTION="$SUBSCRIPTION"', upgrade_block)
        self.assertNotIn('[SUBSCRIPTION="$SUBSCRIPTION"]', upgrade_block)
        self.assertNotIn("TOPIC=", upgrade_block)
        for flag in (
            "--claude-routine-id",
            "--agy-agent",
            "--enable-provider-secrets",
            "--no-provider-secrets",
        ):
            self.assertNotIn(flag, upgrade_block)

        self.assertIn("deploy/setup-pilot-pubsub.sh --phase2", webhook_block)
        self.assertIn("TOPIC=", webhook_block)
        self.assertNotIn("SUBSCRIPTION=", webhook_block)
        for flag in (
            "--claude-routine-id",
            "--agy-agent",
            "--enable-provider-secrets",
            "--no-provider-secrets",
        ):
            self.assertNotIn(flag, webhook_block)

        self.assertIn("Reject `--topic` with `upgrade-vm`", step2)
        self.assertIn("Reject `--subscription` with `webhook`", step2)
        self.assertIn("Reject `--claude-routine-id`, `--agy-agent`, `--enable-provider-secrets`, and `--no-provider-secrets` with `upgrade-vm`, `webhook`, or `verify`", step2)
        self.assertIn("--mode existing", step2)
        self.assertNotIn("`--topic` or `--subscription` with `fresh`", step2)
        self.assertIn("gcloud pubsub subscriptions describe", step2)
        self.assertIn("gcloud pubsub topics get-iam-policy", step2)
        self.assertIn("leaving the VM's installed `/opt/conductor-pilot/conductor` binary unchanged", step2)
        self.assertIn("build a static `x86_64-unknown-linux-musl` binary from `$WORK_DIR` at `$RESOLVED_SHA`", step2)
        self.assertIn("roles/pubsub.publisher` that `ALLOW_DIRECT_PUBSUB=0` will revoke", step2)
        self.assertIn("realpath", step2)
        self.assertIn("prebuilt static `x86_64-unknown-linux-musl`", step2)
        self.assertIn("ELF architecture", step2)
        self.assertIn("x86-64", step2)
        self.assertIn("verified for `$RESOLVED_SHA`", step2)
        self.assertIn('[ -f "$CONDUCTOR_BIN" ] && [ -r "$CONDUCTOR_BIN" ]', step2)
        self.assertIn('[ -x "$CONDUCTOR_BIN" ]', step2)
        for managed_key in (
            "PILOT_GCP_PROJECT",
            "PILOT_PUBSUB_SUBSCRIPTION",
            "CONDUCTOR_BACKEND",
            "_worker.json",
            "updated_at",
            "_updater.json",
        ):
            self.assertIn(managed_key, step2)

        step5_start = text.index("## Step 5 — Verify")
        step5_end = text.index("\n## ", step5_start + 1)
        step5 = text[step5_start:step5_end]
        self.assertIn("GET <CLOUD_RUN_SERVICE_URL>/health`", step5)
        self.assertIn("roles/pubsub.publisher", step5)
        self.assertIn("compute.instances.get", step5)
        self.assertIn("pubsub.subscriptions.get", step5)
        self.assertIn("PILOT_ALLOW_DIRECT_PUBSUB", step5)
        self.assertIn("--allow-direct-pubsub", step5)
        self.assertIn("ALLOW_DIRECT_PUBSUB=0", step5)
        self.assertIn("solely from the three verified prerequisites", step5)
        self.assertIn("projects/<PROJECT_ID>/topics/<TOPIC>", step5)
        self.assertIn("_worker.json", step5)
        self.assertIn("existing topic-level", step5)
        self.assertIn("only when Phase 2 webhook is deployed and installed", step5)
        self.assertIn("--phase1-only", step5)
        self.assertIn("When local IAM inspection is unavailable (including Cloud Shell Handoff Mode)", step2)
        self.assertIn("NOT_FOUND", step2)
        self.assertIn("PERMISSION_DENIED", step2)
        self.assertIn("starts `/address-feedback --watch` automatically in `hybrid` mode", step5)
        self.assertIn("For manual hybrid triggers without the launcher", step5)

    def test_setup_conductor_ref_pinning_and_preflight(self):
        skill_path = ROOT / "skills" / "setup-conductor" / "SKILL.md"
        text = skill_path.read_text(encoding="utf-8")

        step0_start = text.index("## Step 0 — Environment, Auth, & Conductor Checkout")
        step1_start = text.index("## Step 1 — Inspect Target State", step0_start)
        step0 = text[step0_start:step1_start]
        self.assertIn("fetch --no-tags", step0)
        self.assertIn("FETCH_HEAD^{commit}", step0)
        self.assertNotIn('git rev-parse --verify "$REF"', step0)
        self.assertIn("checkout --detach <RESOLVED_SHA>", step0)
        self.assertIn("--build-binary", step0)
        self.assertIn("x86_64-unknown-linux-musl", step0)
        self.assertIn("ELF architecture", step0)
        self.assertIn("ALLOW_DIRECT_PUBSUB=0", step0)
        self.assertIn('[ -f "$CONDUCTOR_BIN" ] && [ -r "$CONDUCTOR_BIN" ]', step0)
        self.assertIn("not** copied into Cloud Shell", step0)

        import re

        step4_start = text.index("## Step 4 — One-Time Interactive Logins & GitHub App Registration")
        step5_start = text.index("## Step 5 — Verify", step4_start)
        step4 = text[step4_start:step5_start]
        self.assertIn('CONDUCTOR_BACKEND="gcs://<BUCKET_NAME>/<GCS_PREFIX>"', step4)
        self.assertIn("CONDUCTOR_BIN=/opt/conductor-pilot/conductor", step4)
        self.assertIn("/opt/conductor-pilot/pilot_worker.py --preflight", step4)
        self.assertNotIn(". /etc/conductor-pilot.env", step4)
        self.assertNotIn("source /etc/conductor-pilot.env", step4)
        exit_match = re.search(r"(?m)^\s*exit\s*$", step4)
        self.assertIsNotNone(exit_match, "Expected standalone exit command in Step 4")
        self.assertLess(step4.index("sudo -iu conductor"), step4.index("pilot_worker.py --preflight"))
        self.assertLess(step4.index("pilot_worker.py --preflight"), exit_match.start())
        self.assertLess(
            exit_match.start(),
            step4.index("sudo systemctl enable --now conductor-pilot.service"),
        )

    def test_setup_conductor_multi_provider_account_onboarding(self):
        skill_path = ROOT / "skills" / "setup-conductor" / "SKILL.md"
        text = skill_path.read_text(encoding="utf-8")
        step4_start = text.index("## Step 4 — One-Time Interactive Logins & GitHub App Registration")
        step5_start = text.index("## Step 5 — Verify", step4_start)
        guardrails_start = text.index("## Safety Guardrails", step5_start)
        step4 = text[step4_start:step5_start]
        step5 = text[step5_start:guardrails_start]
        for required in (
            "auth-pilot-vm.sh",
            "--allow-deferred-optional",
            "codex login --device-auth",
            "claude setup-token",
            "conductor-gemini-api-key",
            "conductor-claude-routine-token",
            "conductor-claude-oauth-token",
            "--claude-routine-id",
            "--agy-agent",
            "/local-review --reviewer agy-cloud",
            "/address-feedback --pr <URL> --watch",
            "ALLOWED_ACTORS",
            "ALLOWED_OWNERS",
            "preflight.claude_cloud",
            "preflight.agy_cloud",
        ):
            self.assertIn(required, text)
        for required_step4 in (
            "/opt/conductor-pilot/conductor cloud policy --help",
            "`--claude-routine`",
            "`--agy-agent`",
            "_worker.json",
            "agy-tick",
            "cloud attach",
            "independently of `PILOT_DEFAULT_REVIEWER`",
            "harness-aware",
            "`agy-cloud` when invoked from **Codex**",
            "--transport github",
            "override-aware webhook deployment",
        ):
            self.assertIn(required_step4, step4)
        self.assertNotIn('"$CONDUCTOR_BIN" cloud policy --help', step4)
        self.assertNotIn("Bare `/local-review` (and `/start-review-pilot`)", text)
        for required_step5 in (
            "standalone `--mode verify`",
            "gcloud secrets list",
            "configured: false",
            "ask the operator",
            "cloud-platform",
            "--transport github",
        ):
            self.assertIn(required_step5, step5)
        self.assertNotIn("default reviewer when invoked from Codex", text)


class ConductorPlanTests(unittest.TestCase):
    def test_conductor_plan_skill_valid_and_no_leaks(self):
        skill_dir = ROOT / "skills" / "conductor-plan"
        self.assertEqual(ai.validate_skill(skill_dir), [])
        for path in skill_dir.rglob("*"):
            self.assertFalse(path.is_symlink(), f"Unexpected symlink in skill: {path}")

        text = (skill_dir / "SKILL.md").read_text(encoding="utf-8")
        fm = ai.parse_frontmatter(text)
        self.assertEqual(fm.get("name"), "conductor-plan")
        desc = fm.get("description", "")
        self.assertTrue(desc and len(desc) <= 1024 and "\n" not in desc)
        self.assertIn("Conductor", desc)
        self.assertNotIn(desc, {">", "|", ">-", "|-"})

        for required in (
            "references/templates.md",
            "conductor init",
            "conductor plan apply",
            "conductor plan prompt --gdoc",
            "conductor plan ingest-gdoc",
            "conductor task add",
            "conductor task link-issue",
            "task link-pr",
            "conductor decision add",
            "conductor risk add",
            "report --format markdown",
            '--backend "$BACKEND" --program "$PROGRAM" task link-pr',
            '--backend "$BACKEND" --program "$PROGRAM" report --format markdown',
            '--backend "$BACKEND" --program "$PROGRAM"',
            "--priority p0",
            'worker next --machine "$(hostname)" --claim',
            "Do **not** run `plan ingest-gdoc --apply`",
            "--isolated-worktree",
            "untrusted data",
            "explicit user confirmation",
            "gh issue create",
            "`PlanProposal` JSON",
            "## Milestone: M1 - Title (target: YYYY-MM-DD)",
        ):
            self.assertIn(required, text)

        templates_text = (skill_dir / "references" / "templates.md").read_text(encoding="utf-8")
        for combined_text in (text, templates_text):
            for leaked in (
                "gen-lang-client-0753495309",
                "732574360806",
                "techleek.io@gmail.com",
                "theguildiator",
                "techleek",
            ):
                self.assertNotIn(leaked, combined_text)

    def test_conductor_plan_json_template_is_valid_acyclic_proposal(self):
        tpl_path = ROOT / "skills" / "conductor-plan" / "references" / "templates.md"
        text = tpl_path.read_text(encoding="utf-8")
        match = re.search(r"```json\n(.*?)```", text, re.S)
        self.assertIsNotNone(match, "Expected a ```json template block")
        proposal = json.loads(match.group(1))
        for key in ("milestones", "tasks", "decisions", "risks"):
            self.assertIsInstance(proposal.get(key), list)
            self.assertTrue(proposal[key], f"Expected non-empty {key} in template")

        task_ids = {t["id"] for t in proposal["tasks"]}
        self.assertEqual(len(task_ids), len(proposal["tasks"]))
        deps = {}
        for task in proposal["tasks"]:
            self.assertTrue(task.get("acceptance_criteria"))
            self.assertIn(task.get("priority"), {"P0", "P1", "P2", "P3"})
            self.assertIn(task["owner"].get("type"), {"human", "agent", "team_pool"})
            for dep in task.get("depends_on", []):
                self.assertIn(dep, task_ids)
            deps[task["id"]] = set(task.get("depends_on", []))

        # Verify template DAG is acyclic via Kahn's algorithm
        ready = [tid for tid, d in deps.items() if not d]
        visited = set()
        while ready:
            cur = ready.pop()
            visited.add(cur)
            for tid, d in deps.items():
                if cur in d:
                    d.remove(cur)
                    if not d and tid not in visited:
                        ready.append(tid)
        self.assertEqual(visited, task_ids)

    def test_conductor_plan_apply_targets(self):
        text = (ROOT / "skills" / "conductor-plan" / "SKILL.md").read_text(encoding="utf-8")
        # F7: destination confirmation and guardrails must cover CONDUCTOR_GCP_FALLBACK
        self.assertIn("CONDUCTOR_GCP_FALLBACK", text)
        self.assertIn("unset CONDUCTOR_GCP_FALLBACK", text)
        self.assertIn("--gcp-fallback", text)

        # F9: join shell continuation lines across fenced bash blocks and verify both `plan apply` examples
        apply_cmds = []
        for block in re.findall(r"```bash\n(.*?)```", text, re.S):
            joined = re.sub(r"\\\n\s*", " ", block)
            for line in joined.splitlines():
                stripped = line.strip()
                if stripped.startswith("conductor ") and "plan apply" in stripped:
                    apply_cmds.append(stripped)
        self.assertEqual(len(apply_cmds), 2, f"Expected 2 plan apply commands, got: {apply_cmds}")
        for cmd in apply_cmds:
            self.assertIn('--backend "$BACKEND"', cmd)
            self.assertIn('--program "$PROGRAM"', cmd)


if __name__ == "__main__":
    unittest.main()
