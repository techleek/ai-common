# `agent-context` Configuration & Troubleshooting Reference

On-demand reference for customizing `.context/config.toml`, GitHub repository settings, harness projections, MCP integration, and session gates.

## 1. Discussion Mediums & Author Trust

Configured in `.context/config.toml` under `[medium]`:

- **`github-issues`** (default for GitHub repos): Stores proposals and comments as issues labeled `agent-context` + `domain:<name>`. Needs standard repository issue permissions.
- **`github-discussions`**: Stores threads via GitHub GraphQL in `discussion_category = "Agent Context"`. Requires GitHub Discussions enabled in repo settings (falls back to the first available category if `"Agent Context"` does not exist yet).
- **`local`**: Stores threads in `.context/discussions.json` (no network or GitHub account needed). Suitable for offline testing or non-GitHub repos.
- **`mcp`**: Connects `ctx` CLI and `ctx curate` to any external message-board MCP server over Streamable HTTP (`mcp_url`) or local stdio (`mcp_command`):
  ```toml
  [medium]
  type = "mcp"
  mcp_url = "https://board.example.com/mcp?board=owner/repo"
  # Optional auth & custom headers (supports ${ENV_VAR} expansion):
  # mcp_auth_env = "CTX_BOARD_TOKEN"
  # mcp_enforces_author_trust = true
  # [medium.mcp_headers]
  # X-Tenant = "${CTX_TENANT}"
  ```
  Or point `mcp_command = ["ctx", "mcp", "--board-only", "--medium", "github-issues"]` at a local stdio board server. To migrate existing threads from another medium and remap `.context/state.json`, run `ctx migrate --from github-issues --to mcp --to-mcp-url "<url>" --dry-run` (then without `--dry-run`).

### Author Trust Filtering

For `github-issues` and `github-discussions` (and `mcp` when `mcp_enforces_author_trust = true`), curation ignores contributions from untrusted authors:

```toml
[medium]
trusted_associations = ["OWNER", "MEMBER", "COLLABORATOR"]
trusted_users = ["my-ci-bot[bot]"]  # extra GitHub logins, matched case-insensitively
```

If you add a trusted login later, run `ctx curate --full` to re-scan previously ignored threads. The `local` medium (and `mcp` with `mcp_enforces_author_trust = false`) trusts all entries.

## 2. GitHub Repository Settings Checklist

When `.github/workflows/context-curate.yml` and `.github/workflows/context-validate.yml` are enabled, configure these in **GitHub → Settings**:

1. **Workflow & PR permissions** (**Settings → Actions → General → Workflow permissions**):
   - Automated with `install_helper.py enable-actions-pr --repo-root .` (after user confirmation) when `gh` has repository admin access (`Administration: Read and write` / `repo` scope). When default permissions are `read`, it preserves `read` and enables **Allow GitHub Actions to create and approve pull requests** idempotently. If default permissions are currently `write`, it refuses unless you pass `--set-read-default` (recommended: switches default permissions to `read` while enabling PR creation) or `--allow-write-default`. Note that organization or enterprise policies (HTTP `409`) may lock this setting.
   - Manual fallback: keep **Read repository contents and packages permissions** as the repository default (do **not** grant repository-wide Read and write permissions; `context-curate.yml` already declares explicit `contents: write` / `pull-requests: write`, and `post-init` adds `permissions: contents: read` to `context-validate.yml`) and check **Allow GitHub Actions to create and approve pull requests** (if blocked, request an organization/enterprise admin to allow Actions PR creation).
2. **LLM provider secret** (**Settings → Secrets and variables → Actions**):
   - Automated with `install_helper.py sync-llm-secret --repo-root .` (after user confirmation) when `gh` is available: reads `[llm] provider` from `.context/config.toml` when `--repo-root` is in use (skipping `heuristic`, honoring an explicit provider), checks both repository secrets and repository-accessible organization secrets (`repos/{owner}/{repo}/actions/organization-secrets`), and otherwise syncs the first confirmed key from the environment. In `--provider auto`, only `ANTHROPIC_API_KEY`, `OPENAI_API_KEY`, and `GEMINI_API_KEY` are scanned (pass `--provider gemini` explicitly to map `GOOGLE_API_KEY` → `GEMINI_API_KEY`, or pass `--force` to add/overwrite). Exits with code `3` and prints direct key-creation URLs when no key is available anywhere (`1` on `gh`/API errors).
   - First-time key setup (if no key is configured on the repo/org or in the environment, and `[llm] provider` is not `heuristic`): create a key at **Google Gemini** (`https://aistudio.google.com/apikey`, free tier available), **Anthropic** (`https://console.anthropic.com/settings/keys`), or **OpenAI** (`https://platform.openai.com/api-keys`). In cloud sessions with secure credential prompts, save it as a **raw** environment variable (never proxy-swapped HTTP header secrets or chat paste) and re-run `sync-llm-secret`; in local CLI sessions, run `gh secret set <KEY> --repo <owner/repo> --app actions` (prompts with hidden input) or `export <KEY>=...` in your shell and re-run `sync-llm-secret`.
   - If none is set and the user opts to skip key creation, `auto` falls back to zero-LLM `heuristic` mode (deterministic synthesis without LLM condensation).
