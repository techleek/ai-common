import contextlib
import importlib.util
import io
import json
import os
import py_compile
import re
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
HELPER_PATH = ROOT / "skills" / "gcp-agent-browser" / "scripts" / "vm_helper.py"
SKILL_DIR = ROOT / "skills" / "gcp-agent-browser"

spec = importlib.util.spec_from_file_location("vm_helper", HELPER_PATH)
vh = importlib.util.module_from_spec(spec)
spec.loader.exec_module(vh)

ai_spec = importlib.util.spec_from_file_location("ai_skills", ROOT / "scripts" / "ai_skills.py")
ai = importlib.util.module_from_spec(ai_spec)
ai_spec.loader.exec_module(ai)


class ValidationTests(unittest.TestCase):
    def test_valid_and_invalid_vm_names(self):
        self.assertEqual(vh.validate_vm_name("agent-browser-vm"), "agent-browser-vm")
        self.assertEqual(vh.validate_vm_name("a1"), "a1")
        for bad in ("", "Agent-VM", "1vm", "vm-", "vm;rm -rf /", "vm$(whoami)", "a" * 64):
            with self.assertRaises(vh.ValidationError, msg=f"expected failure for {bad!r}"):
                vh.validate_vm_name(bad)

    def test_valid_and_invalid_zones(self):
        self.assertEqual(vh.validate_zone("us-west1-b"), "us-west1-b")
        self.assertEqual(vh.zone_to_region("us-central1-a"), "us-central1")
        for bad in ("us-west1", "us-west1-b;id", "US-WEST1-B", "bad zone"):
            with self.assertRaises(vh.ValidationError, msg=f"expected failure for {bad!r}"):
                vh.validate_zone(bad)

    def test_valid_and_invalid_linux_users(self):
        self.assertEqual(vh.validate_linux_user("agentbrowser"), "agentbrowser")
        self.assertEqual(vh.validate_linux_user("chrome_user-1"), "chrome_user-1")
        for bad in ("root", "", "1user", "User", "user;id", "user name"):
            with self.assertRaises(vh.ValidationError, msg=f"expected failure for {bad!r}"):
                vh.validate_linux_user(bad)

    def test_valid_and_invalid_ports_and_windows(self):
        self.assertEqual(vh.validate_port(9222), 9222)
        self.assertEqual(vh.validate_window_size("1440x900"), (1440, 900))
        for bad_port in (22, 1023, 65536, "abc"):
            with self.assertRaises(vh.ValidationError):
                vh.validate_port(bad_port)
        for bad_win in ("800x", "1440x900;id", "100x100", "9999x9999"):
            with self.assertRaises(vh.ValidationError):
                vh.validate_window_size(bad_win)

    def test_distinct_ports_required_in_startup_script(self):
        with self.assertRaises(vh.ValidationError):
            vh.build_startup_script(cdp_port=6080, novnc_port=6080)


class CostAssessmentTests(unittest.TestCase):
    def test_always_free_eligible(self):
        res = vh.assess_cost("us-west1-b", "e2-micro", "pd-standard", 30, existing_e2_micro_count=0)
        self.assertTrue(res["in_free_tier_region"])
        self.assertTrue(res["is_free_tier_machine"])
        self.assertTrue(res["is_free_tier_disk"])
        self.assertTrue(res["free_slot_available"])
        self.assertTrue(res["compute_and_disk_always_free"])
        self.assertTrue(any("3.65" in w for w in res["warnings"]))

    def test_non_free_tier_conditions(self):
        wrong_region = vh.assess_cost("europe-west1-b")
        self.assertFalse(wrong_region["compute_and_disk_always_free"])
        self.assertTrue(any("Always Free regions" in w for w in wrong_region["warnings"]))

        balanced = vh.assess_cost("us-central1-a", disk_type="pd-balanced")
        self.assertFalse(balanced["is_free_tier_disk"])
        self.assertFalse(balanced["compute_and_disk_always_free"])

        e2_small = vh.assess_cost("us-east1-b", machine_type="e2-small")
        self.assertFalse(e2_small["is_free_tier_machine"])
        self.assertFalse(e2_small["compute_and_disk_always_free"])

        slot_used = vh.assess_cost("us-west1-b", existing_e2_micro_count=1, target_is_existing_e2_micro=False)
        self.assertFalse(slot_used["free_slot_available"])
        self.assertFalse(slot_used["compute_and_disk_always_free"])
        self.assertTrue(any("other e2-micro" in w for w in slot_used["warnings"]))

        same_vm = vh.assess_cost("us-west1-b", existing_e2_micro_count=1, target_is_existing_e2_micro=True)
        self.assertTrue(same_vm["free_slot_available"])
        self.assertTrue(same_vm["compute_and_disk_always_free"])


