# GCP Agent Browser — Architecture & Operations Reference

Detailed reference for the `gcp-agent-browser` skill.

## Architecture Overview

```
Local Laptop / Agent Host
  ├─ gcloud compute ssh --tunnel-through-iap
  │    ├─ -L 6080:127.0.0.1:6080  ──▶  websockify + noVNC ──▶ Xtigervnc (:1, VncAuth) + Openbox
  │    └─ -L 9222:127.0.0.1:9222  ──▶  google-chrome-stable (--user-data-dir=~/.agent-chrome-profile)
  │
  └─ chrome-devtools-mcp (--browser-url=http://127.0.0.1:9222)

GCP VM (Debian 13, e2-micro, --no-service-account --no-scopes)
  ├─ Memory: 4 GB /swapfile (+ best-effort 512 MB zram) & --no-install-recommends packages
  ├─ Chrome Managed Policy: /etc/opt/chrome/policies/managed/agent-browser.json
  │    ├─ Claude in Chrome extension (fcoeoabgfenejglbffodgkkbkcdhcgfn, normal_installed + force_pinned)
  │    ├─ Google Password Manager + Chrome Sync enabled (excludes extensions/apps/themes/tabs via SyncTypesListDisabled for e2-micro RAM)
  │    └─ Memory Saver (HighEfficiencyModeEnabled: true)
  └─ Claude extension ──wss://bridge.claudeusercontent.com──▶ Claude Duet / Claude Code
```

Why official `google-chrome-stable` (not `chromium`):
- Anthropic's `bridge.claudeusercontent.com` blocks non-Chrome Chromium builds.
- Google Chrome Sync and built-in Google Password Manager require official Google Chrome builds.
- Chrome 136+ rejects `--remote-debugging-port` on the default profile directory; `agent-chrome-launch` always uses a dedicated non-default `--user-data-dir` (`/home/<user>/.agent-chrome-profile`).

## Cost & Always Free Eligibility

Google Cloud Always Free includes (per billing account, per month):
- **1 non-preemptible `e2-micro`** across `us-west1`, `us-central1`, or `us-east1`
- **30 GB-months** of `pd-standard` persistent disk (NOT `pd-balanced`)
- **1 GB** outbound network egress (excluding China/Australia)

Important caveats:
1. **External IPv4 address**: Running standard VMs with an external IPv4 address incur roughly **\$0.005/hr (~\$3.65/month)** while running.
2. **Pooled instance-hours across regions**: GCP meters Always Free `e2-micro` usage by combined runtime hours across `us-west1`, `us-central1`, and `us-east1` (equal to total hours in the month). Part-time `e2-micro` VMs share that free pool, while running multiple `e2-micro` VMs simultaneously exceeds it (billed around ~\$0.0084/hr for overage).
3. **Stopping the VM & disk GB-months**: `vm_helper.py stop` halts compute and ephemeral external IPv4 charges while preserving `/home/<user>/.agent-chrome-profile` on disk. Note that `pd-standard` disk storage accrues continuously even while stopped, so keep combined `pd-standard` disks across Always Free VMs at or below 30 GB total (e.g., `--disk-size-gb 15` if sharing with another 15 GB VM) to stay within the `30 GB-months` free allowance.
4. **Memory sizing (`e2-micro` vs `e2-small`)**: `e2-micro` has 1 GB RAM + 2 shared vCPUs. Bootstrap configures a 4 GB `/swapfile` (`vm.swappiness=40`) before installing packages and enables Chrome Memory Saver. For heavy multi-tab workflows or concurrent on-VM Node/Claude Code usage, choose `--machine-type e2-small` (2 GB RAM, paid).

## Security Model & Tradeoffs

- **Dedicated Google account**: Create a separate Google account for the agent browser and share only the logins/vault entries you intend personal agents to use. Never sync your primary Google account holding banking or root cloud credentials.
- **Zero GCP IAM inside VM**: VMs launch with `--no-service-account --no-scopes`, preventing compromised web sessions or extensions from querying GCE metadata tokens.
- **IAP-only SSH ingress**: `ensure-network` creates two tag-scoped (`agent-browser-vm`) firewall rules:
  - `agent-browser-allow-iap-ssh` (priority `900`, allow `tcp:22` from `35.235.240.0/20`)
  - `agent-browser-deny-public-ingress` (priority `1000`, deny `tcp:22,tcp:3389` from `0.0.0.0/0`)
  Other VMs without the `agent-browser-vm` tag are unaffected.
