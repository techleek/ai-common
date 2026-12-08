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
        }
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

        rc, out, err = self.run_helper("inspect", "--repo-root", str(self.repo))
        self.assertEqual(rc, 0, err)
        data = json.loads(out)
        self.assertEqual(data["repo_root"], str(self.repo.resolve()))
        self.assertTrue(data["is_git_repo"])
        self.assertEqual(data["github_repo"], "acme/widget")
        self.assertEqual(data["default_branch"], "main")
        self.assertTrue(data["dirty"])
        self.assertTrue(data["already_initialized"])
        self.assertTrue(data["existing_files"]["AGENTS.md"])
        self.assertTrue(data["existing_files"]["CLAUDE.md"])
        self.assertFalse(data["existing_files"][".gitignore"])
        self.assertTrue(data["claude_md_is_symlink"])
        self.assertEqual(data["agents_md_chars"], len("# Agents\nRules here.\n"))
        self.assertTrue(data["python_ok"])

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
        self.assertIn('pip install "git+https://github.com/techleek/agent-context.git"', curate)
        self.assertNotIn("ericlee88", curate)

        validate = (self.repo / ".github/workflows/context-validate.yml").read_text(encoding="utf-8")
        self.assertIn("permissions:\n  contents: read\n", validate)
        self.assertIn('pip install "git+https://github.com/techleek/agent-context.git"', validate)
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
        self.assertIn(
            f'pip install "{fork_src}"',
            (self.repo / ".github/workflows/context-curate.yml").read_text(encoding="utf-8"),
        )
        self.assertIn(
            f"CTX_INSTALL_SOURCE:-{fork_src}",
            (self.repo / ".agents/skills/agent-context/scripts/ctx").read_text(encoding="utf-8"),
        )

        # Bare post-init must NOT downgrade the pinned fork back to mutable default
        rc3, out3, err3 = self.run_helper("post-init", "--repo-root", str(self.repo))
        self.assertEqual(rc3, 0, err3)
        self.assertIn("no changes needed", out3)
        self.assertIn(
            f'pip install "{fork_src}"',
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
            self.assertIn("AGENT_CONTEXT_TOKEN: ${{ secrets.AGENT_CONTEXT_TOKEN }}", text)
            self.assertIn("GIT_CONFIG_COUNT=1", text)
            self.assertIn(
                'GIT_CONFIG_KEY_0="url.https://x-access-token:${AGENT_CONTEXT_TOKEN}@github.com/techleek/agent-context.git.insteadOf"',
                text,
            )
            self.assertIn(
                'GIT_CONFIG_VALUE_0="https://github.com/techleek/agent-context.git"',
                text,
            )
            self.assertIn(f'pip install "{pinned}"', text)
            # Must not expose secret to PR-controlled `pip install -e .`
            self.assertNotIn("pip install -e .", text)
            self.assertNotIn("ericlee88", text)

        # Subsequent step preserved in both workflows
        self.assertIn(
            "Run periodic context curation",
            (self.repo / ".github/workflows/context-curate.yml").read_text(encoding="utf-8"),
        )
        self.assertIn(
            "run: ctx validate --check-anchors",
            (self.repo / ".github/workflows/context-validate.yml").read_text(encoding="utf-8"),
        )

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
        self.assertEqual(rc3, 0)
        self.assertIn("did not match checkout `ref:`", err3)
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


if __name__ == "__main__":
    unittest.main()