3. **Private `agent-context` install secret** (when `techleek/agent-context` is private and `post-init --private-source-secret AGENT_CONTEXT_TOKEN` was used):
   - Create a fine-grained PAT with read-only **Contents** access to `techleek/agent-context`.
   - Save it as `AGENT_CONTEXT_TOKEN` in the target repo's Actions secrets (either via `install_helper.py sync-ci-secret` when `$AGENT_CONTEXT_TOKEN` is in your environment, or manually in GitHub Actions secrets).
   - Both workflows pin the source ref once in workflow-level `env: AGENT_CONTEXT_REF` and replace the upstream `Install agent-context CLI` step (and any legacy inline `extraHeader` clone script) with a 3-step checkout-and-install block:
     1. `Check agent-context CLI token` (checks `secrets.AGENT_CONTEXT_TOKEN`; on `context-validate.yml`, fork PRs emit a `::notice::` and `installed=false` while non-fork PRs, `push` runs, and `context-curate.yml` fail fast with `::error::` and `exit 1`).
     2. `Checkout agent-context CLI` using pinned `actions/checkout` (`repository`, `ref: ${{ env.AGENT_CONTEXT_REF }}`, `token: ${{ secrets.AGENT_CONTEXT_TOKEN }}`, `path: .agent-context-cli-src`, `persist-credentials: false`) without running PR-checked-in scripts.
     3. `Install agent-context CLI` (no secrets in `env`, `trap 'rm -rf .agent-context-cli-src' EXIT`, `pip install --quiet ./.agent-context-cli-src[/<subdir>]`).
4. **Supply-chain pinning & input hardening for privileged CI workflows (recommended)**:
   - `context-curate.yml` runs with `contents: write`, `pull-requests: write`, and LLM secrets. Run `install_helper.py post-init --pin` (resolves `HEAD` via `git ls-remote` using `$AGENT_CONTEXT_TOKEN` when private) or pass `--install-source git+https://github.com/techleek/agent-context.git@<commit-sha>` to pin both workflows (`AGENT_CONTEXT_SOURCE` or `AGENT_CONTEXT_REF`) and `.agents/skills/agent-context/scripts/ctx` to an immutable commit SHA.
   - `install_helper.py post-init` also hardens workflows by adding `concurrency: group: context-curate` serialization and moving `${{ inputs.provider }}` and `${{ inputs.dry_run }}` into step `env:` (`INPUT_PROVIDER` / `INPUT_DRY_RUN`) in `context-curate.yml`, adding `permissions: contents: read` and checkout `persist-credentials: false` on `context-validate.yml`, and (when `--check-hooks` is passed or upstream `>=0.2.0` generated workflows are used) running static `ctx validate --check-anchors --check-hooks`.

### Avoiding Per-Repo Secret Copy-Paste

GitHub personal accounts do not support account-wide Actions secrets. Options to avoid copying `AGENT_CONTEXT_TOKEN` or LLM API keys manually into each new repository:

- **Sync automatically from stored environment variables**: Store the secret once (password manager, macOS Keychain, or a raw environment secret in cloud agent sessions) and run `install_helper.py sync-ci-secret --repo-root .` (for `AGENT_CONTEXT_TOKEN`) and `install_helper.py sync-llm-secret --repo-root .` (`ANTHROPIC_API_KEY`, `OPENAI_API_KEY`, or `GEMINI_API_KEY`; pass `--provider gemini` to map `GOOGLE_API_KEY` → `GEMINI_API_KEY`). Both check repository and organization Actions secrets first and pipe values to `gh secret set` over stdin. Note that cloud agent environments require a **raw** environment variable rather than a proxy-swapped HTTP header secret because `git` uses base64 Basic auth and `gh secret set` encrypts values client-side before uploading.
- **GitHub Organization secrets**: If your repositories live in a GitHub Organization, configure `AGENT_CONTEXT_TOKEN` and shared LLM API keys once at the organization level (on GitHub Free for Organizations, org secrets are accessible only to **public** repos; **private** org repos require Team or Enterprise).
- **Make `agent-context` public (zero-PAT)**: Publishing `techleek/agent-context` publicly (or releasing a public wheel) removes `AGENT_CONTEXT_TOKEN` from CI, cloud VMs, and `.agents/skills/agent-context/scripts/ctx`, and prevents `context-validate.yml` failures on fork PRs against public target repos (since GitHub withholds repository secrets from fork PRs).

