#!/usr/bin/env python3
"""Deterministic helper for the `gcp-agent-browser` skill.

Provisions and manages a hardened, always-on GCP micro VM (default `e2-micro`,
Debian 13) running official Google Chrome with persistent profile &
Google Password Manager sync, the Claude in Chrome extension pre-configured,
and either noVNC over IAP SSH tunnel or Chrome Remote Desktop, plus optional
`chrome-devtools-mcp` and Claude Code CLI (`remote-control`).

Subcommands:
    inspect         Inspect gcloud auth, APIs, existing VMs, firewalls, and free-tier cost.
    render-startup  Render the idempotent Debian 13 VM bootstrap script.
    ensure-network  Enable Compute/IAP APIs and create IAP-only + public-deny firewall rules.
    create          Provision the VM with `--no-service-account --no-scopes` and startup script.
    wait-ready      Wait over SSH until VM bootstrap completes and Chrome status responds.
    status          Inspect VM instance state and in-guest Chrome/VNC/CDP/extension health.
    cdp             Toggle `--remote-debugging-port` (`on`, `off`, `status`) on the VM.
    connect-info    Print exact SSH tunnel, noVNC/CRD, and chrome-devtools-mcp connection details.
    start           Start a stopped VM.
    stop            Stop a running VM (keeps signed-in profile on disk; halts compute billing).
    destroy         Delete the VM (and optionally clean up firewall rules if unused).

Python 3.11+ stdlib only. Never prints or persists service account secret material.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Iterator, NamedTuple

CLAUDE_EXTENSION_ID = "fcoeoabgfenejglbffodgkkbkcdhcgfn"
CHROME_UPDATE_URL = "https://clients2.google.com/service/update2/crx"
FREE_TIER_REGIONS = ("us-west1", "us-central1", "us-east1")
DEFAULT_ZONE = "us-west1-b"
DEFAULT_VM_NAME = "agent-browser-vm"
DEFAULT_MACHINE_TYPE = "e2-micro"
DEFAULT_DISK_TYPE = "pd-standard"
DEFAULT_DISK_SIZE_GB = 30
DEFAULT_SWAP_GB = 4
DEFAULT_CHROME_USER = "agentbrowser"
DEFAULT_TAG = "agent-browser-vm"
DEFAULT_NETWORK = "default"
DEFAULT_WINDOW_SIZE = "1440x900"
DEFAULT_CDP_PORT = 9222
DEFAULT_NOVNC_PORT = 6080
DEFAULT_VNC_PORT = 5901
DEFAULT_SA_KEY_ENV = "GCP_SA_KEY_JSON"

IMAGE_FAMILY = "debian-13"
IMAGE_PROJECT = "debian-cloud"
IAP_SOURCE_RANGE = "35.235.240.0/20"
IAP_ALLOW_RULE = "agent-browser-allow-iap-ssh"
PUBLIC_DENY_RULE = "agent-browser-deny-public-ingress"

VM_NAME_RE = re.compile(r"^[a-z](?:[-a-z0-9]{0,61}[a-z0-9])?$")
ZONE_RE = re.compile(r"^[a-z]+-[a-z]+[0-9]+-[a-z]$")
LINUX_USER_RE = re.compile(r"^[a-z_][a-z0-9_-]{0,31}$")
WINDOW_SIZE_RE = re.compile(r"^(\d{3,4})x(\d{3,4})$")
PROJECT_ID_RE = re.compile(r"^[a-z0-9](?:[a-z0-9.:-]{1,61}[a-z0-9])$")
GCP_TOKEN_RE = re.compile(r"^[a-z](?:[-a-z0-9]{0,61}[a-z0-9])?$")
ENV_VAR_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


class ValidationError(ValueError):
    """Raised when CLI input fails validation."""


class CommandError(RuntimeError):
    """Raised when an external command fails."""


def validate_vm_name(name: str) -> str:
    if not VM_NAME_RE.match(name):
        raise ValidationError(
            f"Invalid VM name {name!r}: must match {VM_NAME_RE.pattern} "
            "(1-63 lowercase letters, digits, or hyphens, starting with a letter)."
        )
    return name


def validate_zone(zone: str) -> str:
    if not ZONE_RE.match(zone):
        raise ValidationError(
            f"Invalid GCP zone {zone!r}: expected format like 'us-west1-b'."
        )
    return zone


def validate_linux_user(user: str) -> str:
    if not LINUX_USER_RE.match(user) or user == "root":
        raise ValidationError(
            f"Invalid Linux username {user!r}: must be a non-root username matching "
            f"{LINUX_USER_RE.pattern}."
        )
    return user


def validate_port(port: int | str, label: str = "port") -> int:
    try:
        value = int(port)
    except (TypeError, ValueError) as exc:
        raise ValidationError(f"Invalid {label} {port!r}: must be an integer.") from exc
    if not (1024 <= value <= 65535):
        raise ValidationError(f"Invalid {label} {value}: must be between 1024 and 65535.")
    return value


def validate_window_size(window_size: str) -> tuple[int, int]:
    match = WINDOW_SIZE_RE.match(window_size)
    if not match:
        raise ValidationError(
            f"Invalid window size {window_size!r}: expected WxH like '1440x900'."
        )
    width, height = int(match.group(1)), int(match.group(2))
    if not (640 <= width <= 4096 and 480 <= height <= 4096):
        raise ValidationError(
            f"Invalid window size {window_size!r}: width must be 640-4096 and height 480-4096."
        )
    return width, height


def validate_project_id(project: str) -> str:
    if not PROJECT_ID_RE.match(project):
        raise ValidationError(
            f"Invalid GCP project ID {project!r}: unexpected characters or format."
        )
    return project


def validate_gcp_token(value: str, label: str) -> str:
    if not GCP_TOKEN_RE.match(value):
        raise ValidationError(
            f"Invalid {label} {value!r}: must match {GCP_TOKEN_RE.pattern}."
        )
    return value


def validate_swap_gb(swap_gb: int | str) -> int:
    try:
        value = int(swap_gb)
    except (TypeError, ValueError) as exc:
        raise ValidationError(f"Invalid swap-gb {swap_gb!r}: must be an integer.") from exc
    if not (0 <= value <= 32):
        raise ValidationError(f"Invalid swap-gb {value}: must be between 0 and 32.")
    return value


def validate_disk_size_gb(size_gb: int | str) -> int:
    try:
        value = int(size_gb)
    except (TypeError, ValueError) as exc:
        raise ValidationError(f"Invalid disk-size-gb {size_gb!r}: must be an integer.") from exc
    if not (10 <= value <= 2000):
        raise ValidationError(f"Invalid disk-size-gb {value}: must be between 10 and 2000.")
    return value


def validate_sa_key_env(name: str | None) -> str | None:
    if not name:
        return None
    if not ENV_VAR_RE.match(name):
        raise ValidationError(f"Invalid environment variable name {name!r}.")
    return name


def zone_to_region(zone: str) -> str:
    validate_zone(zone)
    return zone.rsplit("-", 1)[0]


def assess_cost(
    zone: str,
    machine_type: str = DEFAULT_MACHINE_TYPE,
    disk_type: str = DEFAULT_DISK_TYPE,
    disk_size_gb: int = DEFAULT_DISK_SIZE_GB,
    existing_e2_micro_count: int = 0,
    target_is_existing_e2_micro: bool = False,
) -> dict[str, Any]:
    """Evaluate GCP Always Free eligibility and surface billing warnings."""
    region = zone_to_region(zone)
    in_free_region = region in FREE_TIER_REGIONS
    is_free_machine = machine_type == "e2-micro"
    is_free_disk = disk_type == "pd-standard" and disk_size_gb <= 30

    other_micro_count = (
        max(0, existing_e2_micro_count - 1)
        if target_is_existing_e2_micro
        else existing_e2_micro_count
    )
    free_slot_available = other_micro_count == 0

    warnings: list[str] = [
        "Standard Compute Engine external IPv4 addresses incur ~$0.005/hr (~$3.65/month) while the VM is running."
    ]
    if not in_free_region:
        warnings.append(
            f"Region {region!r} is outside Always Free regions {list(FREE_TIER_REGIONS)}; compute and disk will be billed at standard rates."
        )
    if not is_free_machine:
        warnings.append(
            f"Machine type {machine_type!r} is not covered by Always Free (only one non-preemptible e2-micro/month is free)."
        )
    if not is_free_disk:
        warnings.append(
            f"Boot disk {disk_type} ({disk_size_gb} GB) exceeds Always Free bounds (<=30 GB pd-standard)."
        )
    if is_free_machine and not free_slot_available:
        warnings.append(
            f"Project already has {other_micro_count} other e2-micro instance(s) in Always Free regions; Free Tier e2-micro hours are pooled by combined monthly runtime across us-west1/us-central1/us-east1 (running multiple e2-micro VMs simultaneously exceeds monthly free hours, and combined pd-standard disks above 30 GB-months accrue continuously even while stopped)."
        )

    compute_and_disk_always_free = (
        in_free_region and is_free_machine and is_free_disk and free_slot_available
    )
    return {
        "region": region,
        "in_free_tier_region": in_free_region,
        "is_free_tier_machine": is_free_machine,
        "is_free_tier_disk": is_free_disk,
        "other_e2_micro_count": other_micro_count,
        "free_slot_available": free_slot_available,
        "compute_and_disk_always_free": compute_and_disk_always_free,
        "estimated_external_ipv4_usd_per_month": 3.65,
        "warnings": warnings,
    }


class GcloudContext(NamedTuple):
    env: dict[str, str]
    auth_mode: str  # "gcloud-active" | "sa-env" | "none"
    account: str | None
    project_id: str | None


@contextlib.contextmanager
def gcloud_env(sa_key_env: str | None = DEFAULT_SA_KEY_ENV) -> Iterator[GcloudContext]:
    """Provide an isolated gcloud environment without leaking credentials."""
    validate_sa_key_env(sa_key_env)
    base_env = dict(os.environ)
    base_env.setdefault("CLOUDSDK_CORE_DISABLE_PROMPTS", "1")

    if shutil.which("gcloud"):
        active = subprocess.run(
            ["gcloud", "auth", "list", "--filter=status:ACTIVE", "--format=value(account)"],
            env=base_env,
            capture_output=True,
            text=True,
            check=False,
        )
        accounts = [line.strip() for line in active.stdout.splitlines() if line.strip()]
        if active.returncode == 0 and accounts:
            proj_res = subprocess.run(
                ["gcloud", "config", "get-value", "project"],
                env=base_env,
                capture_output=True,
                text=True,
                check=False,
            )
            proj = proj_res.stdout.strip()
            if proj == "(unset)":
                proj = ""
            yield GcloudContext(
                env=base_env,
                auth_mode="gcloud-active",
                account=accounts[0],
                project_id=proj or None,
            )
            return

    raw_key = os.environ.get(sa_key_env, "").strip() if sa_key_env else ""
    if raw_key and shutil.which("gcloud"):
        try:
            key_data = json.loads(raw_key)
        except json.JSONDecodeError as exc:
            raise CommandError(
                f"Environment variable {sa_key_env} does not contain valid JSON."
            ) from exc
        if not isinstance(key_data, dict):
            raise CommandError(f"Environment variable {sa_key_env} must be a JSON object.")

        key_project = key_data.get("project_id") or None
        key_email = key_data.get("client_email") or None
        tmp_dir = tempfile.mkdtemp(prefix="gcp-agent-browser-gcloud-")
        try:
            os.chmod(tmp_dir, 0o700)
            key_path = Path(tmp_dir) / "sa.json"
            fd = os.open(key_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    fh.write(raw_key)
            except Exception:
                try:
                    os.close(fd)
                except OSError:
                    pass
                raise

            env = dict(os.environ)
            env["CLOUDSDK_CONFIG"] = tmp_dir
            env["CLOUDSDK_CORE_DISABLE_PROMPTS"] = "1"
            auth_res = subprocess.run(
                ["gcloud", "auth", "activate-service-account", "--key-file", str(key_path)],
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            if auth_res.returncode != 0:
                raise CommandError(
                    f"gcloud auth activate-service-account failed: {auth_res.stderr.strip()}"
                )
            yield GcloudContext(
                env=env,
                auth_mode="sa-env",
                account=key_email,
                project_id=key_project,
            )
            return
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    yield GcloudContext(env=base_env, auth_mode="none", account=None, project_id=None)


def run_cmd(
    cmd: list[str],
    env: dict[str, str] | None = None,
    check: bool = True,
) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(cmd, env=env, capture_output=True, text=True, check=False)
    if check and proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        raise CommandError(f"Command failed ({proc.returncode}): {' '.join(cmd)}\n{detail}")
    return proc


def resolve_project(explicit: str | None, ctx: GcloudContext) -> str:
    proj = explicit or ctx.project_id
    if not proj:
        raise ValidationError(
            "No GCP project specified. Pass --project <PROJECT_ID> or set a default gcloud project."
        )
    return validate_project_id(proj)


def build_startup_script(
    *,
    gui: str = "novnc",
    enable_cdp: bool = False,
    cdp_port: int = DEFAULT_CDP_PORT,
    novnc_port: int = DEFAULT_NOVNC_PORT,
    vnc_port: int = DEFAULT_VNC_PORT,
    chrome_user: str = DEFAULT_CHROME_USER,
    swap_gb: int = DEFAULT_SWAP_GB,
    window_size: str = DEFAULT_WINDOW_SIZE,
    install_devtools_mcp: bool = False,
    install_claude_code: bool = False,
) -> str:
    """Render the idempotent Ubuntu 24.04 LTS startup script."""
    if gui not in ("novnc", "crd"):
        raise ValidationError(f"Invalid gui mode {gui!r}: expected 'novnc' or 'crd'.")
    validate_linux_user(chrome_user)
    cdp_port = validate_port(cdp_port, "cdp-port")
    novnc_port = validate_port(novnc_port, "novnc-port")
    vnc_port = validate_port(vnc_port, "vnc-port")
    if len({cdp_port, novnc_port, vnc_port}) != 3:
        raise ValidationError("cdp-port, novnc-port, and vnc-port must be distinct ports.")
    swap_gb = validate_swap_gb(swap_gb)
    width, height = validate_window_size(window_size)
    vnc_geometry = f"{width}x{height}"
    chrome_window_size = f"{width},{height}"

    policy_json = json.dumps(
        {
            "ExtensionSettings": {
                CLAUDE_EXTENSION_ID: {
                    "installation_mode": "normal_installed",
                    "update_url": CHROME_UPDATE_URL,
                    "toolbar_pin": "force_pinned",
                }
            },
            "BrowserSignin": 1,
            "SyncDisabled": False,
            "SyncTypesListDisabled": [
                "extensions",
                "apps",
                "themes",
                "tabs",
                "readingList",
                "savedTabGroups",
            ],
            "PasswordManagerEnabled": True,
            "HighEfficiencyModeEnabled": True,
            "BackgroundModeEnabled": False,
            "DefaultBrowserSettingEnabled": False,
            "MetricsReportingEnabled": False,
            "PromotionalTabsEnabled": False,
            "TranslateEnabled": False,
        },
        indent=2,
    )

    cdp_enabled_val = "1" if enable_cdp else "0"
    install_mcp_val = "1" if install_devtools_mcp else "0"
    install_claude_val = "1" if install_claude_code else "0"

    return f"""#!/usr/bin/env bash