- **Loopback-only listeners**: VNC (`5901`), noVNC (`6080`), and optional CDP (`9222`) bind strictly to `127.0.0.1` — never `0.0.0.0`.
- **VNC authentication**: Even though noVNC binds to `127.0.0.1`, a random 8-character password (`VncAuth`) protects against cross-origin/local WebSocket SSRF from pages loaded inside Chrome.
- **CDP hardening**: When `--enable-cdp` is active, Chrome binds `--remote-debugging-address=127.0.0.1` without `--remote-allow-origins=*`, `--enable-automation`, or `--no-sandbox`. Toggle CDP off anytime with `vm_helper.py cdp --action off`.
- **Unattended password store (`--password-store=basic`)**: Allows Chrome to restart automatically across reboots without blocking on a GNOME Keyring modal. This means Chrome's local cookie/password database relies on Linux user isolation (`0700` home/profile permissions) and GCP disk encryption rather than a separate keyring passphrase.

## Chrome Remote Desktop Setup

If you created the VM with `--gui crd` (or switched using `sudo /usr/local/bin/agent-chrome-ctl switch-gui crd`):

1. Connect to the VM via IAP SSH (`connect-info` prints `interactive_ssh_cmd`).
2. In your local browser, visit `https://remotedesktop.google.com/headless`, click **Begin** → **Next** → **Authorize**, and copy the **Debian Linux** setup command.
3. On the VM (from your SSH login shell, which has `sudo`), prefix the copied command with `sudo` and add `--user-name=agentbrowser` (for example: `sudo DISPLAY= /opt/google/chrome-remote-desktop/start-host --user-name=agentbrowser --code="..." --redirect-url="..." --name=$(hostname)`), then choose a 6+ digit PIN when prompted.
4. Connect anytime from `https://remotedesktop.google.com/access` (desktop or mobile) to sign in, approve 2FA prompts, or solve CAPTCHAs.

`/etc/chrome-remote-desktop-session` runs `/usr/local/bin/agent-crd-session`, which starts `openbox` and supervises `/usr/local/bin/agent-chrome-launch` on CRD's virtual display so Chrome restarts cleanly on `agent-chrome-ctl cdp-on|cdp-off|restart`.

## `chrome-devtools-mcp` Client Configuration

After opening the IAP tunnel (`gcloud compute ssh <name> --project <project> --zone <zone> --tunnel-through-iap -- -N -L 9222:127.0.0.1:9222`):

### Claude Code CLI
```bash
claude mcp add chrome-devtools -- npx -y chrome-devtools-mcp@latest --browser-url=http://127.0.0.1:9222 --no-usage-statistics
```

### Generic MCP JSON (`.mcp.json`, Cursor, Antigravity)
```json
{
  "mcpServers": {
    "chrome-devtools": {
      "command": "npx",
      "args": [
        "-y",
        "chrome-devtools-mcp@latest",
        "--browser-url=http://127.0.0.1:9222",
        "--no-usage-statistics"
      ]
    }
  }
}
```

## Troubleshooting

- **"This browser or app may not be secure" during Google Sign-In**: Google blocks sign-in when `--remote-debugging-port` is active. Run `vm_helper.py cdp --action off`, sign into Google Chrome, then run `vm_helper.py cdp --action on`.
- **Claude extension not connected to Claude Duet / Claude Code**: Confirm Chrome is running (`vm_helper.py status`), check that the extension is signed into the exact same `claude.ai` account and organization, and verify outbound HTTPS/WSS to `bridge.claudeusercontent.com` is allowed. If the extension service worker went idle, click the extension icon or restart Chrome (`sudo /usr/local/bin/agent-chrome-ctl restart`).
- **Extension missing immediately after boot**: Chrome downloads extensions asynchronously on first launch. Wait 30–60 seconds and re-check `vm_helper.py status` (`claude_extension_installed: true`). Inspect Chrome policies at `chrome://policy` inside the VM GUI.
- **Bootstrap taking long or failing on `e2-micro`**: Check `/var/log/agent-browser-bootstrap.log` on the VM via IAP SSH. Ensure `/swapfile` is active (`swapon --show`).
- **Stale profile lock after abrupt reboot**: `agent-chrome-launch` automatically removes `SingletonLock`, `SingletonSocket`, and `SingletonCookie` when no Chrome process is using `$USER_DATA_DIR`.