## 3. Harness Projections (`[sync]`)

`ctx init --harnesses all` and `ctx sync` project context without duplicating text:

- **`AGENTS.md` (canonical)**: Holds three marker-bounded sections (`instructions`, `shortlist`, `index`) alongside any custom repository prose. Enforced under `[budgets] top_level_chars` (default `8000`). If an existing `AGENTS.md` exceeds `8000` characters, increase `top_level_chars` in `.context/config.toml` or extract bulky prose to separate docs.
- **`CLAUDE.md`**:
  - When absent or already a symlink: created as a relative symlink `CLAUDE.md -> AGENTS.md`.
  - When an existing non-empty file has custom content: preserved in place with a managed `<!-- ctx:claude-sync:start --> @AGENTS.md <!-- ctx:claude-sync:end -->` block appended.
- **`.cursor/rules/`**:
  - Creates `ctx-shortlist.md -> ../../AGENTS.md` and `ctx-<domain>.md -> ../../.context/domains/<domain>.md`.
  - If `[sync.domain_globs]` specifies glob patterns for a domain, writes a `.mdc` pointer stub instead:
    ```toml
    [sync.domain_globs]
    backend = ["src/api/**/*.py", "migrations/**"]
    ```
- **`.agents/skills/agent-context/`**:
  - Contains `SKILL.md` and executable `scripts/ctx`, plus relative symlink `.claude/skills/agent-context -> ../../.agents/skills/agent-context`.
  - `.agents/skills/agent-context/scripts/ctx` does not implicitly symlink `~/.local/bin/ctx` and never executes code from target-repo `src/`. Both `$XDG_CACHE_HOME/agent-context` / `$HOME/.cache/agent-context` and `$CTX_CACHE_DIR` use source-hashed per-install immutable venvs (`venvs/<hash>.v.*`) with atomic symlink swaps (synchronized via `flock`, with interruptible `INT`/`TERM` signal traps and no shared `/tmp` fallback), isolate `$AGENT_CONTEXT_TOKEN` / `CTX_TOKEN_ENV` to temporary `git` clones via `extraHeader`, and skip ambient `ctx` installs when pinned with `@<ref>` (legacy pre-hardening wrappers auto-linked `~/.local/bin/ctx` unless `CTX_NO_AUTO_LINK=1`). In `agent-context >= 0.2.0`, `scripts/ctx start` no longer auto-installs a clone-wide `.git/hooks/pre-push` gate (pre-0.2 versions armed `.git/hooks/pre-push` unless `CTX_NO_AUTO_HOOK=1`).
  - Concurrent agents sharing one checkout on harnesses without `CTX_SESSION_ID` env injection (such as Antigravity and Cursor) can pass a unique `--session <id>` (or inline `CTX_SESSION_ID=<id>`) across `start`, contributions, and `close`; `.context/hooks/ctx-hook.sh` resolves the repository's `venvs/<hash>` venv first and bridges explicit `--session` contributions and closes onto the harness session gate.
  - Current `agent-context` preserves existing pinned `CTX_INSTALL_SOURCE` and custom `CTX_TOKEN_ENV` during `ctx sync` / `ctx curate`; when running older pre-fix `ctx` builds, re-run `install_helper.py post-init` (with `--pin` / `--install-source` / `--private-source-secret` if used) afterward.

## 4. MCP Server Setup (`.mcp.json`)

To expose `ctx_session_start`, `ctx_search_facts`, `ctx_propose_fact`, `ctx_corroborate_fact`, `ctx_clarify_fact`, `ctx_dispute_fact`, `ctx_supersede_fact`, and `ctx_session_close` over stdio JSON-RPC (`ctx mcp`), configure `.mcp.json` using the repo's self-bootstrapping wrapper (or, if an unrelated `ctx` binary precedes `~/.local/bin` on `PATH`, use the exact path printed by `ensure-ctx`):

```json
{
  "mcpServers": {
    "agent-context": {
      "command": ".agents/skills/agent-context/scripts/ctx",
      "args": ["mcp"]
    }
  }
}
```

For concurrent sessions (`agent-context >= 0.2.0`), pass `ctx mcp --session <id>` or `--isolated` (or pass the optional `session_id` argument per tool call) so MCP operations bind to the harness session instead of sharing `session.json`.

To run a separated message-board-only MCP server (exposing the 5 structured `board_*` tools + board-scoped `ctx_*` tools without mutating local session state), pass `--board-only` (and optional `--skills-dir <dir>`). Both `ctx mcp` and the hosted Cloud Run + Firestore server (`server/` in `techleek/agent-context`) also expose protocol guidance and discovered `SKILL.md` files via `initialize.instructions`, `resources/list` (`ctx://protocol`, `ctx://skills/<name>`), `prompts/list`, and fallback tools `ctx_list_skills` / `ctx_get_skill`.