class StartupScriptTests(unittest.TestCase):
    def _extract_heredoc(self, script: str, target_path: str) -> str:
        pattern = rf"cat > {re.escape(target_path)} <<'EOF'\n(.*?)\nEOF\n"
        match = re.search(pattern, script, flags=re.DOTALL)
        self.assertIsNotNone(match, f"heredoc for {target_path} not found")
        return match.group(1)

    def test_startup_variants_pass_bash_n_and_invariants(self):
        variants = [
            {"gui": "novnc", "enable_cdp": False, "install_devtools_mcp": False, "install_claude_code": False},
            {"gui": "novnc", "enable_cdp": True, "install_devtools_mcp": True, "install_claude_code": True},
            {"gui": "crd", "enable_cdp": True, "install_devtools_mcp": False, "install_claude_code": True},
        ]
        for opts in variants:
            script = vh.build_startup_script(**opts)
            proc = subprocess.run(["bash", "-n"], input=script, text=True, capture_output=True)
            self.assertEqual(proc.returncode, 0, f"bash -n failed for {opts}: {proc.stderr}")

            # Swap + zram configured before reboot guard, and reboot guard before apt/config
            self.assertLess(script.index("mkswap /swapfile"), script.index("google-chrome-stable"))
            # Best-effort zram guard
            self.assertIn("if modprobe zram 2>/dev/null; then", script)
            guard = "if [ -f /var/lib/agent-browser/bootstrap-complete ]; then"
            self.assertIn(guard, script)
            self.assertLess(script.index("sysctl --system"), script.index(guard))
            self.assertLess(script.index(guard), script.index("apt_get update"))
            self.assertLess(script.index(guard), script.index("/etc/agent-browser/config.env"))
            # PATH includes sbin dirs for Debian non-login shells
            self.assertIn("export PATH=\"/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin:$PATH\"", script)
            # Official Google Chrome repo (not chromium) and minimal apt installs
            self.assertIn("https://dl.google.com/linux/chrome/deb/", script)
            self.assertIn("apt_get install -y --no-install-recommends google-chrome-stable", script)
            self.assertIn("--no-install-recommends", script)
            self.assertIn("iproute2 procps", script)
            if opts["gui"] == "novnc":
                self.assertIn("tigervnc-standalone-server tigervnc-tools xfonts-base", script)
            # Security invariants
            self.assertNotIn("--remote-allow-origins=*", script)
            self.assertNotIn("--no-sandbox", script)
            self.assertNotIn("--enable-automation", script)
            self.assertIn("--password-store=basic", script)
            self.assertIn('"--user-data-dir=${USER_DATA_DIR}"', script)
            self.assertIn("127.0.0.1", script)
            self.assertIn("-SecurityTypes VncAuth", script)

            # Chrome managed policy JSON
            policy_raw = self._extract_heredoc(script, "/etc/opt/chrome/policies/managed/agent-browser.json")
            policy = json.loads(policy_raw)
            ext = policy["ExtensionSettings"][vh.CLAUDE_EXTENSION_ID]
            self.assertEqual(ext["installation_mode"], "normal_installed")
            self.assertEqual(ext["update_url"], vh.CHROME_UPDATE_URL)
            self.assertEqual(ext["toolbar_pin"], "force_pinned")
            self.assertTrue(policy["PasswordManagerEnabled"])
            self.assertFalse(policy["SyncDisabled"])
            for synced_type in ("extensions", "apps", "themes", "tabs", "readingList", "savedTabGroups"):
                self.assertIn(synced_type, policy["SyncTypesListDisabled"])
            self.assertNotIn("passwords", policy["SyncTypesListDisabled"])
            self.assertTrue(policy["HighEfficiencyModeEnabled"])

            # Inner Python CLI compiles cleanly and enforces atomic switch-gui / noVNC deps
            ctl_src = self._extract_heredoc(script, "/usr/local/bin/agent-chrome-ctl")
            with tempfile.NamedTemporaryFile("w", suffix=".py", delete=True, encoding="utf-8") as tf:
                tf.write(ctl_src + "\n")
                tf.flush()
                py_compile.compile(tf.name, doraise=True)

            novnc_pkgs_section = ctl_src.split("NOVNC_PACKAGES =", 1)[1].split(")", 1)[0]
            for pkg in ("tigervnc-tools", "xfonts-base", "x11-xserver-utils", "xauth"):
                self.assertIn(pkg, novnc_pkgs_section)
            ensure_section = ctl_src.split("def ensure_novnc_packages(", 1)[1].split("\ndef ", 1)[0]
            self.assertIn("*NOVNC_PACKAGES", ensure_section)

            switch_section = ctl_src.split('if cmd == "switch-gui":', 1)[1]
            novnc_branch, crd_branch = switch_section.split("else:", 1)
            self.assertNotIn("write_config(cfg)", switch_section.split('if target == "novnc":', 1)[0])
            self.assertLess(novnc_branch.index("ensure_novnc_packages(chrome_user)"), novnc_branch.index("write_config(cfg)"))
            self.assertLess(crd_branch.index("chrome-remote-desktop_current_amd64.deb"), crd_branch.index("write_config(cfg)"))
            self.assertIn("finally:", crd_branch)
            self.assertIn("unlink(missing_ok=True)", crd_branch)
            self.assertIn('"getent", "group", "chrome-remote-desktop"', crd_branch)
            self.assertLess(crd_branch.index('"getent", "group", "chrome-remote-desktop"'), crd_branch.index("usermod"))

            if opts["gui"] == "crd":
                self.assertIn("chrome-remote-desktop_current_amd64.deb", script)
                self.assertIn("if getent group chrome-remote-desktop >/dev/null 2>&1; then", script)
                self.assertIn("/etc/chrome-remote-desktop-session", script)
            if opts["install_devtools_mcp"]:
                self.assertIn("npm install -g chrome-devtools-mcp", script)
            if opts["install_claude_code"]:
                self.assertIn("https://claude.ai/install.sh", script)