set -euo pipefail
export PATH="/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin:$PATH"

mkdir -p /var/log /var/lib/agent-browser /etc/agent-browser
exec > >(tee -a /var/log/agent-browser-bootstrap.log) 2>&1

echo "[$(date -Is)] Starting gcp-agent-browser bootstrap (gui={gui})"

export DEBIAN_FRONTEND=noninteractive
CHROME_USER={shlex.quote(chrome_user)}
GUI_MODE={shlex.quote(gui)}
SWAP_GB={swap_gb}
CDP_ENABLED={cdp_enabled_val}
CDP_PORT={cdp_port}
NOVNC_PORT={novnc_port}
VNC_PORT={vnc_port}
VNC_GEOMETRY={shlex.quote(vnc_geometry)}
CHROME_WINDOW_SIZE={shlex.quote(chrome_window_size)}
INSTALL_DEVTOOLS_MCP={install_mcp_val}
INSTALL_CLAUDE_CODE={install_claude_val}
CLAUDE_EXTENSION_ID={shlex.quote(CLAUDE_EXTENSION_ID)}
USER_DATA_DIR="/home/${{CHROME_USER}}/.agent-chrome-profile"

apt_get() {{
  apt-get -o DPkg::Lock::Timeout=180 "$@"
}}

# 1. Configure swap & zram BEFORE apt/Chrome (critical on 1 GB RAM e2-micro)
if [ "$SWAP_GB" -gt 0 ]; then
  if [ ! -f /swapfile ]; then
    fallocate -l "${{SWAP_GB}}G" /swapfile || dd if=/dev/zero of=/swapfile bs=1M count="$((SWAP_GB * 1024))" status=none
  fi
  chmod 600 /swapfile
  if [ "$(blkid -o value -s TYPE /swapfile 2>/dev/null || true)" != "swap" ]; then
    mkswap /swapfile
  fi
  if ! swapon --show=NAME --noheadings | grep -Fx '/swapfile' >/dev/null 2>&1; then
    swapon -p 10 /swapfile
  fi
  if ! grep -Eq '^/swapfile[[:space:]]' /etc/fstab; then
    echo '/swapfile none swap sw,pri=10 0 0' >> /etc/fstab
  fi
fi

# Best-effort zram (GCP kernels may omit zram module unless modules-extra is installed)
if modprobe zram 2>/dev/null; then
  if [ ! -b /dev/zram0 ] && [ -e /sys/class/zram-control/hot_add ]; then
    cat /sys/class/zram-control/hot_add >/dev/null 2>&1 || true
  fi
  if [ -e /sys/block/zram0/disksize ] && [ "$(cat /sys/block/zram0/disksize 2>/dev/null || echo 0)" = "0" ]; then
    echo lz4 > /sys/block/zram0/comp_algorithm 2>/dev/null || true
    echo 512M > /sys/block/zram0/disksize 2>/dev/null || true
    mkswap /dev/zram0 >/dev/null 2>&1 || true
    swapon -p 100 /dev/zram0 >/dev/null 2>&1 || true
  fi
