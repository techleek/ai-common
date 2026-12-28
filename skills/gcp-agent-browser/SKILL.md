---
name: gcp-agent-browser
description: Provision and manage an always-on GCP micro VM running signed-in Google Chrome with Google Password Manager sync, the Claude in Chrome extension (for Claude Duet and Claude Code), and optional chrome-devtools-mcp or remote Claude Code CLI. Use when setting up or managing a cloud browser VM on Google Cloud for personal AI agents.
---

# GCP Agent Browser (`gcp-agent-browser`)

Provision and manage a hardened, always-on Google Cloud `e2-micro` VM (Debian 13) running official Google Chrome with a persistent profile, Google Password Manager sync, the **Claude in Chrome** extension (`fcoeoabgfenejglbffodgkkbkcdhcgfn`), and optional localhost-tunneled `chrome-devtools-mcp` and/or on-VM Claude Code CLI (`claude remote-control`).

`SKILL_DIR` below means the directory containing this `SKILL.md` (for example `~/.agents/skills/gcp-agent-browser`, `~/.claude/skills/gcp-agent-browser`, or `~/.gemini/skills/gcp-agent-browser`). Run all helper commands as:

```bash
python3 SKILL_DIR/scripts/vm_helper.py <subcommand> ...
```

Read [`references/architecture.md`](references/architecture.md) on demand for cost breakdowns, security boundaries, Chrome Remote Desktop setup, MCP client snippets, and troubleshooting.

## Step 0 — Inspect GCP environment & cost check

Run `inspect` first to verify `gcloud` authentication (`gcloud` active account or `$GCP_SA_KEY_JSON` service-account env var), enabled APIs, existing VMs, firewall rules, and Always Free eligibility:

```bash
python3 SKILL_DIR/scripts/vm_helper.py inspect --zone us-west1-b --name agent-browser-vm
```

Review the JSON output before proceeding:

- **Authentication (`auth_mode`)**: Uses an active `gcloud` login (`gcloud-active`) or isolated temporary config via `$GCP_SA_KEY_JSON` (`sa-env`, configurable with `--sa-key-env`). If `none`, ask the user to run `gcloud auth login` or configure `$GCP_SA_KEY_JSON`.
- **Always Free tier caveats**:
  - Covers combined `e2-micro` compute hours equal to one month (across `us-west1`, `us-central1`, and `us-east1`), `30 GB-months` of `pd-standard` disk, and `1 GB` outbound egress per billing account.
  - Check `free_tier_e2_micro_instances` and `cost_assessment.warnings`: multiple `e2-micro` VMs share that monthly instance-hour pool (if they aren't all running 24/7, remaining hours are free), while combined `pd-standard` disk space over 30 GB accrues continuously even when stopped.
  - Running VMs with an external IPv4 address incur **~$0.005/hr (~$3.65/month)**. Stopping the VM halts compute and external IP charges while keeping the signed-in Chrome profile on disk.

## Step 1 — Confirm configuration

Propose sensible defaults from `inspect` and confirm only choices that differ or add optional components:

1. **GCP project & zone**: Default `--zone us-west1-b` (Always Free region), `--name agent-browser-vm`.
2. **Machine size & disk**: Default `--machine-type e2-micro` (1 GB RAM + 4 GB swapfile + Memory Saver) and `--disk-type pd-standard --disk-size-gb 30`. Suggest `--machine-type e2-small` (2 GB RAM, paid) only if the user expects heavy multi-tab browser workflows.
3. **Interactive GUI mode (`--gui`)**:
   - **`novnc` (default, lightest)**: TigerVNC + Openbox + noVNC bound strictly to `127.0.0.1:6080` and accessed via IAP SSH tunnel (`VncAuth` password protected).
   - **`crd` (optional)**: Chrome Remote Desktop, convenient for approving 2FA/CAPTCHAs from a phone or browser without SSH. Can also be switched later with `agent-chrome-ctl switch-gui crd|novnc`.
4. **Optional `chrome-devtools-mcp` (`--enable-cdp`)**: Disabled by default (`CDP_ENABLED=0`). Enable with `--enable-cdp` to bind Chrome DevTools Protocol strictly to `127.0.0.1:9222` using a dedicated non-default `--user-data-dir`. Add `--install-devtools-mcp` only if running `chrome-devtools-mcp` directly on the VM rather than over an IAP SSH tunnel.
5. **Optional on-VM Claude Code (`--install-claude-code`)**: Installs `tmux` and the Claude Code CLI for running `claude remote-control` on the VM alongside Chrome.

## Step 2 — Ensure IAP network lockdown & create the VM

1. Enable `compute.googleapis.com` and `iap.googleapis.com`, and create tag-scoped (`agent-browser-vm`) firewall rules allowing SSH only from IAP (`35.235.240.0/20`) while denying public SSH/RDP (`0.0.0.0/0` tcp `22,3389`):

```bash
python3 SKILL_DIR/scripts/vm_helper.py ensure-network --project "<PROJECT_ID>"
```

2. Create the VM (`--no-service-account --no-scopes`, Debian 13, `pd-standard` 30 GB, 4 GB swapfile, official `google-chrome-stable`, managed policy for Chrome Sync / Google Password Manager / Claude extension):

```bash
python3 SKILL_DIR/scripts/vm_helper.py create \
  --project "<PROJECT_ID>" \
  --zone us-west1-b \
  --name agent-browser-vm \
  --gui novnc \
  [--enable-cdp] \
  [--install-devtools-mcp] \
  [--install-claude-code]
```

3. Wait for bootstrap completion over IAP SSH (typically 7–12 minutes on `e2-micro` due to shared CPU burst limits, or 2–4 minutes on `e2-small`):

```bash
python3 SKILL_DIR/scripts/vm_helper.py wait-ready \
  --project "<PROJECT_ID>" \
  --zone us-west1-b \
  --name agent-browser-vm \
  --timeout 1500
```

4. Confirm `bootstrap_complete: true`, `chrome_running: true`, `policy_installed: true`, and `claude_extension_installed: true` (wait ~30–60s and re-run `status` if Chrome is still finishing initial extension download under `normal_installed`).

## Step 3 — Sign in interactively (Chrome + Password Manager + Claude)

Fetch exact connection instructions and (if using `novnc`) the generated VNC password:

```bash
python3 SKILL_DIR/scripts/vm_helper.py connect-info \
  --project "<PROJECT_ID>" \
  --zone us-west1-b \
  --name agent-browser-vm \
  --gui novnc \
  [--enable-cdp] \
  --fetch-vnc-password
```

Guide the user through the one-time interactive sign-in:

1. **Open the VM desktop**:
   - **`novnc` mode**: Run the printed `novnc_tunnel_cmd` locally, open `http://127.0.0.1:6080/vnc.html?resize=remote`, click **Connect**, and enter `vnc_password`.
   - **`crd` mode**: Follow [`references/architecture.md`](references/architecture.md#chrome-remote-desktop-setup) (`https://remotedesktop.google.com/headless`) over SSH (`interactive_ssh_cmd`) to authorize the VM under `agentbrowser`.
2. **Sign into Google Chrome (Password Manager Sync)**:
   - Strongly recommend using a **dedicated Google account** scoped to agent workflows (never the user's primary Google account holding all personal/banking credentials).
   - Turn on Chrome Sync so **Google Password Manager** syncs saved logins to the VM profile.
   - **If Google shows *"This browser or app may not be secure"* and `--enable-cdp` is on**: temporarily run `vm_helper.py cdp --action off`, complete Google Sign-In in Chrome, then run `vm_helper.py cdp --action on`.
3. **Sign into the Claude in Chrome extension**:
   - Click the pinned **Claude** extension icon on Chrome's toolbar, sign into `claude.ai` (matching the exact account and organization used by Claude Duet / Claude Code), and approve initial permissions.
4. **Sign into target sites (or let Google Password Manager autofill)**:
   - Open key sites once or test autofill from Google Password Manager so active sessions and cookies persist in `/home/agentbrowser/.agent-chrome-profile`.

## Step 4 — Connect personal agents

- **Claude Duet & Claude Code (`--chrome`)**: Once the **Claude in Chrome** extension is signed into the same `claude.ai` account and organization, Chrome stays connected through Anthropic's WebSocket bridge (`wss://bridge.claudeusercontent.com`) as long as the VM is running. If `--install-claude-code` was used, SSH in as `agentbrowser` inside `tmux` and run `claude` (`/login`) followed by `claude --chrome` or `claude remote-control`.
- **Optional `chrome-devtools-mcp`**: Keep CDP enabled (`vm_helper.py cdp --action on`), open the IAP SSH tunnel (`cdp_tunnel_cmd` or `combined_tunnel_cmd`), and configure the client with `chrome_devtools_mcp_config` (pointing `--browser-url=http://127.0.0.1:9222`).

## Step 5 — Lifecycle & ongoing management

- **Health check**: `python3 SKILL_DIR/scripts/vm_helper.py status --project "<PROJECT_ID>" --zone us-west1-b --name agent-browser-vm`
- **Toggle CDP anytime**: `python3 SKILL_DIR/scripts/vm_helper.py cdp --project "<PROJECT_ID>" --zone us-west1-b --name agent-browser-vm --action on|off|status`
- **Pause / resume billing while keeping profile**: `vm_helper.py stop ...` / `vm_helper.py start ...`
- **Delete VM (and unused firewalls)**: `python3 SKILL_DIR/scripts/vm_helper.py destroy --project "<PROJECT_ID>" --zone us-west1-b --name agent-browser-vm --cleanup-firewalls`