class GcloudIntegrationTests(unittest.TestCase):
    def _run_main(self, argv: list[str]) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = vh.main(argv)
        return rc, out.getvalue(), err.getvalue()

    def test_gcloud_env_isolates_sa_key_cleans_up_and_never_leaks_secret(self):
        canary = "PRIVATE_KEY_CANARY_DO_NOT_LEAK_12345"
        sa_json = json.dumps(
            {
                "type": "service_account",
                "project_id": "demo-proj-123",
                "client_email": "bot@demo-proj-123.iam.gserviceaccount.com",
                "private_key": canary,
            }
        )
        observed_dirs: list[Path] = []

        def fake_run(cmd, env=None, capture_output=True, text=True, check=False):
            if cmd[:3] == ["gcloud", "auth", "list"]:
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
            if cmd[:3] == ["gcloud", "auth", "activate-service-account"]:
                cfg_dir = Path(env["CLOUDSDK_CONFIG"])
                observed_dirs.append(cfg_dir)
                self.assertEqual(stat.S_IMODE(cfg_dir.stat().st_mode), 0o700)
                key_path = Path(cmd[cmd.index("--key-file") + 1])
                self.assertEqual(stat.S_IMODE(key_path.stat().st_mode), 0o600)
                return subprocess.CompletedProcess(cmd, 0, stdout="ok", stderr="")
            if cmd[:3] == ["gcloud", "services", "list"]:
                return subprocess.CompletedProcess(cmd, 0, stdout="compute.googleapis.com\n", stderr="")
            if cmd[:3] == ["gcloud", "compute", "instances"]:
                return subprocess.CompletedProcess(cmd, 0, stdout="[]", stderr="")
            if cmd[:3] == ["gcloud", "compute", "firewall-rules"]:
                return subprocess.CompletedProcess(cmd, 0, stdout="[]", stderr="")
            raise AssertionError(f"Unexpected cmd: {cmd}")

        with mock.patch.dict(os.environ, {"GCP_SA_KEY_JSON": sa_json}, clear=False):
            with mock.patch.object(vh.shutil, "which", return_value="/usr/bin/gcloud"):
                with mock.patch.object(vh.subprocess, "run", side_effect=fake_run):
                    rc, out, err = self._run_main(["inspect", "--zone", "us-west1-b"])
                    self.assertEqual(rc, 0, err)
                    self.assertNotIn(canary, out)
                    self.assertNotIn(canary, err)
                    data = json.loads(out)
                    self.assertEqual(data["auth_mode"], "sa-env")
                    self.assertEqual(data["project_id"], "demo-proj-123")
                    self.assertEqual(data["account"], "bot@demo-proj-123.iam.gserviceaccount.com")
                    self.assertTrue(observed_dirs)
                    for d in observed_dirs:
                        self.assertFalse(d.exists(), "temp CLOUDSDK_CONFIG dir was not cleaned up")

                    # Also verify cleanup on exception inside context manager
                    observed_dirs.clear()
                    with self.assertRaises(RuntimeError):
                        with vh.gcloud_env("GCP_SA_KEY_JSON"):
                            raise RuntimeError("boom")
                    self.assertTrue(observed_dirs)
                    for d in observed_dirs:
                        self.assertFalse(d.exists())

    def test_ensure_network_creates_iap_allow_and_public_deny(self):
        recorded: list[list[str]] = []

        def fake_run(cmd, env=None, capture_output=True, text=True, check=False):
            recorded.append(cmd)
            if cmd[:3] == ["gcloud", "auth", "list"]:
                return subprocess.CompletedProcess(cmd, 0, stdout="user@example.com\n", stderr="")
            if cmd[:3] == ["gcloud", "config", "get-value"]:
                return subprocess.CompletedProcess(cmd, 0, stdout="my-proj-123\n", stderr="")
            if cmd[:3] == ["gcloud", "services", "list"]:
                return subprocess.CompletedProcess(cmd, 0, stdout="compute.googleapis.com\n", stderr="")
            if cmd[:3] == ["gcloud", "compute", "firewall-rules"] and "list" in cmd:
                return subprocess.CompletedProcess(cmd, 0, stdout="[]", stderr="")
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        with mock.patch.object(vh.shutil, "which", return_value="/usr/bin/gcloud"):
            with mock.patch.object(vh.subprocess, "run", side_effect=fake_run):
                rc, out, err = self._run_main(["ensure-network", "--project", "my-proj-123"])
                self.assertEqual(rc, 0, err)
                data = json.loads(out)
                actions = {a["action"]: a for a in data["actions"]}
                self.assertIn("enable_apis", actions)
                self.assertEqual(actions["enable_apis"]["services"], ["iap.googleapis.com"])

                fw_cmds = [c for c in recorded if c[:4] == ["gcloud", "compute", "firewall-rules", "create"]]
                self.assertEqual(len(fw_cmds), 2)
                iap_cmd = " ".join(fw_cmds[0])
                deny_cmd = " ".join(fw_cmds[1])
                self.assertIn(vh.IAP_ALLOW_RULE, iap_cmd)
                self.assertIn("--source-ranges=35.235.240.0/20", iap_cmd)
                self.assertIn("--target-tags=agent-browser-vm", iap_cmd)
                self.assertIn(vh.PUBLIC_DENY_RULE, deny_cmd)
                self.assertIn("--action=DENY", deny_cmd)
                self.assertIn("--rules=tcp:22,tcp:3389", deny_cmd)
                self.assertIn("--source-ranges=0.0.0.0/0", deny_cmd)

    def test_create_dry_run_flags_and_connect_info(self):
        def fake_run(cmd, env=None, capture_output=True, text=True, check=False):
            if cmd[:3] == ["gcloud", "auth", "list"]:
                return subprocess.CompletedProcess(cmd, 0, stdout="user@example.com\n", stderr="")
            if cmd[:3] == ["gcloud", "config", "get-value"]:
                return subprocess.CompletedProcess(cmd, 0, stdout="my-proj-123\n", stderr="")
            raise AssertionError(f"Unexpected cmd: {cmd}")

        with mock.patch.object(vh.shutil, "which", return_value="/usr/bin/gcloud"):
            with mock.patch.object(vh.subprocess, "run", side_effect=fake_run):
                rc, out, err = self._run_main(
                    ["create", "--project", "my-proj-123", "--zone", "us-west1-b", "--enable-cdp", "--dry-run"]
                )
                self.assertEqual(rc, 0, err)
                data = json.loads(out)
                cmd = data["command"]
                self.assertIn("--no-service-account", cmd)
                self.assertIn("--no-scopes", cmd)
                self.assertIn("--boot-disk-type=pd-standard", cmd)
                self.assertIn("--boot-disk-size=30GB", cmd)
                self.assertIn("--image-family=debian-13", cmd)
                self.assertIn("--image-project=debian-cloud", cmd)
                self.assertIn("--tags=agent-browser-vm", cmd)

                rc2, out2, err2 = self._run_main(
                    ["connect-info", "--project", "my-proj-123", "--zone", "us-west1-b", "--enable-cdp"]
                )
                self.assertEqual(rc2, 0, err2)
                conn = json.loads(out2)
                self.assertIn("--tunnel-through-iap", conn["novnc_tunnel_cmd"])
                self.assertIn("6080:127.0.0.1:6080", conn["combined_tunnel_cmd"])
                self.assertIn("9222:127.0.0.1:9222", conn["combined_tunnel_cmd"])
                self.assertIn("--browser-url=http://127.0.0.1:9222", " ".join(conn["chrome_devtools_mcp_config"]["mcpServers"]["chrome-devtools"]["args"]))
                self.assertEqual(conn["claude_extension_id"], vh.CLAUDE_EXTENSION_ID)

    def test_create_reports_existing_free_tier_slot_and_wait_ready_default_timeout(self):
        self.assertEqual(vh.build_parser().parse_args(["wait-ready"]).timeout, 1500)

        def fake_run(cmd, env=None, capture_output=True, text=True, check=False):
            if cmd[:3] == ["gcloud", "auth", "list"]:
                return subprocess.CompletedProcess(cmd, 0, stdout="user@example.com\n", stderr="")
            if cmd[:3] == ["gcloud", "config", "get-value"]:
                return subprocess.CompletedProcess(cmd, 0, stdout="my-proj-123\n", stderr="")
            if cmd[:4] == ["gcloud", "compute", "instances", "list"]:
                return subprocess.CompletedProcess(
                    cmd,
                    0,
                    stdout=json.dumps([
                        {
                            "name": "other-vm",
                            "zone": "projects/my-proj-123/zones/us-east1-b",
                            "machineType": "projects/my-proj-123/zones/us-east1-b/machineTypes/e2-micro",
                        }
                    ]),
                    stderr="",
                )
            if cmd[:4] == ["gcloud", "compute", "instances", "create"]:
                return subprocess.CompletedProcess(
                    cmd,
                    0,
                    stdout=json.dumps([{"name": "agent-browser-vm", "status": "RUNNING"}]),
                    stderr="",
                )
            raise AssertionError(f"Unexpected cmd: {cmd}")

        with mock.patch.object(vh.shutil, "which", return_value="/usr/bin/gcloud"):
            with mock.patch.object(vh.subprocess, "run", side_effect=fake_run):
                rc, out, err = self._run_main(
                    ["create", "--project", "my-proj-123", "--zone", "us-west1-b"]
                )
                self.assertEqual(rc, 0, err)
                data = json.loads(out)
                self.assertTrue(data["created"])
                self.assertEqual(data["cost_assessment"]["other_e2_micro_count"], 1)
                self.assertFalse(data["cost_assessment"]["free_slot_available"])
                self.assertFalse(data["cost_assessment"]["compute_and_disk_always_free"])

    def test_destroy_cleanup_firewalls_respects_other_tagged_instances(self):
        deleted_rules: list[str] = []

        def build_fake_run(remaining_instances: list[dict]):
            def fake_run(cmd, env=None, capture_output=True, text=True, check=False):
                if cmd[:3] == ["gcloud", "auth", "list"]:
                    return subprocess.CompletedProcess(cmd, 0, stdout="user@example.com\n", stderr="")
                if cmd[:3] == ["gcloud", "config", "get-value"]:
                    return subprocess.CompletedProcess(cmd, 0, stdout="my-proj-123\n", stderr="")
                if cmd[:4] == ["gcloud", "compute", "instances", "describe"]:
                    return subprocess.CompletedProcess(cmd, 0, stdout='{"name": "agent-browser-vm"}', stderr="")
                if cmd[:4] == ["gcloud", "compute", "instances", "delete"]:
                    return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
                if cmd[:4] == ["gcloud", "compute", "instances", "list"]:
                    return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(remaining_instances), stderr="")
                if cmd[:4] == ["gcloud", "compute", "firewall-rules", "list"]:
                    return subprocess.CompletedProcess(
                        cmd,
                        0,
                        stdout=json.dumps([{"name": vh.IAP_ALLOW_RULE}, {"name": vh.PUBLIC_DENY_RULE}]),
                        stderr="",
                    )
                if cmd[:4] == ["gcloud", "compute", "firewall-rules", "delete"]:
                    deleted_rules.append(cmd[4])
                    return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
                raise AssertionError(f"Unexpected cmd: {cmd}")
            return fake_run

        with mock.patch.object(vh.shutil, "which", return_value="/usr/bin/gcloud"):
            with mock.patch.object(
                vh.subprocess,
                "run",
                side_effect=build_fake_run([{"name": "other-vm", "tags": {"items": ["agent-browser-vm"]}}]),
            ):
                rc, out, err = self._run_main(["destroy", "--project", "my-proj-123", "--cleanup-firewalls"])
                self.assertEqual(rc, 0, err)
                data = json.loads(out)
                self.assertTrue(data["deleted_vm"])
                self.assertEqual(data["deleted_firewalls"], [])
                self.assertIn("1 instance(s)", data["skipped_firewalls_reason"])

            deleted_rules.clear()
            with mock.patch.object(vh.shutil, "which", return_value="/usr/bin/gcloud"):
                with mock.patch.object(vh.subprocess, "run", side_effect=build_fake_run([])):
                    rc, out, err = self._run_main(["destroy", "--project", "my-proj-123", "--cleanup-firewalls"])
                    self.assertEqual(rc, 0, err)
                    data = json.loads(out)
                    self.assertEqual(data["deleted_firewalls"], [vh.IAP_ALLOW_RULE, vh.PUBLIC_DENY_RULE])
                    self.assertEqual(deleted_rules, [vh.IAP_ALLOW_RULE, vh.PUBLIC_DENY_RULE])


class SkillPackagingTests(unittest.TestCase):
    def test_skill_frontmatter_and_no_symlinks_and_ai_skills_validate(self):
        skill_md = SKILL_DIR / "SKILL.md"
        self.assertTrue(skill_md.is_file())
        text = skill_md.read_text(encoding="utf-8")
        fm = ai.parse_frontmatter(text)
        self.assertEqual(fm.get("name"), "gcp-agent-browser")
        desc = fm.get("description", "")
        self.assertTrue(desc)
        self.assertNotIn(desc, (">", "|"))
        self.assertLessEqual(len(desc), 1024)

        for path in [SKILL_DIR, *SKILL_DIR.rglob("*")]:
            self.assertFalse(path.is_symlink(), f"Symlink not allowed inside skill: {path}")

        with mock.patch.dict(os.environ, {"AI_COMMON_HOME": str(ROOT)}):
            out = io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
                rc = ai.main(["validate"])
            self.assertEqual(rc, 0, out.getvalue())


if __name__ == "__main__":
    unittest.main()