fi

cat > /etc/sysctl.d/99-agent-browser.conf <<'EOF'
vm.swappiness=40
vm.vfs_cache_pressure=50
EOF
sysctl --system >/dev/null 2>&1 || true

if [ -f /var/lib/agent-browser/bootstrap-complete ]; then
  echo "[$(date -Is)] Already bootstrapped; preserving /etc/agent-browser/config.env and skipping one-time setup"
  exit 0
fi

# 2. Dedicated non-root browser user (no sudo privileges)
if ! id -u "$CHROME_USER" >/dev/null 2>&1; then
  useradd -m -s /bin/bash "$CHROME_USER"
fi

# 3. Install base desktop/X11 packages & official Google Chrome
apt_get update
apt_get install -y --no-install-recommends \\
  ca-certificates curl gnupg wget jq dbus-x11 openbox xterm \\
  fonts-liberation fonts-noto-core fonts-noto-color-emoji \\
  xdg-utils python3 x11-utils openssl iproute2 procps

install -d -m 0755 /etc/apt/keyrings
if [ ! -f /etc/apt/keyrings/google-chrome.gpg ]; then
  curl -fsSL https://dl.google.com/linux/linux_signing_key.pub | gpg --dearmor --yes -o /etc/apt/keyrings/google-chrome.gpg
  chmod 0644 /etc/apt/keyrings/google-chrome.gpg
fi
cat > /etc/apt/sources.list.d/google-chrome.list <<'EOF'
deb [arch=amd64 signed-by=/etc/apt/keyrings/google-chrome.gpg] https://dl.google.com/linux/chrome/deb/ stable main
EOF
apt_get update
apt_get install -y --no-install-recommends google-chrome-stable

if [ "$GUI_MODE" = "novnc" ]; then
  apt_get install -y --no-install-recommends tigervnc-standalone-server tigervnc-tools xfonts-base x11-xserver-utils xauth novnc websockify
else
  apt_get install -y --no-install-recommends xvfb xbase-clients
  if ! dpkg -s chrome-remote-desktop >/dev/null 2>&1; then
    curl -fsSL https://dl.google.com/linux/direct/chrome-remote-desktop_current_amd64.deb -o /tmp/chrome-remote-desktop.deb
    rc=0
    apt_get install -y --no-install-recommends /tmp/chrome-remote-desktop.deb || rc=$?
    rm -f /tmp/chrome-remote-desktop.deb
    if [ "$rc" -ne 0 ]; then
      exit "$rc"
    fi
  fi
  if getent group chrome-remote-desktop >/dev/null 2>&1; then
    usermod -aG chrome-remote-desktop "$CHROME_USER"
  fi
fi

if [ "$INSTALL_DEVTOOLS_MCP" = "1" ]; then
  if ! command -v node >/dev/null 2>&1 || [ "$(node -v | sed -E 's/^v([0-9]+).*/\\1/')" -lt 20 ]; then
    curl -fsSL https://deb.nodesource.com/setup_22.x | bash -
    apt_get install -y --no-install-recommends nodejs
  fi
  npm install -g chrome-devtools-mcp
fi

if [ "$INSTALL_CLAUDE_CODE" = "1" ]; then
  apt_get install -y --no-install-recommends tmux
  if [ ! -x "/home/${{CHROME_USER}}/.local/bin/claude" ] && ! su - "$CHROME_USER" -c 'command -v claude >/dev/null 2>&1'; then
    su - "$CHROME_USER" -c 'curl -fsSL https://claude.ai/install.sh | bash'
  fi
fi

# 4. Chrome Managed Policy (Claude extension + Google Password Manager + Memory Saver)
install -d -m 0755 /etc/opt/chrome/policies/managed
cat > /etc/opt/chrome/policies/managed/agent-browser.json <<'EOF'
{policy_json}
EOF
chmod 0644 /etc/opt/chrome/policies/managed/agent-browser.json

# 5. Config, VNC password, Chrome launcher, CRD session supervisor, and control CLI
cat > /etc/agent-browser/config.env <<EOF
CHROME_USER=${{CHROME_USER}}
GUI_MODE=${{GUI_MODE}}
DISPLAY_NUM=:1
VNC_GEOMETRY=${{VNC_GEOMETRY}}
CHROME_WINDOW_SIZE=${{CHROME_WINDOW_SIZE}}
USER_DATA_DIR=${{USER_DATA_DIR}}
CDP_ENABLED=${{CDP_ENABLED}}
CDP_PORT=${{CDP_PORT}}
NOVNC_PORT=${{NOVNC_PORT}}
VNC_PORT=${{VNC_PORT}}
EOF
chmod 0644 /etc/agent-browser/config.env

if [ ! -f /etc/agent-browser/vnc-password ]; then
  python3 -c 'import secrets, string; a = string.ascii_letters + string.digits; print("".join(secrets.choice(a) for _ in range(8)))' > /etc/agent-browser/vnc-password
  chmod 0600 /etc/agent-browser/vnc-password
fi

if [ "$GUI_MODE" = "novnc" ] && ! command -v tigervncpasswd >/dev/null 2>&1; then
  echo "tigervncpasswd is missing (required for GUI_MODE=novnc)" >&2
  exit 1
fi
if command -v tigervncpasswd >/dev/null 2>&1; then
  install -d -m 0700 -o "$CHROME_USER" -g "$CHROME_USER" "/home/${{CHROME_USER}}/.vnc"
  tigervncpasswd -f < /etc/agent-browser/vnc-password > "/home/${{CHROME_USER}}/.vnc/passwd"
  chown "$CHROME_USER:$CHROME_USER" "/home/${{CHROME_USER}}/.vnc/passwd"
  chmod 0600 "/home/${{CHROME_USER}}/.vnc/passwd"
fi

install -d -m 0700 -o "$CHROME_USER" -g "$CHROME_USER" "$USER_DATA_DIR"

cat > /usr/local/bin/agent-chrome-launch <<'EOF'
#!/usr/bin/env bash
set -euo pipefail

source /etc/agent-browser/config.env
export HOME="/home/${{CHROME_USER}}"
export DISPLAY="${{DISPLAY:-${{DISPLAY_NUM}}}}"

for _ in $(seq 1 30); do
  if xdpyinfo -display "$DISPLAY" >/dev/null 2>&1; then
    break
  fi
  sleep 1
done

if ! xdpyinfo -display "$DISPLAY" >/dev/null 2>&1; then
  echo "X display $DISPLAY did not become ready in time" >&2
  exit 1
fi

if [ -z "${{DBUS_SESSION_BUS_ADDRESS:-}}" ] && command -v dbus-launch >/dev/null 2>&1; then
  eval "$(dbus-launch --sh-syntax)"
fi

mkdir -p "$USER_DATA_DIR"
if ! pgrep -u "$CHROME_USER" -f "user-data-dir=${{USER_DATA_DIR}}" >/dev/null 2>&1; then
  rm -f "${{USER_DATA_DIR}}/SingletonLock" "${{USER_DATA_DIR}}/SingletonSocket" "${{USER_DATA_DIR}}/SingletonCookie"
fi

ARGS=(
  "--user-data-dir=${{USER_DATA_DIR}}"
  "--password-store=basic"
  "--no-first-run"
  "--no-default-browser-check"
  "--disable-dev-shm-usage"
  "--disable-gpu"
  "--window-position=0,0"
  "--window-size=${{CHROME_WINDOW_SIZE}}"
  "--start-maximized"
  "--restore-last-session"
)

if [ "${{CDP_ENABLED:-0}}" = "1" ]; then
  ARGS+=(
    "--remote-debugging-address=127.0.0.1"
    "--remote-debugging-port=${{CDP_PORT}}"
  )
fi

exec /usr/bin/google-chrome-stable "${{ARGS[@]}}"
EOF
chmod 0755 /usr/local/bin/agent-chrome-launch

cat > /usr/local/bin/agent-crd-session <<'EOF'
#!/usr/bin/env bash
set -euo pipefail

source /etc/agent-browser/config.env
openbox >/tmp/agent-openbox-crd.log 2>&1 &
OPENBOX_PID=$!
trap 'kill "$OPENBOX_PID" 2>/dev/null || true' EXIT

while true; do
  /usr/local/bin/agent-chrome-launch || true
  sleep 3
done
EOF
chmod 0755 /usr/local/bin/agent-crd-session

cat > /usr/local/bin/agent-chrome-ctl <<'EOF'
#!/usr/bin/env python3
'''In-VM management CLI for gcp-agent-browser.'''

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

_DEFAULT_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
_cur_path = os.environ.get("PATH", "")
os.environ["PATH"] = _DEFAULT_PATH + (":" + _cur_path if _cur_path else "")