## 5. Session Completion Gate (`[session]` & Hooks)

Configured in `.context/config.toml`:

```toml
[session]
min_summary_chars = 15
require_context_on_code_change = true
verify_command = ""  # e.g. "pytest -q" — must pass before `ctx close` succeeds
```

- **Per-session state**: Named sessions (via `CTX_SESSION_ID`, `--session`, or harness hook session IDs) store state under `.git/ctx/sessions/<id>.json` with sidecar file locking, leaving concurrent sessions isolated and un-touched/manual pushes unblocked.
- **Multi-harness lifecycle hooks (`agent-context >= 0.2.0`)**: `ctx hooks --harnesses claude,antigravity,cursor,codex` (or `--harnesses all`) installs `.context/hooks/ctx-hook.sh` and merges non-destructively into `.claude/settings.json`, `.agents/hooks.json`, `.cursor/hooks.json`, and `.codex/hooks.json`:
  - **Clean `.context/hooks/`**: Multi-harness `>= 0.2.0` setups only need `.context/hooks/ctx-hook.sh`. Deprecated `.context/hooks/session-start.sh`, `.context/hooks/stop-gate.sh`, and `.context/hooks/claude-settings.example.json` are only needed for `--git-pre-push` or manual legacy setups.
  - **Default gate (`PreToolUse` / `beforeShellExecution`)**: Intercepts `git push` and `gh pr create` with `--if-touched` only when that session modified non-context code without running `ctx close`, incurring zero turn cost on read-only or iterative turns.
  - **Automatic upgrade & fail-open behavior**: Upgrading `.claude/settings.json` strips legacy `session-start.sh`/`stop-gate.sh` entries automatically, and `.context/hooks/ctx-hook.sh` probes `ctx hook --help` so environments lacking `agent-context >= 0.2.0` fail open cleanly.
  - **Opt-in gates**: Pass `--with-stop` for `Stop` gates or `--git-pre-push` for the legacy clone-wide `.git/hooks/pre-push` hook.
  - **Codex CLI `/hooks` prompt**: New `.codex/hooks.json` hooks require a one-time user trust approval via `/hooks` in Codex CLI.
- **Pre-0.2 `agent-context` fallback**: Older `ctx hooks` overwrote `.claude/settings.json` when `--claude` was passed; use `install_helper.py merge-claude-hooks [--no-stop]` on pre-0.2 installs.
- `.context/.session/` is ignored via `.gitignore` (and `.git/ctx/` is stored inside `.git/`).

## 6. Troubleshooting

- **`pip install` fails in `ensure-ctx` for private `agent-context`**: Export `AGENT_CONTEXT_TOKEN` (or pass `--token-env <VAR>` to `ensure-ctx`, or `--token-env ""` if a token is interfering with a public fork), configure a git credential helper (`gh auth setup-git` via `gh auth login` or `GH_TOKEN`/`GITHUB_TOKEN`), or pass `--source /path/to/local/agent-context`.
- **`git push` blocked by a stale `.git/hooks/pre-push` hook**: Earlier `agent-context` (< 0.2.0) `scripts/ctx` wrappers and `ctx hooks` installed a clone-wide `.git/hooks/pre-push` gate outside git history. Remove `.git/hooks/pre-push` locally (or inspect/strip the `# ctx-session-gate` block) and upgrade to `agent-context >= 0.2.0` + `ctx hooks --harnesses ...`.
- **`ctx validate` fails with `AGENTS.md exceeds char limit`**: Raise `[budgets] top_level_chars` in `.context/config.toml` or move non-context reference prose out of `AGENTS.md`.
- **`ctx validate --check-anchors` fails on external/home-relative paths**: `check-anchors` strips leading `./` and checks any backticked or bare `dir/file.ext` string with a known extension against the repo root (so `.gemini/settings.json` becomes `gemini/settings.json` and fails). Rephrase non-repo paths in prose (for example, `` `settings.json` under the user's `.gemini` dir ``) via `/supersede` and re-run `ctx curate`.
- **`ctx` name collision**: Another binary named `ctx` may exist on `PATH` (for example ConTeXt at `/usr/bin/ctx`). `install_helper.py` and `ctx-hook.sh` (`>= 0.2.0`) probe `hook --help` / `--version` and skip unrelated binaries, whereas older `scripts/ctx` wrappers scan `PATH` before `$CACHE_VENV/bin/ctx`. When another `ctx` precedes `~/.local/bin` on `PATH`, put `~/.local/bin` earlier on `PATH` (or point `.mcp.json` directly at the absolute path returned by `ensure-ctx`).
- **`ctx curate` creates a branch on wrong base**: Check `[pr] default_branch` in `.context/config.toml` and `ref:` in `.github/workflows/context-curate.yml` (fixed automatically by `install_helper.py post-init`).
