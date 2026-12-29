import hashlib
import json
import os
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
HOOK = ROOT / ".context/hooks/ctx-hook.sh"
WRAPPER = ROOT / ".agents/skills/agent-context/scripts/ctx"


def _default_install_source() -> str:
    for line in WRAPPER.read_text(encoding="utf-8").splitlines():
        if line.startswith('INSTALL_SOURCE="${CTX_INSTALL_SOURCE:-') and line.endswith('}"'):
            return line[len('INSTALL_SOURCE="${CTX_INSTALL_SOURCE:-') : -2]
    raise AssertionError("Could not parse INSTALL_SOURCE from scripts/ctx")


def _source_hash(src: str) -> str:
    return hashlib.sha256(src.encode("utf-8")).hexdigest()[:12]


def _make_fake_ctx(venv_dir: Path, label: str) -> None:
    bin_dir = venv_dir / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    ctx = bin_dir / "ctx"
    ctx.write_text(
        "#!/usr/bin/env python3\n"
        "import json, sys\n"
        "args = sys.argv[1:]\n"
        "if args == ['hook', '--help']:\n"
        "    print('usage: ctx hook')\n"
        "    raise SystemExit(0)\n"
        f"print(json.dumps({{'label': {label!r}, 'argv': args}}))\n",
        encoding="utf-8",
    )
    ctx.chmod(ctx.stat().st_mode | stat.S_IXUSR)


EXPECTED_ARGV = ["--repo-root", str(ROOT), "hook", "--harness", "claude", "--event", "session_start"]


class CtxHookCacheDiscoveryTest(unittest.TestCase):
    def _env(self, cache_dir: Path, extra: dict[str, str] | None = None) -> dict[str, str]:
        # Strip any directory containing a real `ctx` binary from PATH.
        safe_path = []
        for entry in os.environ.get("PATH", "").split(os.pathsep):
            if entry and not (Path(entry) / "ctx").exists():
                safe_path.append(entry)
        env = {
            "PATH": os.pathsep.join(safe_path),
            "HOME": str(cache_dir / "empty-home"),
            "CTX_CACHE_DIR": str(cache_dir),
        }
        if extra:
            env.update(extra)
        return env

    def _run_hook(self, cache_dir: Path, *args: str, extra: dict[str, str] | None = None) -> str:
        proc = subprocess.run(
            ["bash", str(HOOK), *args],
            env=self._env(cache_dir, extra),
            input="{}",
            text=True,
            capture_output=True,
            check=True,
        )
        return proc.stdout.strip()

    def test_discovers_hashed_venv_symlink(self) -> None:
        h = _source_hash(_default_install_source())
        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp) / "cache"
            target = cache / "venvs" / f"{h}.v.abc123"
            _make_fake_ctx(target, "hashed")
            (cache / "venvs" / h).symlink_to(f"{h}.v.abc123")

            out = self._run_hook(cache, "--harness", "claude", "--event", "session_start")
            self.assertEqual(json.loads(out), {"label": "hashed", "argv": EXPECTED_ARGV})

    def test_rejects_outside_hashed_symlink_and_falls_back_to_current_venv(self) -> None:
        h = _source_hash(_default_install_source())
        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp) / "cache"
            evil = Path(tmp) / "outside-venv"
            _make_fake_ctx(evil, "outside")
            (cache / "venvs").mkdir(parents=True, exist_ok=True)
            (cache / "venvs" / h).symlink_to(evil)

            good = cache / "venvs" / "other.v.xyz"
            _make_fake_ctx(good, "current")
            (cache / "current-venv").symlink_to(good)

            out = self._run_hook(cache, "--harness", "claude", "--event", "session_start")
            self.assertEqual(json.loads(out), {"label": "current", "argv": EXPECTED_ARGV})

    def test_falls_back_to_current_venv_only(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp) / "cache"
            good = cache / "venvs" / "abcdef123456.v.1"
            _make_fake_ctx(good, "current-only")
            (cache / "current-venv").symlink_to(good)

            out = self._run_hook(cache, "--harness", "claude", "--event", "session_start")
            self.assertEqual(json.loads(out), {"label": "current-only", "argv": EXPECTED_ARGV})

    def test_preserves_legacy_venv_and_direct_cache_dir_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            xdg = Path(tmp) / "xdg"
            _make_fake_ctx(xdg / "agent-context" / "venv", "legacy-sub")
            env_legacy = self._env(Path(tmp) / "unused", {"XDG_CACHE_HOME": str(xdg)})
            env_legacy.pop("CTX_CACHE_DIR", None)
            proc = subprocess.run(
                ["bash", str(HOOK), "--harness", "claude", "--event", "session_start"],
                env=env_legacy,
                input="{}",
                text=True,
                capture_output=True,
                check=True,
            )
            self.assertEqual(json.loads(proc.stdout.strip()), {"label": "legacy-sub", "argv": EXPECTED_ARGV})

            direct = Path(tmp) / "direct-venv"
            _make_fake_ctx(direct, "legacy-direct")
            out2 = self._run_hook(direct, "--harness", "claude", "--event", "session_start")
            self.assertEqual(json.loads(out2), {"label": "legacy-direct", "argv": EXPECTED_ARGV})

    def test_fails_open_when_no_cache_exists(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            missing = Path(tmp) / "missing"
            out_start = self._run_hook(missing, "--harness", "claude", "--event", "session_start")
            payload = json.loads(out_start)
            self.assertIn("systemMessage", payload)
            self.assertEqual(payload["hookSpecificOutput"]["hookEventName"], "SessionStart")

            out_pre = self._run_hook(missing, "--harness", "claude", "--event", "pre_tool")
            self.assertEqual(out_pre, "{}")


if __name__ == "__main__":
    unittest.main()