CONFIG_PATH = Path("/etc/agent-browser/config.env")
VNC_PASSWORD_PATH = Path("/etc/agent-browser/vnc-password")
POLICY_PATH = Path("/etc/opt/chrome/policies/managed/agent-browser.json")
BOOTSTRAP_MARKER = Path("/var/lib/agent-browser/bootstrap-complete")
CRD_SESSION_PATH = Path("/etc/chrome-remote-desktop-session")
CLAUDE_EXTENSION_ID = "fcoeoabgfenejglbffodgkkbkcdhcgfn"
NOVNC_UNITS = ("agent-vnc.service", "agent-openbox.service", "agent-novnc.service", "agent-chrome.service")
NOVNC_PACKAGES = (
    "tigervnc-standalone-server",
    "tigervnc-tools",
    "xfonts-base",
    "x11-xserver-utils",
    "xauth",
    "novnc",
    "websockify",
)


def read_config() -> dict[str, str]:
    cfg: dict[str, str] = {{}}
    for line in CONFIG_PATH.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        cfg[k.strip()] = v.strip().strip('"').strip("'")
    return cfg


def write_config(cfg: dict[str, str]) -> None:
    lines = [f"{{k}}={{v}}" for k, v in cfg.items()]
    tmp_fd, tmp_name = tempfile.mkstemp(prefix="config.env.", dir=str(CONFIG_PATH.parent))
    try:
        with os.fdopen(tmp_fd, "w", encoding="utf-8") as fh:
            fh.write("\\n".join(lines) + "\\n")
        os.chmod(tmp_name, 0o644)
        os.replace(tmp_name, CONFIG_PATH)
    finally:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)


def run(cmd: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, capture_output=True, text=True, check=False)


def parse_meminfo() -> tuple[dict[str, int], dict[str, int]]:
    info: dict[str, int] = {{}}
    for line in Path("/proc/meminfo").read_text(encoding="utf-8").splitlines():
        m = re.match(r"^([^:]+):\\s+(\\d+)\\s+kB", line)
        if m:
            info[m.group(1)] = int(m.group(2)) // 1024
    mem_total = info.get("MemTotal", 0)
    mem_avail = info.get("MemAvailable", 0)
    swap_total = info.get("SwapTotal", 0)
    swap_free = info.get("SwapFree", 0)
    return (
        {{"total": mem_total, "available": mem_avail, "used": max(0, mem_total - mem_avail)}},
        {{"total": swap_total, "free": swap_free, "used": max(0, swap_total - swap_free)}},
    )


def listening_ports(target_ports: set[int]) -> list[str]:
    res = run(["ss", "-tlnH"])
    out: list[str] = []
    for line in res.stdout.splitlines():
        parts = line.split()
        if len(parts) < 4:
            continue
        local = parts[3]
        if ":" in local:
            try:
                port = int(local.rsplit(":", 1)[1])
            except ValueError:
                continue
            if port in target_ports:
                out.append(local)
    return sorted(set(out))


def is_extension_installed(user_data_dir: str) -> bool:
    base = Path(user_data_dir)
    if not base.exists():
        return False
    for profile_dir in [base / "Default", *base.glob("Profile *")]:
        ext_dir = profile_dir / "Extensions" / CLAUDE_EXTENSION_ID
        if ext_dir.is_dir() and any(ext_dir.iterdir()):
            return True
    return False


def get_status() -> dict[str, object]:
    cfg = read_config()
    gui_mode = cfg.get("GUI_MODE", "novnc")
    chrome_user = cfg.get("CHROME_USER", "agentbrowser")
    user_data_dir = cfg.get("USER_DATA_DIR", f"/home/{{chrome_user}}/.agent-chrome-profile")
    cdp_port = int(cfg.get("CDP_PORT", "9222"))
    novnc_port = int(cfg.get("NOVNC_PORT", "6080"))
    vnc_port = int(cfg.get("VNC_PORT", "5901"))

    services: dict[str, str] = {{}}
    units = list(NOVNC_UNITS)
    if gui_mode == "crd":
        units.append(f"chrome-remote-desktop@{{chrome_user}}.service")
    for unit in units:
        services[unit] = run(["systemctl", "is-active", unit]).stdout.strip() or "unknown"

    chrome_pgrep = run(["pgrep", "-u", chrome_user, "-f", f"user-data-dir={{user_data_dir}}"])
    chrome_running = chrome_pgrep.returncode == 0
    chrome_ver = run(["/usr/bin/google-chrome-stable", "--version"]).stdout.strip()

    ports = listening_ports({{cdp_port, novnc_port, vnc_port}})
    cdp_listening = any(p.endswith(f":{{cdp_port}}") for p in ports)

    policy_installed = False
    if POLICY_PATH.is_file():
        try:
            json.loads(POLICY_PATH.read_text(encoding="utf-8"))
            policy_installed = True
        except json.JSONDecodeError:
            policy_installed = False

    mem_mb, swap_mb = parse_meminfo()
    return {{
        "bootstrap_complete": BOOTSTRAP_MARKER.is_file(),
        "gui_mode": gui_mode,
        "chrome_user": chrome_user,
        "services": services,
        "chrome_running": chrome_running,
        "chrome_version": chrome_ver,
        "cdp_enabled": cfg.get("CDP_ENABLED", "0") == "1",
        "cdp_port": cdp_port,
        "cdp_listening": cdp_listening,
        "policy_installed": policy_installed,
        "claude_extension_installed": is_extension_installed(user_data_dir),
        "memory_mb": mem_mb,
        "swap_mb": swap_mb,
        "listening_ports": ports,
    }}


def restart_chrome(cfg: dict[str, str]) -> None:
    if cfg.get("GUI_MODE", "novnc") == "novnc":
        run(["systemctl", "restart", "agent-chrome.service"])
    else:
        chrome_user = cfg.get("CHROME_USER", "agentbrowser")
        user_data_dir = cfg.get("USER_DATA_DIR", f"/home/{{chrome_user}}/.agent-chrome-profile")
        run(["pkill", "-TERM", "-u", chrome_user, "-f", f"user-data-dir={{user_data_dir}}"])


def ensure_novnc_packages(chrome_user: str) -> None:
    check = run(["dpkg", "-s", *NOVNC_PACKAGES])
    if check.returncode != 0:
        env = dict(os.environ, DEBIAN_FRONTEND="noninteractive")
        subprocess.run(["apt-get", "-o", "DPkg::Lock::Timeout=180", "update"], env=env, check=True)
        subprocess.run(
            [
                "apt-get",
                "-o",
                "DPkg::Lock::Timeout=180",
                "install",
                "-y",
                "--no-install-recommends",
                *NOVNC_PACKAGES,
            ],
            env=env,
            check=True,
        )
    passwd_file = Path(f"/home/{{chrome_user}}/.vnc/passwd")
    if not passwd_file.exists() or passwd_file.stat().st_size == 0:
        if not VNC_PASSWORD_PATH.is_file():
            raise RuntimeError(f"Missing VNC password file: {{VNC_PASSWORD_PATH}}")
        passwd_file.parent.mkdir(parents=True, exist_ok=True)
        os.chmod(passwd_file.parent, 0o700)
        pw = VNC_PASSWORD_PATH.read_text(encoding="utf-8").strip()
        proc = subprocess.run(["tigervncpasswd", "-f"], input=(pw + "\\n").encode("utf-8"), capture_output=True, check=True)
        passwd_file.write_bytes(proc.stdout)
        os.chmod(passwd_file, 0o600)
        run(["chown", "-R", f"{{chrome_user}}:{{chrome_user}}", str(passwd_file.parent)])
        if not passwd_file.is_file() or passwd_file.stat().st_size == 0:
            raise RuntimeError(f"Failed to create VNC password file: {{passwd_file}}")


