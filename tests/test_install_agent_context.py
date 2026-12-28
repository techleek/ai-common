import base64
import contextlib
import importlib.util
import io
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import textwrap
import tomllib
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
HELPER_PATH = ROOT / "skills/install-agent-context/scripts/install_helper.py"
spec = importlib.util.spec_from_file_location("install_helper", HELPER_PATH)
helper = importlib.util.module_from_spec(spec)
spec.loader.exec_module(helper)


def git(cwd: Path, *args: str) -> None:
    env = dict(
        os.environ,
        GIT_AUTHOR_NAME="t",
        GIT_AUTHOR_EMAIL="t@t",
        GIT_COMMITTER_NAME="t",
        GIT_COMMITTER_EMAIL="t@t",
    )
    subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, env=env)


def make_fake_ctx(directory: Path, version_output: str, exit_code: int = 0) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    exe = directory / "ctx"
    exe.write_text(
        f"#!{sys.executable}\n"
        "import sys\n"
        f"print({version_output!r})\n"
        f"sys.exit({exit_code})\n",
        encoding="utf-8",
    )
    exe.chmod(0o755)
    return exe


class HelperTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        self.env_patch = {
            "HOME": str(self.home),
            "XDG_CACHE_HOME": str(self.home / ".cache"),
            "CTX_CACHE_DIR": "",
            "CTX_INSTALL_SOURCE": "",
            "AGENT_CONTEXT_HOME": "",
            "AGENT_CONTEXT_TOKEN": "",
            "ANTHROPIC_API_KEY": "",
            "OPENAI_API_KEY": "",
            "GEMINI_API_KEY": "",
            "GOOGLE_API_KEY": "",
            "GIT_CONFIG_COUNT": "",
        }
        # Clear every inherited GIT_CONFIG_KEY_n/VALUE_n too (and restore them afterwards):
        # tests overwrite and pop individual keys, which would otherwise leave a host-provided
        # GIT_CONFIG_COUNT pointing at missing keys and break git in later test modules.
        for k in os.environ:
            if k.startswith(("GIT_CONFIG_KEY_", "GIT_CONFIG_VALUE_")):
                self.env_patch[k] = ""
        self._old_env = {k: os.environ.get(k) for k in self.env_patch}
        for k, v in self.env_patch.items():
            if v == "":
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self.addCleanup(self._restore_env)

    def _restore_env(self):
        for k, v in self._old_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def run_helper(self, *argv: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = helper.main([str(a) for a in argv])
        return rc, out.getvalue(), err.getvalue()


class InspectTests(HelperTestBase):
    def test_inspect_https_remote_dirty_and_existing_files(self):
        git(self.repo, "init", "-q", "-b", "main")
        (self.repo / "README.md").write_text("hello\n", encoding="utf-8")
        git(self.repo, "add", "README.md")
        git(self.repo, "commit", "-qm", "init")
        git(self.repo, "remote", "add", "origin", "https://github.com/acme/widget.git")

        (self.repo / "AGENTS.md").write_text("# Agents\nRules here.\n", encoding="utf-8")
        (self.repo / "CLAUDE.md").symlink_to("AGENTS.md")
        (self.repo / ".context").mkdir()
        (self.repo / ".context/config.toml").write_text("[medium]\n", encoding="utf-8")
        (self.repo / ".cursor").mkdir()
        (self.repo / ".cursor/hooks.json").write_text('{"version": 1}\n', encoding="utf-8")

        rc, out, err = self.run_helper("inspect", "--repo-root", str(self.repo))
        self.assertEqual(rc, 0, err)
        data = json.loads(out)
        self.assertEqual(data["repo_root"], str(self.repo.resolve()))
        self.assertTrue(data["is_git_repo"])
        self.assertEqual(data["github_repo"], "acme/widget")
        self.assertEqual(data["default_branch"], "main")
        self.assertEqual(data["current_branch"], "main")
        self.assertTrue(data["dirty"])
        self.assertTrue(data["already_initialized"])
        self.assertTrue(data["existing_files"]["AGENTS.md"])
        self.assertTrue(data["existing_files"]["CLAUDE.md"])
        self.assertFalse(data["existing_files"][".agents/hooks.json"])
        self.assertTrue(data["existing_files"][".cursor/hooks.json"])
        self.assertFalse(data["existing_files"][".codex/hooks.json"])
        self.assertFalse(data["existing_files"][".gitignore"])
        self.assertTrue(data["claude_md_is_symlink"])
        self.assertEqual(data["agents_md_chars"], len("# Agents\nRules here.\n"))
        self.assertTrue(data["python_ok"])
        self.assertFalse(data["env"]["AGENT_CONTEXT_TOKEN"])
        self.assertFalse(data["env"]["ANTHROPIC_API_KEY"])
        self.assertFalse(data["env"]["OPENAI_API_KEY"])
        self.assertFalse(data["env"]["GEMINI_API_KEY"])
        self.assertFalse(data["env"]["GOOGLE_API_KEY"])

        secret_val = "github_pat_secret_inspect_123"
        gemini_val = "AIzaSyFakeSecretInspect456"
        os.environ["AGENT_CONTEXT_TOKEN"] = secret_val
        os.environ["GOOGLE_API_KEY"] = gemini_val
        rc2, out2, err2 = self.run_helper("inspect", "--repo-root", str(self.repo))
        self.assertEqual(rc2, 0, err2)
        self.assertNotIn(secret_val, out2)
        self.assertNotIn(gemini_val, out2)
        env2 = json.loads(out2)["env"]
        self.assertTrue(env2["AGENT_CONTEXT_TOKEN"])
        self.assertFalse(env2["ANTHROPIC_API_KEY"])
        self.assertFalse(env2["OPENAI_API_KEY"])
        self.assertFalse(env2["GEMINI_API_KEY"])
        self.assertTrue(env2["GOOGLE_API_KEY"])

    def test_inspect_ssh_remote_and_origin_head_overrides_feature_branch(self):
        git(self.repo, "init", "-q", "-b", "master")
        (self.repo / "README.md").write_text("hi\n", encoding="utf-8")
        git(self.repo, "add", "README.md")
        git(self.repo, "commit", "-qm", "init")
        git(self.repo, "remote", "add", "origin", "git@github.com:org-name/repo.name.git")
        # Simulate origin/HEAD -> origin/master while checked out on a feature branch
        (self.repo / ".git/refs/remotes/origin").mkdir(parents=True, exist_ok=True)
        head_sha = subprocess.check_output(
            ["git", "-C", str(self.repo), "rev-parse", "HEAD"], text=True
        ).strip()
        (self.repo / ".git/refs/remotes/origin/master").write_text(head_sha + "\n")
        git(self.repo, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/master")
        git(self.repo, "checkout", "-qb", "feat/setup")

        rc, out, err = self.run_helper("inspect", "--repo-root", str(self.repo))
        self.assertEqual(rc, 0, err)
        data = json.loads(out)
        self.assertEqual(data["github_repo"], "org-name/repo.name")
        self.assertEqual(data["default_branch"], "master")
        self.assertEqual(data["current_branch"], "feat/setup")
        self.assertFalse(data["dirty"])
        self.assertFalse(data["already_initialized"])

    def test_inspect_nonexistent_file_non_git_subdir_non_github_detached_and_tilde(self):
        # Missing path
        rc_miss, _, err_miss = self.run_helper("inspect", "--repo-root", str(self.tmp / "missing"))
        self.assertEqual(rc_miss, 1)
        self.assertIn("does not exist", err_miss)

        # Regular file path (not a directory)
        reg_file = self.tmp / "afile.txt"
        reg_file.write_text("x", encoding="utf-8")
        rc_file, _, err_file = self.run_helper("inspect", "--repo-root", str(reg_file))
        self.assertEqual(rc_file, 1)
        self.assertIn("not a directory", err_file)

        # Non-git directory
        non_git = self.tmp / "plain"
        non_git.mkdir()
        rc_ng, out_ng, err_ng = self.run_helper("inspect", "--repo-root", str(non_git))
        self.assertEqual(rc_ng, 0, err_ng)
        data_ng = json.loads(out_ng)
        self.assertFalse(data_ng["is_git_repo"])
        self.assertEqual(data_ng["github_repo"], "")
        self.assertEqual(data_ng["default_branch"], "main")
        self.assertEqual(data_ng["current_branch"], "")

        # Git subdir, spoofed/non-GitHub remote, detached HEAD, and tilde path
        tilde_repo = self.home / "tilde-repo"
        tilde_repo.mkdir()
        git(tilde_repo, "init", "-q", "-b", "topic")
        (tilde_repo / "sub").mkdir()
        (tilde_repo / "sub/f.txt").write_text("x\n", encoding="utf-8")
        git(tilde_repo, "add", "-A")
        git(tilde_repo, "commit", "-qm", "init")
        git(tilde_repo, "remote", "add", "origin", "https://evil-github.com/attacker/repo;id.git")
        git(tilde_repo, "checkout", "-q", "--detach", "HEAD")

        rc_sub, out_sub, err_sub = self.run_helper("inspect", "--repo-root", "~/tilde-repo/sub")
        self.assertEqual(rc_sub, 0, err_sub)
        data_sub = json.loads(out_sub)
        self.assertEqual(data_sub["repo_root"], str(tilde_repo.resolve()))
        self.assertEqual(data_sub["github_repo"], "")
        self.assertEqual(data_sub["default_branch"], "main")
        self.assertEqual(data_sub["current_branch"], "")

        # GitLab remote also returns empty github_repo
        git(tilde_repo, "remote", "set-url", "origin", "git@gitlab.com:team/project.git")
        rc_gl, out_gl, _ = self.run_helper("inspect", "--repo-root", str(tilde_repo))
        self.assertEqual(rc_gl, 0)
        self.assertEqual(json.loads(out_gl)["github_repo"], "")


class PostInitTests(HelperTestBase):
    def _seed_legacy_files(self, branch_in_repo: str = "master") -> None:
        git(self.repo, "init", "-q", "-b", branch_in_repo)
        (self.repo / "README.md").write_text("hi\n", encoding="utf-8")
        git(self.repo, "add", "README.md")
        git(self.repo, "commit", "-qm", "init")

        (self.repo / ".context").mkdir(parents=True)
        (self.repo / ".context/config.toml").write_text(
            "# Agent Context Framework configuration\n"
            "# Docs: https://github.com/ericlee88/agent-context\n\n"
            "[medium]\n"
            'type = "github-issues"\n\n'
            "[pr]\n"
            'default_branch = "main"\n'
            'branch_prefix = "context/curate"\n',
            encoding="utf-8",
        )
        wf_dir = self.repo / ".github/workflows"
        wf_dir.mkdir(parents=True)
        (wf_dir / "context-curate.yml").write_text(
            "name: Curate Agent Context\n\n"
            "jobs:\n"
            "  curate:\n"
            "    steps:\n"
            "      - name: Checkout repository\n"
            "        uses: actions/checkout@v4\n"
            "        with:\n"
            "          ref: main\n"
            "          fetch-depth: 0\n\n"
            "      - name: Install agent-context CLI\n"
            "        run: |\n"
            '          if [ -f pyproject.toml ] && grep -q \'name = "agent-context"\' pyproject.toml; then\n'
            "            pip install -e .\n"
            "          else\n"
            '            pip install "git+https://github.com/ericlee88/agent-context.git"\n'
            "          fi\n\n"
            "      - name: Run periodic context curation\n"
            "        run: ctx curate --open-pr\n",
            encoding="utf-8",
        )
        (wf_dir / "context-validate.yml").write_text(
            "name: Validate Agent Context\n\n"
            "jobs:\n"
            "  validate:\n"
            "    steps:\n"
            "      - name: Checkout repository\n"
            "        uses: actions/checkout@v4\n\n"
            "      - name: Install agent-context CLI\n"
            "        run: |\n"
            '          if [ -f pyproject.toml ] && grep -q \'name = "agent-context"\' pyproject.toml; then\n'
            "            pip install -e .\n"
            "          else\n"
            '            pip install "git+https://github.com/ericlee88/agent-context.git"\n'
            "          fi\n\n"
            "      - name: Validate\n"
            "        run: ctx validate --check-anchors\n",
            encoding="utf-8",
        )
        wrapper = self.repo / ".agents/skills/agent-context/scripts/ctx"
        wrapper.parent.mkdir(parents=True)
        wrapper.write_text(
            "#!/usr/bin/env bash\n"
            'pip install "${CTX_INSTALL_SOURCE:-git+https://github.com/ericlee88/agent-context.git}"\n',
            encoding="utf-8",
        )
        wrapper.chmod(0o644)

    def test_post_init_rewrites_urls_branch_permissions_gitignore_and_is_idempotent(self):
        self._seed_legacy_files(branch_in_repo="master")

        rc, out, err = self.run_helper("post-init", "--repo-root", str(self.repo))
        self.assertEqual(rc, 0, err)
        for rel in (
            ".context/config.toml",
            ".github/workflows/context-curate.yml",
            ".github/workflows/context-validate.yml",
            ".agents/skills/agent-context/scripts/ctx",
            ".gitignore",
        ):
            self.assertIn(rel, out)

        cfg = (self.repo / ".context/config.toml").read_text(encoding="utf-8")
        self.assertIn("# Docs: https://github.com/techleek/agent-context", cfg)
        self.assertEqual(tomllib.loads(cfg)["pr"]["default_branch"], "master")
        self.assertNotIn("ericlee88", cfg)

        curate = (self.repo / ".github/workflows/context-curate.yml").read_text(encoding="utf-8")
        self.assertIn("ref: master", curate)
        self.assertIn(
            'AGENT_CONTEXT_SOURCE: "git+https://github.com/techleek/agent-context.git"',
            curate,
        )
        self.assertIn('pip install "$AGENT_CONTEXT_SOURCE"', curate)
        self.assertNotIn("ericlee88", curate)

        validate = (self.repo / ".github/workflows/context-validate.yml").read_text(encoding="utf-8")
        self.assertIn("permissions:\n  contents: read\n", validate)
        self.assertIn(
            'AGENT_CONTEXT_SOURCE: "git+https://github.com/techleek/agent-context.git"',
            validate,
        )
        self.assertIn('pip install "$AGENT_CONTEXT_SOURCE"', validate)
        self.assertNotIn("ericlee88", validate)

        wrapper = self.repo / ".agents/skills/agent-context/scripts/ctx"
        wrapper_text = wrapper.read_text(encoding="utf-8")
        self.assertIn(
            "CTX_INSTALL_SOURCE:-git+https://github.com/techleek/agent-context.git",
            wrapper_text,
        )
        self.assertTrue(wrapper.stat().st_mode & stat.S_IXUSR)

        gitignore = (self.repo / ".gitignore").read_text(encoding="utf-8")
        self.assertIn(".context/.session/\n", gitignore)

        # Second run is a clean no-op
        rc2, out2, err2 = self.run_helper("post-init", "--repo-root", str(self.repo))
        self.assertEqual(rc2, 0, err2)
        self.assertIn("no changes needed", out2)

    def test_post_init_does_not_clobber_default_branch_with_feature_branch(self):
        self._seed_legacy_files(branch_in_repo="feat/install-agent-context")
        rc, _, err = self.run_helper("post-init", "--repo-root", str(self.repo))
        self.assertEqual(rc, 0, err)
        cfg = tomllib.loads((self.repo / ".context/config.toml").read_text(encoding="utf-8"))
        self.assertEqual(cfg["pr"]["default_branch"], "main")
        curate = (self.repo / ".github/workflows/context-curate.yml").read_text(encoding="utf-8")
        self.assertIn("ref: main", curate)
        self.assertNotIn("feat/install-agent-context", curate)

    def test_post_init_ignores_ambient_ctx_install_source_and_validates_explicit_source(self):
        self._seed_legacy_files(branch_in_repo="main")
        os.environ["CTX_INSTALL_SOURCE"] = "/tmp/local/agent-context"

        # Ambient local CTX_INSTALL_SOURCE must not leak into workflows or wrapper
        rc, _, err = self.run_helper("post-init", "--repo-root", str(self.repo))
        self.assertEqual(rc, 0, err)
        for rel in (
            ".github/workflows/context-curate.yml",
            ".github/workflows/context-validate.yml",
            ".agents/skills/agent-context/scripts/ctx",
        ):
            content = (self.repo / rel).read_text(encoding="utf-8")
            self.assertNotIn("/tmp/local/agent-context", content)
            self.assertIn("git+https://github.com/techleek/agent-context.git", content)

        # Explicit local path rejected
        rc_loc, _, err_loc = self.run_helper(
            "post-init", "--repo-root", str(self.repo), "--install-source", "/tmp/local/ac"
        )
        self.assertEqual(rc_loc, 2)
        self.assertIn("invalid --install-source", err_loc)

        # Shell/YAML metacharacters rejected
        for bad in (
            'git+https://github.com/techleek/agent-context.git";id',
            "git+https://github.com/techleek/agent-context.git$(whoami)",
            "git+https://github.com/techleek/agent-context.git\n      - run: id",
            "git+https://github.com/techleek/agent-context.git}evil",
        ):
            rc_bad, _, _ = self.run_helper(
                "post-init", "--repo-root", str(self.repo), "--install-source", bad
            )
            self.assertEqual(rc_bad, 2, f"expected rejection for {bad!r}")

    def test_post_init_explicit_install_source_updates_non_legacy_and_bare_preserves_pin(self):
        self._seed_legacy_files(branch_in_repo="main")
        # Initial migration to techleek
        rc, _, err = self.run_helper("post-init", "--repo-root", str(self.repo))
        self.assertEqual(rc, 0, err)

        # Explicit --install-source updates already-migrated URLs to a pinned fork
        fork_src = "git+https://github.com/myorg/agent-context.git@deadbeef"
        rc2, out2, err2 = self.run_helper(
            "post-init", "--repo-root", str(self.repo), "--install-source", fork_src
        )
        self.assertEqual(rc2, 0, err2)
        self.assertIn(".context/config.toml", out2)
        self.assertIn(".github/workflows/context-curate.yml", out2)
        self.assertIn(".github/workflows/context-validate.yml", out2)
        self.assertIn(".agents/skills/agent-context/scripts/ctx", out2)

        self.assertIn(
            "# Docs: https://github.com/myorg/agent-context",
            (self.repo / ".context/config.toml").read_text(encoding="utf-8"),
        )
        curate_text = (self.repo / ".github/workflows/context-curate.yml").read_text(encoding="utf-8")
        self.assertIn(f'AGENT_CONTEXT_SOURCE: "{fork_src}"', curate_text)
        self.assertIn('pip install "$AGENT_CONTEXT_SOURCE"', curate_text)
        self.assertIn(
            f"CTX_INSTALL_SOURCE:-{fork_src}",
            (self.repo / ".agents/skills/agent-context/scripts/ctx").read_text(encoding="utf-8"),
        )

        # Bare post-init must NOT downgrade the pinned fork back to mutable default
        rc3, out3, err3 = self.run_helper("post-init", "--repo-root", str(self.repo))
        self.assertEqual(rc3, 0, err3)
        self.assertIn("no changes needed", out3)
        self.assertIn(
            f'AGENT_CONTEXT_SOURCE: "{fork_src}"',
            (self.repo / ".github/workflows/context-curate.yml").read_text(encoding="utf-8"),
        )

    def test_private_source_secret_pinned_ref_omits_editable_and_validates(self):
        self._seed_legacy_files(branch_in_repo="main")
        pinned = "git+https://github.com/techleek/agent-context.git@v0.1.0#egg=agent-context"

        rc, _, err = self.run_helper(
            "post-init",
            "--repo-root",
            str(self.repo),
            "--install-source",
            pinned,
            "--private-source-secret",
            "AGENT_CONTEXT_TOKEN",
        )
        self.assertEqual(rc, 0, err)

        cfg = (self.repo / ".context/config.toml").read_text(encoding="utf-8")
        self.assertIn("# Docs: https://github.com/techleek/agent-context\n", cfg)
        self.assertNotIn("@v0.1.0", cfg)

        for wf_name in ("context-curate.yml", "context-validate.yml"):
            text = (self.repo / ".github/workflows" / wf_name).read_text(encoding="utf-8")
            self.assertIn('AGENT_CONTEXT_REF: "v0.1.0"', text)
            self.assertNotIn("AGENT_CONTEXT_SOURCE", text)
            self.assertIn("AGENT_CONTEXT_TOKEN: ${{ secrets.AGENT_CONTEXT_TOKEN }}", text)
            self.assertIn(f"uses: {helper.CHECKOUT_ACTION}", text)
            self.assertIn("repository: techleek/agent-context", text)
            self.assertIn("ref: ${{ env.AGENT_CONTEXT_REF }}", text)
            self.assertIn("token: ${{ secrets.AGENT_CONTEXT_TOKEN }}", text)
            self.assertIn("path: .agent-context-cli-src", text)
            self.assertIn("persist-credentials: false", text)
            self.assertIn("trap 'rm -rf .agent-context-cli-src' EXIT", text)
            self.assertIn("pip install --quiet ./.agent-context-cli-src", text)
            self.assertIn(
                'echo "::error::Missing Actions secret AGENT_CONTEXT_TOKEN required to install private agent-context package (configure in Settings -> Secrets and variables -> Actions)."',
                text,
            )
            self.assertIn("exit 1", text)
            # Must not use insteadOf credential URLs, inline git extraHeader, or PR-controlled `pip install -e .`
            self.assertNotIn("insteadOf", text)
            self.assertNotIn("extraHeader", text)
            self.assertNotIn("pip install -e .", text)
            self.assertNotIn("ericlee88", text)

            for step_header in ("- name: Check agent-context CLI token", "- name: Install agent-context CLI"):
                step_blk = text.split(step_header, 1)[1].split("run: |\n", 1)[1]
                step_script_lines = []
                for raw_line in step_blk.splitlines():
                    if raw_line and not raw_line.startswith("          "):
                        break
                    step_script_lines.append(raw_line)
                proc_sh = subprocess.run(
                    ["bash", "-n"],
                    input=textwrap.dedent("\n".join(step_script_lines)) + "\n",
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(proc_sh.returncode, 0, proc_sh.stderr)

        curate_text = (self.repo / ".github/workflows/context-curate.yml").read_text(encoding="utf-8")
        self.assertIn("concurrency:\n  group: context-curate\n  cancel-in-progress: false\n", curate_text)
        # Only `Checkout agent-context CLI` sets `persist-credentials: false` in curate.yml.
        self.assertEqual(curate_text.count("persist-credentials: false"), 1)

        validate_text = (self.repo / ".github/workflows/context-validate.yml").read_text(
            encoding="utf-8"
        )
        self.assertIn("id: install-ctx", validate_text)
        self.assertIn("IS_UNPRIVILEGED_PR:", validate_text)
        self.assertIn("if: steps.install-ctx.outputs.installed == 'true'", validate_text)
        # Both repo checkout and `Checkout agent-context CLI` set `persist-credentials: false`.
        self.assertEqual(validate_text.count("persist-credentials: false"), 2)
        self.assertIn("with:\n          persist-credentials: false\n", validate_text)

        # Subsequent step preserved in both workflows without forcing --check-hooks
        self.assertIn(
            "Run periodic context curation",
            (self.repo / ".github/workflows/context-curate.yml").read_text(encoding="utf-8"),
        )
        self.assertIn("run: ctx validate --check-anchors", validate_text)
        self.assertNotIn("--check-hooks", validate_text)

        # Idempotent re-run
        curate_before = (self.repo / ".github/workflows/context-curate.yml").read_text(
            encoding="utf-8"
        )
        rc2, out2, err2 = self.run_helper(
            "post-init",
            "--repo-root",
            str(self.repo),
            "--install-source",
            pinned,
            "--private-source-secret",
            "AGENT_CONTEXT_TOKEN",
        )
        self.assertEqual(rc2, 0, err2)
        self.assertIn("no changes needed", out2)
        self.assertEqual(
            (self.repo / ".github/workflows/context-curate.yml").read_text(encoding="utf-8"),
            curate_before,
        )

        # Reject invalid secret name and non-GitHub install source
        rc_bad_sec, _, err_bad_sec = self.run_helper(
            "post-init", "--repo-root", str(self.repo), "--private-source-secret", "bad-secret"
        )
        self.assertEqual(rc_bad_sec, 2)
        self.assertIn("invalid GitHub secret name", err_bad_sec)

        rc_non_gh, _, err_non_gh = self.run_helper(
            "post-init",
            "--repo-root",
            str(self.repo),
            "--install-source",
            "git+https://gitlab.com/org/agent-context.git",
            "--private-source-secret",
            "AGENT_CONTEXT_TOKEN",
        )
        self.assertEqual(rc_non_gh, 2)
        self.assertIn("requires a `git+https://github.com/", err_non_gh)

    def test_private_source_secret_fails_when_workflows_missing_or_unmatched(self):
        # No workflows at all
        rc_none, _, err_none = self.run_helper(
            "post-init", "--repo-root", str(self.repo), "--private-source-secret", "MY_TOKEN"
        )
        self.assertEqual(rc_none, 1)
        self.assertIn("no context workflow files exist", err_none)

        # Workflow exists with renamed install step
        wf_dir = self.repo / ".github/workflows"
        wf_dir.mkdir(parents=True)
        (wf_dir / "context-validate.yml").write_text(
            "name: Validate\njobs:\n  validate:\n    steps:\n      - name: Custom step\n        run: echo hi\n",
            encoding="utf-8",
        )
        rc_unm, _, err_unm = self.run_helper(
            "post-init", "--repo-root", str(self.repo), "--private-source-secret", "MY_TOKEN"
        )
        self.assertEqual(rc_unm, 1)
        self.assertIn("could not find an `Install agent-context CLI` step", err_unm)

    def test_branch_validation_quoting_idempotency_and_checkout_scoping(self):
        self._seed_legacy_files(branch_in_repo="main")
        # Add comments/indentation to config.toml and a second checkout + comment/id to curate workflow
        (self.repo / ".context/config.toml").write_text(
            "# Docs: https://github.com/techleek/agent-context\n\n"
            "[pr]  # pull request config\n"
            '  default_branch = "main"  # base branch\n'
            'branch_prefix = "context/curate"\n',
            encoding="utf-8",
        )
        (self.repo / ".github/workflows/context-curate.yml").write_text(
            "name: Curate Agent Context\n\n"
            "jobs:\n"
            "  curate:\n"
            "    steps:\n"
            "      - name: Checkout repository\n"
            "        uses: actions/checkout@v4\n"
            "        id: checkout\n"
            "        with:\n"
            "          # branch to curate\n"
            "          fetch-depth: 0\n"
            "          ref: main  # default\n\n"
            "      - name: Checkout helper repo\n"
            "        uses: actions/checkout@v4\n"
            "        with:\n"
            "          repository: org/other\n"
            "          ref: v2.3.1\n",
            encoding="utf-8",
        )

        # Reject newline/whitespace injection in --default-branch
        rc_bad, _, err_bad = self.run_helper(
            "post-init", "--repo-root", str(self.repo), "--default-branch", "main\n      - run: id"
        )
        self.assertEqual(rc_bad, 2)
        self.assertIn("invalid --default-branch", err_bad)

        # '#main' is quoted cleanly and idempotent across runs in both TOML and YAML
        rc1, _, err1 = self.run_helper(
            "post-init", "--repo-root", str(self.repo), "--default-branch", "#main"
        )
        self.assertEqual(rc1, 0, err1)
        cfg_text = (self.repo / ".context/config.toml").read_text(encoding="utf-8")
        self.assertEqual(tomllib.loads(cfg_text)["pr"]["default_branch"], "#main")
        self.assertIn("# base branch", cfg_text)

        curate_text = (self.repo / ".github/workflows/context-curate.yml").read_text(
            encoding="utf-8"
        )
        self.assertIn('ref: "#main"  # default', curate_text)
        self.assertIn("ref: v2.3.1", curate_text)  # second checkout untouched

        # Re-running with '#main' is idempotent (no corruption)
        rc2, out2, err2 = self.run_helper(
            "post-init", "--repo-root", str(self.repo), "--default-branch", "#main"
        )
        self.assertEqual(rc2, 0, err2)
        self.assertIn("no changes needed", out2)

        # First checkout without ref: must NOT corrupt second checkout's ref:
        (self.repo / ".github/workflows/context-curate.yml").write_text(
            "name: Curate\njobs:\n  curate:\n    steps:\n"
            "      - name: Checkout main repo\n"
            "        uses: actions/checkout@v4\n\n"
            "      - name: Checkout tooling\n"
            "        uses: actions/checkout@v4\n"
            "        with:\n"
            "          repository: org/tools\n"
            "          ref: v2.3.1\n",
            encoding="utf-8",
        )
        rc3, _, err3 = self.run_helper(
            "post-init", "--repo-root", str(self.repo), "--default-branch", "develop"
        )
        self.assertEqual(rc3, 0, err3)
        self.assertEqual(err3, "")
        self.assertIn(
            "ref: v2.3.1",
            (self.repo / ".github/workflows/context-curate.yml").read_text(encoding="utf-8"),
        )

    def test_post_init_refuses_symlinks_fixes_wrapper_mode_and_rejects_missing_root(self):
        # Missing --repo-root returns rc=1 cleanly (no FileNotFoundError)
        rc_miss, _, err_miss = self.run_helper(
            "post-init", "--repo-root", str(self.tmp / "does-not-exist")
        )
        self.assertEqual(rc_miss, 1)
        self.assertIn("does not exist", err_miss)

        # Symlinked .gitignore pointing outside repo is refused without touching external target
        outside = self.tmp / "outside.txt"
        outside.write_text("secret\n", encoding="utf-8")
        (self.repo / ".gitignore").symlink_to(outside)
        rc_sym, _, err_sym = self.run_helper("post-init", "--repo-root", str(self.repo))
        self.assertEqual(rc_sym, 1)
        self.assertIn("refusing symlink", err_sym)
        self.assertEqual(outside.read_text(encoding="utf-8"), "secret\n")
        (self.repo / ".gitignore").unlink()

        # Symlinked wrapper is also refused
        wrapper = self.repo / ".agents/skills/agent-context/scripts/ctx"
        wrapper.parent.mkdir(parents=True)
        wrapper.symlink_to(outside)
        rc_wrap_sym, _, err_wrap_sym = self.run_helper("post-init", "--repo-root", str(self.repo))
        self.assertEqual(rc_wrap_sym, 1)
        self.assertIn("refusing symlink", err_wrap_sym)
        wrapper.unlink()

        # Already-migrated wrapper with mode 0o644 gets chmod 0o755
        wrapper.write_text(
            "#!/usr/bin/env bash\n"
            'pip install "${CTX_INSTALL_SOURCE:-git+https://github.com/techleek/agent-context.git}"\n',
            encoding="utf-8",
        )
        wrapper.chmod(0o644)
        (self.repo / ".gitignore").write_text(".context/.session/\n", encoding="utf-8")
        rc_chmod, out_chmod, err_chmod = self.run_helper("post-init", "--repo-root", str(self.repo))
        self.assertEqual(rc_chmod, 0, err_chmod)
        self.assertIn(".agents/skills/agent-context/scripts/ctx", out_chmod)
        self.assertEqual(stat.S_IMODE(wrapper.stat().st_mode), 0o755)

    def test_gitignore_without_trailing_newline_and_already_present(self):
        gi = self.repo / ".gitignore"
        gi.write_text("node_modules/", encoding="utf-8")  # no trailing newline
        rc, _, err = self.run_helper("post-init", "--repo-root", str(self.repo))
        self.assertEqual(rc, 0, err)
        self.assertEqual(gi.read_text(encoding="utf-8"), "node_modules/\n.context/.session/\n")

        gi.write_text("node_modules/\n.context/.session\n", encoding="utf-8")
        rc2, out2, err2 = self.run_helper("post-init", "--repo-root", str(self.repo))
        self.assertEqual(rc2, 0, err2)
        self.assertIn("no changes needed", out2)
        self.assertEqual(gi.read_text(encoding="utf-8"), "node_modules/\n.context/.session\n")

    def test_post_init_pin_resolves_sha_with_auth_and_redacts_failures(self):
        import subprocess
        from unittest import mock

        self._seed_legacy_files(branch_in_repo="main")
        pinned_sha = "9922df006ea637b8be1fcb84c062bb5a7a07b949"
        seen_calls: list[tuple[list[str], dict[str, str] | None]] = []
        orig_run = helper._run

        def fake_run(cmd, *, cwd=None, timeout=30, extra_env=None, stdin_input=None):
            if cmd[:2] == ["git", "ls-remote"]:
                seen_calls.append((cmd, extra_env))
                return subprocess.CompletedProcess(
                    cmd, 0, stdout=f"{pinned_sha}\tHEAD\n", stderr=""
                )
            return orig_run(
                cmd, cwd=cwd, timeout=timeout, extra_env=extra_env, stdin_input=stdin_input
            )

        self.addCleanup(os.environ.pop, "CUSTOM_PAT", None)
        os.environ["CUSTOM_PAT"] = "ghp_super_secret_token_999"
        with mock.patch.object(helper, "_run", side_effect=fake_run):
            rc, out, err = self.run_helper(
                "post-init",
                "--repo-root",
                str(self.repo),
                "--pin",
                "--token-env",
                "CUSTOM_PAT",
                "--private-source-secret",
                "AGENT_CONTEXT_TOKEN",
            )
        self.assertEqual(rc, 0, err)
        self.assertEqual(len(seen_calls), 1)
        cmd, extra_env = seen_calls[0]
        self.assertEqual(
            cmd, ["git", "ls-remote", "--", "https://github.com/techleek/agent-context.git", "HEAD"]
        )
        expected_b64 = base64.b64encode(b"x-access-token:ghp_super_secret_token_999").decode("ascii")
        self.assertEqual(extra_env["GIT_TERMINAL_PROMPT"], "0")
        self.assertEqual(extra_env["GIT_CONFIG_COUNT"], "2")
        self.assertEqual(extra_env["GIT_CONFIG_KEY_0"], "credential.https://github.com.helper")
        self.assertEqual(extra_env["GIT_CONFIG_VALUE_0"], "")
        self.assertEqual(
            extra_env["GIT_CONFIG_KEY_1"],
            "http.https://github.com/techleek/agent-context.git.extraHeader",
        )
        self.assertEqual(extra_env["GIT_CONFIG_VALUE_1"], f"AUTHORIZATION: basic {expected_b64}")

        expected_src = f"git+https://github.com/techleek/agent-context.git@{pinned_sha}"
        curate_text = (self.repo / ".github/workflows/context-curate.yml").read_text(
            encoding="utf-8"
        )
        validate_text = (self.repo / ".github/workflows/context-validate.yml").read_text(
            encoding="utf-8"
        )
        wrapper_text = (self.repo / ".agents/skills/agent-context/scripts/ctx").read_text(
            encoding="utf-8"
        )
        self.assertIn(f'AGENT_CONTEXT_REF: "{pinned_sha}"', curate_text)
        self.assertIn("repository: techleek/agent-context", curate_text)
        self.assertIn("AGENT_CONTEXT_TOKEN", curate_text)
        self.assertIn(f'AGENT_CONTEXT_REF: "{pinned_sha}"', validate_text)
        self.assertIn("repository: techleek/agent-context", validate_text)
        self.assertIn(expected_src, wrapper_text)
        self.assertIn(".github/workflows/context-curate.yml", out)

        # Public/default pin without secret succeeds and writes pinned source into both workflows & wrapper
        shutil.rmtree(self.repo)
        self.repo.mkdir()
        self._seed_legacy_files(branch_in_repo="main")
        public_sha = "b" * 40
        with mock.patch.object(
            helper,
            "_run",
            side_effect=lambda cmd, *, cwd=None, timeout=30, extra_env=None, stdin_input=None: (
                subprocess.CompletedProcess(cmd, 0, stdout=f"{public_sha}\tHEAD\n", stderr="")
                if cmd[:2] == ["git", "ls-remote"]
                else orig_run(
                    cmd, cwd=cwd, timeout=timeout, extra_env=extra_env, stdin_input=stdin_input
                )
            ),
        ):
            rc_pub, _, err_pub = self.run_helper(
                "post-init", "--repo-root", str(self.repo), "--pin", "--token-env", ""
            )
        self.assertEqual(rc_pub, 0, err_pub)
        expected_pub = f"git+https://github.com/techleek/agent-context.git@{public_sha}"
        self.assertIn(
            expected_pub,
            (self.repo / ".github/workflows/context-curate.yml").read_text(encoding="utf-8"),
        )
        self.assertIn(
            expected_pub,
            (self.repo / ".github/workflows/context-validate.yml").read_text(encoding="utf-8"),
        )
        self.assertIn(
            expected_pub,
            (self.repo / ".agents/skills/agent-context/scripts/ctx").read_text(encoding="utf-8"),
        )

        # Auth failure on ls-remote redacts raw token AND base64 Basic auth and includes actionable private-repo hint
        def fake_fail(cmd, *, cwd=None, timeout=30, extra_env=None, stdin_input=None):
            if cmd[:2] == ["git", "ls-remote"]:
                return subprocess.CompletedProcess(
                    cmd,
                    128,
                    stdout="",
                    stderr=(
                        "fatal: auth failed with "
                        f"https://x-access-token:ghp_super_secret_token_999@github.com and basic {expected_b64}"
                    ),
                )
            return orig_run(
                cmd, cwd=cwd, timeout=timeout, extra_env=extra_env, stdin_input=stdin_input
            )

        shutil.rmtree(self.repo)
        self.repo.mkdir()
        self._seed_legacy_files(branch_in_repo="main")
        with mock.patch.object(helper, "_run", side_effect=fake_fail):
            rc_fail, _, err_fail = self.run_helper(
                "post-init",
                "--repo-root",
                str(self.repo),
                "--pin",
                "--token-env",
                "CUSTOM_PAT",
            )
        self.assertEqual(rc_fail, 1)
        self.assertIn("***", err_fail)
        self.assertNotIn("ghp_super_secret_token_999", err_fail)
        self.assertNotIn(expected_b64, err_fail)
        self.assertIn("AGENT_CONTEXT_TOKEN", err_fail)

    def test_post_init_pin_resolves_annotated_tag_and_avoids_suffix_collision(self):
        import subprocess
        from unittest import mock

        self._seed_legacy_files(branch_in_repo="main")
        orig_run = helper._run
        seen_cmds: list[list[str]] = []
        wrong_sha = "1" * 40
        right_branch_sha = "2" * 40
        tag_obj_sha = "3" * 40
        peeled_tag_sha = "4" * 40

        # 1. @main ignores suffix-matching refs/heads/feature/main
        def fake_branch(cmd, *, cwd=None, timeout=30, extra_env=None, stdin_input=None):
            if cmd[:2] == ["git", "ls-remote"]:
                seen_cmds.append(cmd)
                return subprocess.CompletedProcess(
                    cmd,
                    0,
                    stdout=(
                        f"{wrong_sha}\trefs/heads/feature/main\n"
                        f"{right_branch_sha}\trefs/heads/main\n"
                    ),
                    stderr="",
                )
            return orig_run(
                cmd, cwd=cwd, timeout=timeout, extra_env=extra_env, stdin_input=stdin_input
            )

        with mock.patch.object(helper, "_run", side_effect=fake_branch):
            rc, _, err = self.run_helper(
                "post-init",
                "--repo-root",
                str(self.repo),
                "--install-source",
                "git+https://github.com/techleek/agent-context.git@main",
                "--pin",
            )
        self.assertEqual(rc, 0, err)
        self.assertIn("refs/heads/main", seen_cmds[0])
        self.assertIn(
            f"@{right_branch_sha}",
            (self.repo / ".github/workflows/context-curate.yml").read_text(encoding="utf-8"),
        )

        # 2. Annotated tag resolves to peeled commit SHA (`^{}`)
        shutil.rmtree(self.repo)
        self.repo.mkdir()
        self._seed_legacy_files(branch_in_repo="main")
        seen_cmds.clear()

        def fake_tag(cmd, *, cwd=None, timeout=30, extra_env=None, stdin_input=None):
            if cmd[:2] == ["git", "ls-remote"]:
                seen_cmds.append(cmd)
                return subprocess.CompletedProcess(
                    cmd,
                    0,
                    stdout=(
                        f"{tag_obj_sha}\trefs/tags/v1\n"
                        f"{peeled_tag_sha}\trefs/tags/v1^{{}}\n"
                    ),
                    stderr="",
                )
            return orig_run(
                cmd, cwd=cwd, timeout=timeout, extra_env=extra_env, stdin_input=stdin_input
            )

        with mock.patch.object(helper, "_run", side_effect=fake_tag):
            rc_t, _, err_t = self.run_helper(
                "post-init",
                "--repo-root",
                str(self.repo),
                "--install-source",
                "git+https://github.com/techleek/agent-context.git@v1",
                "--pin",
            )
        self.assertEqual(rc_t, 0, err_t)
        self.assertIn("refs/tags/v1", seen_cmds[0])
        self.assertIn("refs/tags/v1^{}", seen_cmds[0])
        self.assertIn(
            f"@{peeled_tag_sha}",
            (self.repo / ".github/workflows/context-validate.yml").read_text(encoding="utf-8"),
        )

        # 3. Ambiguous ref matching both refs/heads/<ref> and refs/tags/<ref> errors cleanly
        def fake_ambig(cmd, *, cwd=None, timeout=30, extra_env=None, stdin_input=None):
            if cmd[:2] == ["git", "ls-remote"]:
                return subprocess.CompletedProcess(
                    cmd,
                    0,
                    stdout=(
                        f"{right_branch_sha}\trefs/heads/v1\n"
                        f"{peeled_tag_sha}\trefs/tags/v1\n"
                    ),
                    stderr="",
                )
            return orig_run(
                cmd, cwd=cwd, timeout=timeout, extra_env=extra_env, stdin_input=stdin_input
            )

        with mock.patch.object(helper, "_run", side_effect=fake_ambig):
            rc_a, _, err_a = self.run_helper(
                "post-init",
                "--repo-root",
                str(self.repo),
                "--install-source",
                "git+https://github.com/techleek/agent-context.git@v1",
                "--pin",
            )
        self.assertEqual(rc_a, 1)
        self.assertIn("matched both refs/heads/v1 and refs/tags/v1", err_a)

    def test_post_init_pin_preserves_existing_sha_and_rejects_bad_sha(self):
        import subprocess
        from unittest import mock

        self._seed_legacy_files(branch_in_repo="main")
        pinned_sha = "a" * 40
        pinned_src = f"git+https://github.com/techleek/agent-context.git@{pinned_sha}"
        orig_run = helper._run

        def fail_if_ls_remote(cmd, *, cwd=None, timeout=30, extra_env=None, stdin_input=None):
            if cmd[:2] == ["git", "ls-remote"]:
                raise AssertionError(
                    "git ls-remote should not be called when already pinned to 40-hex SHA"
                )
            return orig_run(
                cmd, cwd=cwd, timeout=timeout, extra_env=extra_env, stdin_input=stdin_input
            )

        with mock.patch.object(helper, "_run", side_effect=fail_if_ls_remote):
            rc, _, err = self.run_helper(
                "post-init",
                "--repo-root",
                str(self.repo),
                "--install-source",
                pinned_src,
                "--pin",
            )
        self.assertEqual(rc, 0, err)
        self.assertIn(
            pinned_src,
            (self.repo / ".agents/skills/agent-context/scripts/ctx").read_text(encoding="utf-8"),
        )

        # Invalid/short SHA returned by git ls-remote fails non-zero before modifying files
        shutil.rmtree(self.repo)
        self.repo.mkdir()
        self._seed_legacy_files(branch_in_repo="main")
        before_wrap = (self.repo / ".agents/skills/agent-context/scripts/ctx").read_text(
            encoding="utf-8"
        )

        def fake_bad_sha(cmd, *, cwd=None, timeout=30, extra_env=None, stdin_input=None):
            if cmd[:2] == ["git", "ls-remote"]:
                return subprocess.CompletedProcess(cmd, 0, stdout="deadbeef\tHEAD\n", stderr="")
            return orig_run(
                cmd, cwd=cwd, timeout=timeout, extra_env=extra_env, stdin_input=stdin_input
            )

        with mock.patch.object(helper, "_run", side_effect=fake_bad_sha):
            rc_bad, _, err_bad = self.run_helper(
                "post-init", "--repo-root", str(self.repo), "--pin"
            )
        self.assertEqual(rc_bad, 1)
        self.assertIn("40-char commit SHA", err_bad)
        self.assertEqual(
            (self.repo / ".agents/skills/agent-context/scripts/ctx").read_text(encoding="utf-8"),
            before_wrap,
        )

    def test_post_init_pin_handles_timeout_missing_git_and_validates_flags_before_network(self):
        import subprocess
        from unittest import mock

        self._seed_legacy_files(branch_in_repo="main")
        orig_run = helper._run
        before_wrap = (self.repo / ".agents/skills/agent-context/scripts/ctx").read_text(
            encoding="utf-8"
        )

        # 1. Invalid flags fail rc==2 BEFORE invoking git ls-remote
        def forbid_ls_remote(cmd, *, cwd=None, timeout=30, extra_env=None, stdin_input=None):
            if cmd[:2] == ["git", "ls-remote"]:
                raise AssertionError("git ls-remote should not run when flags fail validation")
            return orig_run(
                cmd, cwd=cwd, timeout=timeout, extra_env=extra_env, stdin_input=stdin_input
            )

        with mock.patch.object(helper, "_run", side_effect=forbid_ls_remote):
            rc_tok, _, err_tok = self.run_helper(
                "post-init", "--repo-root", str(self.repo), "--pin", "--token-env", "bad-name"
            )
            self.assertEqual(rc_tok, 2)
            self.assertIn("invalid --token-env", err_tok)

            rc_ng, _, err_ng = self.run_helper(
                "post-init",
                "--repo-root",
                str(self.repo),
                "--install-source",
                "git+https://gitlab.com/org/agent-context.git",
                "--pin",
            )
            self.assertEqual(rc_ng, 2)
            self.assertIn("--pin requires a valid", err_ng)

            rc_br, _, err_br = self.run_helper(
                "post-init",
                "--repo-root",
                str(self.repo),
                "--pin",
                "--default-branch",
                "bad branch",
            )
            self.assertEqual(rc_br, 2)
            self.assertIn("invalid --default-branch", err_br)

        # 2. TimeoutExpired & FileNotFoundError fail gracefully rc==1 with secret redacted
        self.addCleanup(os.environ.pop, "PIN_PAT", None)
        os.environ["PIN_PAT"] = "ghp_timeout_secret_123"

        def raise_timeout(cmd, *, cwd=None, timeout=30, extra_env=None, stdin_input=None):
            if cmd[:2] == ["git", "ls-remote"]:
                raise subprocess.TimeoutExpired(
                    cmd, timeout, stderr=b"ghp_timeout_secret_123"
                )
            return orig_run(
                cmd, cwd=cwd, timeout=timeout, extra_env=extra_env, stdin_input=stdin_input
            )

        with mock.patch.object(helper, "_run", side_effect=raise_timeout):
            rc_to, _, err_to = self.run_helper(
                "post-init", "--repo-root", str(self.repo), "--pin", "--token-env", "PIN_PAT"
            )
        self.assertEqual(rc_to, 1)
        self.assertIn("git ls-remote failed", err_to)
        self.assertNotIn("ghp_timeout_secret_123", err_to)

        def raise_no_git(cmd, *, cwd=None, timeout=30, extra_env=None, stdin_input=None):
            if cmd[:2] == ["git", "ls-remote"]:
                raise FileNotFoundError(2, "No such file or directory", "git")
            return orig_run(
                cmd, cwd=cwd, timeout=timeout, extra_env=extra_env, stdin_input=stdin_input
            )

        with mock.patch.object(helper, "_run", side_effect=raise_no_git):
            rc_fnf, _, err_fnf = self.run_helper(
                "post-init", "--repo-root", str(self.repo), "--pin", "--token-env", "PIN_PAT"
            )
        self.assertEqual(rc_fnf, 1)
        self.assertIn("git ls-remote failed", err_fnf)
        self.assertEqual(
            (self.repo / ".agents/skills/agent-context/scripts/ctx").read_text(encoding="utf-8"),
            before_wrap,
        )

    def test_post_init_hardens_curate_workflow_inputs_idempotently(self):
        self._seed_legacy_files(branch_in_repo="main")
        curate_path = self.repo / ".github/workflows/context-curate.yml"
        curate_path.write_text(
            "name: Curate Agent Context\n\n"
            "jobs:\n"
            "  curate:\n"
            "    steps:\n"
            "      - name: Checkout repository\n"
            "        uses: actions/checkout@v4\n"
            "        with:\n"
            "          ref: main\n\n"
            "      - name: Install agent-context CLI\n"
            "        run: |\n"
            '          pip install "git+https://github.com/techleek/agent-context.git"\n\n'
            "      - name: Run periodic context curation\n"
            "        env:\n"
            "          GITHUB_TOKEN: ${{ secrets.GITHUB_TOKEN }}\n"
            "          GEMINI_API_KEY: ${{ secrets.GEMINI_API_KEY }}\n"
            "        run: |\n"
            '          PROVIDER="${{ inputs.provider || \'heuristic\' }}"\n'
            '          if [ "${{ inputs.dry_run }}" = "true" ]; then\n'
            '            ctx curate --provider "$PROVIDER" --dry-run\n'
            "          else\n"
            '            ctx curate --provider "$PROVIDER" --open-pr\n'
            "          fi\n",
            encoding="utf-8",
        )
        (self.repo / ".gitignore").write_text(".context/.session/\n", encoding="utf-8")

        rc1, out1, err1 = self.run_helper("post-init", "--repo-root", str(self.repo))
        self.assertEqual(rc1, 0, err1)
        self.assertIn(".github/workflows/context-curate.yml", out1)
        self.assertNotIn("warning:", err1)
        updated = curate_path.read_text(encoding="utf-8")
        self.assertIn("          INPUT_PROVIDER: ${{ inputs.provider }}", updated)
        self.assertIn("          INPUT_DRY_RUN: ${{ inputs.dry_run }}", updated)
        self.assertIn('          PROVIDER="${INPUT_PROVIDER:-heuristic}"', updated)
        self.assertIn('          if [ "${INPUT_DRY_RUN:-false}" = "true" ]; then', updated)
        run_section = updated.split("run: |", 2)[-1]
        self.assertNotIn("${{ inputs.", run_section)

        # Second run is strictly idempotent.
        rc2, out2, err2 = self.run_helper("post-init", "--repo-root", str(self.repo))
        self.assertEqual(rc2, 0, err2)
        self.assertIn("no changes needed", out2)
        self.assertEqual(curate_path.read_text(encoding="utf-8"), updated)

    def test_post_init_hardens_curate_step_without_env_block_flow_env_and_warns_on_drift(self):
        self._seed_legacy_files(branch_in_repo="main")
        curate_path = self.repo / ".github/workflows/context-curate.yml"
        (self.repo / ".gitignore").write_text(".context/.session/\n", encoding="utf-8")

        # 1. Step with NO env: block + nested env: text inside run: + double-quoted provider default
        curate_path.write_text(
            "name: Curate Agent Context\n\n"
            "jobs:\n"
            "  curate:\n"
            "    steps:\n"
            "      - name: Checkout repository\n"
            "        uses: actions/checkout@v4\n"
            "        with:\n"
            "          ref: main\n\n"
            "      - name: Install agent-context CLI\n"
            "        run: |\n"
            '          pip install "git+https://github.com/techleek/agent-context.git"\n\n'
            "      - name: Run periodic context curation\n"
            "        run: |\n"
            '          PROVIDER="${{ inputs.provider || "auto" }}"\n'
            '          if [ "${{ inputs.dry_run }}" = "true" ]; then\n'
            '            env:\n'
            '            ctx curate --provider "$PROVIDER" --dry-run\n'
            "          fi\n",
            encoding="utf-8",
        )
        rc1, _, err1 = self.run_helper("post-init", "--repo-root", str(self.repo))
        self.assertEqual(rc1, 0, err1)
        out_no_env = curate_path.read_text(encoding="utf-8")
        self.assertIn(
            "      - name: Run periodic context curation\n"
            "        env:\n"
            "          INPUT_PROVIDER: ${{ inputs.provider }}\n"
            "          INPUT_DRY_RUN: ${{ inputs.dry_run }}\n"
            "        run: |",
            out_no_env,
        )
        self.assertIn('          PROVIDER="${INPUT_PROVIDER:-auto}"', out_no_env)
        rc1b, out1b, _ = self.run_helper("post-init", "--repo-root", str(self.repo))
        self.assertEqual(rc1b, 0)
        self.assertIn("no changes needed", out1b)

        # 2. Step with flow `env: {}` + residual unrewritten `${{ inputs.extra }}` warns user
        curate_path.write_text(
            "name: Curate Agent Context\n\n"
            "jobs:\n"
            "  curate:\n"
            "    steps:\n"
            "      - name: Checkout repository\n"
            "        uses: actions/checkout@v4\n"
            "        with:\n"
            "          ref: main\n\n"
            "      - name: Install agent-context CLI\n"
            "        run: |\n"
            '          pip install "git+https://github.com/techleek/agent-context.git"\n\n'
            "      - name: Run periodic context curation\n"
            "        env: {}\n"
            "        run: |\n"
            '          PROVIDER="${{ inputs.provider || \'auto\' }}"\n'
            '          EXTRA="${{ inputs.extra }}"\n',
            encoding="utf-8",
        )
        rc2, _, err2 = self.run_helper("post-init", "--repo-root", str(self.repo))
        self.assertEqual(rc2, 0)
        self.assertIn("warning:", err2)
        self.assertIn(".github/workflows/context-curate.yml", err2)
        flow_out = curate_path.read_text(encoding="utf-8")
        self.assertNotIn("env: {}", flow_out)
        self.assertIn("          INPUT_PROVIDER: ${{ inputs.provider }}", flow_out)

    def test_post_init_workflow_source_env_with_existing_env_and_pin_preservation(self):
        self._seed_legacy_files(branch_in_repo="main")
        (self.repo / ".gitignore").write_text(".context/.session/\n", encoding="utf-8")
        curate_wf = self.repo / ".github/workflows/context-curate.yml"
        validate_wf = self.repo / ".github/workflows/context-validate.yml"

        curate_wf.write_text(
            "name: Curate Agent Context\n\n"
            "env:\n"
            "  FOO: bar\n\n"
            "jobs:\n"
            "  curate:\n"
            "    steps:\n"
            "      - name: Install agent-context CLI\n"
            "        run: |\n"
            '          pip install "git+https://github.com/ericlee88/agent-context.git"\n',
            encoding="utf-8",
        )
        validate_wf.write_text(
            "name: Validate Agent Context\n\n"
            "env: {}\n\n"
            "jobs:\n"
            "  validate:\n"
            "    steps:\n"
            "      - name: Install agent-context CLI\n"
            "        run: |\n"
            '          pip install "git+https://github.com/ericlee88/agent-context.git"\n',
            encoding="utf-8",
        )

        rc1, _, err1 = self.run_helper("post-init", "--repo-root", str(self.repo))
        self.assertEqual(rc1, 0, err1)
        curate_out = curate_wf.read_text(encoding="utf-8")
        self.assertIn("  FOO: bar\n", curate_out)
        self.assertIn(
            '  AGENT_CONTEXT_SOURCE: "git+https://github.com/techleek/agent-context.git"\n',
            curate_out,
        )
        self.assertIn('pip install "$AGENT_CONTEXT_SOURCE"', curate_out)
        self.assertEqual(curate_out.count("AGENT_CONTEXT_SOURCE:"), 1)

        validate_out = validate_wf.read_text(encoding="utf-8")
        self.assertNotIn("env: {}", validate_out)
        self.assertIn(
            'env:\n  AGENT_CONTEXT_SOURCE: "git+https://github.com/techleek/agent-context.git"\n',
            validate_out,
        )
        self.assertIn('pip install "$AGENT_CONTEXT_SOURCE"', validate_out)

        # Bare post-init preserves an already-pinned AGENT_CONTEXT_SOURCE in workflow env
        pinned_src = "git+https://github.com/techleek/agent-context.git@deadbeef"
        rc_pin, _, err_pin = self.run_helper(
            "post-init", "--repo-root", str(self.repo), "--install-source", pinned_src
        )
        self.assertEqual(rc_pin, 0, err_pin)
        rc_bare, out_bare, err_bare = self.run_helper("post-init", "--repo-root", str(self.repo))
        self.assertEqual(rc_bare, 0, err_bare)
        self.assertIn("no changes needed", out_bare)
        self.assertIn(f'AGENT_CONTEXT_SOURCE: "{pinned_src}"', curate_wf.read_text(encoding="utf-8"))

    def test_post_init_private_secret_fork_skip_and_fail_fast(self):
        self._seed_legacy_files(branch_in_repo="main")
        (self.repo / ".gitignore").write_text(".context/.session/\n", encoding="utf-8")
        curate_wf = self.repo / ".github/workflows/context-curate.yml"
        validate_wf = self.repo / ".github/workflows/context-validate.yml"

        pinned = "git+https://github.com/techleek/agent-context.git@v0.2.0"
        rc, _, err = self.run_helper(
            "post-init",
            "--repo-root",
            str(self.repo),
            "--install-source",
            pinned,
            "--private-source-secret",
            "AGENT_CONTEXT_TOKEN",
        )
        self.assertEqual(rc, 0, err)

        curate_text = curate_wf.read_text(encoding="utf-8")
        self.assertEqual(curate_text.count("AGENT_CONTEXT_REF:"), 1)
        self.assertNotIn("AGENT_CONTEXT_SOURCE", curate_text)
        self.assertNotIn('pip install "https', curate_text)
        self.assertIn('echo "::error::Missing Actions secret AGENT_CONTEXT_TOKEN', curate_text)
        self.assertNotIn("IS_UNPRIVILEGED_PR", curate_text)
        self.assertNotIn("IS_FORK_PR", curate_text)
        self.assertEqual(curate_text.count("pip install --quiet ./.agent-context-cli-src"), 1)
        self.assertNotIn("insteadOf", curate_text)
        self.assertNotIn("extraHeader", curate_text)

        val_text = validate_wf.read_text(encoding="utf-8")
        self.assertLess(val_text.index("permissions:"), val_text.index("env:"))
        self.assertEqual(val_text.count("AGENT_CONTEXT_REF:"), 1)
        self.assertNotIn("AGENT_CONTEXT_SOURCE", val_text)
        self.assertIn("id: install-ctx", val_text)
        self.assertIn(
            "IS_UNPRIVILEGED_PR: ${{ github.event_name == 'pull_request' && (github.event.pull_request.head.repo.full_name != github.repository || github.actor == 'dependabot[bot]' || github.event.pull_request.user.login == 'dependabot[bot]') }}",
            val_text,
        )
        self.assertIn('echo "installed=true" >> "$GITHUB_OUTPUT"', val_text)
        self.assertIn('elif [ "${IS_UNPRIVILEGED_PR:-false}" = "true" ]; then', val_text)
        self.assertIn("::notice::Skipping full agent-context validation on unprivileged PR", val_text)
        self.assertIn('echo "installed=false" >> "$GITHUB_OUTPUT"', val_text)
        self.assertIn('echo "::error::Missing Actions secret AGENT_CONTEXT_TOKEN', val_text)
        self.assertEqual(val_text.count("if: steps.install-ctx.outputs.installed == 'true'"), 3)
        self.assertIn(
            "      - name: Validate\n"
            "        if: steps.install-ctx.outputs.installed == 'true'\n"
            "        run: ctx validate --check-anchors\n",
            val_text,
        )
        self.assertNotIn("--check-hooks", val_text)

        # Idempotent re-run
        rc2, out2, err2 = self.run_helper(
            "post-init",
            "--repo-root",
            str(self.repo),
            "--install-source",
            pinned,
            "--private-source-secret",
            "AGENT_CONTEXT_TOKEN",
        )
        self.assertEqual(rc2, 0, err2)
        self.assertIn("no changes needed", out2)

        # Does not overwrite an explicit custom `if:` on the validate step
        custom_val = validate_wf.read_text(encoding="utf-8").replace(
            "      - name: Validate\n        if: steps.install-ctx.outputs.installed == 'true'",
            "      - name: Validate\n        if: always()",
        )
        validate_wf.write_text(custom_val, encoding="utf-8")
        rc3, _, err3 = self.run_helper(
            "post-init",
            "--repo-root",
            str(self.repo),
            "--install-source",
            pinned,
            "--private-source-secret",
            "AGENT_CONTEXT_TOKEN",
        )
        self.assertEqual(rc3, 0, err3)
        after_custom = validate_wf.read_text(encoding="utf-8")
        self.assertEqual(after_custom.count("if: always()"), 1)
        self.assertEqual(after_custom.count("if: steps.install-ctx.outputs.installed == 'true'"), 2)

    def test_post_init_updates_validate_push_branch_and_skips_missing_curate_ref_warning(self):
        self._seed_legacy_files(branch_in_repo="main")
        (self.repo / ".gitignore").write_text(".context/.session/\n", encoding="utf-8")
        curate_wf = self.repo / ".github/workflows/context-curate.yml"
        validate_wf = self.repo / ".github/workflows/context-validate.yml"

        curate_wf.write_text(
            "name: Curate Agent Context\n\n"
            "env:\n"
            '  AGENT_CONTEXT_SOURCE: "git+https://github.com/techleek/agent-context.git"\n\n'
            "jobs:\n"
            "  curate:\n"
            "    steps:\n"
            "      - name: Checkout repository\n"
            "        uses: actions/checkout@11d5960a326750d5838078e36cf38b85af677262 # v4\n"
            "        with:\n"
            "          fetch-depth: 0\n\n"
            "      - name: Install agent-context CLI\n"
            '        run: pip install "$AGENT_CONTEXT_SOURCE"\n',
            encoding="utf-8",
        )
        # 1. Single-item block list in push.branches updates cleanly while pull_request.branches stays intact
        validate_wf.write_text(
            "name: Validate Agent Context\n\n"
            "on:\n"
            "  pull_request:\n"
            "    branches:\n"
            '      - "main"\n'
            "  push:\n"
            "    branches:\n"
            '      - "main"  # primary\n\n'
            "permissions:\n"
            "  contents: read\n\n"
            "jobs:\n"
            "  validate:\n"
            "    steps:\n"
            "      - name: Validate\n"
            "        run: ctx validate --check-anchors\n",
            encoding="utf-8",
        )

        rc1, _, err1 = self.run_helper(
            "post-init", "--repo-root", str(self.repo), "--default-branch", "#main"
        )
        self.assertEqual(rc1, 0, err1)
        self.assertEqual(err1, "")
        val1 = validate_wf.read_text(encoding="utf-8")
        self.assertIn('  pull_request:\n    branches:\n      - "main"\n', val1)
        self.assertIn('  push:\n    branches:\n      - "#main"  # primary\n', val1)

        # 2. Inline single-item list updates; multi-branch list stays untouched
        validate_wf.write_text(
            "name: Validate Agent Context\n\n"
            "on:\n"
            "  pull_request:\n"
            "  push:\n"
            "    branches: [main] # inline\n\n"
            "permissions:\n"
            "  contents: read\n\n"
            "jobs:\n"
            "  validate:\n"
            "    steps:\n"
            "      - name: Validate\n"
            "        run: ctx validate --check-anchors\n",
            encoding="utf-8",
        )
        rc2, _, err2 = self.run_helper(
            "post-init", "--repo-root", str(self.repo), "--default-branch", "develop"
        )
        self.assertEqual(rc2, 0, err2)
        self.assertIn('    branches: ["develop"] # inline\n', validate_wf.read_text(encoding="utf-8"))

        validate_wf.write_text(
            "name: Validate Agent Context\n\n"
            "on:\n"
            "  push:\n"
            "    branches:\n"
            "      - main\n"
            "      - release\n\n"
            "permissions:\n"
            "  contents: read\n\n"
            "jobs:\n"
            "  validate:\n"
            "    steps:\n"
            "      - name: Validate\n"
            "        run: ctx validate --check-anchors\n",
            encoding="utf-8",
        )
        rc3, _, err3 = self.run_helper(
            "post-init", "--repo-root", str(self.repo), "--default-branch", "develop"
        )
        self.assertEqual(rc3, 0, err3)
        self.assertIn("      - main\n      - release\n", validate_wf.read_text(encoding="utf-8"))

    def test_post_init_updates_wrapper_ctx_token_env(self):
        self._seed_legacy_files(branch_in_repo="main")
        (self.repo / ".gitignore").write_text(".context/.session/\n", encoding="utf-8")
        wrapper = self.repo / ".agents/skills/agent-context/scripts/ctx"
        wrapper.write_text(
            "#!/usr/bin/env bash\n"
            'INSTALL_SOURCE="${CTX_INSTALL_SOURCE:-git+https://github.com/techleek/agent-context.git}"\n'
            'TOKEN_ENV="${CTX_TOKEN_ENV:-AGENT_CONTEXT_TOKEN}"\n',
            encoding="utf-8",
        )

        rc1, out1, err1 = self.run_helper(
            "post-init",
            "--repo-root",
            str(self.repo),
            "--private-source-secret",
            "CUSTOM_SECRET",
        )
        self.assertEqual(rc1, 0, err1)
        self.assertIn(".agents/skills/agent-context/scripts/ctx", out1)
        self.assertIn('TOKEN_ENV="${CTX_TOKEN_ENV-CUSTOM_SECRET}"', wrapper.read_text(encoding="utf-8"))

        rc2, out2, err2 = self.run_helper(
            "post-init",
            "--repo-root",
            str(self.repo),
            "--private-source-secret",
            "CUSTOM_SECRET",
        )
        self.assertEqual(rc2, 0, err2)
        self.assertIn("no changes needed", out2)

        rc3, out3, err3 = self.run_helper(
            "post-init",
            "--repo-root",
            str(self.repo),
            "--private-source-secret",
            "OTHER_SECRET",
        )
        self.assertEqual(rc3, 0, err3)
        self.assertIn(".agents/skills/agent-context/scripts/ctx", out3)
        self.assertIn('TOKEN_ENV="${CTX_TOKEN_ENV-OTHER_SECRET}"', wrapper.read_text(encoding="utf-8"))

    def test_post_init_removes_stray_hook_lockfiles_and_refuses_symlinked_lockfiles(self):
        self._seed_legacy_files(branch_in_repo="main")
        lock_rels = (
            ".claude/settings.json.lock",
            ".agents/hooks.json.lock",
            ".cursor/hooks.json.lock",
            ".codex/hooks.json.lock",
        )
        for rel in lock_rels:
            p = self.repo / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text("", encoding="utf-8")

        rc1, out1, err1 = self.run_helper("post-init", "--repo-root", str(self.repo))
        self.assertEqual(rc1, 0, err1)
        for rel in lock_rels:
            self.assertFalse((self.repo / rel).exists(), f"expected {rel} removed")
            self.assertIn(rel, out1)

        rc2, out2, err2 = self.run_helper("post-init", "--repo-root", str(self.repo))
        self.assertEqual(rc2, 0, err2)
        self.assertIn("no changes needed", out2)

        # Symlinked lockfile fails atomically before modifying .gitignore or external target
        outside = self.tmp / "outside_lock_target.txt"
        outside.write_text("keep\n", encoding="utf-8")
        (self.repo / ".gitignore").write_text("dist/\n", encoding="utf-8")
        (self.repo / ".claude/settings.json.lock").symlink_to(outside)

        rc_sym, _, err_sym = self.run_helper("post-init", "--repo-root", str(self.repo))
        self.assertEqual(rc_sym, 1)
        self.assertIn("refusing symlink", err_sym)
        self.assertEqual(outside.read_text(encoding="utf-8"), "keep\n")
        self.assertEqual((self.repo / ".gitignore").read_text(encoding="utf-8"), "dist/\n")

    def test_post_init_private_secret_preserves_existing_pinned_source(self):
        self._seed_legacy_files(branch_in_repo="main")
        (self.repo / ".gitignore").write_text(".context/.session/\n", encoding="utf-8")
        curate_wf = self.repo / ".github/workflows/context-curate.yml"
        validate_wf = self.repo / ".github/workflows/context-validate.yml"

        pinned_env_src = "git+https://github.com/myorg/agent-context.git@" + ("a" * 40)
        pinned_inline_src = "git+https://github.com/otherorg/agent-context.git@" + ("b" * 40)
        curate_wf.write_text(
            "name: Curate Agent Context\n\n"
            "env:\n"
            f'  AGENT_CONTEXT_SOURCE: "{pinned_env_src}"\n\n'
            "jobs:\n"
            "  curate:\n"
            "    steps:\n"
            "      - name: Install agent-context CLI\n"
            '        run: pip install "$AGENT_CONTEXT_SOURCE"\n',
            encoding="utf-8",
        )
        validate_wf.write_text(
            "name: Validate Agent Context\n\n"
            "jobs:\n"
            "  validate:\n"
            "    steps:\n"
            "      - name: Install agent-context CLI\n"
            f'        run: pip install "{pinned_inline_src}"\n'
            "      - name: Validate\n"
            "        run: ctx validate --check-anchors\n",
            encoding="utf-8",
        )

        rc, _, err = self.run_helper(
            "post-init",
            "--repo-root",
            str(self.repo),
            "--private-source-secret",
            "CUSTOM_PAT",
        )
        self.assertEqual(rc, 0, err)
        curate_out = curate_wf.read_text(encoding="utf-8")
        val_out = validate_wf.read_text(encoding="utf-8")
        self.assertIn(f'AGENT_CONTEXT_REF: "{"a" * 40}"', curate_out)
        self.assertNotIn("AGENT_CONTEXT_SOURCE", curate_out)
        self.assertIn("repository: myorg/agent-context", curate_out)
        self.assertIn(f'AGENT_CONTEXT_REF: "{"b" * 40}"', val_out)
        self.assertNotIn("AGENT_CONTEXT_SOURCE", val_out)
        self.assertIn("repository: otherorg/agent-context", val_out)
        self.assertIn("run: ctx validate --check-anchors\n", val_out)
        self.assertNotIn("--check-hooks", val_out)

    def test_post_init_jobs_comments_crlf_and_nonempty_flow_env(self):
        self._seed_legacy_files(branch_in_repo="main")
        (self.repo / ".gitignore").write_text(".context/.session/\n", encoding="utf-8")
        curate_wf = self.repo / ".github/workflows/context-curate.yml"
        validate_wf = self.repo / ".github/workflows/context-validate.yml"

        # 1. CRLF + comment on jobs: header
        pinned = "git+https://github.com/techleek/agent-context.git@" + ("d" * 40)
        validate_wf.write_bytes(
            (
                "name: Validate Agent Context\r\n\r\n"
                "jobs:  # workflow jobs\r\n"
                "  validate:\r\n"
                "    steps:\r\n"
                "      - name: Install agent-context CLI\r\n"
                '        run: pip install "git+https://github.com/ericlee88/agent-context.git"\r\n'
                "      - name: Validate\r\n"
                "        run: ctx validate --check-anchors\r\n"
            ).encode("utf-8")
        )
        curate_wf.write_text(
            "name: Curate Agent Context\n\n"
            "jobs: # curate jobs\n"
            "  curate:\n"
            "    steps:\n"
            "      - name: Install agent-context CLI\n"
            '        run: pip install "git+https://github.com/ericlee88/agent-context.git"\n',
            encoding="utf-8",
        )

        rc1, _, err1 = self.run_helper(
            "post-init",
            "--repo-root",
            str(self.repo),
            "--install-source",
            pinned,
        )
        self.assertEqual(rc1, 0, err1)
        val_text = validate_wf.read_text(encoding="utf-8")
        self.assertIn("permissions:\n  contents: read\n\n", val_text)
        self.assertIn(f'env:\n  AGENT_CONTEXT_SOURCE: "{pinned}"\n\njobs:  # workflow jobs\n', val_text)
        self.assertIn('pip install "$AGENT_CONTEXT_SOURCE"', val_text)
        # Helper functions also preserve CRLF when invoked directly on \r\n strings.
        raw_crlf = (
            "name: Validate\r\n\r\njobs:  # workflow jobs\r\n  validate:\r\n    steps:\r\n"
            "      - name: Install agent-context CLI\r\n"
            '        run: pip install "git+https://github.com/ericlee88/agent-context.git"\r\n'
            "      - run: ctx validate --check-anchors\r\n"
        )
        crlf_perms = helper._ensure_readonly_validate_permissions(raw_crlf)
        self.assertIn("permissions:\r\n  contents: read\r\n\r\n", crlf_perms)
        crlf_env, has_crlf_env = helper._ensure_workflow_source_env(
            crlf_perms, pinned, ensure_present=True, overwrite_existing=True
        )
        self.assertTrue(has_crlf_env)
        self.assertIn(f'env:\r\n  AGENT_CONTEXT_SOURCE: "{pinned}"\r\n\r\njobs:  # workflow jobs\r\n', crlf_env)
        crlf_guarded = helper._guard_validate_step_for_fork_skip(crlf_env)
        self.assertIn(
            "      - if: steps.install-ctx.outputs.installed == 'true'\r\n"
            "        run: ctx validate --check-anchors\r\n",
            crlf_guarded,
        )
        curate_out = curate_wf.read_text(encoding="utf-8")
        self.assertIn(f'env:\n  AGENT_CONTEXT_SOURCE: "{pinned}"\n\njobs: # curate jobs\n', curate_out)

        # 2. Non-empty flow mapping env: { FOO: bar } avoids duplicate env: key and falls back safely
        pinned2 = "git+https://github.com/techleek/agent-context.git@" + ("e" * 40)
        validate_wf.write_text(
            "name: Validate\n\n"
            "env: { FOO: bar }\n\n"
            "jobs:\n"
            "  validate:\n"
            "    steps:\n"
            "      - name: Install agent-context CLI\n"
            '        run: pip install "git+https://github.com/techleek/agent-context.git"\n'
            "      - name: Validate\n"
            "        run: ctx validate --check-anchors\n",
            encoding="utf-8",
        )
        rc2, _, err2 = self.run_helper(
            "post-init",
            "--repo-root",
            str(self.repo),
            "--install-source",
            pinned2,
        )
        self.assertEqual(rc2, 0, err2)
        val_flow = validate_wf.read_text(encoding="utf-8")
        self.assertEqual(val_flow.count("env:"), 1)
        self.assertIn(f'pip install "{pinned2}"', val_flow)

        # 3. Under --private-source-secret, non-empty flow env fails atomically before editing files
        (self.repo / ".gitignore").write_text("dist/\n", encoding="utf-8")
        before_curate = curate_wf.read_text(encoding="utf-8")
        before_val = validate_wf.read_text(encoding="utf-8")
        rc3, _, err3 = self.run_helper(
            "post-init",
            "--repo-root",
            str(self.repo),
            "--install-source",
            pinned2,
            "--private-source-secret",
            "AGENT_CONTEXT_TOKEN",
        )
        self.assertEqual(rc3, 1)
        self.assertIn("could not ensure top-level", err3)
        self.assertEqual(curate_wf.read_text(encoding="utf-8"), before_curate)
        self.assertEqual(validate_wf.read_text(encoding="utf-8"), before_val)
        self.assertEqual((self.repo / ".gitignore").read_text(encoding="utf-8"), "dist/\n")

    def test_post_init_handles_yaml_hash_single_quotes_glob_branches_nameless_steps_pip_quotes_and_dash_sources(self):
        self._seed_legacy_files(branch_in_repo="main")
        (self.repo / ".gitignore").write_text(".context/.session/\n", encoding="utf-8")
        curate_wf = self.repo / ".github/workflows/context-curate.yml"
        validate_wf = self.repo / ".github/workflows/context-validate.yml"

        # 1. Leading-dash --install-source rejected with rc=2 (pass via = so argparse hands value to handler)
        for bad in ("--index-url=https://evil.test/simple", "-r/tmp/req.txt"):
            rc_bad, _, err_bad = self.run_helper(
                "post-init", "--repo-root", str(self.repo), f"--install-source={bad}"
            )
            self.assertEqual(rc_bad, 2)
            self.assertIn("invalid --install-source", err_bad)

        # 2. Single-quoted legacy env + unquoted #egg=... scalar + single-quoted & unquoted pip install specs
        curate_wf.write_text(
            "name: Curate\n\n"
            "env:\n"
            "  AGENT_CONTEXT_SOURCE: 'git+https://github.com/ericlee88/agent-context.git'\n\n"
            "jobs:\n"
            "  curate:\n"
            "    steps:\n"
            "      - name: Install agent-context CLI\n"
            "        run: |\n"
            "          if false; then\n"
            "            pip install -e .\n"
            "          else\n"
            "            pip install 'git+https://github.com/ericlee88/agent-context.git'\n"
            "          fi\n",
            encoding="utf-8",
        )
        validate_wf.write_text(
            "name: Validate\n\n"
            "on:\n"
            "  pull_request:\n"
            "  push:\n"
            "    branches:\n"
            "      - release#1 # literal branch with #\n\n"
            "env:\n"
            "  AGENT_CONTEXT_SOURCE: git+https://github.com/techleek/agent-context.git#egg=agent-context # unquoted\n\n"
            "jobs:\n"
            "  validate:\n"
            "    steps:\n"
            "      - name: Install agent-context CLI\n"
            "        run: pip install git+https://github.com/techleek/agent-context.git\n"
            "      - run: ctx validate --check-anchors\n"
            "      - id: val_multi\n"
            "        run: |\n"
            "          ctx validate --check-anchors\n",
            encoding="utf-8",
        )

        new_src = "git+https://github.com/techleek/agent-context.git@" + ("f" * 40) + "#egg=agent-context"
        rc1, _, err1 = self.run_helper(
            "post-init",
            "--repo-root",
            str(self.repo),
            "--install-source",
            new_src,
            "--default-branch",
            "release#2",
            "--private-source-secret",
            "AGENT_CONTEXT_TOKEN",
        )
        self.assertEqual(rc1, 0, err1)

        curate_out = curate_wf.read_text(encoding="utf-8")
        self.assertIn(f'  AGENT_CONTEXT_REF: "{"f" * 40}"\n', curate_out)
        self.assertNotIn("AGENT_CONTEXT_SOURCE", curate_out)
        self.assertNotIn("ericlee88", curate_out)

        val_out = validate_wf.read_text(encoding="utf-8")
        # Full #egg=agent-context replaced without trailing leftover '#egg=...'
        self.assertIn(f'  AGENT_CONTEXT_REF: "{"f" * 40}" # unquoted\n', val_out)
        self.assertNotIn("AGENT_CONTEXT_SOURCE", val_out)
        self.assertNotIn("git+https://github.com/techleek/agent-context.git#egg=agent-context # unquoted", val_out)
        self.assertIn('      - "release#2" # literal branch with #\n', val_out)
        self.assertIn(
            "      - if: steps.install-ctx.outputs.installed == 'true'\n"
            "        run: ctx validate --check-anchors\n",
            val_out,
        )
        self.assertIn(
            "      - id: val_multi\n"
            "        if: steps.install-ctx.outputs.installed == 'true'\n"
            "        run: |\n"
            "          ctx validate --check-anchors\n",
            val_out,
        )
        self.assertNotIn("--check-hooks", val_out)

        # Idempotent re-run leaves nameless and id-first steps untouched
        rc2, out2, err2 = self.run_helper(
            "post-init",
            "--repo-root",
            str(self.repo),
            "--install-source",
            new_src,
            "--default-branch",
            "release#2",
            "--private-source-secret",
            "AGENT_CONTEXT_TOKEN",
        )
        self.assertEqual(rc2, 0, err2)
        self.assertIn("no changes needed", out2)

        # 3. Single-item globs and inline multi-branch lists stay untouched in push.branches; unquoted pip rewritten
        curate_wf.write_text(
            "name: Curate\njobs:\n  curate:\n    steps:\n"
            "      - name: Install agent-context CLI\n"
            "        run: |\n"
            "          pip install -e .\n"
            "          pip install git+https://github.com/techleek/agent-context.git\n",
            encoding="utf-8",
        )
        for glob_branch in ('["release/*"]', '["**"]', "\n      - \"release/*\""):
            if glob_branch.startswith("\n"):
                branches_yaml = f"    branches:{glob_branch}\n"
            else:
                branches_yaml = f"    branches: {glob_branch}\n"
            validate_wf.write_text(
                "name: Validate\n\non:\n  push:\n"
                + branches_yaml
                + "\npermissions:\n  contents: read\n\njobs:\n  validate:\n    steps:\n"
                "      - name: Install agent-context CLI\n"
                "        run: pip install 'git+https://github.com/techleek/agent-context.git'\n",
                encoding="utf-8",
            )
            rc_g, _, err_g = self.run_helper(
                "post-init",
                "--repo-root",
                str(self.repo),
                "--default-branch",
                "main",
                "--install-source",
                new_src,
            )
            self.assertEqual(rc_g, 0, err_g)
            self.assertIn(branches_yaml, validate_wf.read_text(encoding="utf-8"))
            self.assertIn('pip install "$AGENT_CONTEXT_SOURCE"', validate_wf.read_text(encoding="utf-8"))

        curate_multi = curate_wf.read_text(encoding="utf-8")
        self.assertIn("pip install -e .", curate_multi)
        self.assertIn('pip install "$AGENT_CONTEXT_SOURCE"', curate_multi)

        validate_wf.write_text(
            "name: Validate\n\non:\n  push:\n    branches: [main, release]\n\n"
            "permissions:\n  contents: read\n\njobs:\n  validate:\n    steps:\n"
            "      - name: Install agent-context CLI\n"
            '        run: pip install "$AGENT_CONTEXT_SOURCE"\n',
            encoding="utf-8",
        )
        rc_multi, _, err_multi = self.run_helper(
            "post-init", "--repo-root", str(self.repo), "--default-branch", "develop"
        )
        self.assertEqual(rc_multi, 0, err_multi)
        self.assertIn("branches: [main, release]", validate_wf.read_text(encoding="utf-8"))

    def test_ensure_curate_concurrency_and_validate_persist_credentials_false(self):
        # 1. _ensure_curate_concurrency inserts before env:/jobs:, preserves CRLF, and skips if present.
        raw_env = "name: Curate\n\nenv:\n  FOO: bar\n\njobs:\n  curate:\n    steps: []\n"
        with_conc = helper._ensure_curate_concurrency(raw_env)
        self.assertIn(
            "concurrency:\n  group: context-curate\n  cancel-in-progress: false\n\nenv:\n",
            with_conc,
        )
        self.assertEqual(helper._ensure_curate_concurrency(with_conc), with_conc)

        custom_conc = "name: Curate\n\nconcurrency:\n  group: custom\n\njobs:\n  curate:\n    steps: []\n"
        self.assertEqual(helper._ensure_curate_concurrency(custom_conc), custom_conc)

        crlf_curate = "name: Curate\r\n\r\njobs:\r\n  curate:\r\n    steps: []\r\n"
        crlf_conc = helper._ensure_curate_concurrency(crlf_curate)
        self.assertIn("concurrency:\r\n  group: context-curate\r\n  cancel-in-progress: false\r\n\r\njobs:", crlf_conc)

        # 2. _ensure_validate_persist_credentials_false handles all checkout variants safely.
        no_with = (
            "jobs:\n  validate:\n    steps:\n"
            "      - name: Checkout repository\n        uses: actions/checkout@v4\n"
            "      - run: echo ok\n"
        )
        added = helper._ensure_validate_persist_credentials_false(no_with)
        self.assertIn(
            "        uses: actions/checkout@v4\n        with:\n          persist-credentials: false\n",
            added,
        )
        self.assertEqual(helper._ensure_validate_persist_credentials_false(added), added)

        dash_uses = "jobs:\n  validate:\n    steps:\n      - uses: actions/checkout@v4\n"
        self.assertIn(
            "      - uses: actions/checkout@v4\n        with:\n          persist-credentials: false\n",
            helper._ensure_validate_persist_credentials_false(dash_uses),
        )

        existing_with = (
            "jobs:\r\n  validate:\r\n    steps:\r\n"
            "      - name: Checkout\r\n        uses: actions/checkout@v4\r\n"
            "        with:\r\n          fetch-depth: 0\r\n"
        )
        merged_with = helper._ensure_validate_persist_credentials_false(existing_with)
        self.assertIn(
            "        with:\r\n          persist-credentials: false\r\n          fetch-depth: 0\r\n",
            merged_with,
        )

        # Preserves explicit persist-credentials and skips external repository checkouts.
        ext_checkout = (
            "jobs:\n  validate:\n    steps:\n"
            "      - uses: actions/checkout@v4\n        with:\n          repository: org/other\n"
        )
        self.assertEqual(helper._ensure_validate_persist_credentials_false(ext_checkout), ext_checkout)

        already_true = (
            "jobs:\n  validate:\n    steps:\n"
            "      - uses: actions/checkout@v4\n        with:\n          persist-credentials: true\n"
        )
        self.assertEqual(helper._ensure_validate_persist_credentials_false(already_true), already_true)

    def test_rendered_private_install_steps_execute_token_gate_and_cleanup_trap(self):
        sha = "c" * 40
        self._seed_legacy_files(branch_in_repo="main")
        pinned_sub = f"git+https://github.com/techleek/agent-context.git@{sha}#subdirectory=subpkg"
        rc, _, err = self.run_helper(
            "post-init",
            "--repo-root",
            str(self.repo),
            "--install-source",
            pinned_sub,
            "--private-source-secret",
            "CUSTOM_TOKEN",
        )
        self.assertEqual(rc, 0, err)

        curate_text = (self.repo / ".github/workflows/context-curate.yml").read_text(encoding="utf-8")
        val_text = (self.repo / ".github/workflows/context-validate.yml").read_text(encoding="utf-8")
        for wf in (curate_text, val_text):
            self.assertIn(f'AGENT_CONTEXT_REF: "{sha}"', wf)
            self.assertIn(f"uses: {helper.CHECKOUT_ACTION}", wf)
            self.assertIn("repository: techleek/agent-context", wf)
            self.assertIn("ref: ${{ env.AGENT_CONTEXT_REF }}", wf)
            self.assertIn("token: ${{ secrets.CUSTOM_TOKEN }}", wf)
            self.assertIn("path: .agent-context-cli-src", wf)
            self.assertIn("persist-credentials: false", wf)

        def _extract_step_yaml_block(wf_text: str, step_header: str) -> str:
            tail = wf_text.split(step_header, 1)[1]
            lines = []
            for raw in tail.splitlines()[1:]:
                if raw and not raw.startswith("        "):
                    break
                lines.append(raw)
            return "\n".join(lines)

        for wf in (curate_text, val_text):
            install_blk = _extract_step_yaml_block(wf, "- name: Install agent-context CLI")
            self.assertIn("pip install --quiet ./.agent-context-cli-src/subpkg", install_blk)
            self.assertNotIn("env:", install_blk)
            self.assertNotIn("secrets.", install_blk)

        def _extract_step_script(wf_text: str, step_header: str) -> str:
            blk = wf_text.split(step_header, 1)[1].split("run: |\n", 1)[1]
            script_lines = []
            for raw in blk.splitlines():
                if raw and not raw.startswith("          "):
                    break
                script_lines.append(raw)
            return textwrap.dedent("\n".join(script_lines)) + "\n"

        check_script = _extract_step_script(val_text, "- name: Check agent-context CLI token")
        curate_check_script = _extract_step_script(
            curate_text, "- name: Check agent-context CLI token"
        )
        install_script = _extract_step_script(curate_text, "- name: Install agent-context CLI")
        for s in (check_script, curate_check_script, install_script):
            syn = subprocess.run(["bash", "-n"], input=s, capture_output=True, text=True, check=False)
            self.assertEqual(syn.returncode, 0, syn.stderr)

        # 1a. Execute curate workflow Check agent-context CLI token (missing fails 1, present exits 0)
        res_cur_missing = subprocess.run(
            ["bash", "-e"],
            input=curate_check_script,
            env={"PATH": "/usr/bin:/bin"},
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(res_cur_missing.returncode, 1)
        self.assertIn("Missing Actions secret CUSTOM_TOKEN", res_cur_missing.stdout)

        res_cur_ok = subprocess.run(
            ["bash", "-e"],
            input=curate_check_script,
            env={"PATH": "/usr/bin:/bin", "CUSTOM_TOKEN": "ghp_secret_123"},
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(res_cur_ok.returncode, 0, res_cur_ok.stderr)

        # 1b. Execute validate Check agent-context CLI token branches (missing non-fork, unprivileged skip, present)
        gh_out = self.tmp / "github_output"
        gh_out.write_text("", encoding="utf-8")
        res_missing = subprocess.run(
            ["bash", "-e"],
            input=check_script,
            env={"PATH": "/usr/bin:/bin", "GITHUB_OUTPUT": str(gh_out), "IS_UNPRIVILEGED_PR": "false"},
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(res_missing.returncode, 1)
        self.assertIn("Missing Actions secret CUSTOM_TOKEN", res_missing.stdout)

        gh_out.write_text("", encoding="utf-8")
        res_fork = subprocess.run(
            ["bash", "-e"],
            input=check_script,
            env={"PATH": "/usr/bin:/bin", "GITHUB_OUTPUT": str(gh_out), "IS_UNPRIVILEGED_PR": "true"},
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(res_fork.returncode, 0, res_fork.stderr)
        self.assertIn("::notice::Skipping full agent-context validation on unprivileged PR", res_fork.stdout)
        self.assertEqual(gh_out.read_text(encoding="utf-8").strip(), "installed=false")

        gh_out.write_text("", encoding="utf-8")
        res_present = subprocess.run(
            ["bash", "-e"],
            input=check_script,
            env={
                "PATH": "/usr/bin:/bin",
                "GITHUB_OUTPUT": str(gh_out),
                "IS_UNPRIVILEGED_PR": "false",
                "CUSTOM_TOKEN": "ghp_secret_123",
            },
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(res_present.returncode, 0, res_present.stderr)
        self.assertEqual(gh_out.read_text(encoding="utf-8").strip(), "installed=true")

        # 2. Execute Install agent-context CLI with fake pip and verify EXIT trap cleanup on success & failure
        fake_bin = self.tmp / "step_bin"
        fake_bin.mkdir()
        pip_dump = self.tmp / "pip_dump.json"
        (fake_bin / "pip").write_text(
            f"#!{sys.executable}\n"
            "import json, os, pathlib, sys\n"
            "payload = {\n"
            "    'target': sys.argv[-1],\n"
            "    'has_toml': (pathlib.Path(sys.argv[-1]) / 'pyproject.toml').is_file(),\n"
            "}\n"
            f"pathlib.Path({str(pip_dump)!r}).write_text(json.dumps(payload), encoding='utf-8')\n"
            "sys.exit(int(os.environ.get('FAKE_PIP_RC', '0')))\n",
            encoding="utf-8",
        )
        (fake_bin / "pip").chmod(0o755)
        py_parent = str(Path(sys.executable).parent)

        work_ok = self.tmp / "work_ok"
        (work_ok / ".agent-context-cli-src/subpkg").mkdir(parents=True)
        (work_ok / ".agent-context-cli-src/subpkg/pyproject.toml").write_text(
            '[project]\nname="agent-context"\n', encoding="utf-8"
        )
        proc_ok = subprocess.run(
            ["bash", "-e"],
            cwd=work_ok,
            input=install_script,
            env={"PATH": f"{fake_bin}:{py_parent}:/usr/bin:/bin"},
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc_ok.returncode, 0, proc_ok.stderr)
        dumped = json.loads(pip_dump.read_text(encoding="utf-8"))
        self.assertEqual(dumped["target"], "./.agent-context-cli-src/subpkg")
        self.assertTrue(dumped["has_toml"])
        self.assertFalse((work_ok / ".agent-context-cli-src").exists())

        work_fail = self.tmp / "work_fail"
        (work_fail / ".agent-context-cli-src/subpkg").mkdir(parents=True)
        proc_fail = subprocess.run(
            ["bash", "-e"],
            cwd=work_fail,
            input=install_script,
            env={"PATH": f"{fake_bin}:{py_parent}:/usr/bin:/bin", "FAKE_PIP_RC": "1"},
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc_fail.returncode, 1)
        self.assertFalse((work_fail / ".agent-context-cli-src").exists())

    def test_post_init_upgrades_legacy_extra_header_private_workflow_cleanly(self):
        self._seed_legacy_files(branch_in_repo="main")
        (self.repo / ".gitignore").write_text(".context/.session/\n", encoding="utf-8")
        curate_wf = self.repo / ".github/workflows/context-curate.yml"
        validate_wf = self.repo / ".github/workflows/context-validate.yml"

        pinned = "git+https://github.com/techleek/agent-context.git@" + ("d" * 40)
        curate_wf.write_text(
            "name: Curate Agent Context\n\n"
            "concurrency:\n"
            "  group: context-curate\n"
            "  cancel-in-progress: false\n\n"
            "env:\n"
            '  OTHER_VAR: "keep"\n'
            f'  AGENT_CONTEXT_SOURCE: "{pinned}"\n\n'
            "jobs:\n"
            "  curate:\n"
            "    steps:\n"
            "      - name: Install agent-context CLI\n"
            "        env:\n"
            "          AGENT_CONTEXT_TOKEN: ${{ secrets.AGENT_CONTEXT_TOKEN }}\n"
            "        run: |\n"
            '          TMP_CLONE="$(mktemp -d)"\n'
            '          git -c http.extraHeader="x" clone "$AGENT_CONTEXT_SOURCE" "$TMP_CLONE"\n'
            '          pip install "$TMP_CLONE"\n'
            "      - name: Run periodic context curation\n"
            "        run: |\n"
            "          ctx validate --check-anchors\n"
            "          ctx curate --open-pr\n",
            encoding="utf-8",
        )
        validate_wf.write_text(
            "name: Validate Agent Context\n\n"
            "permissions:\n"
            "  contents: read\n\n"
            "env:\n"
            '  OTHER_VAR: "keep"\n'
            f'  AGENT_CONTEXT_SOURCE: "{pinned}"\n\n'
            "jobs:\n"
            "  validate:\n"
            "    steps:\n"
            "      - name: Checkout repository\n"
            "        uses: actions/checkout@v4\n"
            "        with:\n"
            "          persist-credentials: false\n"
            "      - name: Install agent-context CLI\n"
            "        id: install-ctx\n"
            "        env:\n"
            "          AGENT_CONTEXT_TOKEN: ${{ secrets.AGENT_CONTEXT_TOKEN }}\n"
            "        run: |\n"
            '          echo "installed=true" >> "$GITHUB_OUTPUT"\n'
            "      - name: Validate\n"
            "        if: steps.install-ctx.outputs.installed == 'true'\n"
            "        run: ctx validate --check-anchors\n",
            encoding="utf-8",
        )

        rc1, _, err1 = self.run_helper(
            "post-init",
            "--repo-root",
            str(self.repo),
            "--private-source-secret",
            "AGENT_CONTEXT_TOKEN",
        )
        self.assertEqual(rc1, 0, err1)

        for wf in (curate_wf, validate_wf):
            txt = wf.read_text(encoding="utf-8")
            self.assertNotIn("AGENT_CONTEXT_SOURCE", txt)
            self.assertNotIn("TMP_CLONE", txt)
            self.assertNotIn("extraHeader", txt)
            self.assertIn(f"uses: {helper.CHECKOUT_ACTION}", txt)
            self.assertIn("- name: Check agent-context CLI token", txt)
            self.assertIn("- name: Checkout agent-context CLI", txt)
            self.assertIn("- name: Install agent-context CLI", txt)
            self.assertIn("pip install --quiet ./.agent-context-cli-src", txt)
            self.assertIn("ctx validate --check-anchors", txt)
            self.assertNotIn("--check-hooks", txt)
            # `AGENT_CONTEXT_SOURCE` removal must not leave a blank line inside `env:`.
            self.assertIn(
                f'env:\n  OTHER_VAR: "keep"\n  AGENT_CONTEXT_REF: "{"d" * 40}"\n\n',
                txt,
            )

        rc2, out2, err2 = self.run_helper(
            "post-init",
            "--repo-root",
            str(self.repo),
            "--private-source-secret",
            "AGENT_CONTEXT_TOKEN",
        )
        self.assertEqual(rc2, 0, err2)
        self.assertIn("no changes needed", out2)

    def test_post_init_private_secret_rejects_unsafe_ref_subdir_and_handles_bare_and_pin(self):
        self._seed_legacy_files(branch_in_repo="main")
        for bad_sub in ("/abs/path", "../escape", "sub/../escape"):
            rc, _, err = self.run_helper(
                "post-init",
                "--repo-root",
                str(self.repo),
                "--install-source",
                f"git+https://github.com/techleek/agent-context.git@v0.1.0#subdirectory={bad_sub}",
                "--private-source-secret",
                "AGENT_CONTEXT_TOKEN",
            )
            self.assertEqual(rc, 2)
            self.assertIn("invalid subdirectory", err)

        rc_bad_ref, _, err_bad_ref = self.run_helper(
            "post-init",
            "--repo-root",
            str(self.repo),
            "--install-source",
            "git+https://github.com/techleek/agent-context.git@-badref",
            "--private-source-secret",
            "AGENT_CONTEXT_TOKEN",
        )
        self.assertEqual(rc_bad_ref, 2)
        self.assertIn("invalid Git ref", err_bad_ref)

        # Bare source without @ref produces empty AGENT_CONTEXT_REF: ""
        rc_bare, _, err_bare = self.run_helper(
            "post-init",
            "--repo-root",
            str(self.repo),
            "--install-source",
            "git+https://github.com/techleek/agent-context.git",
            "--private-source-secret",
            "AGENT_CONTEXT_TOKEN",
        )
        self.assertEqual(rc_bare, 0, err_bare)
        curate_text = (self.repo / ".github/workflows/context-curate.yml").read_text(encoding="utf-8")
        self.assertIn('AGENT_CONTEXT_REF: ""', curate_text)

        # --pin + --private-source-secret + #subdirectory=subpkg updates to resolved SHA cleanly
        pinned_sha = "e" * 40
        pinned_sub = f"git+https://github.com/techleek/agent-context.git@{pinned_sha}#subdirectory=subpkg"
        with mock.patch.object(
            helper, "_resolve_pinned_github_source", return_value=(pinned_sub, None, 0)
        ):
            rc_pin, _, err_pin = self.run_helper(
                "post-init",
                "--repo-root",
                str(self.repo),
                "--pin",
                "--install-source",
                "git+https://github.com/techleek/agent-context.git@main#subdirectory=subpkg",
                "--private-source-secret",
                "AGENT_CONTEXT_TOKEN",
            )
        self.assertEqual(rc_pin, 0, err_pin)
        val_text = (self.repo / ".github/workflows/context-validate.yml").read_text(encoding="utf-8")
        self.assertIn(f'AGENT_CONTEXT_REF: "{pinned_sha}"', val_text)
        self.assertIn("pip install --quiet ./.agent-context-cli-src/subpkg", val_text)

    def test_post_init_check_hooks_opt_in_and_idempotency(self):
        self._seed_legacy_files(branch_in_repo="main")
        cur_wf = self.repo / ".github/workflows/context-curate.yml"
        cur_wf.write_text(
            cur_wf.read_text(encoding="utf-8").replace(
                "        run: ctx curate --open-pr\n",
                "        run: |\n          ctx validate --check-anchors\n          ctx curate --open-pr\n",
            ),
            encoding="utf-8",
        )
        pinned = "git+https://github.com/techleek/agent-context.git@" + ("a" * 40)

        rc1, _, err1 = self.run_helper(
            "post-init", "--repo-root", str(self.repo), "--install-source", pinned
        )
        self.assertEqual(rc1, 0, err1)
        val_wf = self.repo / ".github/workflows/context-validate.yml"
        self.assertNotIn("--check-hooks", val_wf.read_text(encoding="utf-8"))
        self.assertNotIn("--check-hooks", cur_wf.read_text(encoding="utf-8"))

        rc2, out2, err2 = self.run_helper(
            "post-init",
            "--repo-root",
            str(self.repo),
            "--install-source",
            pinned,
            "--check-hooks",
        )
        self.assertEqual(rc2, 0, err2)
        self.assertIn("context-validate.yml", out2)
        self.assertIn("run: ctx validate --check-anchors --check-hooks", val_wf.read_text(encoding="utf-8"))
        self.assertIn("ctx validate --check-anchors --check-hooks", cur_wf.read_text(encoding="utf-8"))

        rc3, out3, err3 = self.run_helper(
            "post-init",
            "--repo-root",
            str(self.repo),
            "--install-source",
            pinned,
            "--check-hooks",
        )
        self.assertEqual(rc3, 0, err3)
        self.assertIn("no changes needed", out3)

    def test_post_init_without_private_secret_updates_and_preserves_private_workflows(self):
        self._seed_legacy_files(branch_in_repo="main")
        (self.repo / ".gitignore").write_text(".context/.session/\n", encoding="utf-8")
        sha1, sha2, sha3 = "1" * 40, "2" * 40, "3" * 40
        rc1, _, err1 = self.run_helper(
            "post-init",
            "--repo-root",
            str(self.repo),
            "--install-source",
            f"git+https://github.com/customorg/agent-context.git@{sha1}#subdirectory=oldsub",
            "--private-source-secret",
            "CUSTOM_PAT",
        )
        self.assertEqual(rc1, 0, err1)

        curate_wf = self.repo / ".github/workflows/context-curate.yml"
        val_wf = self.repo / ".github/workflows/context-validate.yml"
        cur_before = curate_wf.read_text(encoding="utf-8")
        val_before = val_wf.read_text(encoding="utf-8")

        # 1. Bare post-init without --install-source preserves existing private workflow cleanly
        rc_bare, out_bare, err_bare = self.run_helper("post-init", "--repo-root", str(self.repo))
        self.assertEqual(rc_bare, 0, err_bare)
        self.assertIn("no changes needed", out_bare)
        self.assertEqual(curate_wf.read_text(encoding="utf-8"), cur_before)
        self.assertEqual(val_wf.read_text(encoding="utf-8"), val_before)

        # 2. Updating --install-source without --private-source-secret updates AGENT_CONTEXT_REF & subdir
        rc2, _, err2 = self.run_helper(
            "post-init",
            "--repo-root",
            str(self.repo),
            "--install-source",
            f"git+https://github.com/customorg/agent-context.git@{sha2}#subdirectory=newsub",
        )
        self.assertEqual(rc2, 0, err2)
        for wf in (curate_wf, val_wf):
            txt = wf.read_text(encoding="utf-8")
            self.assertIn(f'AGENT_CONTEXT_REF: "{sha2}"', txt)
            self.assertNotIn("AGENT_CONTEXT_SOURCE", txt)
            self.assertIn("token: ${{ secrets.CUSTOM_PAT }}", txt)
            self.assertIn("pip install --quiet ./.agent-context-cli-src/newsub", txt)

        # 3. Missing extractable secret on one private workflow fails atomically before any file write
        cur_snap = curate_wf.read_text(encoding="utf-8")
        val_broken = val_wf.read_text(encoding="utf-8").replace(
            "          token: ${{ secrets.CUSTOM_PAT }}\n", ""
        )
        val_wf.write_text(val_broken, encoding="utf-8")
        rc_fail, _, err_fail = self.run_helper(
            "post-init",
            "--repo-root",
            str(self.repo),
            "--install-source",
            f"git+https://github.com/customorg/agent-context.git@{sha3}",
        )
        self.assertEqual(rc_fail, 1)
        self.assertIn("private-source-secret", err_fail)
        self.assertEqual(curate_wf.read_text(encoding="utf-8"), cur_snap)
        self.assertEqual(val_wf.read_text(encoding="utf-8"), val_broken)

    def test_post_init_bare_check_hooks_adds_fork_skip_guard_only_when_install_ctx_present(self):
        self._seed_legacy_files(branch_in_repo="main")
        (self.repo / ".gitignore").write_text(".context/.session/\n", encoding="utf-8")
        sha1 = "1" * 40
        rc1, _, err1 = self.run_helper(
            "post-init",
            "--repo-root",
            str(self.repo),
            "--install-source",
            f"git+https://github.com/techleek/agent-context.git@{sha1}",
            "--private-source-secret",
            "AGENT_CONTEXT_TOKEN",
        )
        self.assertEqual(rc1, 0, err1)

        val_wf = self.repo / ".github/workflows/context-validate.yml"
        # Simulate an extra unguarded `ctx validate` step (or older private template) before bare `post-init --check-hooks`
        with_extra_step = val_wf.read_text(encoding="utf-8") + (
            "      - name: Extra validate check\n"
            "        run: ctx validate --check-anchors\n"
        )
        before_guards = with_extra_step.count("steps.install-ctx.outputs.installed == 'true'")
        val_wf.write_text(with_extra_step, encoding="utf-8")

        rc2, _, err2 = self.run_helper(
            "post-init", "--repo-root", str(self.repo), "--check-hooks"
        )
        self.assertEqual(rc2, 0, err2)
        updated = val_wf.read_text(encoding="utf-8")
        self.assertEqual(
            updated.count("steps.install-ctx.outputs.installed == 'true'"),
            before_guards + 1,
        )
        self.assertIn("run: ctx validate --check-anchors --check-hooks", updated)

        # If a workflow matches private checkout only via AGENT_CONTEXT_REF without `id: install-ctx`,
        # bare post-init must NOT inject a broken `steps.install-ctx` reference.
        no_id_wf = with_extra_step.replace("        id: install-ctx\n", "")
        no_id_guards = no_id_wf.count("steps.install-ctx.outputs.installed == 'true'")
        val_wf.write_text(no_id_wf, encoding="utf-8")
        rc3, _, err3 = self.run_helper("post-init", "--repo-root", str(self.repo))
        self.assertEqual(rc3, 0, err3)
        self.assertEqual(
            val_wf.read_text(encoding="utf-8").count("steps.install-ctx.outputs.installed == 'true'"),
            no_id_guards,
        )

    def test_post_init_without_secret_validates_subdir_before_pin_handles_errors_and_public_non_github(
        self,
    ):
        self._seed_legacy_files(branch_in_repo="main")
        (self.repo / ".gitignore").write_text(".context/.session/\n", encoding="utf-8")

        # Public workflows keep supporting non-GitHub --install-source without --private-source-secret (F5 trade-off)
        rc_pub, _, err_pub = self.run_helper(
            "post-init",
            "--repo-root",
            str(self.repo),
            "--install-source",
            "git+https://gitlab.com/acme/agent-context.git@main",
        )
        self.assertEqual(rc_pub, 0, err_pub)
        val_wf = self.repo / ".github/workflows/context-validate.yml"
        self.assertIn("https://gitlab.com/acme/agent-context.git@main", val_wf.read_text(encoding="utf-8"))

        # Now convert to private checkout workflows
        sha1 = "1" * 40
        sha2 = "2" * 40
        rc1, _, err1 = self.run_helper(
            "post-init",
            "--repo-root",
            str(self.repo),
            "--install-source",
            f"git+https://github.com/customorg/agent-context.git@{sha1}",
            "--private-source-secret",
            "CUSTOM_PAT",
        )
        self.assertEqual(rc1, 0, err1)
        curate_wf = self.repo / ".github/workflows/context-curate.yml"
        cur_snap = curate_wf.read_text(encoding="utf-8")
        val_snap = val_wf.read_text(encoding="utf-8")

        # F3: bad subdirectory rejected with rc=2 BEFORE calling git ls-remote (_resolve_pinned_github_source)
        with mock.patch.object(
            helper,
            "_resolve_pinned_github_source",
            side_effect=AssertionError("must not run ls-remote before validating subdirectory"),
        ):
            rc_bad_sub, _, err_bad_sub = self.run_helper(
                "post-init",
                "--repo-root",
                str(self.repo),
                "--pin",
                "--install-source",
                "git+https://github.com/customorg/agent-context.git@main#subdirectory=bad;dir",
            )
        self.assertEqual(rc_bad_sub, 2)
        self.assertIn("invalid subdirectory", err_bad_sub)

        # F4: non-GitHub source and bad Git ref rejected cleanly with rc=2 on private workflows
        for bad_src in (
            "git+https://gitlab.com/acme/agent-context.git@main",
            "git+https://github.com/customorg/agent-context.git@-badref",
        ):
            rc_bad, _, _ = self.run_helper(
                "post-init", "--repo-root", str(self.repo), "--install-source", bad_src
            )
            self.assertEqual(rc_bad, 2)

        # F4: omitted-secret --pin updates AGENT_CONTEXT_REF in both workflows
        pinned_sub = f"git+https://github.com/customorg/agent-context.git@{sha2}#subdirectory=pkg"
        with mock.patch.object(
            helper, "_resolve_pinned_github_source", return_value=(pinned_sub, None, 0)
        ):
            rc_pin, _, err_pin = self.run_helper(
                "post-init",
                "--repo-root",
                str(self.repo),
                "--pin",
                "--install-source",
                "git+https://github.com/customorg/agent-context.git@main#subdirectory=pkg",
            )
        self.assertEqual(rc_pin, 0, err_pin)
        for wf in (curate_wf, val_wf):
            txt = wf.read_text(encoding="utf-8")
            self.assertIn(f'AGENT_CONTEXT_REF: "{sha2}"', txt)
            self.assertIn("pip install --quiet ./.agent-context-cli-src/pkg", txt)

        # F4: atomic rc=1 failure on non-empty flow `env: { FOO: bar }` or partial checkout block
        cur_snap2 = curate_wf.read_text(encoding="utf-8")
        val_flow = val_wf.read_text(encoding="utf-8").replace(
            f'env:\n  AGENT_CONTEXT_REF: "{sha2}"\n',
            'env: { FOO: bar }\n',
        )
        # Re-add Checkout step marker without AGENT_CONTEXT_REF so it stays detected as private checkout
        self.assertIn("Checkout agent-context CLI", val_flow)
        val_wf.write_text(val_flow, encoding="utf-8")
        rc_flow, _, err_flow = self.run_helper(
            "post-init",
            "--repo-root",
            str(self.repo),
            "--install-source",
            f"git+https://github.com/customorg/agent-context.git@{sha1}",
        )
        self.assertEqual(rc_flow, 1)
        self.assertIn("could not update", err_flow)
        self.assertEqual(curate_wf.read_text(encoding="utf-8"), cur_snap2)
        self.assertEqual(val_wf.read_text(encoding="utf-8"), val_flow)

        # Restoring workflow with partial/split block also fails atomically with rc=1
        val_wf.write_text(val_snap.replace("- name: Checkout agent-context CLI", "- name: Other step"), encoding="utf-8")
        rc_part, _, err_part = self.run_helper(
            "post-init",
            "--repo-root",
            str(self.repo),
            "--install-source",
            f"git+https://github.com/customorg/agent-context.git@{sha1}",
        )
        self.assertEqual(rc_part, 1)
        self.assertEqual(curate_wf.read_text(encoding="utf-8"), cur_snap2)
        del cur_snap

    def test_post_init_private_secret_rejects_partial_private_block_without_duplicating(self):
        self._seed_legacy_files(branch_in_repo="main")
        val_wf = self.repo / ".github/workflows/context-validate.yml"
        partial = (
            "name: Validate Agent Context\n\n"
            "permissions:\n"
            "  contents: read\n\n"
            "env:\n"
            '  AGENT_CONTEXT_REF: "main"\n\n'
            "jobs:\n"
            "  validate:\n"
            "    steps:\n"
            "      - name: Check agent-context CLI token\n"
            "        run: echo ok\n"
            "      - name: Custom step between checkout and install\n"
            "        run: echo mid\n"
            "      - name: Install agent-context CLI\n"
            "        run: pip install --quiet ./.agent-context-cli-src\n"
        )
        val_wf.write_text(partial, encoding="utf-8")
        rc, _, err = self.run_helper(
            "post-init",
            "--repo-root",
            str(self.repo),
            "--install-source",
            "git+https://github.com/techleek/agent-context.git@" + ("a" * 40),
            "--private-source-secret",
            "AGENT_CONTEXT_TOKEN",
        )
        self.assertEqual(rc, 1)
        self.assertIn("could not find", err)
        self.assertEqual(val_wf.read_text(encoding="utf-8").count("- name: Check agent-context CLI token"), 1)

    def test_extract_workflow_install_source_and_private_post_init_crlf_and_subdir_idempotency(self):
        sha = "e" * 40
        crlf_wf = (
            "name: Curate\r\n\r\n"
            "env:\r\n"
            f'  AGENT_CONTEXT_REF: "{sha}"\r\n\r\n'
            "jobs:\r\n"
            "  curate:\r\n"
            "    steps:\r\n"
            "      - name: Check agent-context CLI token\r\n"
            "        run: echo ok\r\n"
            "      - name: Checkout agent-context CLI\r\n"
            f"        uses: {helper.CHECKOUT_ACTION}\r\n"
            "        with:\r\n"
            "          repository: custom/ctx\r\n"
            "          ref: ${{ env.AGENT_CONTEXT_REF }}\r\n"
            "          token: ${{ secrets.CUSTOM_PAT }}\r\n"
            "          path: .agent-context-cli-src\r\n"
            "          persist-credentials: false\r\n"
            "      - name: Install agent-context CLI\r\n"
            "        run: |\r\n"
            "          pip install --quiet ./.agent-context-cli-src/subpkg\r\n"
        )
        self.assertEqual(
            helper._extract_workflow_install_source(crlf_wf),
            f"git+https://github.com/custom/ctx.git@{sha}#subdirectory=subpkg",
        )

        # Bare post-init --private-source-secret on CRLF custom-repo/#subdirectory= workflows stays idempotent
        self._seed_legacy_files(branch_in_repo="main")
        (self.repo / ".gitignore").write_text(".context/.session/\n", encoding="utf-8")
        curate_wf = self.repo / ".github/workflows/context-curate.yml"
        val_wf = self.repo / ".github/workflows/context-validate.yml"
        curate_wf.write_bytes(curate_wf.read_text(encoding="utf-8").replace("\n", "\r\n").encode("utf-8"))
        val_wf.write_bytes(val_wf.read_text(encoding="utf-8").replace("\n", "\r\n").encode("utf-8"))

        rc1, _, err1 = self.run_helper(
            "post-init",
            "--repo-root",
            str(self.repo),
            "--install-source",
            f"git+https://github.com/custom/ctx.git@{sha}#subdirectory=subpkg",
            "--private-source-secret",
            "CUSTOM_PAT",
        )
        self.assertEqual(rc1, 0, err1)
        rc2, out2, err2 = self.run_helper(
            "post-init",
            "--repo-root",
            str(self.repo),
            "--private-source-secret",
            "CUSTOM_PAT",
        )
        self.assertEqual(rc2, 0, err2)
        self.assertIn("no changes needed", out2)
        self.assertIn(f'AGENT_CONTEXT_REF: "{sha}"', val_wf.read_text(encoding="utf-8"))
        self.assertIn("repository: custom/ctx", val_wf.read_text(encoding="utf-8"))
        self.assertIn("pip install --quiet ./.agent-context-cli-src/subpkg", val_wf.read_text(encoding="utf-8"))

    def test_post_init_static_fork_pr_checks_execution_upgrade_and_idempotency(self):
        self._seed_legacy_files(branch_in_repo="main")
        (self.repo / ".gitignore").write_text(".context/.session/\n", encoding="utf-8")
        sha1 = "a" * 40
        sha2 = "b" * 40

        rc1, _, err1 = self.run_helper(
            "post-init",
            "--repo-root",
            str(self.repo),
            "--install-source",
            f"git+https://github.com/techleek/agent-context.git@{sha1}",
            "--private-source-secret",
            "AGENT_CONTEXT_TOKEN",
        )
        self.assertEqual(rc1, 0, err1)

        curate_text = (self.repo / ".github/workflows/context-curate.yml").read_text(encoding="utf-8")
        validate_text = (self.repo / ".github/workflows/context-validate.yml").read_text(encoding="utf-8")
        self.assertNotIn("Static unprivileged PR checks", curate_text)
        self.assertNotIn("Static fork PR checks (unprivileged)", curate_text)
        self.assertIn("Static unprivileged PR checks", validate_text)
        self.assertIn("if: steps.install-ctx.outputs.installed != 'true'", validate_text)

        blk = validate_text.split("- name: Static unprivileged PR checks", 1)[1].split(
            "run: |\n", 1
        )[1]
        script_lines = []
        for raw_line in blk.splitlines():
            if raw_line and not raw_line.startswith("          "):
                break
            script_lines.append(raw_line)
        fork_script = textwrap.dedent("\n".join(script_lines)) + "\n"
        syn = subprocess.run(["bash", "-n"], input=fork_script, capture_output=True, text=True, check=False)
        self.assertEqual(syn.returncode, 0, syn.stderr)

        # Valid repo passes (executable scripts, symlinks, hook JSON commands)
        (self.repo / ".agents/skills/agent-context/scripts/ctx").chmod(0o755)
        hook_sh = self.repo / ".context/hooks/ctx-hook.sh"
        hook_sh.parent.mkdir(parents=True, exist_ok=True)
        hook_sh.write_text("#!/usr/bin/env bash\nprintf '{}'\n", encoding="utf-8")
        hook_sh.chmod(0o755)
        (self.repo / ".agents/skills/agent-context/SKILL.md").write_text(
            "---\nname: agent-context\n---\n", encoding="utf-8"
        )
        (self.repo / ".claude/skills").mkdir(parents=True, exist_ok=True)
        (self.repo / ".claude/skills/agent-context").symlink_to("../../.agents/skills/agent-context")
        (self.repo / "AGENTS.md").write_text("# Agents\n", encoding="utf-8")
        (self.repo / "CLAUDE.md").symlink_to("AGENTS.md")
        (self.repo / ".cursor/rules").mkdir(parents=True, exist_ok=True)
        (self.repo / ".cursor/rules/ctx-shortlist.md").symlink_to("../../AGENTS.md")
        valid_hooks_json = json.dumps(
            {
                "agent-context": {
                    "SessionStart": [
                        {
                            "type": "command",
                            "command": '"$(git rev-parse --show-toplevel)/.context/hooks/ctx-hook.sh"',
                        }
                    ]
                }
            }
        )
        (self.repo / ".agents/hooks.json").write_text(valid_hooks_json, encoding="utf-8")

        res_ok = subprocess.run(
            ["bash", "-e"],
            cwd=self.repo,
            input=fork_script,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(res_ok.returncode, 0, res_ok.stderr)

        # Broken ctx-hook.sh bash syntax fails
        orig_hook = hook_sh.read_text(encoding="utf-8")
        hook_sh.write_text("#!/usr/bin/env bash\nif true\n", encoding="utf-8")
        res_bad_sh = subprocess.run(
            ["bash", "-e"], cwd=self.repo, input=fork_script, capture_output=True, text=True, check=False
        )
        self.assertNotEqual(res_bad_sh.returncode, 0)
        self.assertIn("bash -n failed", res_bad_sh.stderr)
        hook_sh.write_text(orig_hook, encoding="utf-8")

        # Non-executable ctx-hook.sh fails (F5)
        hook_sh.chmod(0o644)
        res_noexec = subprocess.run(
            ["bash", "-e"], cwd=self.repo, input=fork_script, capture_output=True, text=True, check=False
        )
        self.assertNotEqual(res_noexec.returncode, 0)
        self.assertIn("not executable", res_noexec.stderr)
        hook_sh.chmod(0o755)

        # Escaping symlink fails
        (self.repo / "CLAUDE.md").unlink()
        (self.repo / "CLAUDE.md").symlink_to("/etc/passwd")
        res_bad_sym = subprocess.run(
            ["bash", "-e"], cwd=self.repo, input=fork_script, capture_output=True, text=True, check=False
        )
        self.assertNotEqual(res_bad_sym.returncode, 0)
        self.assertIn("resolves outside repo root", res_bad_sym.stderr)
        (self.repo / "CLAUDE.md").unlink()
        (self.repo / "CLAUDE.md").symlink_to("AGENTS.md")

        # .cursor/rules as regular file fails (F5)
        import shutil as _shutil

        _shutil.rmtree(self.repo / ".cursor/rules")
        (self.repo / ".cursor/rules").write_text("not a dir\n", encoding="utf-8")
        res_bad_cr = subprocess.run(
            ["bash", "-e"], cwd=self.repo, input=fork_script, capture_output=True, text=True, check=False
        )
        self.assertNotEqual(res_bad_cr.returncode, 0)
        self.assertIn(".cursor/rules: not a directory", res_bad_cr.stderr)
        (self.repo / ".cursor/rules").unlink()
        (self.repo / ".cursor/rules").mkdir(parents=True, exist_ok=True)
        (self.repo / ".cursor/rules/ctx-shortlist.md").symlink_to("../../AGENTS.md")

        # Real .claude/skills/agent-context missing SKILL.md reports missing SKILL.md, not broken symlink (F5/F11)
        (self.repo / ".claude/skills/agent-context").unlink()
        (self.repo / ".claude/skills/agent-context").mkdir(parents=True)
        res_missing_md = subprocess.run(
            ["bash", "-e"], cwd=self.repo, input=fork_script, capture_output=True, text=True, check=False
        )
        self.assertNotEqual(res_missing_md.returncode, 0)
        self.assertIn("missing SKILL.md", res_missing_md.stderr)
        self.assertNotIn("broken symlink", res_missing_md.stderr)

        # .claude/skills/agent-context/SKILL.md as directory fails (F5)
        (self.repo / ".claude/skills/agent-context/SKILL.md").mkdir()
        res_dir_md = subprocess.run(
            ["bash", "-e"], cwd=self.repo, input=fork_script, capture_output=True, text=True, check=False
        )
        self.assertNotEqual(res_dir_md.returncode, 0)
        self.assertIn("not a regular file", res_dir_md.stderr)
        _shutil.rmtree(self.repo / ".claude/skills/agent-context")
        (self.repo / ".claude/skills/agent-context").symlink_to("../../.agents/skills/agent-context")

        # Non-dict JSON in .claude/settings.json fails (F5)
        (self.repo / ".claude/settings.json").write_text("[]\n", encoding="utf-8")
        res_bad_dict = subprocess.run(
            ["bash", "-e"], cwd=self.repo, input=fork_script, capture_output=True, text=True, check=False
        )
        self.assertNotEqual(res_bad_dict.returncode, 0)
        self.assertIn("top-level JSON value must be an object", res_bad_dict.stderr)
        (self.repo / ".claude/settings.json").unlink()

        # Broken hook JSON sh -n syntax fails
        (self.repo / ".agents/hooks.json").write_text(
            json.dumps(
                {
                    "agent-context": {
                        "SessionStart": [
                            {
                                "type": "command",
                                "command": 'if then "$(git rev-parse --show-toplevel)/.context/hooks/ctx-hook.sh"',
                            }
                        ]
                    }
                }
            ),
            encoding="utf-8",
        )
        res_bad_cmd = subprocess.run(
            ["bash", "-e"], cwd=self.repo, input=fork_script, capture_output=True, text=True, check=False
        )
        self.assertNotEqual(res_bad_cmd.returncode, 0)
        self.assertIn("sh -n failed", res_bad_cmd.stderr)
        (self.repo / ".agents/hooks.json").write_text(valid_hooks_json, encoding="utf-8")

        # v6 F1: Custom [sync] paths in .context/config.toml are honored
        orig_cfg = (self.repo / ".context/config.toml").read_text(encoding="utf-8")
        (self.repo / ".context/config.toml").write_text(
            orig_cfg + '\n[sync]\nclaude_file = "docs/CLAUDE_CUSTOM.md"\n',
            encoding="utf-8",
        )
        (self.repo / "docs").mkdir(parents=True, exist_ok=True)
        (self.repo / "docs/CLAUDE_CUSTOM.md").symlink_to("/etc/passwd")
        res_custom_bad = subprocess.run(
            ["bash", "-e"], cwd=self.repo, input=fork_script, capture_output=True, text=True, check=False
        )
        self.assertNotEqual(res_custom_bad.returncode, 0)
        self.assertIn("docs/CLAUDE_CUSTOM.md: resolves outside repo root", res_custom_bad.stderr)
        (self.repo / "docs/CLAUDE_CUSTOM.md").unlink()
        (self.repo / "docs/CLAUDE_CUSTOM.md").symlink_to("../AGENTS.md")
        res_custom_ok = subprocess.run(
            ["bash", "-e"], cwd=self.repo, input=fork_script, capture_output=True, text=True, check=False
        )
        self.assertEqual(res_custom_ok.returncode, 0, res_custom_ok.stderr)
        _shutil.rmtree(self.repo / "docs")
        (self.repo / ".context/config.toml").write_text(orig_cfg, encoding="utf-8")

        # v6 F1: Nested `hooks` group inside .agents/hooks.json SessionStart fails
        (self.repo / ".agents/hooks.json").write_text(
            json.dumps(
                {
                    "agent-context": {
                        "SessionStart": [
                            {
                                "hooks": [
                                    {
                                        "type": "command",
                                        "command": '"$(git rev-parse --show-toplevel)/.context/hooks/ctx-hook.sh"',
                                    }
                                ]
                            }
                        ]
                    }
                }
            ),
            encoding="utf-8",
        )
        res_nested_ag = subprocess.run(
            ["bash", "-e"], cwd=self.repo, input=fork_script, capture_output=True, text=True, check=False
        )
        self.assertNotEqual(res_nested_ag.returncode, 0)
        self.assertIn("must use flat command schema", res_nested_ag.stderr)

        # v6 F1: Bare relative hook command fails
        (self.repo / ".agents/hooks.json").write_text(
            json.dumps(
                {
                    "agent-context": {
                        "SessionStart": [
                            {"type": "command", "command": ".context/hooks/ctx-hook.sh"}
                        ]
                    }
                }
            ),
            encoding="utf-8",
        )
        res_rel_cmd = subprocess.run(
            ["bash", "-e"], cwd=self.repo, input=fork_script, capture_output=True, text=True, check=False
        )
        self.assertNotEqual(res_rel_cmd.returncode, 0)
        self.assertIn("bare relative path", res_rel_cmd.stderr)
        (self.repo / ".agents/hooks.json").write_text(valid_hooks_json, encoding="utf-8")

        # v6 F1: .cursor/hooks.json missing integer `version` fails
        (self.repo / ".cursor/hooks.json").write_text(
            json.dumps(
                {
                    "hooks": {
                        "sessionStart": [
                            {"command": '"$(git rev-parse --show-toplevel)/.context/hooks/ctx-hook.sh"'}
                        ]
                    }
                }
            ),
            encoding="utf-8",
        )
        res_cur_ver = subprocess.run(
            ["bash", "-e"], cwd=self.repo, input=fork_script, capture_output=True, text=True, check=False
        )
        self.assertNotEqual(res_cur_ver.returncode, 0)
        self.assertIn("integer version field is required", res_cur_ver.stderr)
        (self.repo / ".cursor/hooks.json").unlink()

        # Non-string `command` in .cursor/hooks.json fails with specific error
        (self.repo / ".cursor/hooks.json").write_text(
            json.dumps(
                {
                    "version": 1,
                    "hooks": {
                        "sessionStart": [
                            {"command": [".context/hooks/ctx-hook.sh"]}
                        ]
                    },
                }
            ),
            encoding="utf-8",
        )
        res_cur_non_str = subprocess.run(
            ["bash", "-e"], cwd=self.repo, input=fork_script, capture_output=True, text=True, check=False
        )
        self.assertNotEqual(res_cur_non_str.returncode, 0)
        self.assertIn("must specify a string command", res_cur_non_str.stderr)
        self.assertNotIn("bare relative path", res_cur_non_str.stderr)
        (self.repo / ".cursor/hooks.json").unlink()

        # .context/state.json validation: invalid JSON, non-object JSON, and valid empty object
        (self.repo / ".context/state.json").write_text("{bad", encoding="utf-8")
        res_state_bad = subprocess.run(
            ["bash", "-e"], cwd=self.repo, input=fork_script, capture_output=True, text=True, check=False
        )
        self.assertNotEqual(res_state_bad.returncode, 0)
        self.assertIn("invalid JSON", res_state_bad.stderr)

        (self.repo / ".context/state.json").write_text("[]", encoding="utf-8")
        res_state_list = subprocess.run(
            ["bash", "-e"], cwd=self.repo, input=fork_script, capture_output=True, text=True, check=False
        )
        self.assertNotEqual(res_state_list.returncode, 0)
        self.assertIn("top-level JSON value must be an object", res_state_list.stderr)

        (self.repo / ".context/state.json").write_text("{}", encoding="utf-8")
        res_state_ok = subprocess.run(
            ["bash", "-e"], cwd=self.repo, input=fork_script, capture_output=True, text=True, check=False
        )
        self.assertEqual(res_state_ok.returncode, 0, msg=res_state_ok.stderr)
        (self.repo / ".context/state.json").unlink()

        # Missing bash/sh on PATH fails explicitly (F11)
        py_code = fork_script.split("python3 - <<'PY'\n", 1)[1].rsplit("\nPY", 1)[0]
        res_noshells = subprocess.run(
            [sys.executable, "-c", py_code],
            cwd=self.repo,
            env={"PATH": ""},
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertNotEqual(res_noshells.returncode, 0)
        self.assertIn("bash not found on PATH", res_noshells.stderr)
        self.assertIn("sh not found on PATH", res_noshells.stderr)

        # Legacy 3-step workflow (without step4) and v5 named workflow both upgrade cleanly and idempotently
        validate_wf = self.repo / ".github/workflows/context-validate.yml"
        legacy_3step = (
            validate_text.split("\n      - name: Static unprivileged PR checks")[0]
            + "\n\n      - name: Validate"
            + validate_text.split("\n      - name: Validate")[1]
        )
        validate_wf.write_text(legacy_3step, encoding="utf-8")
        rc2, out2, err2 = self.run_helper(
            "post-init",
            "--repo-root",
            str(self.repo),
            "--install-source",
            f"git+https://github.com/techleek/agent-context.git@{sha2}",
        )
        self.assertEqual(rc2, 0, err2)
        self.assertIn(".github/workflows/context-validate.yml", out2)
        upgraded = validate_wf.read_text(encoding="utf-8")
        self.assertEqual(upgraded.count("Static unprivileged PR checks"), 1)
        self.assertNotIn("Static fork PR checks (unprivileged)", upgraded)
        self.assertIn(f'AGENT_CONTEXT_REF: "{sha2}"', upgraded)

        v5_named = upgraded.replace("Static unprivileged PR checks", "Static fork PR checks (unprivileged)")
        validate_wf.write_text(v5_named, encoding="utf-8")
        rc_v5, out_v5, err_v5 = self.run_helper(
            "post-init",
            "--repo-root",
            str(self.repo),
            "--install-source",
            f"git+https://github.com/techleek/agent-context.git@{sha2}",
        )
        self.assertEqual(rc_v5, 0, err_v5)
        self.assertIn(".github/workflows/context-validate.yml", out_v5)
        upgraded_v5 = validate_wf.read_text(encoding="utf-8")
        self.assertEqual(upgraded_v5.count("Static unprivileged PR checks"), 1)
        self.assertNotIn("Static fork PR checks (unprivileged)", upgraded_v5)

        rc3, out3, err3 = self.run_helper(
            "post-init",
            "--repo-root",
            str(self.repo),
            "--install-source",
            f"git+https://github.com/techleek/agent-context.git@{sha2}",
        )
        self.assertEqual(rc3, 0, err3)
        self.assertIn("post-init: no changes needed", out3)


class MergeClaudeHooksTests(HelperTestBase):
    def test_creates_settings_with_umask_mode_and_warns_until_scripts_exist(self):
        umask = os.umask(0)
        os.umask(umask)
        expected_mode = 0o644 & ~umask

        rc, _, err = self.run_helper("merge-claude-hooks", "--repo-root", str(self.repo))
        self.assertEqual(rc, 0)
        self.assertIn("session-start.sh does not exist", err)
        self.assertIn("stop-gate.sh does not exist", err)

        settings = self.repo / ".claude/settings.json"
        mode = stat.S_IMODE(settings.stat().st_mode)
        self.assertEqual(mode, expected_mode)
        self.assertNotEqual(mode, 0o600)

        data = json.loads(settings.read_text(encoding="utf-8"))
        self.assertEqual(
            data["hooks"]["SessionStart"][0]["hooks"][0]["command"],
            ".context/hooks/session-start.sh",
        )
        self.assertEqual(
            data["hooks"]["Stop"][0]["hooks"][0]["command"],
            ".context/hooks/stop-gate.sh",
        )

        # Creating the hook scripts silences warnings
        hooks_dir = self.repo / ".context/hooks"
        hooks_dir.mkdir(parents=True)
        (hooks_dir / "session-start.sh").write_text("#!/bin/sh\n", encoding="utf-8")
        (hooks_dir / "stop-gate.sh").write_text("#!/bin/sh\n", encoding="utf-8")
        rc2, out2, err2 = self.run_helper("merge-claude-hooks", "--repo-root", str(self.repo))
        self.assertEqual(rc2, 0)
        self.assertIn("no changes needed", out2)
        self.assertEqual(err2, "")

    def test_merges_existing_settings_preserves_mode_and_deduplicates_flat_hooks(self):
        settings = self.repo / ".claude/settings.json"
        settings.parent.mkdir(parents=True)
        existing = {
            "permissions": {"allow": ["Read"]},
            "hooks": {
                "SessionStart": [
                    "non-dict-ignored",
                    {"command": ".context/hooks/session-start.sh"},
                ]
            },
        }
        settings.write_text(json.dumps(existing, indent=2) + "\n", encoding="utf-8")
        settings.chmod(0o644)

        # Flat hook entry already covers SessionStart -> --no-stop is a no-op
        rc, out, _ = self.run_helper(
            "merge-claude-hooks", "--repo-root", str(self.repo), "--no-stop"
        )
        self.assertEqual(rc, 0)
        self.assertIn("no changes needed", out)

        # Running without --no-stop adds Stop and preserves 0o644 mode
        rc2, _, _ = self.run_helper("merge-claude-hooks", "--repo-root", str(self.repo))
        self.assertEqual(rc2, 0)
        self.assertEqual(stat.S_IMODE(settings.stat().st_mode), 0o644)
        data = json.loads(settings.read_text(encoding="utf-8"))
        self.assertEqual(data["permissions"], {"allow": ["Read"]})
        self.assertEqual(len(data["hooks"]["SessionStart"]), 2)
        self.assertEqual(
            data["hooks"]["Stop"][0]["hooks"][0]["command"],
            ".context/hooks/stop-gate.sh",
        )

    def test_refuses_malformed_json_invalid_schemas_symlinks_and_missing_root(self):
        # Missing --repo-root refused without creating dirs
        missing = self.tmp / "typo-repo"
        rc_miss, _, err_miss = self.run_helper("merge-claude-hooks", "--repo-root", str(missing))
        self.assertEqual(rc_miss, 1)
        self.assertIn("does not exist", err_miss)
        self.assertFalse(missing.exists())

        # Tilde expansion works
        tilde_repo = self.home / "tilde-hooks"
        tilde_repo.mkdir()
        rc_tilde, _, _ = self.run_helper("merge-claude-hooks", "--repo-root", "~/tilde-hooks")
        self.assertEqual(rc_tilde, 0)
        self.assertTrue((tilde_repo / ".claude/settings.json").is_file())

        settings = self.repo / ".claude/settings.json"
        settings.parent.mkdir(parents=True)

        # Invalid JSON and non-object/malformed schemas must leave file untouched
        for bad_raw in (
            "{not valid json",
            "[]",
            json.dumps({"hooks": []}),
            json.dumps({"hooks": {"SessionStart": [], "Stop": {}}}),
        ):
            settings.write_text(bad_raw, encoding="utf-8")
            rc, _, _ = self.run_helper("merge-claude-hooks", "--repo-root", str(self.repo))
            self.assertEqual(rc, 1, f"expected refusal for {bad_raw!r}")
            self.assertEqual(settings.read_text(encoding="utf-8"), bad_raw)

        # Symlinked settings.json (existing and dangling) refused
        outside = self.tmp / "external_settings.json"
        outside.write_text('{"secret": "keep-out"}\n', encoding="utf-8")
        settings.unlink()
        settings.symlink_to(outside)
        rc_sym, _, err_sym = self.run_helper("merge-claude-hooks", "--repo-root", str(self.repo))
        self.assertEqual(rc_sym, 1)
        self.assertIn("refusing symlink", err_sym)
        self.assertTrue(settings.is_symlink())
        self.assertEqual(outside.read_text(encoding="utf-8"), '{"secret": "keep-out"}\n')

        settings.unlink()
        settings.symlink_to(self.tmp / "dangling.json")
        rc_dang, _, err_dang = self.run_helper("merge-claude-hooks", "--repo-root", str(self.repo))
        self.assertEqual(rc_dang, 1)
        self.assertIn("refusing symlink", err_dang)

        # Symlinked .claude directory refused
        shutil.rmtree(self.repo / ".claude")
        ext_claude = self.tmp / "ext_claude"
        ext_claude.mkdir()
        (self.repo / ".claude").symlink_to(ext_claude)
        rc_dir_sym, _, err_dir_sym = self.run_helper(
            "merge-claude-hooks", "--repo-root", str(self.repo)
        )
        self.assertEqual(rc_dir_sym, 1)
        self.assertIn("refusing symlink", err_dir_sym)
        self.assertFalse((ext_claude / "settings.json").exists())


class EnsureCtxTests(HelperTestBase):
    def setUp(self):
        super().setUp()
        self._old_path = os.environ.get("PATH", "")
        self.addCleanup(lambda: os.environ.__setitem__("PATH", self._old_path))
        # Isolate sys.executable parent so host venv `ctx` never leaks into tests
        self._fake_py_dir = self.tmp / "isolated_py"
        self._fake_py_dir.mkdir()
        self._fake_py = self._fake_py_dir / "python3"
        self._fake_py.symlink_to(sys.executable)

    def test_detects_valid_ctx_ignores_unrelated_and_skips_dot_in_path(self):
        bad_dir = self.tmp / "bad_bin"
        good_dir = self.tmp / "good_bin"
        make_fake_ctx(bad_dir, "ConTeXt version 2024.01")
        good_exe = make_fake_ctx(good_dir, "agent-context 0.1.0")

        # Also place a malicious ./ctx in cwd and include '.' in PATH
        cwd_dir = self.tmp / "untrusted_cwd"
        make_fake_ctx(cwd_dir, "agent-context 9.9.9")
        old_cwd = Path.cwd()
        os.chdir(cwd_dir)
        self.addCleanup(os.chdir, old_cwd)

        with mock.patch.object(helper.sys, "executable", str(self._fake_py)):
            os.environ["PATH"] = f".{os.pathsep}{bad_dir}"
            cache_dir = self.tmp / "dry_venv"
            rc, out, err = self.run_helper(
                "ensure-ctx", "--cache-dir", str(cache_dir), "--dry-run", "--no-link"
            )
            self.assertEqual(rc, 0, err)
            self.assertIn("would install", out)
            self.assertFalse(cache_dir.exists())

            # Unrelated ctx first, real ctx second -> picks real absolute ctx
            os.environ["PATH"] = f".{os.pathsep}{bad_dir}{os.pathsep}{good_dir}"
            rc2, out2, err2 = self.run_helper("ensure-ctx", "--no-link")
            self.assertEqual(rc2, 0, err2)
            self.assertEqual(out2.strip(), str(good_exe.resolve()))

    def test_finds_local_bin_ctx_off_path_and_returns_absolute_relative_cache_dir(self):
        local_bin = self.home / ".local/bin"
        local_ctx = make_fake_ctx(local_bin, "agent-context 0.1.0")

        with mock.patch.object(helper.sys, "executable", str(self._fake_py)):
            os.environ["PATH"] = str(self.tmp / "empty_path")
            rc, out, err = self.run_helper("ensure-ctx", "--no-link")
            self.assertEqual(rc, 0, err)
            self.assertEqual(out.strip(), str(local_ctx.resolve()))

        # Relative --cache-dir yields absolute path in dry-run output
        old_cwd = Path.cwd()
        os.chdir(self.tmp)
        self.addCleanup(os.chdir, old_cwd)
        rc2, out2, err2 = self.run_helper(
            "ensure-ctx",
            "--source",
            "git+https://github.com/techleek/agent-context.git",
            "--cache-dir",
            "rel-venv",
            "--dry-run",
        )
        self.assertEqual(rc2, 0, err2)
        self.assertIn(str((self.tmp / "rel-venv").resolve()), out2)

    def test_install_flow_force_reinstall_broken_venv_and_local_bin_no_clobber(self):
        cache_dir = self.tmp / "venv"
        # Pre-seed a broken venv (bin/pip present, bin/python fails) to verify --clear recovery
        (cache_dir / "bin").mkdir(parents=True)
        (cache_dir / "bin/python").write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
        (cache_dir / "bin/python").chmod(0o755)
        (cache_dir / "bin/pip").write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
        (cache_dir / "bin/pip").chmod(0o755)

        calls: list[list[str]] = []

        def fake_run(cmd, *, cwd=None, timeout=30):
            calls.append(list(cmd))
            if cmd[1:3] == ["-m", "pip"]:
                return subprocess.CompletedProcess(cmd, 1, "", "broken python")
            if cmd[1:3] == ["-m", "venv"]:
                (cache_dir / "bin").mkdir(parents=True, exist_ok=True)
                (cache_dir / "bin/pip").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
                (cache_dir / "bin/pip").chmod(0o755)
                return subprocess.CompletedProcess(cmd, 0, "", "")
            if cmd[0].endswith("/pip"):
                make_fake_ctx(cache_dir / "bin", "agent-context 0.1.0")
                return subprocess.CompletedProcess(cmd, 0, "", "")
            if cmd[0].endswith("/ctx") and cmd[1:] == ["--version"]:
                return subprocess.CompletedProcess(cmd, 0, "agent-context 0.1.0\n", "")
            return subprocess.CompletedProcess(cmd, 0, "", "")

        with (
            mock.patch.object(helper.sys, "executable", str(self._fake_py)),
            mock.patch.object(helper, "_run", side_effect=fake_run),
        ):
            os.environ["PATH"] = str(self.tmp / "empty_path")
            rc, out, err = self.run_helper(
                "ensure-ctx",
                "--source",
                "git+https://github.com/myfork/agent-context.git",
                "--cache-dir",
                str(cache_dir),
            )
            self.assertEqual(rc, 0, err)
            self.assertEqual(out.strip(), str((cache_dir / "bin/ctx").resolve()))
            self.assertTrue(any("--clear" in c for c in calls))
            pip_calls = [c for c in calls if c[0].endswith("/pip")]
            self.assertEqual(len(pip_calls), 1)
            self.assertIn("--upgrade", pip_calls[0])
            self.assertIn("--force-reinstall", pip_calls[0])

            local_link = self.home / ".local/bin/ctx"
            self.assertTrue(local_link.is_symlink())
            self.assertEqual(local_link.resolve(), (cache_dir / "bin/ctx").resolve())

        # _maybe_link_local_bin must never clobber existing regular file or dangling symlink
        local_link.unlink()
        local_link.write_text("user binary\n", encoding="utf-8")
        helper._maybe_link_local_bin(cache_dir / "bin/ctx", no_link=False)
        self.assertFalse(local_link.is_symlink())
        self.assertEqual(local_link.read_text(encoding="utf-8"), "user binary\n")

        local_link.unlink()
        local_link.symlink_to(self.tmp / "nonexistent-target")
        helper._maybe_link_local_bin(cache_dir / "bin/ctx", no_link=False)
        self.assertEqual(os.readlink(local_link), str(self.tmp / "nonexistent-target"))

    def test_ensure_ctx_error_paths_and_source_env_precedence(self):
        # Tilde expansion and env precedence in _resolve_install_source
        local_ac = self.home / "agent-context"
        local_ac.mkdir()
        (local_ac / "pyproject.toml").write_text('[project]\nname = "agent-context"\n')

        self.assertEqual(
            helper._resolve_install_source("~/agent-context"),
            str(local_ac.resolve()),
        )
        os.environ["AGENT_CONTEXT_HOME"] = "~/agent-context"
        self.assertEqual(helper._resolve_install_source(None), str(local_ac.resolve()))
        os.environ["CTX_INSTALL_SOURCE"] = "~/agent-context"
        self.assertEqual(helper._resolve_install_source(None), str(local_ac.resolve()))
        os.environ["CTX_CACHE_DIR"] = "relative-cache"
        self.assertTrue(helper._default_cache_venv().is_absolute())

        # Error paths include source and actionable hints
        cache_dir = self.tmp / "err_venv"
        with (
            mock.patch.object(helper.sys, "executable", str(self._fake_py)),
            mock.patch.object(
                helper,
                "_run",
                return_value=subprocess.CompletedProcess(["venv"], 1, "", "ensurepip missing"),
            ),
        ):
            rc_v, _, err_v = self.run_helper(
                "ensure-ctx",
                "--source",
                "git+https://github.com/techleek/agent-context.git",
                "--cache-dir",
                str(cache_dir),
                "--no-link",
            )
            self.assertEqual(rc_v, 1)
            self.assertIn("techleek/agent-context.git", err_v)
            self.assertIn("python3-venv", err_v)

        # pip install succeeds but produces no valid ctx CLI
        def fake_no_cli(cmd, *, cwd=None, timeout=30):
            if cmd[1:3] == ["-m", "venv"]:
                (cache_dir / "bin").mkdir(parents=True, exist_ok=True)
                (cache_dir / "bin/pip").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
                (cache_dir / "bin/pip").chmod(0o755)
            return subprocess.CompletedProcess(cmd, 0, "", "")

        with (
            mock.patch.object(helper.sys, "executable", str(self._fake_py)),
            mock.patch.object(helper, "_run", side_effect=fake_no_cli),
        ):
            rc_nocli, _, err_nocli = self.run_helper(
                "ensure-ctx",
                "--source",
                "git+https://github.com/techleek/wrong.git",
                "--cache-dir",
                str(cache_dir),
                "--no-link",
            )
            self.assertEqual(rc_nocli, 1)
            self.assertIn("techleek/wrong.git", err_nocli)
            self.assertIn("hint:", err_nocli)

    def test_ensure_ctx_uses_token_env_for_private_github_source_and_redacts_errors(self):
        cache_dir = self.tmp / "token_venv"
        (cache_dir / "bin").mkdir(parents=True)
        (cache_dir / "bin/python").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        (cache_dir / "bin/python").chmod(0o755)
        (cache_dir / "bin/pip").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        (cache_dir / "bin/pip").chmod(0o755)

        secret = "ghp_super_secret_token_abc123"
        os.environ["AGENT_CONTEXT_TOKEN"] = secret
        self.addCleanup(os.environ.pop, "CUSTOM_PAT", None)

        # Dry-run shows variable name, never the token value
        rc_dry, out_dry, err_dry = self.run_helper(
            "ensure-ctx",
            "--source",
            "git+https://github.com/techleek/agent-context.git",
            "--cache-dir",
            str(cache_dir),
            "--dry-run",
        )
        self.assertEqual(rc_dry, 0, err_dry)
        self.assertIn("(using $AGENT_CONTEXT_TOKEN)", out_dry)
        self.assertNotIn(secret, out_dry)

        # Captures git fetch extraHeader auth and stripped pip install environment
        git_envs: list[dict[str, str] | None] = []
        pip_calls: list[tuple[list[str], dict[str, str] | None, set[str] | None]] = []

        def fake_run(
            cmd,
            *,
            cwd=None,
            timeout=30,
            extra_env=None,
            stdin_input=None,
            unset_env=None,
        ):
            if cmd[0] == "git" and "fetch" in cmd:
                git_envs.append(extra_env)
                return subprocess.CompletedProcess(cmd, 0, "", "")
            if cmd[0].endswith("/pip"):
                pip_calls.append((list(cmd), extra_env, unset_env))
                make_fake_ctx(cache_dir / "bin", "agent-context 0.1.0")
                return subprocess.CompletedProcess(cmd, 0, "", "")
            if cmd[0].endswith("/ctx") and cmd[1:] == ["--version"]:
                return subprocess.CompletedProcess(cmd, 0, "agent-context 0.1.0\n", "")
            return subprocess.CompletedProcess(cmd, 0, "", "")

        expected_b64 = base64.b64encode(f"x-access-token:{secret}".encode("utf-8")).decode("ascii")
        custom_b64 = base64.b64encode(b"x-access-token:custom_tok_789").decode("ascii")

        with (
            mock.patch.object(helper.sys, "executable", str(self._fake_py)),
            mock.patch.object(helper, "_run", side_effect=fake_run),
        ):
            rc1, _, err1 = self.run_helper(
                "ensure-ctx",
                "--source",
                "git+https://github.com/techleek/agent-context.git@v0.1.0",
                "--cache-dir",
                str(cache_dir),
                "--no-link",
            )
            self.assertEqual(rc1, 0, err1)
            self.assertEqual(
                git_envs[-1],
                {
                    "GIT_CONFIG_COUNT": "2",
                    "GIT_CONFIG_KEY_0": "credential.https://github.com.helper",
                    "GIT_CONFIG_VALUE_0": "",
                    "GIT_CONFIG_KEY_1": "http.https://github.com/techleek/agent-context.git.extraHeader",
                    "GIT_CONFIG_VALUE_1": f"AUTHORIZATION: basic {expected_b64}",
                },
            )
            pip_cmd, pip_env, pip_unset = pip_calls[-1]
            self.assertIsNone(pip_env)
            self.assertNotIn("github.com", pip_cmd[-1])
            self.assertTrue({"AGENT_CONTEXT_TOKEN", "GIT_CONFIG_COUNT", "GIT_CONFIG_PARAMETERS"}.issubset(pip_unset))

            # Pre-existing GIT_CONFIG_COUNT=1 appends at indices 1 and 2 on git, and stays unset for pip
            os.environ["GIT_CONFIG_COUNT"] = "1"
            os.environ["GIT_CONFIG_KEY_0"] = "user.name"
            self.addCleanup(os.environ.pop, "GIT_CONFIG_KEY_0", None)
            rc_app, _, err_app = self.run_helper(
                "ensure-ctx",
                "--source",
                "git+https://github.com/techleek/agent-context.git",
                "--cache-dir",
                str(cache_dir),
                "--no-link",
            )
            self.assertEqual(rc_app, 0, err_app)
            self.assertEqual(git_envs[-1]["GIT_CONFIG_COUNT"], "3")
            self.assertEqual(git_envs[-1]["GIT_CONFIG_KEY_1"], "credential.https://github.com.helper")
            self.assertEqual(
                git_envs[-1]["GIT_CONFIG_KEY_2"],
                "http.https://github.com/techleek/agent-context.git.extraHeader",
            )
            self.assertEqual(git_envs[-1]["GIT_CONFIG_VALUE_2"], f"AUTHORIZATION: basic {expected_b64}")
            self.assertIn("GIT_CONFIG_KEY_0", pip_calls[-1][2])
            os.environ.pop("GIT_CONFIG_COUNT", None)
            os.environ.pop("GIT_CONFIG_KEY_0", None)

            # --token-env "" disables auth
            git_count_before = len(git_envs)
            rc_dis, _, err_dis = self.run_helper(
                "ensure-ctx",
                "--source",
                "git+https://github.com/techleek/agent-context.git",
                "--cache-dir",
                str(cache_dir),
                "--token-env",
                "",
                "--no-link",
            )
            self.assertEqual(rc_dis, 0, err_dis)
            self.assertEqual(len(git_envs), git_count_before)
            self.assertIsNone(pip_calls[-1][1])

            # Custom --token-env: warns when unset, uses when set
            rc_warn, _, err_warn = self.run_helper(
                "ensure-ctx",
                "--source",
                "git+https://github.com/techleek/agent-context.git",
                "--cache-dir",
                str(cache_dir),
                "--token-env",
                "CUSTOM_PAT",
                "--no-link",
            )
            self.assertEqual(rc_warn, 0)
            self.assertIn("--token-env CUSTOM_PAT is not set", err_warn)
            self.assertIsNone(pip_calls[-1][1])

            os.environ["CUSTOM_PAT"] = "custom_tok_789"
            rc_cust, _, err_cust = self.run_helper(
                "ensure-ctx",
                "--source",
                "git+https://github.com/techleek/agent-context.git",
                "--cache-dir",
                str(cache_dir),
                "--token-env",
                "CUSTOM_PAT",
                "--no-link",
            )
            self.assertEqual(rc_cust, 0, err_cust)
            self.assertEqual(
                git_envs[-1]["GIT_CONFIG_VALUE_1"],
                f"AUTHORIZATION: basic {custom_b64}",
            )
            self.assertIn("CUSTOM_PAT", pip_calls[-1][2])

            # Local checkout and non-GitHub URL do NOT receive GIT_CONFIG_* auth
            git_count_before = len(git_envs)
            local_ac = self.home / "local_ac"
            local_ac.mkdir()
            (local_ac / "pyproject.toml").write_text('[project]\nname = "agent-context"\n')
            rc_loc, _, err_loc = self.run_helper(
                "ensure-ctx",
                "--source",
                str(local_ac),
                "--cache-dir",
                str(cache_dir),
                "--no-link",
            )
            self.assertEqual(rc_loc, 0, err_loc)
            self.assertEqual(len(git_envs), git_count_before)
            self.assertIsNone(pip_calls[-1][1])

            rc_gl, _, err_gl = self.run_helper(
                "ensure-ctx",
                "--source",
                "git+https://gitlab.com/org/agent-context.git",
                "--cache-dir",
                str(cache_dir),
                "--no-link",
            )
            self.assertEqual(rc_gl, 0, err_gl)
            self.assertEqual(len(git_envs), git_count_before)
            self.assertIsNone(pip_calls[-1][1])

        # Error redaction (both raw token AND base64 Basic credentials) on git fetch / pip failure and OSError
        def fake_fail_git(
            cmd,
            *,
            cwd=None,
            timeout=30,
            extra_env=None,
            stdin_input=None,
            unset_env=None,
        ):
            if cmd[0] == "git" and "fetch" in cmd:
                return subprocess.CompletedProcess(
                    cmd,
                    128,
                    "",
                    f"fatal: auth failed with {secret} and AUTHORIZATION: basic {expected_b64}",
                )
            return subprocess.CompletedProcess(cmd, 0, "", "")

        with (
            mock.patch.object(helper.sys, "executable", str(self._fake_py)),
            mock.patch.object(helper, "_run", side_effect=fake_fail_git),
        ):
            rc_f, _, err_f = self.run_helper(
                "ensure-ctx",
                "--source",
                "git+https://github.com/techleek/agent-context.git",
                "--cache-dir",
                str(cache_dir),
                "--no-link",
            )
            self.assertEqual(rc_f, 1)
            self.assertNotIn(secret, err_f)
            self.assertNotIn(expected_b64, err_f)
            self.assertIn("***", err_f)
            self.assertIn("AGENT_CONTEXT_TOKEN", err_f)

        def fake_exc_pip(
            cmd,
            *,
            cwd=None,
            timeout=30,
            extra_env=None,
            stdin_input=None,
            unset_env=None,
        ):
            if cmd[0].endswith("/pip"):
                raise OSError(f"failed with {secret} and {expected_b64}")
            return subprocess.CompletedProcess(cmd, 0, "", "")

        with (
            mock.patch.object(helper.sys, "executable", str(self._fake_py)),
            mock.patch.object(helper, "_run", side_effect=fake_exc_pip),
        ):
            rc_exc, _, err_exc = self.run_helper(
                "ensure-ctx",
                "--source",
                "git+https://github.com/techleek/agent-context.git",
                "--cache-dir",
                str(cache_dir),
                "--no-link",
            )
            self.assertEqual(rc_exc, 1)
            self.assertNotIn(secret, err_exc)
            self.assertNotIn(expected_b64, err_exc)
            self.assertIn("***", err_exc)

        # Invalid --token-env, invalid ref/subdirectory, and unsafe token chars return 2 without leaking token
        rc_bad_env, _, err_bad_env = self.run_helper("ensure-ctx", "--token-env", "bad-name")
        self.assertEqual(rc_bad_env, 2)
        self.assertIn("invalid --token-env", err_bad_env)

        rc_bad_sub, _, err_bad_sub = self.run_helper(
            "ensure-ctx",
            "--source",
            "git+https://github.com/techleek/agent-context.git#subdirectory=../escape",
            "--cache-dir",
            str(cache_dir),
        )
        self.assertEqual(rc_bad_sub, 2)
        self.assertIn("invalid subdirectory", err_bad_sub)

        for bad_tok in ("tok with space", "tok@evil", "tok\nline"):
            os.environ["AGENT_CONTEXT_TOKEN"] = bad_tok
            rc_bad_tok, _, err_bad_tok = self.run_helper(
                "ensure-ctx",
                "--source",
                "git+https://github.com/techleek/agent-context.git",
                "--cache-dir",
                str(cache_dir),
                "--no-link",
            )
            self.assertEqual(rc_bad_tok, 2)
            self.assertNotIn(bad_tok, err_bad_tok)
            self.assertIn("contains whitespace, '@', or control characters", err_bad_tok)

    def test_ensure_ctx_real_local_git_clone_strips_secrets_for_pip(self):
        # Create a real local git repository with two commits and a nested subdirectory package
        upstream = self.tmp / "real_upstream"
        (upstream / "pkg").mkdir(parents=True)
        (upstream / "pkg/marker.txt").write_text("v1\n", encoding="utf-8")
        git(upstream, "init", "-q", "-b", "main")
        git(upstream, "add", "-A")
        git(upstream, "commit", "-qm", "v1")
        sha1 = subprocess.check_output(["git", "-C", str(upstream), "rev-parse", "HEAD"], text=True).strip()
        (upstream / "pkg/marker.txt").write_text("v2\n", encoding="utf-8")
        git(upstream, "add", "-A")
        git(upstream, "commit", "-qm", "v2")

        cache_dir = self.tmp / "real_git_venv"
        (cache_dir / "bin").mkdir(parents=True)
        (cache_dir / "bin/python").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        (cache_dir / "bin/python").chmod(0o755)
        (cache_dir / "bin/pip").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        (cache_dir / "bin/pip").chmod(0o755)

        secret = "ghp_real_git_clone_secret"
        os.environ["AGENT_CONTEXT_TOKEN"] = secret
        orig_run = helper._run
        cloned_marker = ""
        pip_saw_secret = "UNSET"
        pip_saw_git_cfg = "UNSET"

        def intercept_run(cmd, *, cwd=None, timeout=30, extra_env=None, stdin_input=None, unset_env=None):
            nonlocal cloned_marker, pip_saw_secret, pip_saw_git_cfg
            if cmd[0] == "git" and "remote" in cmd and "add" in cmd:
                # Redirect GitHub HTTPS URL to the local git repository while still exercising real git fetch/checkout
                rewritten = [*cmd[:-1], str(upstream)]
                return orig_run(rewritten, cwd=cwd, timeout=timeout, extra_env=extra_env, stdin_input=stdin_input, unset_env=unset_env)
            if cmd[0] == "git":
                return orig_run(cmd, cwd=cwd, timeout=timeout, extra_env=extra_env, stdin_input=stdin_input, unset_env=unset_env)
            if cmd[0].endswith("/pip"):
                if "--version" in cmd:
                    return subprocess.CompletedProcess(cmd, 0, "pip 24.0\n", "")
                target_path = Path(cmd[-1])
                cloned_marker = (target_path / "marker.txt").read_text(encoding="utf-8").strip()
                env_probe = orig_run(
                    [
                        sys.executable,
                        "-I",
                        "-c",
                        'import os; print(os.environ.get("AGENT_CONTEXT_TOKEN","UNSET"), os.environ.get("GIT_CONFIG_COUNT","UNSET"))',
                    ],
                    unset_env=unset_env,
                    extra_env=extra_env,
                )
                pip_saw_secret, pip_saw_git_cfg = env_probe.stdout.strip().split(" ", 1)
                make_fake_ctx(cache_dir / "bin", "agent-context 0.2.0")
                return subprocess.CompletedProcess(cmd, 0, "", "")
            if cmd[0].endswith("/ctx") and cmd[1:] == ["--version"]:
                return subprocess.CompletedProcess(cmd, 0, "agent-context 0.2.0\n", "")
            return orig_run(cmd, cwd=cwd, timeout=timeout, extra_env=extra_env, stdin_input=stdin_input, unset_env=unset_env)

        with (
            mock.patch.object(helper.sys, "executable", str(self._fake_py)),
            mock.patch.object(helper, "_run", side_effect=intercept_run),
        ):
            rc, out, err = self.run_helper(
                "ensure-ctx",
                "--source",
                f"git+https://github.com/techleek/agent-context.git@{sha1}#subdirectory=pkg",
                "--cache-dir",
                str(cache_dir),
                "--no-link",
            )
        self.assertEqual(rc, 0, err)
        self.assertEqual(cloned_marker, "v1")
        self.assertEqual(pip_saw_secret, "UNSET")
        self.assertEqual(pip_saw_git_cfg, "UNSET")
        self.assertTrue(out.strip().endswith("/bin/ctx"))

    def test_ensure_ctx_rejects_unsafe_subdirectory_chars_when_token_set(self):
        cache_dir = self.tmp / "cache_bad_subdir"
        with mock.patch.dict(os.environ, {"AGENT_CONTEXT_TOKEN": "tok-secret"}, clear=False):
            rc, _, err = self.run_helper(
                "ensure-ctx",
                "--source",
                "git+https://github.com/techleek/agent-context.git@main#subdirectory=bad;dir",
                "--cache-dir",
                str(cache_dir),
                "--no-link",
            )
        self.assertEqual(rc, 2)
        self.assertIn("invalid subdirectory", err)


class SyncCiSecretTests(HelperTestBase):
    def _init_github_repo(self, remote: str = "https://github.com/acme/widget.git") -> None:
        git(self.repo, "init", "-q", "-b", "main")
        (self.repo / "README.md").write_text("hi\n", encoding="utf-8")
        git(self.repo, "add", "README.md")
        git(self.repo, "commit", "-qm", "init")
        git(self.repo, "remote", "add", "origin", remote)

    def test_sync_ci_secret_sets_skips_overwrites_and_dry_run(self):
        self._init_github_repo()
        secret = "ghp_sync_secret_value_999"
        calls: list[tuple[list[str], str | None]] = []

        orig_run = helper._run

        def make_runner(existing_names: list[str], org_names: list[str] | None = None):
            def fake_run(cmd, *, cwd=None, timeout=30, extra_env=None, stdin_input=None):
                if cmd[0] != "gh":
                    return orig_run(
                        cmd,
                        cwd=cwd,
                        timeout=timeout,
                        extra_env=extra_env,
                        stdin_input=stdin_input,
                    )
                calls.append((list(cmd), stdin_input))
                if cmd[:3] == ["gh", "secret", "list"]:
                    return subprocess.CompletedProcess(
                        cmd, 0, json.dumps([{"name": n} for n in existing_names]), ""
                    )
                if cmd[:2] == ["gh", "api"] and any("organization-secrets" in part for part in cmd):
                    if org_names is None:
                        return subprocess.CompletedProcess(cmd, 1, "", "gh: Validation Failed (HTTP 422)")
                    return subprocess.CompletedProcess(
                        cmd, 0, "\n".join(org_names) + ("\n" if org_names else ""), ""
                    )
                if cmd[:3] == ["gh", "secret", "set"]:
                    return subprocess.CompletedProcess(cmd, 0, "", "")
                return subprocess.CompletedProcess(cmd, 0, "", "")

            return fake_run

        with mock.patch.object(helper.shutil, "which", return_value="/usr/bin/gh"):
            # Missing secret -> dry-run prints planned action without calling set
            os.environ["AGENT_CONTEXT_TOKEN"] = secret
            calls.clear()
            with mock.patch.object(helper, "_run", side_effect=make_runner([])):
                rc_dry, out_dry, err_dry = self.run_helper(
                    "sync-ci-secret", "--repo-root", str(self.repo), "--dry-run"
                )
            self.assertEqual(rc_dry, 0, err_dry)
            self.assertIn("would set Actions secret AGENT_CONTEXT_TOKEN on acme/widget", out_dry)
            self.assertNotIn(secret, out_dry)
            self.assertFalse(any(c[0][:3] == ["gh", "secret", "set"] for c in calls))

            # Missing secret -> sets via stdin_input, never in argv
            calls.clear()
            with mock.patch.object(helper, "_run", side_effect=make_runner([])):
                rc_set, out_set, err_set = self.run_helper(
                    "sync-ci-secret", "--repo-root", str(self.repo)
                )
            self.assertEqual(rc_set, 0, err_set)
            self.assertIn("configured Actions secret AGENT_CONTEXT_TOKEN on acme/widget", out_set)
            self.assertNotIn(secret, out_set)
            set_calls = [c for c in calls if c[0][:3] == ["gh", "secret", "set"]]
            self.assertEqual(len(set_calls), 1)
            set_cmd, set_stdin = set_calls[0]
            self.assertEqual(
                set_cmd,
                ["gh", "secret", "set", "AGENT_CONTEXT_TOKEN", "--repo", "acme/widget", "--app", "actions"],
            )
            self.assertEqual(set_stdin, secret)
            self.assertNotIn(secret, " ".join(set_cmd))

            # Already configured (case-insensitive) -> skips even if env var is unset
            os.environ.pop("AGENT_CONTEXT_TOKEN", None)
            calls.clear()
            with mock.patch.object(helper, "_run", side_effect=make_runner(["agent_context_token"])):
                rc_skip, out_skip, err_skip = self.run_helper(
                    "sync-ci-secret", "--repo-root", str(self.repo)
                )
            self.assertEqual(rc_skip, 0, err_skip)
            self.assertIn("already configured on acme/widget", out_skip)
            self.assertFalse(any(c[0][:3] == ["gh", "secret", "set"] for c in calls))

            # Already configured at org level -> skips cleanly unless --force creates repo override
            calls.clear()
            with mock.patch.object(
                helper, "_run", side_effect=make_runner([], org_names=["AGENT_CONTEXT_TOKEN"])
            ):
                rc_org, out_org, err_org = self.run_helper(
                    "sync-ci-secret", "--repo-root", str(self.repo)
                )
            self.assertEqual(rc_org, 0, err_org)
            self.assertIn("via organization secrets", out_org)
            self.assertFalse(any(c[0][:3] == ["gh", "secret", "set"] for c in calls))

            os.environ["AGENT_CONTEXT_TOKEN"] = secret
            calls.clear()
            with mock.patch.object(
                helper, "_run", side_effect=make_runner([], org_names=["AGENT_CONTEXT_TOKEN"])
            ):
                rc_org_dry, out_org_dry, err_org_dry = self.run_helper(
                    "sync-ci-secret", "--repo-root", str(self.repo), "--force", "--dry-run"
                )
            self.assertEqual(rc_org_dry, 0, err_org_dry)
            self.assertIn("would set Actions secret AGENT_CONTEXT_TOKEN on acme/widget", out_org_dry)

            # --force with --repo and --token-env overwrites
            self.addCleanup(os.environ.pop, "SRC_PAT", None)
            os.environ["SRC_PAT"] = "pat_override_456"
            calls.clear()
            with mock.patch.object(helper, "_run", side_effect=make_runner(["AGENT_CONTEXT_TOKEN"])):
                rc_force, out_force, err_force = self.run_helper(
                    "sync-ci-secret",
                    "--repo",
                    "other/repo",
                    "--secret-name",
                    "MY_CTX_PAT",
                    "--token-env",
                    "SRC_PAT",
                    "--force",
                )
            self.assertEqual(rc_force, 0, err_force)
            self.assertIn("configured Actions secret MY_CTX_PAT on other/repo", out_force)
            set_calls = [c for c in calls if c[0][:3] == ["gh", "secret", "set"]]
            self.assertEqual(
                set_calls,
                [(
                    ["gh", "secret", "set", "MY_CTX_PAT", "--repo", "other/repo", "--app", "actions"],
                    "pat_override_456",
                )],
            )

    def test_sync_ci_secret_validation_and_error_paths(self):
        # Invalid secret name, token env, and repo slug -> rc 2
        rc_sec, _, err_sec = self.run_helper("sync-ci-secret", "--secret-name", "bad-secret")
        self.assertEqual(rc_sec, 2)
        self.assertIn("invalid GitHub secret name", err_sec)

        rc_tenv, _, err_tenv = self.run_helper("sync-ci-secret", "--token-env", "123BAD")
        self.assertEqual(rc_tenv, 2)
        self.assertIn("invalid --token-env", err_tenv)

        for bad_repo in ("noslash", "../evil", "owner/..", "a/b/c", "acme/widget.git", "acme/.git"):
            rc_rep, _, err_rep = self.run_helper("sync-ci-secret", "--repo", bad_repo)
            self.assertEqual(rc_rep, 2, f"expected rc=2 for {bad_repo}")
            self.assertIn("invalid --repo", err_rep)

        # Non-git directory and missing origin remote -> rc 1
        rc_ng, _, err_ng = self.run_helper("sync-ci-secret", "--repo-root", str(self.repo))
        self.assertEqual(rc_ng, 1)
        self.assertIn("not a git repository", err_ng)

        self._init_github_repo(remote="git@gitlab.com:org/proj.git")
        rc_noorg, _, err_noorg = self.run_helper("sync-ci-secret", "--repo-root", str(self.repo))
        self.assertEqual(rc_noorg, 1)
        self.assertIn("could not detect GitHub origin remote", err_noorg)

        # Missing gh binary -> rc 1
        with mock.patch.object(helper.shutil, "which", return_value=None):
            rc_nogh, _, err_nogh = self.run_helper("sync-ci-secret", "--repo", "acme/widget")
        self.assertEqual(rc_nogh, 1)
        self.assertIn("`gh` CLI is not installed", err_nogh)

        with mock.patch.object(helper.shutil, "which", return_value="/usr/bin/gh"):
            # gh secret list failure -> rc 1
            with mock.patch.object(
                helper,
                "_run",
                return_value=subprocess.CompletedProcess(["gh"], 1, "", "HTTP 403"),
            ):
                rc_listfail, _, err_listfail = self.run_helper(
                    "sync-ci-secret", "--repo", "acme/widget"
                )
            self.assertEqual(rc_listfail, 1)
            self.assertIn("failed to list Actions secrets", err_listfail)

            # Unset env var when secret is missing -> rc 1
            def fake_empty_list(cmd, **kwargs):
                if cmd[:2] == ["gh", "api"]:
                    return subprocess.CompletedProcess(cmd, 1, "", "HTTP 422")
                return subprocess.CompletedProcess(cmd, 0, "[]", "")

            with mock.patch.object(helper, "_run", side_effect=fake_empty_list):
                rc_unset, _, err_unset = self.run_helper(
                    "sync-ci-secret", "--repo", "acme/widget"
                )
            self.assertEqual(rc_unset, 1)
            self.assertIn("AGENT_CONTEXT_TOKEN is not set or empty", err_unset)

            # Unsafe token chars -> rc 2 without leaking
            for bad_tok in ("has space", "has\nnewline"):
                os.environ["AGENT_CONTEXT_TOKEN"] = bad_tok
                with mock.patch.object(helper, "_run", side_effect=fake_empty_list):
                    rc_utok, _, err_utok = self.run_helper(
                        "sync-ci-secret", "--repo", "acme/widget"
                    )
                self.assertEqual(rc_utok, 2)
                self.assertNotIn(bad_tok, err_utok)
                self.assertIn("contains whitespace or control characters", err_utok)

            # gh secret set failure redacts token
            secret = "ghp_fail_secret_val"
            os.environ["AGENT_CONTEXT_TOKEN"] = secret

            def fake_fail_set(cmd, *, cwd=None, timeout=30, extra_env=None, stdin_input=None):
                if cmd[:3] == ["gh", "secret", "list"]:
                    return subprocess.CompletedProcess(cmd, 0, "[]", "")
                if cmd[:2] == ["gh", "api"]:
                    return subprocess.CompletedProcess(cmd, 1, "", "HTTP 422")
                return subprocess.CompletedProcess(cmd, 1, "", f"rejected {secret}")

            with mock.patch.object(helper, "_run", side_effect=fake_fail_set):
                rc_sfail, _, err_sfail = self.run_helper(
                    "sync-ci-secret", "--repo", "acme/widget"
                )
            self.assertEqual(rc_sfail, 1)
            self.assertNotIn(secret, err_sfail)
            self.assertIn("***", err_sfail)


class EnableActionsPrTests(HelperTestBase):
    def _init_github_repo(self) -> None:
        git(self.repo, "init", "-q", "-b", "main")
        (self.repo / "README.md").write_text("hi\n", encoding="utf-8")
        git(self.repo, "add", "README.md")
        git(self.repo, "commit", "-qm", "init")
        git(self.repo, "remote", "add", "origin", "https://github.com/acme/widget.git")

    def _mock_workflow_api(
        self,
        *,
        default_perm: str = "read",
        can_approve: bool = False,
        put_proc: subprocess.CompletedProcess | None = None,
        get_proc: subprocess.CompletedProcess | None = None,
        get_exc: Exception | None = None,
        put_exc: Exception | None = None,
    ):
        calls: list[list[str]] = []
        real_run = helper._run

        def fake_run(cmd, **kwargs):
            if cmd[0] == "git":
                return real_run(cmd, **kwargs)
            calls.append(list(cmd))
            if "--method" not in cmd:
                if get_exc is not None:
                    raise get_exc
                if get_proc is not None:
                    return get_proc
                return subprocess.CompletedProcess(
                    cmd,
                    0,
                    stdout=json.dumps(
                        {
                            "default_workflow_permissions": default_perm,
                            "can_approve_pull_request_reviews": can_approve,
                        }
                    ),
                    stderr="",
                )
            if put_exc is not None:
                raise put_exc
            if put_proc is not None:
                return put_proc
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        return calls, fake_run

    def test_enables_pr_creation_preserving_read_default(self):
        self._init_github_repo()
        calls, fake_run = self._mock_workflow_api(default_perm="read", can_approve=False)

        with (
            mock.patch.object(helper.shutil, "which", return_value="/usr/bin/gh"),
            mock.patch.object(helper, "_run", side_effect=fake_run),
        ):
            rc, out, err = self.run_helper("enable-actions-pr", "--repo-root", str(self.repo))

        self.assertEqual(rc, 0, err)
        self.assertEqual(err, "")
        self.assertIn("enabled GitHub Actions PR creation on acme/widget", out)
        self.assertIn("default_workflow_permissions=read", out)
        self.assertEqual(
            calls,
            [
                ["gh", "api", "repos/acme/widget/actions/permissions/workflow"],
                [
                    "gh",
                    "api",
                    "--method",
                    "PUT",
                    "repos/acme/widget/actions/permissions/workflow",
                    "-f",
                    "default_workflow_permissions=read",
                    "-F",
                    "can_approve_pull_request_reviews=true",
                ],
            ],
        )

    def test_dry_run_skips_put(self):
        calls, fake_run = self._mock_workflow_api(default_perm="read", can_approve=False)
        with (
            mock.patch.object(helper.shutil, "which", return_value="/usr/bin/gh"),
            mock.patch.object(helper, "_run", side_effect=fake_run),
        ):
            rc, out, err = self.run_helper("enable-actions-pr", "--repo", "acme/widget", "--dry-run")

        self.assertEqual(rc, 0, err)
        self.assertIn("would enable GitHub Actions PR creation on acme/widget", out)
        self.assertEqual(len(calls), 1)

    def test_already_enabled_skips_put(self):
        calls, fake_run = self._mock_workflow_api(default_perm="read", can_approve=True)
        with (
            mock.patch.object(helper.shutil, "which", return_value="/usr/bin/gh"),
            mock.patch.object(helper, "_run", side_effect=fake_run),
        ):
            rc, out, err = self.run_helper("enable-actions-pr", "--repo", "acme/widget")

        self.assertEqual(rc, 0, err)
        self.assertIn("already enabled on acme/widget", out)
        self.assertEqual(len(calls), 1)

    def test_write_default_refuses_without_explicit_flag(self):
        calls, fake_run = self._mock_workflow_api(default_perm="write", can_approve=False)
        with (
            mock.patch.object(helper.shutil, "which", return_value="/usr/bin/gh"),
            mock.patch.object(helper, "_run", side_effect=fake_run),
        ):
            rc, out, err = self.run_helper("enable-actions-pr", "--repo", "acme/widget")

        self.assertEqual(rc, 1)
        self.assertEqual(out, "")
        self.assertIn("--set-read-default", err)
        self.assertIn("--allow-write-default", err)
        self.assertEqual(len(calls), 1)

    def test_write_default_with_set_read_default_switches_to_read(self):
        calls_dry, fake_dry = self._mock_workflow_api(default_perm="write", can_approve=False)
        with (
            mock.patch.object(helper.shutil, "which", return_value="/usr/bin/gh"),
            mock.patch.object(helper, "_run", side_effect=fake_dry),
        ):
            rc_dry, out_dry, err_dry = self.run_helper(
                "enable-actions-pr", "--repo", "acme/widget", "--set-read-default", "--dry-run"
            )
        self.assertEqual(rc_dry, 0, err_dry)
        self.assertIn("changing default_workflow_permissions from write to read", out_dry)
        self.assertEqual(len(calls_dry), 1)

        calls, fake_run = self._mock_workflow_api(default_perm="write", can_approve=False)
        with (
            mock.patch.object(helper.shutil, "which", return_value="/usr/bin/gh"),
            mock.patch.object(helper, "_run", side_effect=fake_run),
        ):
            rc, out, err = self.run_helper(
                "enable-actions-pr", "--repo", "acme/widget", "--set-read-default"
            )

        self.assertEqual(rc, 0, err)
        self.assertIn("default_workflow_permissions=read", out)
        self.assertEqual(len(calls), 2)
        self.assertIn("default_workflow_permissions=read", calls[1])

    def test_write_default_with_allow_write_default_warns_and_preserves(self):
        calls, fake_run = self._mock_workflow_api(default_perm="write", can_approve=False)
        with (
            mock.patch.object(helper.shutil, "which", return_value="/usr/bin/gh"),
            mock.patch.object(helper, "_run", side_effect=fake_run),
        ):
            rc, out, err = self.run_helper(
                "enable-actions-pr", "--repo", "acme/widget", "--allow-write-default"
            )

        self.assertEqual(rc, 0)
        self.assertIn("--allow-write-default", err)
        self.assertIn("default_workflow_permissions=write", out)
        self.assertEqual(len(calls), 2)
        self.assertIn("default_workflow_permissions=write", calls[1])

    def test_write_default_when_already_enabled_warns_unless_set_read_default(self):
        calls_warn, fake_warn = self._mock_workflow_api(default_perm="write", can_approve=True)
        with (
            mock.patch.object(helper.shutil, "which", return_value="/usr/bin/gh"),
            mock.patch.object(helper, "_run", side_effect=fake_warn),
        ):
            rc, out, err = self.run_helper("enable-actions-pr", "--repo", "acme/widget")
        self.assertEqual(rc, 0)
        self.assertIn("--set-read-default", err)
        self.assertIn("already enabled on acme/widget", out)
        self.assertEqual(len(calls_warn), 1)

        calls_fix, fake_fix = self._mock_workflow_api(default_perm="write", can_approve=True)
        with (
            mock.patch.object(helper.shutil, "which", return_value="/usr/bin/gh"),
            mock.patch.object(helper, "_run", side_effect=fake_fix),
        ):
            rc_fix, out_fix, err_fix = self.run_helper(
                "enable-actions-pr", "--repo", "acme/widget", "--set-read-default"
            )
        self.assertEqual(rc_fix, 0, err_fix)
        self.assertIn("default_workflow_permissions=read", out_fix)
        self.assertEqual(len(calls_fix), 2)
        self.assertIn("default_workflow_permissions=read", calls_fix[1])

    def test_enable_actions_pr_rejects_unknown_default_permission(self):
        calls, fake_run = self._mock_workflow_api(default_perm="none", can_approve=False)
        with (
            mock.patch.object(helper.shutil, "which", return_value="/usr/bin/gh"),
            mock.patch.object(helper, "_run", side_effect=fake_run),
        ):
            rc, _, err = self.run_helper("enable-actions-pr", "--repo", "acme/widget")

        self.assertEqual(rc, 1)
        self.assertIn("unexpected `default_workflow_permissions`", err)
        self.assertEqual(len(calls), 1)

    def test_invalid_repos_and_missing_gh(self):
        for bad_repo in ("../bad", "acme/widget.git", "acme/.git"):
            with self.subTest(bad_repo=bad_repo):
                rc, _, err = self.run_helper("enable-actions-pr", "--repo", bad_repo)
                self.assertEqual(rc, 2)
                self.assertIn("invalid --repo", err)

        with mock.patch.object(helper.shutil, "which", return_value=None):
            rc_nogh, _, err_nogh = self.run_helper("enable-actions-pr", "--repo", "acme/widget")
        self.assertEqual(rc_nogh, 1)
        self.assertIn("`gh` CLI is not installed", err_nogh)
        self.assertIn("Settings → Actions → General", err_nogh)

    def test_api_failure_paths(self):
        scenarios = [
            (
                "get_403",
                dict(get_proc=subprocess.CompletedProcess([], 1, "", "HTTP 403 Forbidden")),
                ("Administration", "Settings → Actions → General"),
            ),
            (
                "get_invalid_json",
                dict(get_proc=subprocess.CompletedProcess([], 0, "{not-json", "")),
                ("invalid JSON",),
            ),
            (
                "get_timeout",
                dict(get_exc=subprocess.TimeoutExpired(["gh", "api"], 30)),
                ("Settings → Actions → General",),
            ),
            (
                "put_409_org_policy",
                dict(
                    default_perm="read",
                    can_approve=False,
                    put_proc=subprocess.CompletedProcess([], 1, "", "HTTP 409 Conflict"),
                ),
                ("HTTP 409", "organization or enterprise policy", "Settings → Actions → General"),
            ),
            (
                "put_oserror",
                dict(default_perm="read", can_approve=False, put_exc=OSError("gh vanished")),
                ("gh vanished", "Settings → Actions → General"),
            ),
        ]
        for label, api_kwargs, expected_snippets in scenarios:
            with self.subTest(label=label):
                _, fake_run = self._mock_workflow_api(**api_kwargs)
                with (
                    mock.patch.object(helper.shutil, "which", return_value="/usr/bin/gh"),
                    mock.patch.object(helper, "_run", side_effect=fake_run),
                ):
                    rc, _, err = self.run_helper("enable-actions-pr", "--repo", "acme/widget")
                self.assertEqual(rc, 1)
                for snippet in expected_snippets:
                    self.assertIn(snippet, err)


class SyncLlmSecretTests(HelperTestBase):
    def _gh_runner(
        self,
        *,
        repo_names: list[str] | None = None,
        org_names: list[str] | None = None,
        org_error: tuple[int, str] | None = (1, "gh: Validation Failed (HTTP 422)"),
        list_proc: subprocess.CompletedProcess | None = None,
        set_proc: subprocess.CompletedProcess | None = None,
    ):
        calls: list[tuple[list[str], str | None]] = []
        orig_run = helper._run

        def fake_run(cmd, *, cwd=None, timeout=30, extra_env=None, stdin_input=None):
            if cmd[0] != "gh":
                return orig_run(
                    cmd,
                    cwd=cwd,
                    timeout=timeout,
                    extra_env=extra_env,
                    stdin_input=stdin_input,
                )
            calls.append((list(cmd), stdin_input))
            if cmd[:3] == ["gh", "secret", "list"]:
                if list_proc is not None:
                    return list_proc
                return subprocess.CompletedProcess(
                    cmd, 0, json.dumps([{"name": n} for n in (repo_names or [])]), ""
                )
            if cmd[:2] == ["gh", "api"] and any("organization-secrets" in part for part in cmd):
                if org_names is not None:
                    return subprocess.CompletedProcess(
                        cmd, 0, "\n".join(org_names) + ("\n" if org_names else ""), ""
                    )
                err_rc, err_msg = org_error or (1, "HTTP 404")
                return subprocess.CompletedProcess(cmd, err_rc, "", err_msg)
            if cmd[:3] == ["gh", "secret", "set"]:
                if set_proc is not None:
                    return set_proc
                return subprocess.CompletedProcess(cmd, 0, "", "")
            return subprocess.CompletedProcess(cmd, 0, "", "")

        return calls, fake_run

    def _write_ctx_config(self, repo: Path, provider_value: str) -> None:
        (repo / ".context").mkdir(parents=True, exist_ok=True)
        (repo / ".context" / "config.toml").write_text(
            f'[llm]\nprovider = "{provider_value}"\n', encoding="utf-8"
        )

    def test_auto_skips_when_llm_secret_already_configured(self):
        calls, fake_run = self._gh_runner(repo_names=["OPENAI_API_KEY"])
        with (
            mock.patch.object(helper.shutil, "which", return_value="/usr/bin/gh"),
            mock.patch.object(helper, "_run", side_effect=fake_run),
        ):
            rc, out, err = self.run_helper("sync-llm-secret", "--repo", "acme/widget")

        self.assertEqual(rc, 0, err)
        self.assertIn("OPENAI_API_KEY is already configured on acme/widget", out)
        self.assertIn("--provider <name> [--force] to add or replace a key", out)
        self.assertFalse(any(c[0][:3] == ["gh", "secret", "set"] for c in calls))

    def test_org_secret_skips_and_non_422_warns_without_failing(self):
        calls, fake_run = self._gh_runner(org_names=["ANTHROPIC_API_KEY"])
        with (
            mock.patch.object(helper.shutil, "which", return_value="/usr/bin/gh"),
            mock.patch.object(helper, "_run", side_effect=fake_run),
        ):
            rc, out, err = self.run_helper("sync-llm-secret", "--repo", "acme/widget")

        self.assertEqual(rc, 0, err)
        self.assertIn("ANTHROPIC_API_KEY is already configured on acme/widget", out)
        self.assertFalse(any(c[0][:3] == ["gh", "secret", "set"] for c in calls))

        calls_explicit, fake_explicit = self._gh_runner(org_names=["OPENAI_API_KEY"])
        with (
            mock.patch.object(helper.shutil, "which", return_value="/usr/bin/gh"),
            mock.patch.object(helper, "_run", side_effect=fake_explicit),
        ):
            rc_exp, out_exp, err_exp = self.run_helper(
                "sync-llm-secret", "--repo", "acme/widget", "--provider", "openai"
            )
        self.assertEqual(rc_exp, 0, err_exp)
        self.assertIn("via organization secrets", out_exp)
        self.assertFalse(any(c[0][:3] == ["gh", "secret", "set"] for c in calls_explicit))

        os.environ["OPENAI_API_KEY"] = "sk-openai-500-warn"
        _, fake_500 = self._gh_runner(org_error=(1, "HTTP 500 Internal Server Error"))
        with (
            mock.patch.object(helper.shutil, "which", return_value="/usr/bin/gh"),
            mock.patch.object(helper, "_run", side_effect=fake_500),
        ):
            rc_500, out_500, err_500 = self.run_helper(
                "sync-llm-secret", "--repo", "acme/widget", "--dry-run"
            )
        self.assertEqual(rc_500, 0)
        self.assertIn("warning: could not check organization Actions secrets", err_500)
        self.assertIn("would set Actions secret OPENAI_API_KEY", out_500)

    def test_auto_does_not_upload_google_api_key_and_respects_precedence(self):
        os.environ["GOOGLE_API_KEY"] = "AIzaSyGenericMapsKey999"
        calls, fake_run = self._gh_runner()
        with (
            mock.patch.object(helper.shutil, "which", return_value="/usr/bin/gh"),
            mock.patch.object(helper, "_run", side_effect=fake_run),
        ):
            rc_auto, out_auto, err_auto = self.run_helper(
                "sync-llm-secret", "--repo", "acme/widget"
            )

        self.assertEqual(rc_auto, 3)
        self.assertEqual(out_auto, "")
        self.assertIn("GOOGLE_API_KEY", err_auto)
        self.assertIn("--provider gemini", err_auto)
        self.assertIn("heuristic", err_auto)
        self.assertFalse(any(c[0][:3] == ["gh", "secret", "set"] for c in calls))

        os.environ["GEMINI_API_KEY"] = "AIzaSyGeminiCanonical111"
        os.environ["OPENAI_API_KEY"] = "sk-openai-precedence-111"
        os.environ["ANTHROPIC_API_KEY"] = "sk-ant-precedence-222"
        _, fake_prec = self._gh_runner()
        with (
            mock.patch.object(helper.shutil, "which", return_value="/usr/bin/gh"),
            mock.patch.object(helper, "_run", side_effect=fake_prec),
        ):
            rc_prec, out_prec, err_prec = self.run_helper(
                "sync-llm-secret", "--repo", "acme/widget", "--dry-run"
            )
        self.assertEqual(rc_prec, 0, err_prec)
        self.assertIn("from $ANTHROPIC_API_KEY", out_prec)

    def test_gemini_provider_prefers_gemini_over_google(self):
        os.environ["GOOGLE_API_KEY"] = "AIzaSyFallbackGoogle888"
        os.environ["GEMINI_API_KEY"] = "AIzaSyPreferredGemini777"
        _, fake_both = self._gh_runner()
        with (
            mock.patch.object(helper.shutil, "which", return_value="/usr/bin/gh"),
            mock.patch.object(helper, "_run", side_effect=fake_both),
        ):
            rc_both, out_both, err_both = self.run_helper(
                "sync-llm-secret", "--repo", "acme/widget", "--provider", "gemini", "--dry-run"
            )
        self.assertEqual(rc_both, 0, err_both)
        self.assertIn(
            "would set Actions secret GEMINI_API_KEY on acme/widget from $GEMINI_API_KEY",
            out_both,
        )

        os.environ.pop("GEMINI_API_KEY", None)
        google_secret = os.environ["GOOGLE_API_KEY"]
        calls_fb, fake_fb = self._gh_runner()
        with (
            mock.patch.object(helper.shutil, "which", return_value="/usr/bin/gh"),
            mock.patch.object(helper, "_run", side_effect=fake_fb),
        ):
            rc_fb, out_fb, err_fb = self.run_helper(
                "sync-llm-secret", "--repo", "acme/widget", "--provider", "gemini"
            )
        self.assertEqual(rc_fb, 0, err_fb)
        self.assertIn("configured Actions secret GEMINI_API_KEY on acme/widget", out_fb)
        self.assertNotIn(google_secret, out_fb)
        set_calls = [c for c in calls_fb if c[0][:3] == ["gh", "secret", "set"]]
        self.assertEqual(
            set_calls,
            [(
                ["gh", "secret", "set", "GEMINI_API_KEY", "--repo", "acme/widget", "--app", "actions"],
                google_secret,
            )],
        )

    def test_config_toml_provider_behavior(self):
        git(self.repo, "init", "-q", "-b", "main")
        (self.repo / "README.md").write_text("hi\n", encoding="utf-8")
        git(self.repo, "add", "README.md")
        git(self.repo, "commit", "-qm", "init")
        git(self.repo, "remote", "add", "origin", "https://github.com/acme/widget.git")

        os.environ["ANTHROPIC_API_KEY"] = "sk-ant-cfg-111"
        os.environ["OPENAI_API_KEY"] = "sk-oai-cfg-222"

        # 1. heuristic in config skips without touching gh
        self._write_ctx_config(self.repo, "heuristic")
        calls_heur, fake_heur = self._gh_runner()
        with (
            mock.patch.object(helper.shutil, "which", return_value="/usr/bin/gh"),
            mock.patch.object(helper, "_run", side_effect=fake_heur),
        ):
            rc_h, out_h, err_h = self.run_helper("sync-llm-secret", "--repo-root", str(self.repo))
        self.assertEqual(rc_h, 0, err_h)
        self.assertIn("heuristic", out_h)
        self.assertEqual(calls_heur, [])

        # Explicit CLI --provider overrides heuristic config
        with (
            mock.patch.object(helper.shutil, "which", return_value="/usr/bin/gh"),
            mock.patch.object(helper, "_run", side_effect=fake_heur),
        ):
            rc_ov, out_ov, err_ov = self.run_helper(
                "sync-llm-secret", "--repo-root", str(self.repo), "--provider", "openai", "--dry-run"
            )
        self.assertEqual(rc_ov, 0, err_ov)
        self.assertIn("OPENAI_API_KEY", out_ov)

        # 2. explicit provider in config honors gemini and does NOT auto-upload GOOGLE_API_KEY
        self._write_ctx_config(self.repo, "gemini")
        os.environ["GOOGLE_API_KEY"] = "AIzaSyAmbientGoogle333"
        with (
            mock.patch.object(helper.shutil, "which", return_value="/usr/bin/gh"),
            mock.patch.object(helper, "_run", side_effect=self._gh_runner()[1]),
        ):
            rc_g_err, _, err_g_err = self.run_helper(
                "sync-llm-secret", "--repo-root", str(self.repo)
            )
        self.assertEqual(rc_g_err, 3)
        self.assertIn("pass --provider gemini", err_g_err)

        os.environ["GEMINI_API_KEY"] = "AIzaSyConfigGemini444"
        with (
            mock.patch.object(helper.shutil, "which", return_value="/usr/bin/gh"),
            mock.patch.object(helper, "_run", side_effect=self._gh_runner()[1]),
        ):
            rc_g, out_g, err_g = self.run_helper(
                "sync-llm-secret", "--repo-root", str(self.repo), "--dry-run"
            )
        self.assertEqual(rc_g, 0, err_g)
        self.assertIn("from $GEMINI_API_KEY", out_g)

        # 3. Explicit --repo without --repo-root ignores cwd's .context/config.toml
        self._write_ctx_config(self.repo, "heuristic")
        orig_cwd = Path.cwd()
        os.chdir(self.repo)
        self.addCleanup(os.chdir, orig_cwd)
        with (
            mock.patch.object(helper.shutil, "which", return_value="/usr/bin/gh"),
            mock.patch.object(helper, "_run", side_effect=self._gh_runner()[1]),
        ):
            rc_cwd, out_cwd, err_cwd = self.run_helper(
                "sync-llm-secret", "--repo", "acme/widget", "--dry-run"
            )
        self.assertEqual(rc_cwd, 0, err_cwd)
        self.assertIn("ANTHROPIC_API_KEY", out_cwd)

    def test_explicit_provider_token_env_force_and_multi_secret_warning(self):
        os.environ["OPENAI_API_KEY"] = "sk-openai-explicit-444"
        calls, fake_run = self._gh_runner(repo_names=["ANTHROPIC_API_KEY"])
        with (
            mock.patch.object(helper.shutil, "which", return_value="/usr/bin/gh"),
            mock.patch.object(helper, "_run", side_effect=fake_run),
        ):
            rc_oai, out_oai, err_oai = self.run_helper(
                "sync-llm-secret", "--repo", "acme/widget", "--provider", "openai"
            )
        self.assertEqual(rc_oai, 0)
        self.assertIn("configured Actions secret OPENAI_API_KEY on acme/widget", out_oai)
        self.assertIn("will have multiple LLM secrets (ANTHROPIC_API_KEY, OPENAI_API_KEY)", err_oai)
        self.assertIn("prefers ANTHROPIC_API_KEY", err_oai)

        # auto --force adding higher-precedence secret alongside configured secret warns clearly
        os.environ["ANTHROPIC_API_KEY"] = "sk-ant-force-999"
        calls_af, fake_af = self._gh_runner(repo_names=["OPENAI_API_KEY"])
        with (
            mock.patch.object(helper.shutil, "which", return_value="/usr/bin/gh"),
            mock.patch.object(helper, "_run", side_effect=fake_af),
        ):
            rc_af, out_af, err_af = self.run_helper(
                "sync-llm-secret", "--repo", "acme/widget", "--force", "--dry-run"
            )
        self.assertEqual(rc_af, 0)
        self.assertIn("would set Actions secret ANTHROPIC_API_KEY", out_af)
        self.assertIn("will have multiple LLM secrets (ANTHROPIC_API_KEY, OPENAI_API_KEY)", err_af)
        self.assertIn("prefers ANTHROPIC_API_KEY", err_af)

        # Explicit --provider gemini with existing GEMINI_API_KEY skips unless --force (no env leak)
        with (
            mock.patch.dict(os.environ, {"CUSTOM_GEMINI_KEY": "AIzaSyCustomKey555"}),
            mock.patch.object(helper.shutil, "which", return_value="/usr/bin/gh"),
            mock.patch.object(helper, "_run", side_effect=self._gh_runner(repo_names=["GEMINI_API_KEY"])[1]),
        ):
            rc_skip, out_skip, err_skip = self.run_helper(
                "sync-llm-secret",
                "--repo",
                "acme/widget",
                "--provider",
                "gemini",
                "--token-env",
                "CUSTOM_GEMINI_KEY",
            )
            self.assertEqual(rc_skip, 0, err_skip)
            self.assertIn("GEMINI_API_KEY is already configured on acme/widget", out_skip)

            rc_force, out_force, err_force = self.run_helper(
                "sync-llm-secret",
                "--repo",
                "acme/widget",
                "--provider",
                "gemini",
                "--token-env",
                "CUSTOM_GEMINI_KEY",
                "--force",
                "--dry-run",
            )
            self.assertEqual(rc_force, 0, err_force)
            self.assertIn(
                "would overwrite Actions secret GEMINI_API_KEY on acme/widget from $CUSTOM_GEMINI_KEY",
                out_force,
            )

    def test_sync_llm_explicit_provider_missing_env(self):
        _, fake_run = self._gh_runner()
        with (
            mock.patch.object(helper.shutil, "which", return_value="/usr/bin/gh"),
            mock.patch.object(helper, "_run", side_effect=fake_run),
        ):
            rc, _, err = self.run_helper(
                "sync-llm-secret", "--repo", "acme/widget", "--provider", "openai"
            )
        self.assertEqual(rc, 3)
        self.assertIn("OPENAI_API_KEY", err)
        self.assertIn("https://platform.openai.com/api-keys", err)
        self.assertIn("heuristic", err)

    def test_validation_exit_codes_and_redacted_gh_errors(self):
        rc_auto, _, err_auto = self.run_helper(
            "sync-llm-secret", "--repo", "acme/widget", "--token-env", "MY_KEY"
        )
        self.assertEqual(rc_auto, 2)
        self.assertIn("--token-env requires an explicit --provider", err_auto)

        rc_bad, _, err_bad = self.run_helper(
            "sync-llm-secret", "--repo", "acme/widget", "--provider", "openai", "--token-env", "bad-key"
        )
        self.assertEqual(rc_bad, 2)
        self.assertIn("invalid --token-env", err_bad)

        rc_git_slug, _, err_git_slug = self.run_helper(
            "sync-llm-secret", "--repo", "acme/widget.git"
        )
        self.assertEqual(rc_git_slug, 2)
        self.assertIn("invalid --repo", err_git_slug)

        # No key available -> rc 3 with key-creation URLs and free tier callout
        with (
            mock.patch.object(helper.shutil, "which", return_value="/usr/bin/gh"),
            mock.patch.object(helper, "_run", side_effect=self._gh_runner()[1]),
        ):
            rc_none, _, err_none = self.run_helper("sync-llm-secret", "--repo", "acme/widget")
        self.assertEqual(rc_none, 3)
        self.assertIn("ANTHROPIC_API_KEY", err_none)
        self.assertIn("OPENAI_API_KEY", err_none)
        self.assertIn("GEMINI_API_KEY", err_none)
        self.assertIn("https://aistudio.google.com/apikey", err_none)
        self.assertIn("https://console.anthropic.com/settings/keys", err_none)
        self.assertIn("https://platform.openai.com/api-keys", err_none)
        self.assertIn("free tier", err_none)
        self.assertIn("heuristic", err_none)

        # Unsafe token chars -> rc 2, and does NOT emit multi-secret warning beforehand
        os.environ["OPENAI_API_KEY"] = "bad key with spaces"
        with (
            mock.patch.object(helper.shutil, "which", return_value="/usr/bin/gh"),
            mock.patch.object(
                helper, "_run", side_effect=self._gh_runner(repo_names=["ANTHROPIC_API_KEY"])[1]
            ),
        ):
            rc_ws, _, err_ws = self.run_helper(
                "sync-llm-secret", "--repo", "acme/widget", "--provider", "openai"
            )
        self.assertEqual(rc_ws, 2)
        self.assertIn("whitespace or control characters", err_ws)
        self.assertNotIn("multiple LLM secrets", err_ws)

        # gh failure -> rc 1 with redacted secret
        secret = "sk-ant-leak-test-secret-777"
        os.environ.pop("OPENAI_API_KEY", None)
        os.environ["ANTHROPIC_API_KEY"] = secret
        _, fake_fail = self._gh_runner(
            set_proc=subprocess.CompletedProcess([], 1, stdout="", stderr=f"failed: {secret}")
        )
        with (
            mock.patch.object(helper.shutil, "which", return_value="/usr/bin/gh"),
            mock.patch.object(helper, "_run", side_effect=fake_fail),
        ):
            rc_fail, _, err_fail = self.run_helper("sync-llm-secret", "--repo", "acme/widget")
        self.assertEqual(rc_fail, 1)
        self.assertNotIn(secret, err_fail)
        self.assertIn("***", err_fail)


class HookValidationAndCacheDiscoveryTests(HelperTestBase):
    def test_ensure_validate_check_hooks_idempotent_and_preserves_suffixes(self):
        sample = (
            "steps:\n"
            "  - run: ctx validate --check-anchors\n"
            "  - run: ctx validate --check-anchors # inline comment\n"
            "  - run: |\n"
            "      ctx validate --check-anchors && echo ok\n"
            "      ctx validate --check-anchors --check-hooks\n"
        )
        once = helper._ensure_validate_check_hooks(sample)
        expected = (
            "steps:\n"
            "  - run: ctx validate --check-anchors --check-hooks\n"
            "  - run: ctx validate --check-anchors --check-hooks # inline comment\n"
            "  - run: |\n"
            "      ctx validate --check-anchors --check-hooks && echo ok\n"
            "      ctx validate --check-anchors --check-hooks\n"
        )
        self.assertEqual(once, expected)
        self.assertEqual(helper._ensure_validate_check_hooks(once), expected)

    def test_find_existing_ctx_finds_current_venv(self):
        cache_root = self.tmp / "cache" / "agent-context"
        ctx_bin = cache_root / "current-venv" / "bin" / "ctx"
        ctx_bin.parent.mkdir(parents=True)
        ctx_bin.write_text("#!/bin/sh\necho 'agent-context 0.1.0'\n", encoding="utf-8")
        ctx_bin.chmod(0o755)

        fake_home = self.tmp / "isolated_home"
        fake_home.mkdir()
        with (
            mock.patch.dict(
                os.environ,
                {"PATH": "/nonexistent-bin", "XDG_CACHE_HOME": str(self.tmp / "cache")},
                clear=True,
            ),
            mock.patch.object(helper.Path, "home", return_value=fake_home),
            mock.patch.object(helper.sys, "executable", str(fake_home / "bin" / "python3")),
        ):
            found = helper._find_existing_ctx()
        self.assertEqual(found, ctx_bin.resolve())

    def test_find_existing_ctx_respects_cache_dir_boundary_symlink_and_precedence(self):
        # 1. Symlinked current-venv -> venvs/<hash> beats legacy venv/bin/ctx when using CTX_CACHE_DIR
        ctx_cache = self.tmp / "explicit_cache"
        target_ctx = ctx_cache / "venvs" / ("a" * 16) / "bin" / "ctx"
        target_ctx.parent.mkdir(parents=True)
        target_ctx.write_text("#!/bin/sh\necho 'agent-context 0.2.0'\n", encoding="utf-8")
        target_ctx.chmod(0o755)
        (ctx_cache / "current-venv").symlink_to("venvs/" + ("a" * 16))

        legacy_ctx = ctx_cache / "bin" / "ctx"
        legacy_ctx.parent.mkdir(parents=True)
        legacy_ctx.write_text("#!/bin/sh\necho 'agent-context 0.1.0'\n", encoding="utf-8")
        legacy_ctx.chmod(0o755)

        # Unrelated sibling current-venv in ctx_cache.parent must be ignored when CTX_CACHE_DIR / --cache-dir is used.
        parent_current = self.tmp / "current-venv" / "bin" / "ctx"
        parent_current.parent.mkdir(parents=True)
        parent_current.write_text("#!/bin/sh\necho 'agent-context 0.9.9'\n", encoding="utf-8")
        parent_current.chmod(0o755)

        fake_home = self.tmp / "isolated_home"
        fake_home.mkdir(exist_ok=True)
        with (
            mock.patch.dict(
                os.environ,
                {"PATH": "/nonexistent-bin", "CTX_CACHE_DIR": str(ctx_cache)},
                clear=True,
            ),
            mock.patch.object(helper.Path, "home", return_value=fake_home),
            mock.patch.object(helper.sys, "executable", str(fake_home / "bin" / "python3")),
        ):
            found = helper._find_existing_ctx()
        self.assertEqual(found, ctx_cache.resolve() / "current-venv" / "bin" / "ctx")

        # 2. Empty custom cache dir via CTX_CACHE_DIR or --cache-dir must ignore self.tmp/current-venv
        empty_cache = self.tmp / "empty_custom_cache"
        empty_cache.mkdir()
        with (
            mock.patch.dict(
                os.environ,
                {"PATH": "/nonexistent-bin", "CTX_CACHE_DIR": str(empty_cache)},
                clear=True,
            ),
            mock.patch.object(helper.Path, "home", return_value=fake_home),
            mock.patch.object(helper.sys, "executable", str(fake_home / "bin" / "python3")),
        ):
            self.assertIsNone(helper._find_existing_ctx())
            rc, out, err = self.run_helper("ensure-ctx", "--dry-run")
        self.assertEqual(rc, 0, err)
        self.assertIn("would install", out)
        self.assertNotIn("current-venv", out)

        with (
            mock.patch.dict(os.environ, {"PATH": "/nonexistent-bin"}, clear=True),
            mock.patch.object(helper.Path, "home", return_value=fake_home),
            mock.patch.object(helper.sys, "executable", str(fake_home / "bin" / "python3")),
        ):
            rc2, out2, err2 = self.run_helper(
                "ensure-ctx", "--cache-dir", str(empty_cache), "--dry-run"
            )
        self.assertEqual(rc2, 0, err2)
        self.assertIn("would install", out2)
        self.assertNotIn("current-venv", out2)

    def test_ensure_ctx_explicit_cache_at_default_xdg_path_ignores_parent_current_venv(self):
        fake_home = self.tmp / "xdg_home"
        xdg_cache = fake_home / "xdg_cache"
        parent_current = xdg_cache / "agent-context" / "current-venv" / "bin" / "ctx"
        parent_current.parent.mkdir(parents=True)
        parent_current.write_text("#!/bin/sh\necho 'agent-context 0.2.0'\n", encoding="utf-8")
        parent_current.chmod(0o755)
        default_xdg_venv = xdg_cache / "agent-context" / "venv"

        with (
            mock.patch.dict(
                os.environ,
                {"PATH": "/nonexistent-bin", "XDG_CACHE_HOME": str(xdg_cache)},
                clear=True,
            ),
            mock.patch.object(helper.Path, "home", return_value=fake_home),
            mock.patch.object(helper.sys, "executable", str(fake_home / "bin" / "python3")),
        ):
            # Implicit default cache path picks up sibling current-venv
            self.assertEqual(
                helper._find_existing_ctx(default_xdg_venv, explicit_cache=False),
                parent_current.resolve().parents[1].parent / "current-venv" / "bin" / "ctx",
            )
            # Explicit --cache-dir pointing at the exact default XDG venv path must ignore parent current-venv
            self.assertIsNone(helper._find_existing_ctx(default_xdg_venv, explicit_cache=True))
            rc, out, err = self.run_helper(
                "ensure-ctx", "--cache-dir", str(default_xdg_venv), "--dry-run"
            )
        self.assertEqual(rc, 0, err)
        self.assertIn("would install", out)
        self.assertNotIn("current-venv", out)


class UpdateModeTests(HelperTestBase):
    def test_ensure_ctx_upgrade_bypasses_existing_ctx_and_forces_reinstall(self):
        old_path = os.environ.get("PATH", "")
        self.addCleanup(lambda: os.environ.__setitem__("PATH", old_path))

        fake_py_dir = self.tmp / "isolated_py"
        fake_py_dir.mkdir()
        fake_py = fake_py_dir / "python3"
        fake_py.symlink_to(sys.executable)

        path_bin = self.tmp / "path_bin"
        path_ctx = make_fake_ctx(path_bin, "agent-context 0.1.0")
        local_bin = self.home / ".local/bin"
        make_fake_ctx(local_bin, "agent-context 0.1.0")

        cache_dir = self.tmp / "upgrade_venv"

        with (
            mock.patch.object(helper.sys, "executable", str(fake_py)),
            mock.patch.dict(os.environ, {"PATH": str(path_bin)}),
        ):
            rc_plain, out_plain, err_plain = self.run_helper("ensure-ctx", "--no-link")
            self.assertEqual(rc_plain, 0, err_plain)
            self.assertEqual(out_plain.strip(), str(path_ctx.resolve()))

            rc_dry, out_dry, err_dry = self.run_helper(
                "ensure-ctx", "--upgrade", "--cache-dir", str(cache_dir), "--dry-run", "--no-link"
            )
            self.assertEqual(rc_dry, 0, err_dry)
            self.assertIn("would upgrade", out_dry)
            self.assertFalse(cache_dir.exists())

            calls: list[tuple[list[str], dict[str, str] | None, set[str] | None]] = []

            def fake_run(cmd, *, cwd=None, timeout=60, extra_env=None, unset_env=None):
                calls.append((list(cmd), extra_env, unset_env))
                if cmd[1:3] == ["-m", "venv"]:
                    (cache_dir / "bin").mkdir(parents=True, exist_ok=True)
                    (cache_dir / "bin/python").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
                    (cache_dir / "bin/python").chmod(0o755)
                    (cache_dir / "bin/pip").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
                    (cache_dir / "bin/pip").chmod(0o755)
                    return subprocess.CompletedProcess(cmd, 0, "", "")
                if cmd[1:3] == ["-m", "pip"]:
                    return subprocess.CompletedProcess(cmd, 0, "pip 24.0", "")
                if cmd[0].endswith("/pip"):
                    make_fake_ctx(cache_dir / "bin", "agent-context 0.2.0")
                    return subprocess.CompletedProcess(cmd, 0, "", "")
                if cmd[0].endswith("/ctx") and cmd[1:] == ["--version"]:
                    return subprocess.CompletedProcess(cmd, 0, "agent-context 0.2.0\n", "")
                return subprocess.CompletedProcess(cmd, 0, "", "")

            with mock.patch.object(helper, "_run", side_effect=fake_run):
                rc_up, out_up, err_up = self.run_helper(
                    "ensure-ctx", "--upgrade", "--cache-dir", str(cache_dir), "--no-link"
                )
            self.assertEqual(rc_up, 0, err_up)
            self.assertEqual(out_up.strip(), str((cache_dir / "bin/ctx").resolve()))
            pip_calls = [c for c in calls if c[0] and c[0][0].endswith("/pip")]
            self.assertEqual(len(pip_calls), 1)
            self.assertEqual(
                pip_calls[0][0],
                [str(cache_dir / "bin/pip"), "install", "--quiet", "--upgrade", "--force-reinstall", helper.DEFAULT_INSTALL_SOURCE],
            )

            # Private AGENT_CONTEXT_TOKEN clone + local pip upgrade path with --upgrade
            calls.clear()
            with (
                mock.patch.dict(os.environ, {"AGENT_CONTEXT_TOKEN": "ghp_secret_upgrade_tok"}),
                mock.patch.object(helper, "_run", side_effect=fake_run),
            ):
                rc_priv, out_priv, err_priv = self.run_helper(
                    "ensure-ctx", "--upgrade", "--cache-dir", str(cache_dir), "--no-link"
                )
            self.assertEqual(rc_priv, 0, err_priv)
            self.assertEqual(out_priv.strip(), str((cache_dir / "bin/ctx").resolve()))
            pip_priv = [c for c in calls if c[0] and c[0][0].endswith("/pip")]
            self.assertEqual(len(pip_priv), 1)
            self.assertIn("--upgrade", pip_priv[0][0])
            self.assertIn("--force-reinstall", pip_priv[0][0])
            self.assertIn("AGENT_CONTEXT_TOKEN", pip_priv[0][2] or set())

    def _init_git_repo(self, target: Path) -> None:
        git(target, "init", "-q", "-b", "main")
        (target / "README.md").write_text("hello\n", encoding="utf-8")
        git(target, "add", "README.md")
        git(target, "commit", "-qm", "init")

    def test_inspect_reports_config_hooks_private_workflows_and_pins(self):
        sha1 = "1" * 40
        self._init_git_repo(self.repo)

        (self.repo / ".context").mkdir()
        (self.repo / ".context/config.toml").write_text(
            "[llm]\n"
            'provider = "auto"\n\n'
            "[sync]\n"
            "claude_md = true\n"
            "cursor_rules = false\n"
            "skill_bundle = true\n"
            'skill_path = ".agents/skills/agent-context/SKILL.md"\n',
            encoding="utf-8",
        )
        (self.repo / "AGENTS.md").write_text("# Agents\n", encoding="utf-8")
        (self.repo / "CLAUDE.md").symlink_to("AGENTS.md")

        wrapper_dir = self.repo / ".agents/skills/agent-context/scripts"
        wrapper_dir.mkdir(parents=True)
        (self.repo / ".agents/skills/agent-context/SKILL.md").write_text("# Skill\n", encoding="utf-8")
        pinned_src1 = f"git+https://github.com/techleek/agent-context.git@{sha1}"
        (wrapper_dir / "ctx").write_text(
            f'#!/usr/bin/env bash\nINSTALL_SOURCE="${{CTX_INSTALL_SOURCE:-{pinned_src1}}}"\nTOKEN_ENV="${{CTX_TOKEN_ENV-AGENT_CONTEXT_TOKEN}}"\n',
            encoding="utf-8",
        )

        wf_dir = self.repo / ".github/workflows"
        wf_dir.mkdir(parents=True)
        (wf_dir / "context-validate.yml").write_text(
            "name: Validate\n"
            "env:\n"
            f'  AGENT_CONTEXT_REF: "{sha1}"\n'
            "jobs:\n"
            "  validate:\n"
            "    steps:\n"
            "      - name: Checkout agent-context CLI\n"
            "        with:\n"
            '          repository: "techleek/agent-context"\n'
            '          token: "${{ secrets.AGENT_CONTEXT_TOKEN }}"\n'
            "      - name: Validate\n"
            "        run: ctx validate --check-anchors --check-hooks\n",
            encoding="utf-8",
        )
        (wf_dir / "context-curate.yml").write_text(
            "name: Curate\n"
            "env:\n"
            f'  AGENT_CONTEXT_REF: "{sha1}"\n'
            "jobs:\n"
            "  curate:\n"
            "    steps:\n"
            "      - name: Checkout agent-context CLI\n"
            "        with:\n"
            '          repository: "techleek/agent-context"\n'
            '          token: "${{ secrets.AGENT_CONTEXT_TOKEN }}"\n',
            encoding="utf-8",
        )

        (self.repo / ".claude").mkdir()
        (self.repo / ".claude/settings.json").write_text(
            json.dumps(
                {
                    "hooks": {
                        "PreToolUse": [
                            {"hooks": [{"type": "command", "command": ".context/hooks/ctx-hook.sh"}]}
                        ],
                        "Stop": [
                            {"hooks": [{"type": "command", "command": ".context/hooks/ctx-hook.sh"}]}
                        ],
                    }
                }
            ),
            encoding="utf-8",
        )
        (self.repo / ".agents").mkdir(exist_ok=True)
        (self.repo / ".agents/hooks.json").write_text(
            json.dumps(
                {
                    "agent-context": {
                        "SessionStart": [
                            {"type": "command", "command": ".context/hooks/ctx-hook.sh"}
                        ]
                    }
                }
            ),
            encoding="utf-8",
        )
        # Unrelated hook entry in .cursor/hooks.json must NOT mark cursor as installed
        (self.repo / ".cursor").mkdir()
        (self.repo / ".cursor/hooks.json").write_text(
            json.dumps({"version": 1, "hooks": {"sessionStart": [{"command": "echo hi"}]}}),
            encoding="utf-8",
        )
        hooks_git_dir = self.repo / ".git/hooks"
        hooks_git_dir.mkdir(parents=True, exist_ok=True)
        (hooks_git_dir / "pre-push").write_text(
            "#!/bin/sh\n# ctx-session-gate\nctx check-closed\n", encoding="utf-8"
        )

        rc, out, err = self.run_helper("inspect", "--repo-root", str(self.repo))
        self.assertEqual(rc, 0, err)
        data = json.loads(out)
        self.assertEqual(data["installed_harnesses"], ["claude", "skill"])
        self.assertEqual(data["installed_hook_harnesses"], ["claude", "antigravity"])
        self.assertTrue(data["hooks_include_stop"])
        self.assertTrue(data["has_git_pre_push"])
        self.assertTrue(data["has_workflows"])
        self.assertEqual(data["private_source_secret"], "AGENT_CONTEXT_TOKEN")
        self.assertTrue(data["workflows_check_hooks"])
        self.assertEqual(data["llm_provider"], "auto")
        self.assertEqual(data["current_pin"], sha1)
        self.assertFalse(data["pin_mismatch"])
        self.assertEqual(data["upgrade_source"], "")

    def test_inspect_pin_mismatch_for_different_and_partially_pinned_sources(self):
        sha1 = "1" * 40
        sha2 = "2" * 40
        wrapper_dir = self.repo / ".agents/skills/agent-context/scripts"
        wrapper_dir.mkdir(parents=True)
        wrapper_path = wrapper_dir / "ctx"
        wf_dir = self.repo / ".github/workflows"
        wf_dir.mkdir(parents=True)
        val_wf = wf_dir / "context-validate.yml"

        # 1. Two distinct pinned SHAs
        wrapper_path.write_text(
            f'INSTALL_SOURCE="${{CTX_INSTALL_SOURCE:-git+https://github.com/techleek/agent-context.git@{sha1}}}"\n',
            encoding="utf-8",
        )
        val_wf.write_text(
            f'env:\n  AGENT_CONTEXT_SOURCE: "git+https://github.com/techleek/agent-context.git@{sha2}"\n',
            encoding="utf-8",
        )
        rc, out, err = self.run_helper("inspect", "--repo-root", str(self.repo))
        self.assertEqual(rc, 0, err)
        self.assertTrue(json.loads(out)["pin_mismatch"])

        # 2. Pinned wrapper + unpinned workflow -> pin_mismatch True
        val_wf.write_text(
            'env:\n  AGENT_CONTEXT_SOURCE: "git+https://github.com/techleek/agent-context.git"\n',
            encoding="utf-8",
        )
        rc2, out2, err2 = self.run_helper("inspect", "--repo-root", str(self.repo))
        self.assertEqual(rc2, 0, err2)
        self.assertTrue(json.loads(out2)["pin_mismatch"])

        # 3. Unpinned wrapper + pinned workflow -> pin_mismatch True and current_pin falls back to workflow
        wrapper_path.write_text(
            'INSTALL_SOURCE="${CTX_INSTALL_SOURCE:-git+https://github.com/techleek/agent-context.git}"\n',
            encoding="utf-8",
        )
        val_wf.write_text(
            f'env:\n  AGENT_CONTEXT_SOURCE: "git+https://github.com/techleek/agent-context.git@{sha2}"\n',
            encoding="utf-8",
        )
        rc3, out3, err3 = self.run_helper("inspect", "--repo-root", str(self.repo))
        self.assertEqual(rc3, 0, err3)
        data3 = json.loads(out3)
        self.assertTrue(data3["pin_mismatch"])
        self.assertEqual(data3["current_pin"], sha2)

    def test_inspect_upgrade_source_for_custom_fork_tags_and_legacy_slug(self):
        sha1 = "1" * 40
        wrapper_dir = self.repo / ".agents/skills/agent-context/scripts"
        wrapper_dir.mkdir(parents=True)
        wrapper_path = wrapper_dir / "ctx"

        cases = [
            (
                f"git+https://github.com/myfork/agent-context.git@{sha1}#subdirectory=pkg",
                sha1,
                "git+https://github.com/myfork/agent-context.git#subdirectory=pkg",
            ),
            (
                "git+https://github.com/myfork/agent-context.git@v0.2.0",
                "",
                "git+https://github.com/myfork/agent-context.git@v0.2.0",
            ),
            (
                f"git+https://github.com/ericlee88/agent-context.git@{sha1}",
                sha1,
                "",
            ),
        ]
        for raw_source, expected_pin, expected_upgrade in cases:
            with self.subTest(raw_source=raw_source):
                wrapper_path.write_text(
                    f'INSTALL_SOURCE="${{CTX_INSTALL_SOURCE:-{raw_source}}}"\n', encoding="utf-8"
                )
                rc, out, err = self.run_helper("inspect", "--repo-root", str(self.repo))
                self.assertEqual(rc, 0, err)
                data = json.loads(out)
                self.assertEqual(data["current_pin"], expected_pin)
                self.assertEqual(data["upgrade_source"], expected_upgrade)

    def test_inspect_public_workflows_ignore_wrapper_token_env(self):
        sha1 = "1" * 40
        wrapper_dir = self.repo / ".agents/skills/agent-context/scripts"
        wrapper_dir.mkdir(parents=True)
        wf_dir = self.repo / ".github/workflows"
        wf_dir.mkdir(parents=True)

        (wf_dir / "context-validate.yml").write_text(
            f'env:\n  AGENT_CONTEXT_SOURCE: "git+https://github.com/techleek/agent-context.git@{sha1}"\n',
            encoding="utf-8",
        )
        (wf_dir / "context-curate.yml").write_text(
            f'env:\n  AGENT_CONTEXT_SOURCE: "git+https://github.com/techleek/agent-context.git@{sha1}"\n',
            encoding="utf-8",
        )
        (wrapper_dir / "ctx").write_text(
            f'INSTALL_SOURCE="${{CTX_INSTALL_SOURCE:-git+https://github.com/techleek/agent-context.git@{sha1}}}"\n'
            'TOKEN_ENV="${CTX_TOKEN_ENV-AGENT_CONTEXT_TOKEN}"\n',
            encoding="utf-8",
        )
        rc, out, err = self.run_helper("inspect", "--repo-root", str(self.repo))
        self.assertEqual(rc, 0, err)
        self.assertEqual(json.loads(out)["private_source_secret"], "")

    def test_inspect_redacts_credentials_including_at_in_password_and_tolerates_bad_files(self):
        sha1 = "1" * 40
        (self.repo / ".context").mkdir()
        (self.repo / ".context/config.toml").write_text("=broken toml[", encoding="utf-8")
        (self.repo / ".claude").mkdir()
        (self.repo / ".claude/settings.json").write_text("{bad json", encoding="utf-8")
        (self.repo / ".agents").mkdir()
        (self.repo / ".agents/hooks.json").write_text(
            json.dumps(
                {
                    "agent-context": {
                        "SessionStart": [
                            {"type": "command", "command": ".context/hooks/ctx-hook.sh"}
                        ]
                    }
                }
            ),
            encoding="utf-8",
        )

        wrapper_dir = self.repo / ".agents/skills/agent-context/scripts"
        wrapper_dir.mkdir(parents=True)
        cred_src = f"https://user:p@ssword!secret@example.com/agent-context.git@{sha1}"
        (wrapper_dir / "ctx").write_text(
            f'INSTALL_SOURCE="${{CTX_INSTALL_SOURCE:-{cred_src}}}"\n', encoding="utf-8"
        )

        outside_wf = self.tmp / "outside.yml"
        outside_wf.write_text("token: ${{ secrets.LEAKED_OUTSIDE }}\n", encoding="utf-8")
        wf_dir = self.repo / ".github/workflows"
        wf_dir.mkdir(parents=True)
        (wf_dir / "context-validate.yml").symlink_to(outside_wf)

        rc, out, err = self.run_helper("inspect", "--repo-root", str(self.repo))
        self.assertEqual(rc, 0, err)
        self.assertNotIn("p@ssword", out)
        self.assertNotIn("secret@", out)
        self.assertNotIn("LEAKED_OUTSIDE", out)
        data = json.loads(out)
        self.assertEqual(
            data["current_install_source"],
            f"https://***@example.com/agent-context.git@{sha1}",
        )
        self.assertEqual(data["private_source_secret"], "")
        self.assertEqual(data["installed_hook_harnesses"], ["antigravity"])

    def test_inspect_infers_harnesses_without_sync_section_and_uses_custom_skill_path(self):
        sha1 = "1" * 40
        (self.repo / ".context").mkdir()
        (self.repo / ".context/config.toml").write_text('[medium]\ntype = "local"\n', encoding="utf-8")
        (self.repo / "AGENTS.md").write_text("# Agents\n", encoding="utf-8")
        (self.repo / "CLAUDE.md").symlink_to("AGENTS.md")
        (self.repo / ".cursor/rules").mkdir(parents=True)
        (self.repo / ".agents/skills/agent-context").mkdir(parents=True)
        (self.repo / ".agents/skills/agent-context/SKILL.md").write_text("# Skill\n", encoding="utf-8")

        rc, out, err = self.run_helper("inspect", "--repo-root", str(self.repo))
        self.assertEqual(rc, 0, err)
        self.assertEqual(json.loads(out)["installed_harnesses"], ["claude", "cursor", "skill"])

        # Custom sync.skill_path resolves pin from custom location
        custom_scripts = self.repo / "custom/skill/scripts"
        custom_scripts.mkdir(parents=True)
        (custom_scripts / "ctx").write_text(
            f'INSTALL_SOURCE="${{CTX_INSTALL_SOURCE:-git+https://github.com/techleek/agent-context.git@{sha1}}}"\n',
            encoding="utf-8",
        )
        (self.repo / ".context/config.toml").write_text(
            "[sync]\n"
            "skill_bundle = true\n"
            'skill_path = "custom/skill/SKILL.md"\n',
            encoding="utf-8",
        )
        rc2, out2, err2 = self.run_helper("inspect", "--repo-root", str(self.repo))
        self.assertEqual(rc2, 0, err2)
        data2 = json.loads(out2)
        self.assertEqual(data2["installed_harnesses"], ["skill"])
        self.assertEqual(data2["current_pin"], sha1)

    def test_inspect_detects_cursor_codex_legacy_claude_hooks_and_worktree_pre_push(self):
        # 1. Cursor lower-case "stop" + Codex "Stop" + Legacy Claude command markers
        (self.repo / ".cursor").mkdir()
        (self.repo / ".cursor/hooks.json").write_text(
            json.dumps(
                {
                    "version": 1,
                    "hooks": {
                        "beforeShellExecution": [{"command": ".context/hooks/ctx-hook.sh"}],
                        "stop": [{"command": ".context/hooks/ctx-hook.sh"}],
                    },
                }
            ),
            encoding="utf-8",
        )
        rc_cur, out_cur, err_cur = self.run_helper("inspect", "--repo-root", str(self.repo))
        self.assertEqual(rc_cur, 0, err_cur)
        data_cur = json.loads(out_cur)
        self.assertEqual(data_cur["installed_hook_harnesses"], ["cursor"])
        self.assertTrue(data_cur["hooks_include_stop"])

        (self.repo / ".cursor/hooks.json").unlink()
        (self.repo / ".codex").mkdir()
        (self.repo / ".codex/hooks.json").write_text(
            json.dumps(
                {
                    "hooks": {
                        "SessionStart": [{"hooks": [{"command": ".context/hooks/ctx-hook.sh"}]}],
                        "Stop": [{"hooks": [{"command": ".context/hooks/ctx-hook.sh"}]}],
                    }
                }
            ),
            encoding="utf-8",
        )
        rc_codex, out_codex, err_codex = self.run_helper("inspect", "--repo-root", str(self.repo))
        self.assertEqual(rc_codex, 0, err_codex)
        data_codex = json.loads(out_codex)
        self.assertEqual(data_codex["installed_hook_harnesses"], ["codex"])
        self.assertTrue(data_codex["hooks_include_stop"])

        (self.repo / ".codex/hooks.json").unlink()
        (self.repo / ".claude").mkdir()
        (self.repo / ".claude/settings.json").write_text(
            json.dumps(
                {
                    "hooks": {
                        "SessionStart": [{"hooks": [{"command": ".context/hooks/session-start.sh"}]}],
                        "Stop": [{"hooks": [{"command": ".context/hooks/stop-gate.sh"}]}],
                    }
                }
            ),
            encoding="utf-8",
        )
        rc_leg, out_leg, err_leg = self.run_helper("inspect", "--repo-root", str(self.repo))
        self.assertEqual(rc_leg, 0, err_leg)
        data_leg = json.loads(out_leg)
        self.assertEqual(data_leg["installed_hook_harnesses"], ["claude"])
        self.assertTrue(data_leg["hooks_include_stop"])

        # 2. Git worktree pre-push detection where .git is a gitfile pointing to common hooks dir
        main_repo = self.tmp / "wt_main"
        main_repo.mkdir()
        self._init_git_repo(main_repo)
        wt_dir = self.tmp / "wt_work"
        git(main_repo, "worktree", "add", "-q", "-b", "wt-branch", str(wt_dir))
        self.assertTrue((wt_dir / ".git").is_file())

        wt_pre_push_rel = subprocess.check_output(
            ["git", "-C", str(wt_dir), "rev-parse", "--git-path", "hooks/pre-push"],
            text=True,
        ).strip()
        wt_pre_push = Path(wt_pre_push_rel)
        if not wt_pre_push.is_absolute():
            wt_pre_push = wt_dir / wt_pre_push
        wt_pre_push.parent.mkdir(parents=True, exist_ok=True)
        wt_pre_push.write_text("#!/bin/sh\n# ctx-session-gate\n", encoding="utf-8")

        rc_wt, out_wt, err_wt = self.run_helper("inspect", "--repo-root", str(wt_dir))
        self.assertEqual(rc_wt, 0, err_wt)
        self.assertTrue(json.loads(out_wt)["has_git_pre_push"])

    def test_skill_md_frontmatter_and_update_mode_documentation(self):
        skill_md = ROOT / "skills/install-agent-context/SKILL.md"
        text = skill_md.read_text(encoding="utf-8")
        lines = text.splitlines()
        self.assertEqual(lines[0].strip(), "---")
        end_idx = lines[1:].index("---") + 1
        fm: dict[str, str] = {}
        for line in lines[1:end_idx]:
            if ":" in line:
                k, v = line.split(":", 1)
                fm[k.strip()] = v.strip()
        self.assertEqual(fm.get("name"), "install-agent-context")
        desc = fm.get("description", "")
        self.assertTrue(desc)
        self.assertNotIn(desc[0], (">", "|"))
        self.assertLessEqual(len(desc), 1024)
        self.assertIn("update", desc.lower())

        self.assertIn("## Update mode", text)
        self.assertIn("--update", text)
        self.assertIn("ensure-ctx --upgrade", text)
        self.assertIn("--instructions", text)
        self.assertIn("--workflows", text)
        self.assertIn('HAS_WORKFLOWS="<has_workflows>"', text)
        self.assertIn("`has_git_pre_push` is `true`", text)


if __name__ == "__main__":
    unittest.main()