def main(argv: list[str]) -> int:
    if len(argv) < 2:
        print("Usage: agent-chrome-ctl <status|cdp-on|cdp-off|restart|vnc-password|switch-gui novnc|crd>", file=sys.stderr)
        return 2
    cmd = argv[1]
    if cmd == "status":
        print(json.dumps(get_status(), indent=2))
        return 0
    if cmd == "vnc-password":
        if not VNC_PASSWORD_PATH.is_file():
            print("VNC password file missing", file=sys.stderr)
            return 1
        print(VNC_PASSWORD_PATH.read_text(encoding="utf-8").strip())
        return 0
    if cmd in ("cdp-on", "cdp-off"):
        cfg = read_config()
        cfg["CDP_ENABLED"] = "1" if cmd == "cdp-on" else "0"
        write_config(cfg)
        restart_chrome(cfg)
        print(json.dumps({{"cdp_enabled": cmd == "cdp-on", "gui_mode": cfg.get("GUI_MODE", "novnc")}}))
        return 0
    if cmd == "restart":
        cfg = read_config()
        restart_chrome(cfg)
        print(json.dumps({{"restarted": True, "gui_mode": cfg.get("GUI_MODE", "novnc")}}))
        return 0
    if cmd == "switch-gui":
        if len(argv) != 3 or argv[2] not in ("novnc", "crd"):
            print("Usage: agent-chrome-ctl switch-gui <novnc|crd>", file=sys.stderr)
            return 2
        target = argv[2]
        cfg = read_config()
        chrome_user = cfg.get("CHROME_USER", "agentbrowser")
        if target == "novnc":
            ensure_novnc_packages(chrome_user)
            cfg["GUI_MODE"] = target
            write_config(cfg)
            run(["systemctl", "disable", "--now", f"chrome-remote-desktop@{{chrome_user}}.service"])
            run(["systemctl", "enable", *NOVNC_UNITS])
            for unit in NOVNC_UNITS:
                run(["systemctl", "restart", unit])
        else:
            if run(["dpkg", "-s", "chrome-remote-desktop"]).returncode != 0:
                env = dict(os.environ, DEBIAN_FRONTEND="noninteractive")
                deb_path = Path("/tmp/chrome-remote-desktop.deb")
                subprocess.run(["apt-get", "-o", "DPkg::Lock::Timeout=180", "update"], env=env, check=True)
                subprocess.run(["apt-get", "-o", "DPkg::Lock::Timeout=180", "install", "-y", "--no-install-recommends", "xvfb", "xbase-clients"], env=env, check=True)
                try:
                    subprocess.run(["curl", "-fsSL", "https://dl.google.com/linux/direct/chrome-remote-desktop_current_amd64.deb", "-o", str(deb_path)], check=True)
                    subprocess.run(["apt-get", "-o", "DPkg::Lock::Timeout=180", "install", "-y", "--no-install-recommends", str(deb_path)], env=env, check=True)
                finally:
                    deb_path.unlink(missing_ok=True)
                if run(["getent", "group", "chrome-remote-desktop"]).returncode == 0:
                    subprocess.run(["usermod", "-aG", "chrome-remote-desktop", chrome_user], check=True)
            CRD_SESSION_PATH.write_text("#!/usr/bin/env bash\\nexec /usr/local/bin/agent-crd-session\\n", encoding="utf-8")
            os.chmod(CRD_SESSION_PATH, 0o755)
            cfg["GUI_MODE"] = target
            write_config(cfg)
            run(["systemctl", "disable", "--now", *NOVNC_UNITS])
        print(json.dumps({{"gui_mode": target}}))
        return 0

    print(f"Unknown subcommand: {{cmd}}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
EOF
chmod 0755 /usr/local/bin/agent-chrome-ctl

# 6. Install systemd units
cat > /etc/systemd/system/agent-vnc.service <<EOF
[Unit]
Description=Agent Browser TigerVNC Server (:1 on loopback)
After=network.target

[Service]
Type=simple
User=${{CHROME_USER}}
Environment=HOME=/home/${{CHROME_USER}}
EnvironmentFile=/etc/agent-browser/config.env
ExecStart=/usr/bin/Xtigervnc :1 -localhost -rfbport \\${{VNC_PORT}} -geometry \\${{VNC_GEOMETRY}} -depth 24 -SecurityTypes VncAuth -PasswordFile /home/${{CHROME_USER}}/.vnc/passwd -AlwaysShared -AcceptSetDesktopSize=1
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
EOF

cat > /etc/systemd/system/agent-openbox.service <<EOF
[Unit]
Description=Agent Browser Openbox Window Manager
Requires=agent-vnc.service
After=agent-vnc.service

[Service]
Type=simple
User=${{CHROME_USER}}
Environment=HOME=/home/${{CHROME_USER}}
Environment=DISPLAY=:1
ExecStart=/usr/bin/openbox
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
EOF

cat > /etc/systemd/system/agent-novnc.service <<EOF
[Unit]
Description=Agent Browser noVNC WebSocket Proxy (loopback only)
Requires=agent-vnc.service
After=agent-vnc.service

[Service]
Type=simple
User=${{CHROME_USER}}
Environment=HOME=/home/${{CHROME_USER}}
EnvironmentFile=/etc/agent-browser/config.env
ExecStart=/usr/bin/websockify --web=/usr/share/novnc 127.0.0.1:\\${{NOVNC_PORT}} 127.0.0.1:\\${{VNC_PORT}}
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
EOF

cat > /etc/systemd/system/agent-chrome.service <<EOF
[Unit]
Description=Agent Browser Google Chrome Session
Requires=agent-vnc.service
After=agent-vnc.service agent-openbox.service

[Service]
Type=simple
User=${{CHROME_USER}}
Environment=HOME=/home/${{CHROME_USER}}
Environment=DISPLAY=:1
EnvironmentFile=/etc/agent-browser/config.env
ExecStart=/usr/local/bin/agent-chrome-launch
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF

cat > /etc/chrome-remote-desktop-session <<'EOF'
#!/usr/bin/env bash
exec /usr/local/bin/agent-crd-session
EOF
chmod 0755 /etc/chrome-remote-desktop-session

systemctl daemon-reload
if [ "$GUI_MODE" = "novnc" ]; then
  systemctl enable agent-vnc.service agent-openbox.service agent-novnc.service agent-chrome.service
  systemctl restart agent-vnc.service agent-openbox.service agent-novnc.service agent-chrome.service
else
  systemctl disable --now agent-vnc.service agent-openbox.service agent-novnc.service agent-chrome.service 2>/dev/null || true
fi

# 7. Readiness marker
date -Is > /var/lib/agent-browser/bootstrap-complete
chmod 0644 /var/lib/agent-browser/bootstrap-complete
echo "[$(date -Is)] Bootstrap complete"
"""


def _build_ssh_cmd(
    project: str,
    zone: str,
    name: str,
    *,
    ssh_mode: str = "iap",
    command: str | None = None,
) -> list[str]:
    cmd = [
        "gcloud",
        "compute",
        "ssh",
        name,
        "--project",
        project,
        "--zone",
        zone,
        "--quiet",
        "--strict-host-key-checking=no",
    ]
    if ssh_mode == "iap":
        cmd.append("--tunnel-through-iap")
    if command is not None:
        cmd.extend(["--command", command])
    return cmd


def _format_ssh_display(
    project: str,
    zone: str,
    name: str,
    *,
    ssh_mode: str = "iap",
    command: str | None = None,
    tunnel_args: list[str] | None = None,
) -> str:
    parts = [
        "gcloud",
        "compute",
        "ssh",
        name,
        "--project",
        project,
        "--zone",
        zone,
    ]
    if ssh_mode == "iap":
        parts.append("--tunnel-through-iap")
    if command is not None:
        parts.extend(["--command", command])
    if tunnel_args:
        parts.append("--")
        parts.extend(tunnel_args)
    return " ".join(shlex.quote(p) for p in parts)


def _describe_instance(
    project: str, zone: str, name: str, env: dict[str, str]
) -> dict[str, Any] | None:
    res = run_cmd(
        [
            "gcloud",
            "compute",
            "instances",
            "describe",
            name,
            "--project",
            project,
            "--zone",
            zone,
            "--format=json",
        ],
        env=env,
        check=False,
    )
    if res.returncode != 0:
        return None
    try:
        return json.loads(res.stdout)
    except json.JSONDecodeError:
        return None


def _list_instances(project: str, env: dict[str, str]) -> list[dict[str, Any]]:
    res = run_cmd(
        ["gcloud", "compute", "instances", "list", "--project", project, "--format=json"],
        env=env,
        check=False,
    )
    if res.returncode != 0:
        return []
    try:
        data = json.loads(res.stdout)
        return data if isinstance(data, list) else []
    except json.JSONDecodeError:
        return []


def _list_firewalls(project: str, env: dict[str, str]) -> dict[str, dict[str, Any]]:
    res = run_cmd(
        ["gcloud", "compute", "firewall-rules", "list", "--project", project, "--format=json"],
        env=env,
        check=False,
    )
    if res.returncode != 0:
        return {}
    try:
        items = json.loads(res.stdout)
    except json.JSONDecodeError:
        return {}
    return {item["name"]: item for item in items if isinstance(item, dict) and "name" in item}


def _enabled_services(project: str, env: dict[str, str]) -> list[str]:
    res = run_cmd(
        [
            "gcloud",
            "services",
            "list",
            "--enabled",
            "--project",
            project,
            "--filter=config.name:(compute.googleapis.com OR iap.googleapis.com)",
            "--format=value(config.name)",
        ],
        env=env,
        check=False,
    )
    if res.returncode != 0:
        return []
    return sorted({line.strip() for line in res.stdout.splitlines() if line.strip()})


def cmd_inspect(args: argparse.Namespace) -> int:
    zone = validate_zone(args.zone)
    name = validate_vm_name(args.name)
    tag = validate_gcp_token(args.tag, "tag")
    machine_type = validate_gcp_token(args.machine_type, "machine-type")
    disk_type = validate_gcp_token(args.disk_type, "disk-type")
    disk_size_gb = validate_disk_size_gb(args.disk_size_gb)

    tools = {t: shutil.which(t) for t in ("gcloud", "ssh", "python3")}
    with gcloud_env(args.sa_key_env) as ctx:
        project = validate_project_id(args.project) if args.project else ctx.project_id
        payload: dict[str, Any] = {
            "tools": tools,
            "auth_mode": ctx.auth_mode,
            "account": ctx.account,
            "project_id": project,
            "target": {
                "name": name,
                "zone": zone,
                "machine_type": machine_type,
                "disk_type": disk_type,
                "disk_size_gb": disk_size_gb,
                "tag": tag,
            },
        }
        if ctx.auth_mode == "none" or not project or not tools["gcloud"]:
            payload["cost_assessment"] = assess_cost(
                zone=zone,
                machine_type=machine_type,
                disk_type=disk_type,
                disk_size_gb=disk_size_gb,
            )
            payload["ready_to_provision"] = False
            print(json.dumps(payload, indent=2))
            return 0

        services = _enabled_services(project, ctx.env)
        instances = _list_instances(project, ctx.env)
        firewalls = _list_firewalls(project, ctx.env)

        free_tier_micros: list[dict[str, str]] = []
        matching_vm: dict[str, Any] | None = None
        for inst in instances:
            inst_zone = str(inst.get("zone", "")).rsplit("/", 1)[-1]
            inst_region = inst_zone.rsplit("-", 1)[0] if "-" in inst_zone else ""
            inst_mt = str(inst.get("machineType", "")).rsplit("/", 1)[-1]
            if inst_mt == "e2-micro" and inst_region in FREE_TIER_REGIONS:
                free_tier_micros.append(
                    {
                        "name": str(inst.get("name", "")),
                        "zone": inst_zone,
                        "status": str(inst.get("status", "")),
                    }
                )
            if inst.get("name") == name and inst_zone == zone:
                matching_vm = {
                    "name": inst.get("name"),
                    "zone": inst_zone,
                    "status": inst.get("status"),
                    "machine_type": inst_mt,
                    "tags": (inst.get("tags") or {}).get("items", []),
                    "labels": inst.get("labels") or {},
                }

        target_is_existing_micro = bool(
            matching_vm and matching_vm.get("machine_type") == "e2-micro" and zone_to_region(zone) in FREE_TIER_REGIONS
        )
        payload["enabled_services"] = {
            "compute": "compute.googleapis.com" in services,
            "iap": "iap.googleapis.com" in services,
        }
        payload["existing_target_vm"] = matching_vm
        payload["free_tier_e2_micro_instances"] = free_tier_micros
        payload["firewalls"] = {
            IAP_ALLOW_RULE: IAP_ALLOW_RULE in firewalls,
            PUBLIC_DENY_RULE: PUBLIC_DENY_RULE in firewalls,
        }
        payload["cost_assessment"] = assess_cost(
            zone=zone,
            machine_type=machine_type,
            disk_type=disk_type,
            disk_size_gb=disk_size_gb,
            existing_e2_micro_count=len(free_tier_micros),
            target_is_existing_e2_micro=target_is_existing_micro,
        )
        payload["ready_to_provision"] = True
        print(json.dumps(payload, indent=2))
        return 0


def cmd_render_startup(args: argparse.Namespace) -> int:
    script = build_startup_script(
        gui=args.gui,
        enable_cdp=args.enable_cdp,
        cdp_port=args.cdp_port,
        novnc_port=args.novnc_port,
        vnc_port=args.vnc_port,
        chrome_user=args.chrome_user,
        swap_gb=args.swap_gb,
        window_size=args.window_size,
        install_devtools_mcp=args.install_devtools_mcp,
        install_claude_code=args.install_claude_code,
    )
    if args.output:
        out_path = Path(args.output)
        out_path.write_text(script, encoding="utf-8")
        os.chmod(out_path, 0o755)
        print(json.dumps({"written": str(out_path), "bytes": len(script)}))
    else:
        sys.stdout.write(script)
    return 0


def cmd_ensure_network(args: argparse.Namespace) -> int:
    network = validate_gcp_token(args.network, "network")
    tag = validate_gcp_token(args.tag, "tag")
    with gcloud_env(args.sa_key_env) as ctx:
        project = resolve_project(args.project, ctx)
        actions: list[dict[str, Any]] = []

        if not args.no_enable_apis:
            current_services = set() if args.dry_run else set(_enabled_services(project, ctx.env))
            needed = [s for s in ("compute.googleapis.com", "iap.googleapis.com") if s not in current_services]
            if needed:
                cmd = ["gcloud", "services", "enable", *needed, "--project", project]
                actions.append({"action": "enable_apis", "services": needed, "cmd": cmd})
                if not args.dry_run:
                    run_cmd(cmd, env=ctx.env)

        firewalls = {} if args.dry_run else _list_firewalls(project, ctx.env)
        if IAP_ALLOW_RULE not in firewalls:
            cmd = [
                "gcloud",
                "compute",
                "firewall-rules",
                "create",
                IAP_ALLOW_RULE,
                "--project",
                project,
                "--network",
                network,
                "--direction=INGRESS",
                "--priority=900",
                "--action=ALLOW",
                "--rules=tcp:22",
                f"--source-ranges={IAP_SOURCE_RANGE}",
                f"--target-tags={tag}",
                "--description=Allow SSH via Google Cloud Identity-Aware Proxy only",
            ]
            actions.append({"action": "create_firewall", "rule": IAP_ALLOW_RULE, "cmd": cmd})
            if not args.dry_run:
                run_cmd(cmd, env=ctx.env)
        else:
            actions.append({"action": "skip_existing_firewall", "rule": IAP_ALLOW_RULE})

        if not args.no_lockdown_public_ssh:
            if PUBLIC_DENY_RULE not in firewalls:
                cmd = [
                    "gcloud",
                    "compute",
                    "firewall-rules",
                    "create",
                    PUBLIC_DENY_RULE,
                    "--project",
                    project,
                    "--network",
                    network,
                    "--direction=INGRESS",
                    "--priority=1000",
                    "--action=DENY",
                    "--rules=tcp:22,tcp:3389",
                    "--source-ranges=0.0.0.0/0",
                    f"--target-tags={tag}",
                    "--description=Block public SSH/RDP ingress for agent-browser VMs",
                ]
                actions.append({"action": "create_firewall", "rule": PUBLIC_DENY_RULE, "cmd": cmd})
                if not args.dry_run:
                    run_cmd(cmd, env=ctx.env)
            else:
                actions.append({"action": "skip_existing_firewall", "rule": PUBLIC_DENY_RULE})

        print(
            json.dumps(
                {
                    "project_id": project,
                    "network": network,
                    "tag": tag,
                    "dry_run": args.dry_run,
                    "actions": actions,
                },
                indent=2,
            )
        )
        return 0


def cmd_create(args: argparse.Namespace) -> int:
    zone = validate_zone(args.zone)
    name = validate_vm_name(args.name)
    machine_type = validate_gcp_token(args.machine_type, "machine-type")
    disk_type = validate_gcp_token(args.disk_type, "disk-type")
    disk_size_gb = validate_disk_size_gb(args.disk_size_gb)
    network = validate_gcp_token(args.network, "network")
    tag = validate_gcp_token(args.tag, "tag")

    startup_script = build_startup_script(
        gui=args.gui,
        enable_cdp=args.enable_cdp,
        cdp_port=args.cdp_port,
        novnc_port=args.novnc_port,
        vnc_port=args.vnc_port,
        chrome_user=args.chrome_user,
        swap_gb=args.swap_gb,
        window_size=args.window_size,
        install_devtools_mcp=args.install_devtools_mcp,
        install_claude_code=args.install_claude_code,
    )

    with gcloud_env(args.sa_key_env) as ctx:
        project = resolve_project(args.project, ctx)
        existing_micro_count = 0
        if not args.dry_run:
            for inst in _list_instances(project, ctx.env):
                inst_zone = str(inst.get("zone", "")).rsplit("/", 1)[-1]
                inst_region = inst_zone.rsplit("-", 1)[0] if "-" in inst_zone else ""
                inst_mt = str(inst.get("machineType", "")).rsplit("/", 1)[-1]
                if inst_mt == "e2-micro" and inst_region in FREE_TIER_REGIONS:
                    existing_micro_count += 1
        cost = assess_cost(
            zone=zone,
            machine_type=machine_type,
            disk_type=disk_type,
            disk_size_gb=disk_size_gb,
            existing_e2_micro_count=existing_micro_count,
        )

        tmp_script_path: str | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w", suffix=".sh", prefix="agent-browser-startup-", delete=False, encoding="utf-8"
            ) as tf:
                tf.write(startup_script)
                tmp_script_path = tf.name

            cmd = [
                "gcloud",
                "compute",
                "instances",
                "create",
                name,
                "--project",
                project,
                "--zone",
                zone,
                f"--machine-type={machine_type}",
                f"--image-family={IMAGE_FAMILY}",
                f"--image-project={IMAGE_PROJECT}",
                f"--boot-disk-type={disk_type}",
                f"--boot-disk-size={disk_size_gb}GB",
                "--no-service-account",
                "--no-scopes",
                f"--network={network}",
                f"--tags={tag}",
                f"--labels=managed-by=gcp-agent-browser,gui-mode={args.gui}",
                f"--metadata-from-file=startup-script={tmp_script_path}",
                "--format=json",
            ]

            if args.dry_run:
                print(
                    json.dumps(
                        {
                            "dry_run": True,
                            "project_id": project,
                            "zone": zone,
                            "name": name,
                            "command": cmd,
                            "startup_script_bytes": len(startup_script),
                            "cost_assessment": cost,
                        },
                        indent=2,
                    )
                )
                return 0

            res = run_cmd(cmd, env=ctx.env)
            created = json.loads(res.stdout)
            inst = created[0] if isinstance(created, list) and created else created
            print(
                json.dumps(
                    {
                        "created": True,
                        "project_id": project,
                        "zone": zone,
                        "name": name,
                        "status": inst.get("status") if isinstance(inst, dict) else None,
                        "machine_type": machine_type,
                        "disk_type": disk_type,
                        "disk_size_gb": disk_size_gb,
                        "gui": args.gui,
                        "enable_cdp": args.enable_cdp,
                        "cost_assessment": cost,
                        "next_step": (
                            f"python3 {Path(__file__).name} wait-ready "
                            f"--project {project} --zone {zone} --name {name}"
                        ),
                    },
                    indent=2,
                )
            )
            return 0
        finally:
            if tmp_script_path and os.path.exists(tmp_script_path):
                os.unlink(tmp_script_path)


def cmd_wait_ready(args: argparse.Namespace) -> int:
    zone = validate_zone(args.zone)
    name = validate_vm_name(args.name)
    timeout = max(30, int(args.timeout))
    poll_interval = max(3, int(args.poll_interval))

    with gcloud_env(args.sa_key_env) as ctx:
        project = resolve_project(args.project, ctx)
        deadline = time.monotonic() + timeout
        last_error = ""
        attempts = 0
        check_cmd = _build_ssh_cmd(
            project,
            zone,
            name,
            ssh_mode=args.ssh_mode,
            command="test -f /var/lib/agent-browser/bootstrap-complete && sudo /usr/local/bin/agent-chrome-ctl status",
        )

        while True:
            attempts += 1
            proc = run_cmd(check_cmd, env=ctx.env, check=False)
            if proc.returncode == 0 and proc.stdout.strip():
                try:
                    status_json = json.loads(proc.stdout)
                except json.JSONDecodeError:
                    last_error = f"Non-JSON status output: {proc.stdout.strip()[:200]}"
                else:
                    if status_json.get("bootstrap_complete"):
                        print(
                            json.dumps(
                                {
                                    "ready": True,
                                    "attempts": attempts,
                                    "project_id": project,
                                    "zone": zone,
                                    "name": name,
                                    "guest_status": status_json,
                                },
                                indent=2,
                            )
                        )
                        return 0
                    last_error = "bootstrap_complete not true yet"
            else:
                last_error = (proc.stderr or proc.stdout or f"rc={proc.returncode}").strip()

            if time.monotonic() >= deadline:
                log_tail = ""
                tail_proc = run_cmd(
                    _build_ssh_cmd(
                        project,
                        zone,
                        name,
                        ssh_mode=args.ssh_mode,
                        command="tail -n 40 /var/log/agent-browser-bootstrap.log 2>/dev/null || true",
                    ),
                    env=ctx.env,
                    check=False,
                )
                if tail_proc.returncode == 0:
                    log_tail = tail_proc.stdout.strip()
                raise CommandError(
                    f"Timed out after {timeout}s waiting for {name} ({attempts} attempts). "
                    f"Last error: {last_error}\n{log_tail}"
                )
            time.sleep(poll_interval)


def cmd_status(args: argparse.Namespace) -> int:
    zone = validate_zone(args.zone)
    name = validate_vm_name(args.name)
    with gcloud_env(args.sa_key_env) as ctx:
        project = resolve_project(args.project, ctx)
        inst = _describe_instance(project, zone, name, ctx.env)
        if not inst:
            print(
                json.dumps(
                    {
                        "exists": False,
                        "project_id": project,
                        "zone": zone,
                        "name": name,
                    },
                    indent=2,
                )
            )
            return 0

        vm_status = str(inst.get("status", "UNKNOWN"))
        guest_status: dict[str, Any] | None = None
        guest_error: str | None = None
        if vm_status == "RUNNING":
            proc = run_cmd(
                _build_ssh_cmd(
                    project,
                    zone,
                    name,
                    ssh_mode=args.ssh_mode,
                    command="sudo /usr/local/bin/agent-chrome-ctl status",
                ),
                env=ctx.env,
                check=False,
            )
            if proc.returncode == 0:
                try:
                    guest_status = json.loads(proc.stdout)
                except json.JSONDecodeError:
                    guest_error = proc.stdout.strip()
            else:
                guest_error = (proc.stderr or proc.stdout).strip()

        print(
            json.dumps(
                {
                    "exists": True,
                    "project_id": project,
                    "zone": zone,
                    "name": name,
                    "vm_status": vm_status,
                    "machine_type": str(inst.get("machineType", "")).rsplit("/", 1)[-1],
                    "tags": (inst.get("tags") or {}).get("items", []),
                    "labels": inst.get("labels") or {},
                    "guest_status": guest_status,
                    "guest_error": guest_error,
                },
                indent=2,
            )
        )
        return 0


def cmd_cdp(args: argparse.Namespace) -> int:
    zone = validate_zone(args.zone)
    name = validate_vm_name(args.name)
    subcmd = {"on": "cdp-on", "off": "cdp-off", "status": "status"}[args.action]
    with gcloud_env(args.sa_key_env) as ctx:
        project = resolve_project(args.project, ctx)
        proc = run_cmd(
            _build_ssh_cmd(
                project,
                zone,
                name,
                ssh_mode=args.ssh_mode,
                command=f"sudo /usr/local/bin/agent-chrome-ctl {subcmd}",
            ),
            env=ctx.env,
        )
        try:
            data = json.loads(proc.stdout)
        except json.JSONDecodeError:
            data = {"raw": proc.stdout.strip()}
        print(json.dumps({"project_id": project, "zone": zone, "name": name, "action": args.action, "result": data}, indent=2))
        return 0


def cmd_connect_info(args: argparse.Namespace) -> int:
    zone = validate_zone(args.zone)
    name = validate_vm_name(args.name)
    novnc_port = validate_port(args.novnc_port, "novnc-port")
    cdp_port = validate_port(args.cdp_port, "cdp-port")

    with gcloud_env(args.sa_key_env) as ctx:
        project = resolve_project(args.project, ctx)
        vnc_password: str | None = None
        if args.fetch_vnc_password:
            proc = run_cmd(
                _build_ssh_cmd(
                    project,
                    zone,
                    name,
                    ssh_mode=args.ssh_mode,
                    command="sudo /usr/local/bin/agent-chrome-ctl vnc-password",
                ),
                env=ctx.env,
            )
            vnc_password = proc.stdout.strip()

    mcp_args = [
        "-y",
        "chrome-devtools-mcp@latest",
        f"--browser-url=http://127.0.0.1:{cdp_port}",
        "--no-usage-statistics",
    ]
    payload: dict[str, Any] = {
        "project_id": project,
        "zone": zone,
        "name": name,
        "gui": args.gui,
        "ssh_mode": args.ssh_mode,
        "novnc_tunnel_cmd": _format_ssh_display(
            project, zone, name, ssh_mode=args.ssh_mode, tunnel_args=["-N", "-L", f"{novnc_port}:127.0.0.1:{novnc_port}"]
        ),
        "novnc_url": f"http://127.0.0.1:{novnc_port}/vnc.html?resize=remote",
        "vnc_password_cmd": _format_ssh_display(
            project,
            zone,
            name,
            ssh_mode=args.ssh_mode,
            command="sudo /usr/local/bin/agent-chrome-ctl vnc-password",
        ),
        "vnc_password": vnc_password,
        "cdp_tunnel_cmd": _format_ssh_display(
            project, zone, name, ssh_mode=args.ssh_mode, tunnel_args=["-N", "-L", f"{cdp_port}:127.0.0.1:{cdp_port}"]
        ),
        "combined_tunnel_cmd": _format_ssh_display(
            project,
            zone,
            name,
            ssh_mode=args.ssh_mode,
            tunnel_args=[
                "-N",
                "-L",
                f"{novnc_port}:127.0.0.1:{novnc_port}",
                "-L",
                f"{cdp_port}:127.0.0.1:{cdp_port}",
            ],
        ),
        "chrome_devtools_mcp_enabled": args.enable_cdp,
        "chrome_devtools_mcp_config": {
            "mcpServers": {
                "chrome-devtools": {
                    "command": "npx",
                    "args": mcp_args,
                }
            }
        },
        "claude_code_add_mcp_cmd": (
            f"claude mcp add chrome-devtools -- npx {' '.join(mcp_args)}"
        ),
        "crd_setup_url": "https://remotedesktop.google.com/headless",
        "crd_switch_cmd": _format_ssh_display(
            project,
            zone,
            name,
            ssh_mode=args.ssh_mode,
            command="sudo /usr/local/bin/agent-chrome-ctl switch-gui crd",
        ),
        "interactive_ssh_cmd": _format_ssh_display(project, zone, name, ssh_mode=args.ssh_mode),
        "claude_extension_id": CLAUDE_EXTENSION_ID,
    }
    print(json.dumps(payload, indent=2))
    return 0


def cmd_start_stop(args: argparse.Namespace, verb: str) -> int:
    zone = validate_zone(args.zone)
    name = validate_vm_name(args.name)
    with gcloud_env(args.sa_key_env) as ctx:
        project = resolve_project(args.project, ctx)
        run_cmd(
            ["gcloud", "compute", "instances", verb, name, "--project", project, "--zone", zone, "--quiet"],
            env=ctx.env,
        )
        print(json.dumps({"action": verb, "project_id": project, "zone": zone, "name": name}, indent=2))
        return 0


def cmd_destroy(args: argparse.Namespace) -> int:
    zone = validate_zone(args.zone)
    name = validate_vm_name(args.name)
    tag = validate_gcp_token(args.tag, "tag")
    with gcloud_env(args.sa_key_env) as ctx:
        project = resolve_project(args.project, ctx)
        deleted_vm = False
        if _describe_instance(project, zone, name, ctx.env) is not None:
            run_cmd(
                [
                    "gcloud",
                    "compute",
                    "instances",
                    "delete",
                    name,
                    "--project",
                    project,
                    "--zone",
                    zone,
                    "--quiet",
                ],
                env=ctx.env,
            )
            deleted_vm = True

        deleted_firewalls: list[str] = []
        skipped_firewalls: str | None = None
        if args.cleanup_firewalls:
            remaining = [
                inst
                for inst in _list_instances(project, ctx.env)
                if tag in ((inst.get("tags") or {}).get("items") or [])
            ]
            if remaining:
                skipped_firewalls = f"{len(remaining)} instance(s) still carry tag {tag!r}"
            else:
                firewalls = _list_firewalls(project, ctx.env)
                for rule in (IAP_ALLOW_RULE, PUBLIC_DENY_RULE):
                    if rule in firewalls:
                        run_cmd(
                            [
                                "gcloud",
                                "compute",
                                "firewall-rules",
                                "delete",
                                rule,
                                "--project",
                                project,
                                "--quiet",
                            ],
                            env=ctx.env,
                        )
                        deleted_firewalls.append(rule)

        print(
            json.dumps(
                {
                    "deleted_vm": deleted_vm,
                    "project_id": project,
                    "zone": zone,
                    "name": name,
                    "deleted_firewalls": deleted_firewalls,
                    "skipped_firewalls_reason": skipped_firewalls,
                },
                indent=2,
            )
        )
        return 0


def _add_common_vm_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("--project", help="GCP project ID (defaults to active gcloud project or SA key project_id).")
    p.add_argument("--zone", default=DEFAULT_ZONE, help=f"GCP zone (default: {DEFAULT_ZONE}).")
    p.add_argument("--name", default=DEFAULT_VM_NAME, help=f"VM instance name (default: {DEFAULT_VM_NAME}).")
    p.add_argument(
        "--sa-key-env",
        default=DEFAULT_SA_KEY_ENV,
        help=f"Env var holding service account JSON when gcloud is unauthenticated (default: {DEFAULT_SA_KEY_ENV}).",
    )


def _add_startup_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("--gui", choices=("novnc", "crd"), default="novnc", help="Remote GUI mode (default: novnc).")
    p.add_argument("--enable-cdp", action="store_true", help="Bind Chrome CDP strictly to 127.0.0.1:cdp-port.")
    p.add_argument("--cdp-port", type=int, default=DEFAULT_CDP_PORT, help=f"CDP localhost port (default: {DEFAULT_CDP_PORT}).")
    p.add_argument("--novnc-port", type=int, default=DEFAULT_NOVNC_PORT, help=f"noVNC localhost port (default: {DEFAULT_NOVNC_PORT}).")
    p.add_argument("--vnc-port", type=int, default=DEFAULT_VNC_PORT, help=f"VNC localhost port (default: {DEFAULT_VNC_PORT}).")
    p.add_argument("--chrome-user", default=DEFAULT_CHROME_USER, help=f"Dedicated Linux user for Chrome (default: {DEFAULT_CHROME_USER}).")
    p.add_argument("--swap-gb", type=int, default=DEFAULT_SWAP_GB, help=f"Swapfile size in GB (default: {DEFAULT_SWAP_GB}).")
    p.add_argument("--window-size", default=DEFAULT_WINDOW_SIZE, help=f"Virtual screen and Chrome window size (default: {DEFAULT_WINDOW_SIZE}).")
    p.add_argument("--install-devtools-mcp", action="store_true", help="Also install Node 22 + chrome-devtools-mcp on the VM.")
    p.add_argument("--install-claude-code", action="store_true", help="Also install tmux + Claude Code CLI for chrome-user on the VM.")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Manage GCP micro VMs for signed-in Chrome agents.")
    sub = parser.add_subparsers(dest="subcommand", required=True)

    p_inspect = sub.add_parser("inspect", help="Inspect gcloud auth, APIs, VMs, firewalls, and free-tier cost.")
    _add_common_vm_args(p_inspect)
    p_inspect.add_argument("--machine-type", default=DEFAULT_MACHINE_TYPE)
    p_inspect.add_argument("--disk-type", default=DEFAULT_DISK_TYPE)
    p_inspect.add_argument("--disk-size-gb", type=int, default=DEFAULT_DISK_SIZE_GB)
    p_inspect.add_argument("--tag", default=DEFAULT_TAG)

    p_render = sub.add_parser("render-startup", help="Render the Debian 13 VM bootstrap script.")
    _add_startup_args(p_render)
    p_render.add_argument("--output", help="Write rendered startup script to path instead of stdout.")

    p_net = sub.add_parser("ensure-network", help="Enable Compute/IAP APIs and configure IAP-only firewall rules.")
    p_net.add_argument("--project", help="GCP project ID.")
    p_net.add_argument("--network", default=DEFAULT_NETWORK)
    p_net.add_argument("--tag", default=DEFAULT_TAG)
    p_net.add_argument("--no-lockdown-public-ssh", action="store_true", help="Skip creating public SSH/RDP deny rule.")
    p_net.add_argument("--no-enable-apis", action="store_true", help="Skip enabling compute/iap APIs.")
    p_net.add_argument("--dry-run", action="store_true")
    p_net.add_argument("--sa-key-env", default=DEFAULT_SA_KEY_ENV)

    p_create = sub.add_parser("create", help="Provision the GCP VM.")
    _add_common_vm_args(p_create)
    _add_startup_args(p_create)
    p_create.add_argument("--machine-type", default=DEFAULT_MACHINE_TYPE)
    p_create.add_argument("--disk-type", default=DEFAULT_DISK_TYPE)
    p_create.add_argument("--disk-size-gb", type=int, default=DEFAULT_DISK_SIZE_GB)
    p_create.add_argument("--network", default=DEFAULT_NETWORK)
    p_create.add_argument("--tag", default=DEFAULT_TAG)
    p_create.add_argument("--dry-run", action="store_true")

    p_wait = sub.add_parser("wait-ready", help="Wait for VM bootstrap completion over SSH.")
    _add_common_vm_args(p_wait)
    p_wait.add_argument("--timeout", type=int, default=1500)
    p_wait.add_argument("--poll-interval", type=int, default=15)
    p_wait.add_argument("--ssh-mode", choices=("iap", "direct"), default="iap")

    p_status = sub.add_parser("status", help="Inspect VM instance and in-guest Chrome status.")
    _add_common_vm_args(p_status)
    p_status.add_argument("--ssh-mode", choices=("iap", "direct"), default="iap")

    p_cdp = sub.add_parser("cdp", help="Enable, disable, or check Chrome CDP on the VM.")
    _add_common_vm_args(p_cdp)
    p_cdp.add_argument("--action", choices=("on", "off", "status"), required=True)
    p_cdp.add_argument("--ssh-mode", choices=("iap", "direct"), default="iap")

    p_conn = sub.add_parser("connect-info", help="Output SSH tunnel, GUI, and MCP connection details.")
    _add_common_vm_args(p_conn)
    p_conn.add_argument("--gui", choices=("novnc", "crd"), default="novnc")
    p_conn.add_argument("--enable-cdp", action="store_true")
    p_conn.add_argument("--novnc-port", type=int, default=DEFAULT_NOVNC_PORT)
    p_conn.add_argument("--cdp-port", type=int, default=DEFAULT_CDP_PORT)
    p_conn.add_argument("--ssh-mode", choices=("iap", "direct"), default="iap")
    p_conn.add_argument("--fetch-vnc-password", action="store_true")

    p_start = sub.add_parser("start", help="Start a stopped VM.")
    _add_common_vm_args(p_start)

    p_stop = sub.add_parser("stop", help="Stop a running VM.")
    _add_common_vm_args(p_stop)

    p_destroy = sub.add_parser("destroy", help="Delete the VM (and optionally unused firewall rules).")
    _add_common_vm_args(p_destroy)
    p_destroy.add_argument("--tag", default=DEFAULT_TAG)
    p_destroy.add_argument("--cleanup-firewalls", action="store_true")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        cmd = args.subcommand
        if cmd == "inspect":
            return cmd_inspect(args)
        if cmd == "render-startup":
            return cmd_render_startup(args)
        if cmd == "ensure-network":
            return cmd_ensure_network(args)
        if cmd == "create":
            return cmd_create(args)
        if cmd == "wait-ready":
            return cmd_wait_ready(args)
        if cmd == "status":
            return cmd_status(args)
        if cmd == "cdp":
            return cmd_cdp(args)
        if cmd == "connect-info":
            return cmd_connect_info(args)
        if cmd == "start":
            return cmd_start_stop(args, "start")
        if cmd == "stop":
            return cmd_start_stop(args, "stop")
        if cmd == "destroy":
            return cmd_destroy(args)
        parser.error(f"Unknown subcommand: {cmd}")
        return 2
    except (ValidationError, CommandError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
