---
name: install-agent-context
description: Install, configure, or update the agent-context (ctx) knowledge framework in a new or existing repository. Use when the user asks to install, set up, bootstrap, add, update, upgrade, or refresh agent-context, ctx, bump the pinned agent-context commit/version, update AGENTS.md context protocol, .context/, harness projections (CLAUDE.md, Cursor rules, per-repo SKILL.md), session hooks, or curation/validation workflows in the current repository (including /install-agent-context --update).
---

# Install or Update `agent-context` (`ctx`) in the Current Repository

Bootstrap or safely update the discussion-driven `agent-context` knowledge framework (`AGENTS.md`, `.context/`, optional GitHub Actions curation/validation workflows, harness projections, and session completion gate hooks) in a repository without polluting project dependencies.

`SKILL_DIR` below means the directory containing this `SKILL.md` (for example `~/.agents/skills/install-agent-context`, `~/.claude/skills/install-agent-context`, or `~/.gemini/skills/install-agent-context`). Run the helper as:

```bash
python3 SKILL_DIR/scripts/install_helper.py <subcommand> ...
```

## Step 0 — Inspect the repository

Run the inspection helper first and capture `repo_root`:

```bash
python3 SKILL_DIR/scripts/install_helper.py inspect --repo-root .
```

If you invoked `inspect` from a subdirectory, `cd` to the reported `repo_root` (`REPO_ROOT=...`) before running subsequent commands—or pass `--repo-root "$REPO_ROOT"` consistently to **both** `"$CTX"` and `install_helper.py`—so `ctx` and `install_helper.py` do not write into different directories.

Review the JSON output before making changes:

- **Existing installation (`already_initialized: true`)**: Do **not** run `ctx init --force` without explicit user approval (it overwrites `.context/config.toml`, `.context/state.json`, and—unless `--no-workflows` is passed—`.github/workflows/context-*.yml`). Follow **Update mode** below unless the user specifically asked for a destructive re-initialization.
- **Existing setup metadata (`already_initialized: true`)**: Review `installed_harnesses`, `installed_hook_harnesses`, `hooks_include_stop`, `has_git_pre_push`, `has_workflows`, `private_source_secret`, `workflows_check_hooks`, `current_install_source`, `current_pin`, `pin_mismatch`, and `upgrade_source` so Update mode preserves existing choices without re-asking.
- **Dirty working tree (`dirty: true`)**: Note uncommitted changes so you don't overwrite or commit unrelated work.
- **GitHub remote, default branch & current branch**: Check `github_repo` (`owner/repo`), `default_branch` (`main`, `master`, etc.), and `current_branch` (empty string if detached HEAD or non-git) so you know whether to create a dedicated branch for the installation or update PR.
- **Existing `AGENTS.md` (`agents_md_chars`)**: Default budget is `8000` chars (`budgets.top_level_chars`). If existing `AGENTS.md` is close to or above `8000` chars, plan to raise `top_level_chars` in `.context/config.toml` or move long prose into linked docs before validating.
- **Existing `CLAUDE.md` & harness hooks**: If `CLAUDE.md` is already a real non-managed file, `ctx sync` preserves it and appends a managed `@AGENTS.md` block rather than replacing it with a symlink. With `agent-context >= 0.2.0` (`ctx hook --help` succeeds), `ctx hooks --harnesses ...` merges JSON non-destructively across `.claude/settings.json`, `.agents/hooks.json`, `.cursor/hooks.json`, and `.codex/hooks.json` (while removing legacy `session-start.sh`/`stop-gate.sh` entries). Preserve `install_helper.py merge-claude-hooks` only when running pre-0.2 `ctx`.
- **Python, `ctx`, & token availability**: Verify `python_ok` (`Python 3.11+`), check whether `ctx_path` is already present, and check the `env` booleans: `env.AGENT_CONTEXT_TOKEN` (`true` means `ensure-ctx` and `sync-ci-secret` can authenticate against private `techleek/agent-context` without extra setup) plus LLM API key availability (`env.ANTHROPIC_API_KEY`, `env.OPENAI_API_KEY`, `env.GEMINI_API_KEY`, `env.GOOGLE_API_KEY`).
- **Existing `agent-context` issues (if `github_repo` is set)**: Run `gh issue list --label agent-context --state open` (when `gh` is available) so you know if proposal threads already exist before seeding new ones.

## Update mode (`--update` or `already_initialized: true`)

Use this workflow whenever the user asks to update, upgrade, refresh, or bump the pinned version of `agent-context` (including `/install-agent-context --update`), or automatically when `inspect` reports `already_initialized: true` (unless the user asked to add or change initial setup options interactively).

**Guardrail:** If the user explicitly asked for `--update` (or to update/upgrade) on a repository where `already_initialized: false`, **stop and ask** whether they want to run a fresh installation instead.

1. **Step U1 — Capture existing setup & create branch**:
   - Record `current_pin`, `upgrade_source`, `installed_harnesses`, `installed_hook_harnesses`, `hooks_include_stop`, `has_git_pre_push`, `has_workflows`, `private_source_secret`, `workflows_check_hooks`, and `default_branch` from `inspect` *before* touching any files.
   - Do **not** run `ctx init --force`, and skip the fresh-install questionnaire unless the user asked to modify settings. Preserve `.context/config.toml` user settings, `.context/state.json`, and curated domain facts.
   - If `is_git_repo` is true, `github_repo` is set, and `current_branch` equals `default_branch` (or is detached HEAD), create a dedicated update branch:
     ```bash
     git -C "$REPO_ROOT" checkout -b chore/update-agent-context
     ```
2. **Step U2 — Upgrade the cached `ctx` binary first**:
   ```bash
   CTX="$(python3 SKILL_DIR/scripts/install_helper.py ensure-ctx --upgrade [--source <user-ref-or-upgrade_source>] [--token-env <TOKEN_ENV>])"
   ```
   Always pass `--upgrade` here instead of reusing a stale cached `ctx` binary—otherwise `post-init --pin` would pin CI/scripts to a new commit SHA while regenerating templates from an outdated `ctx` build. Pass `--source <user-ref>` if the user requested a specific ref/fork, or `--source <upgrade_source>` when `inspect.upgrade_source` is non-empty (omit `--source` when `upgrade_source` is empty so it upgrades from canonical `main`).
3. **Step U3 — Refresh managed templates and hooks in place**:
   - Refresh harnesses, the managed `AGENTS.md` instructions section, and (when `has_workflows` is `true`) `.github/workflows/context-*.yml`:
     ```bash
     HAS_WORKFLOWS="<has_workflows>"  # from inspect
     SYNC_ARGS=()
     if "$CTX" sync --help 2>/dev/null | grep -q -- '--instructions'; then
       SYNC_ARGS+=(--instructions)
     fi
     if [ "$HAS_WORKFLOWS" = "true" ] && "$CTX" sync --help 2>/dev/null | grep -q -- '--workflows'; then
       SYNC_ARGS+=(--workflows)
     fi
     "$CTX" sync "${SYNC_ARGS[@]}"
     ```
     Pass `--harnesses <comma-joined installed_harnesses> --save` only if `installed_harnesses` is non-empty and `[sync]` was not yet saved in `.context/config.toml` (or the user asked to change harnesses).
   - If `installed_hook_harnesses` is non-empty **or** `has_git_pre_push` is `true`, and `"$CTX" hook --help >/dev/null 2>&1` succeeds, refresh `.context/hooks/ctx-hook.sh`, existing hook JSON files, and/or `.git/hooks/pre-push` in place:
     ```bash
     "$CTX" hooks [--harnesses <comma-joined installed_hook_harnesses>] [--with-stop] [--git-pre-push]
     ```
     Pass `--harnesses <comma-joined installed_hook_harnesses>` only when `installed_hook_harnesses` is non-empty, `--with-stop` when `hooks_include_stop` is `true`, and `--git-pre-push` when `has_git_pre_push` is `true`.
4. **Step U4 — Re-pin & restore private CI auth**:
   ```bash
   python3 SKILL_DIR/scripts/install_helper.py post-init \
     --pin \
     [--install-source <user-ref-or-upgrade_source>] \
     [--default-branch <default_branch>] \
     [--private-source-secret <private_source_secret>] \
     [--token-env <TOKEN_ENV>] \
     [--check-hooks]
   ```
   **Important:** Always pass `--private-source-secret <private_source_secret>` whenever `inspect` reported one—`ctx sync --workflows` re-renders public workflow templates first, so `post-init` must restore private checkout steps, `AGENT_CONTEXT_REF`, and `Static unprivileged PR checks`. Pass `--check-hooks` whenever `workflows_check_hooks` is `true` or `installed_hook_harnesses` is non-empty.
5. **Step U5 — Skip redundant GitHub settings**: Skip `sync-ci-secret`, `enable-actions-pr`, and `sync-llm-secret` unless the user explicitly requested them, is newly switching to private CI, or is newly adding workflows.
6. **Step U6 — Validate, handle no-op, commit & open PR**:
   - Run the Step 6 validation and smoke checks (`--check-anchors --check-hooks --exec-hook-smoke` + `.agents/skills/agent-context/scripts/ctx --version`).
   - If `git -C "$REPO_ROOT" status --porcelain` is empty, report that the repository is already up to date at `<short-sha>` (and switch back / remove the empty `chore/update-agent-context` branch if you created one).
   - Otherwise stage only the updated `agent-context` files, commit (`chore: update agent-context to <new-short-sha>`), push (`git -C "$REPO_ROOT" push -u origin HEAD`), and open a PR against `default_branch` summarizing `<old-short-sha> -> <new-short-sha>` and which templates, hooks, and workflows changed.

## Step 1 — Confirm configuration (fresh install; ask only when needed)

Propose sensible defaults from `inspect` and ask the user only for choices that are ambiguous or invasive:

1. **Discussion medium**: Default `github-issues` when `github_repo` is non-empty, otherwise `local` (`.context/discussions.json`). Ask if the user prefers `github-discussions` (requires GitHub Discussions enabled in repo settings) or `local`.
2. **Harnesses**: Default `all` (`claude`, `cursor`, `skill`), creating `CLAUDE.md -> AGENTS.md`, `.cursor/rules/ctx-*`, `.agents/skills/agent-context/` (with self-bootstrapping `scripts/ctx`), and `.claude/skills/agent-context`. OpenCode reads `AGENTS.md` and `.agents/skills/agent-context/` natively.
3. **GitHub Actions workflows & SHA pinning**: Enabled by default when `github_repo` is present (`--no-workflows` for local/non-GitHub repos). Recommend pinning `agent-context` to an immutable commit SHA via `post-init --pin` so privileged workflows (`context-curate.yml`) do not float on `main`. Also ask before running `install_helper.py enable-actions-pr` to turn on **Allow GitHub Actions to create and approve pull requests** (`enable-actions-pr` refuses when default permissions are `write` unless the user chooses `--set-read-default` [recommended] or `--allow-write-default`).
4. **Curation LLM provider (`[llm] provider`) & API key sync**: Keep default `auto` (uses `ANTHROPIC_API_KEY`, `OPENAI_API_KEY`, or `GEMINI_API_KEY` when configured in CI). Switch to `heuristic` only if the user explicitly wants zero-LLM curation. Ask before uploading any ambient LLM key from the shell via `sync-llm-secret` (matching `sync-ci-secret`; `--provider auto` never auto-uploads `GOOGLE_API_KEY` without explicit `--provider gemini`). Unless the user explicitly chooses `heuristic`, if no LLM key is found in Step 3 you will walk them through creating and configuring one interactively rather than passively leaving CI in heuristic mode.
5. **Session hooks**: Ask before wiring harness hooks. Recommend concurrency-safe per-session hooks (`ctx hooks --harnesses all` or a subset of `claude,antigravity,cursor,codex`), which gate `git push` / `gh pr create` via `PreToolUse`/`beforeShellExecution` (`--if-touched`) with zero overhead on read-only or iterative turns and no clone-wide `.git/hooks/pre-push` blocking human pushes. Note that `--with-stop` and `--git-pre-push` are opt-in, Codex CLI prompts once via `/hooks` to trust new `.codex/hooks.json` entries, and OpenCode does not have a generated `ctx hooks` plugin (it relies on `AGENTS.md`).
6. **Private `agent-context` CI secret**: `techleek/agent-context` may be a private repository. If generating GitHub Actions workflows, ask whether CI needs a token secret (for example `AGENT_CONTEXT_TOKEN`) passed via `post-init --private-source-secret AGENT_CONTEXT_TOKEN`. If `AGENT_CONTEXT_TOKEN` is already set in the environment and `gh` is available, `install_helper.py sync-ci-secret` can configure the repository's Actions secret automatically.
7. **Optional initial seeding**: Ask if the user wants 3–6 initial architectural/workflow facts proposed and curated right away.
8. **Branch & Pull Request**: When `github_repo` and `gh` are available, default to creating a dedicated branch (for example `chore/install-agent-context` when `current_branch` equals `default_branch` or HEAD is detached), committing only the installation files, pushing, and opening a PR against `default_branch`. Ask only if the user prefers changes left uncommitted or committed directly to the current branch, or if `dirty: true` has conflicting edits.

## Step 2 — Ensure the `ctx` CLI is available

Locate an existing `agent-context` CLI or install it into an isolated cache venv (`~/.cache/agent-context/venv` by default; pass `--upgrade` when updating an existing installation per **Update mode**):

```bash
CTX="$(python3 SKILL_DIR/scripts/install_helper.py ensure-ctx [--upgrade])"
```

- Pass `--source <git-url-or-local-checkout>` if installing from a local checkout or custom fork.
- For private `git+https://github.com/...` sources, `ensure-ctx` automatically reads `$AGENT_CONTEXT_TOKEN` (override with `--token-env <VAR>`, or pass `--token-env ""` to disable) and clones into a temporary directory via `http.<url>.extraHeader` with `GIT_TERMINAL_PROMPT=0` before running `pip install` locally with secret and `GIT_CONFIG_*` environment variables unset (without touching `~/.gitconfig`).
- **Never** add `agent-context` to the target repository's `pyproject.toml`, `requirements.txt`, or project virtualenv.

## Step 3 — Initialize the repository (fresh install; use Update mode for existing repos)

If `is_git_repo` is true, `github_repo` is set, and `current_branch` equals `default_branch` (or is empty / detached HEAD), create and switch to a dedicated branch before writing files (unless the user asked to work directly on the current branch):

```bash
git -C "$REPO_ROOT" checkout -b chore/install-agent-context
```

(Pick a unique suffix if `chore/install-agent-context` already exists.)

From `"$REPO_ROOT"` (or passing `--repo-root "$REPO_ROOT"`):

For a **fresh repository** (`already_initialized: false`):

```bash
"$CTX" init --medium <medium> --harnesses <harnesses> [--repo "<owner/repo>"] [--no-workflows]
```

If updating an **already-initialized repository** (`already_initialized: true`), follow **Update mode** above (`ensure-ctx --upgrade` → `ctx sync` with `--instructions`/`--workflows` → `ctx hooks` → `post-init --pin`).

Then run `post-init` (pass `--pin` when CI workflows are enabled) to resolve and pin the 40-char commit SHA (stored in `AGENT_CONTEXT_SOURCE` for public repos, or `AGENT_CONTEXT_REF` + pinned `actions/checkout` when `--private-source-secret` is set), rewrite legacy `ericlee88/agent-context` URLs to `techleek/agent-context`, align `default_branch` in `.context/config.toml`, `context-curate.yml` (`ref:` if present), and single-branch `context-validate.yml` (`on.push.branches`), harden `context-curate.yml` (`concurrency` group + step `env:` for `INPUT_PROVIDER` / `INPUT_DRY_RUN`), optionally add `--check-hooks` alongside `--check-anchors` in CI validation (`--check-hooks`, only when targeting `agent-context` builds that support it), add `permissions: contents: read` and checkout `persist-credentials: false` to `context-validate.yml`, clean up any stray `*.json.lock` hook lockfiles, add `.context/.session/` to `.gitignore`, sync `CTX_TOKEN_ENV` in `.agents/skills/agent-context/scripts/ctx`, and optionally wire fork-safe, fail-fast private CI auth:

```bash
python3 SKILL_DIR/scripts/install_helper.py post-init \
  --pin \
  [--token-env AGENT_CONTEXT_TOKEN] \
  [--install-source <remote-git-url>] \
  [--default-branch <branch>] \
  [--private-source-secret AGENT_CONTEXT_TOKEN] \
  [--check-hooks]
```

`post-init` never inherits ambient `CTX_INSTALL_SOURCE` (so local paths do not leak into CI) and only rewrites non-legacy URLs when `--install-source` or `--pin` is passed.

If you passed `--private-source-secret AGENT_CONTEXT_TOKEN` and `$AGENT_CONTEXT_TOKEN` is available in the environment, sync the repository's Actions secret via `gh` (skips cleanly if already configured; pass `--force` to overwrite; sends the secret over stdin without exposing it in command arguments):

```bash
python3 SKILL_DIR/scripts/install_helper.py sync-ci-secret \
  --repo-root "$REPO_ROOT" \
  --secret-name AGENT_CONTEXT_TOKEN
```

When GitHub Actions workflows are enabled, `gh` is available, and the user confirmed in Step 1, configure the repository's Actions PR permission and (unless `[llm] provider = "heuristic"` was chosen) check/sync its LLM curation secret as separate, checked commands so exit code `3` is never hidden by `&&`:

```bash
python3 SKILL_DIR/scripts/install_helper.py enable-actions-pr \
  --repo-root "$REPO_ROOT"
```

```bash
python3 SKILL_DIR/scripts/install_helper.py sync-llm-secret \
  --repo-root "$REPO_ROOT"
```

- `enable-actions-pr` preserves `read` default permissions and turns on **Allow GitHub Actions to create and approve pull requests**; if defaults are `write`, it refuses unless you pass `--set-read-default` (recommended) or `--allow-write-default`. If it fails (for example missing admin access or HTTP `409` org/enterprise lock), report the manual fallback in Step 6.
- Skip `sync-llm-secret` when `heuristic` mode was selected (and when `--repo-root` is set, `sync-llm-secret` automatically skips `.context/config.toml` `[llm] provider = "heuristic"` and honors an explicit provider). Otherwise it checks both repo and org secrets first, and syncs the first configured `ANTHROPIC_API_KEY`, `OPENAI_API_KEY`, or `GEMINI_API_KEY` (`GOOGLE_API_KEY` requires explicit `--provider gemini`). Exit `1` indicates a `gh`/API error; exit `3` means no key exists anywhere.

### First-time LLM key setup (when `sync-llm-secret` exits `3`)

Unless the user explicitly chose `heuristic` mode, **never** passively fall back to `heuristic` mode and end with "add a secret manually later"—walk them through creating and configuring an API key right now:

1. Present the provider options inline so they can create a key in one click:
   - **Google Gemini** (`GEMINI_API_KEY`, free tier available): `https://aistudio.google.com/apikey` → **Create API key**
   - **Anthropic** (`ANTHROPIC_API_KEY`): `https://console.anthropic.com/settings/keys` → **Create Key**
   - **OpenAI** (`OPENAI_API_KEY`): `https://platform.openai.com/api-keys` → **Create new secret key**
   - Or **skip and keep deterministic `heuristic` mode** (no API key required).
2. **Never ask the user to paste an API key in chat.**
   - **Cloud agent sessions with secure credential prompts**: If the user already chose a provider, immediately trigger a **raw** environment-variable secret prompt for that provider's key (`GEMINI_API_KEY`, `ANTHROPIC_API_KEY`, or `OPENAI_API_KEY`)—never a proxy-swapped HTTP header secret, since `gh secret set` encrypts values client-side—right alongside the key-creation link. Otherwise ask which provider they want and open the raw secret prompt as soon as they pick one. Once saved, run `python3 SKILL_DIR/scripts/install_helper.py sync-llm-secret --repo-root "$REPO_ROOT" --provider <chosen>` to upload it to GitHub Actions (storing it once also auto-syncs future repos).
   - **Local CLI sessions (including OpenCode)**: Share the direct URL and ask them to create the key and run either `gh secret set <KEY> --repo <owner/repo> --app actions` (prompts with hidden input) or `export <KEY>=...` followed by re-running `sync-llm-secret --provider <chosen>`.
3. **Do not block opening the PR on key setup**: Because `.context/config.toml` already defaults to `[llm] provider = "auto"` regardless of which LLM key is added later, still commit, push, and open the PR in Step 6, then immediately present this interactive key-creation prompt in the same response (unless the user explicitly picked `[llm] provider = "heuristic"`, in which case update `.context/config.toml` before committing and opening the PR).

## Step 4 — Install hooks safely (if requested)

With `agent-context >= 0.2.0` (`"$CTX" hook --help >/dev/null 2>&1` succeeds), run `ctx hooks` with the selected harnesses (typically `claude,antigravity,cursor,codex` or `all`). This installs `.context/hooks/ctx-hook.sh` and merges non-destructively into `.claude/settings.json`, `.agents/hooks.json`, `.cursor/hooks.json`, and `.codex/hooks.json` without creating a clone-wide `.git/hooks/pre-push` gate (pass `--with-stop` or `--git-pre-push` only if explicitly requested):

```bash
"$CTX" hooks --harnesses claude,antigravity,cursor,codex [--with-stop] [--git-pre-push]
```

Multi-harness setups only need `.context/hooks/ctx-hook.sh` plus the selected harness config files. If an older `0.2.0` build created unused deprecated files (`.context/hooks/session-start.sh`, `.context/hooks/stop-gate.sh`, `.context/hooks/claude-settings.example.json`) and neither `--git-pre-push` nor legacy manual configs are used, delete those three unused files before committing. When running a pre-hardening `ctx` binary that leaves `*.json.lock` files next to hook JSON configs, re-run `post-init` (or delete the stray `*.json.lock` files) afterward.

If updating an older pre-0.2 `ctx` binary where `ctx hook --help` fails, run `"$CTX" hooks` **without** `--claude` and merge `.claude/settings.json` safely with:

```bash
python3 SKILL_DIR/scripts/install_helper.py merge-claude-hooks [--no-stop]
```

## Step 5 — Tune config & optional initial seeding

- **Budget check**: Compare `AGENTS.md` character count against `budgets.top_level_chars` in `.context/config.toml`; adjust `top_level_chars` or trim prose if needed.
- **Optional advanced configuration**: Read `references/configuration.md` if you need `[session] verify_command`, `[medium] trusted_users` / `trusted_associations`, `[sync.domain_globs]`, or MCP setup (`.mcp.json` or OpenCode `opencode.json(c)`) for `ctx mcp`.
- **Initial fact seeding (only if requested)**:
  - Check `"$CTX" list` first; if valid `agent-context` proposal threads already exist, curate or `/supersede` them rather than opening duplicate issues.
  - Otherwise inspect the repository's key architecture, build/test commands, and conventions, propose 3–6 durable facts with evidence paths via `"$CTX" propose`, and run `"$CTX" curate --provider heuristic` (or `--provider auto` when an LLM API key is available in the environment). Note: when using `github-issues` or `github-discussions`, `propose` opens live issues/discussions in the repository.
  - **Anchor-safety pitfall**: `ctx validate --check-anchors` extracts relative paths with extensions (from backticks or bare `dir/file.ext` text) and verifies they exist in the repo. Do not put non-repo or home-relative file paths (such as `.gemini/settings.json`) in backticks or bare `dir/file.ext` form; phrase them in prose (for example, `` `settings.json` under the user's `.gemini` dir ``).
  - Current `agent-context` preserves existing pinned `CTX_INSTALL_SOURCE` and `CTX_TOKEN_ENV` during `ctx sync` / `ctx curate`; when running older pre-fix builds, re-run `python3 SKILL_DIR/scripts/install_helper.py post-init` (reusing the same `--pin`, `--token-env`, `--install-source`, and `--private-source-secret` flags from Step 3) immediately afterward.

## Step 6 — Validate, open a PR, and report

1. Run validation and smoke checks from `"$REPO_ROOT"`:
   ```bash
   if "$CTX" validate --help 2>/dev/null | grep -q -- '--exec-hook-smoke'; then
     "$CTX" validate --check-anchors --check-hooks --exec-hook-smoke
   elif "$CTX" validate --help 2>/dev/null | grep -q -- '--check-hooks'; then
     "$CTX" validate --check-anchors --check-hooks
   else
     "$CTX" validate --check-anchors
   fi
   .agents/skills/agent-context/scripts/ctx --version
   ```
   Both must exit `0` (to smoke-test a fresh wrapper bootstrap cleanly without touching global state, run `TMP_CACHE="$(mktemp -d)" && CTX_CACHE_DIR="$TMP_CACHE" .agents/skills/agent-context/scripts/ctx --version && rm -rf "$TMP_CACHE"`). Note that `--check-hooks` is static-only (`bash -n`, hook JSON schemas, and symlink containment), whereas `--exec-hook-smoke` additionally executes `.context/hooks/ctx-hook.sh` in a non-secret environment locally.
   - If `.context/hooks/ctx-hook.sh` and harness hook configs were installed (already covered automatically when `--exec-hook-smoke` is available, or verify manually when only static `--check-hooks` / older `ctx` is present):
     - Validate every generated hook JSON file (`.claude/settings.json`, `.agents/hooks.json`, `.cursor/hooks.json`, `.codex/hooks.json`) parses cleanly (`python3 -m json.tool ... >/dev/null`), and confirm `.agents/hooks.json` uses flat `[{"type": "command", "command": ...}]` arrays for `SessionStart` / `Stop` (not `{"hooks": [...]}` groups) alongside matcher groups for `PreToolUse` / `PostToolUse`.
     - Run `.context/hooks/ctx-hook.sh` from a subdirectory (for example `(cd .context && printf '{}' | ../.context/hooks/ctx-hook.sh --harness claude --event post_tool)`) and confirm exit `0`, valid JSON stdout, and **no `[ctx-hook] warning:`** on stderr (so you catch missing `ctx` / fail-open bypasses before opening the PR).
   - Verify all generated symlinks (`CLAUDE.md`, `.claude/skills/agent-context`, `.cursor/rules/ctx-*`) resolve to valid targets (`ls -la`, `readlink`) and review `git status`.
2. **Commit, push, and open a Pull Request** (when `is_git_repo` and `github_repo` are set, unless the user opted out):
   - Ensure you are on the dedicated branch (run `git -C "$REPO_ROOT" checkout -b chore/install-agent-context` if still on `default_branch` or detached HEAD).
   - Stage **only** the files created or modified for `agent-context` (for example `AGENTS.md`, `CLAUDE.md`, `.context/`, `.agents/`, `.claude/`, `.cursor/`, `.codex/`, `.github/workflows/context-curate.yml`, `.github/workflows/context-validate.yml`, `.gitignore`, `.mcp.json`, `opencode.json(c)` — only paths touched by this install; never run `git add -A` when unrelated dirty files exist, and exclude any stray `*.json.lock` files if present or re-run `post-init` to remove them) and review `git diff --cached --stat`.
   - Commit the staged changes (for example `git -C "$REPO_ROOT" commit -m "chore: install agent-context knowledge framework"`).
   - If a `ctx` session was opened in `"$REPO_ROOT"` during Step 5 seeding, run `"$CTX" --repo-root "$REPO_ROOT" close --summary "..."` before pushing so the newly installed `PreToolUse` hook does not block `git push` or `gh pr create`.
   - Push and open the PR via `gh`:
     ```bash
     git -C "$REPO_ROOT" push -u origin HEAD
     gh pr create --repo "$GITHUB_REPO" --base "$DEFAULT_BRANCH" \
       --title "chore: install agent-context knowledge framework" \
       --body "..."
     ```
     Include a concise PR summary covering medium, harnesses, SHA-pinned workflows, hooks, GitHub settings applied vs. pending, and `ctx validate --check-anchors --check-hooks` status. If `gh` is unavailable or push/PR creation fails, keep the local commit on the branch and print the exact `git push` and `gh pr create` commands for the user.
3. **Report & guide any pending LLM key creation**:
   - Share the opened PR link (using the host environment's PR bookmark/URL card if supported) and concisely list the files changed and GitHub settings configured vs. remaining manual steps (referencing `references/configuration.md`):
     - Confirm **Allow GitHub Actions to create and approve pull requests** along with the actual `default_workflow_permissions` reported by `enable-actions-pr` (flagging `write` as a recommended change to `read` in **Settings → Actions → General**)—or report enabling it manually only if `enable-actions-pr` was skipped or failed.
     - Confirm `AGENT_CONTEXT_TOKEN` was synced via `sync-ci-secret`—or remind the user to add it (fine-grained PAT with `Contents: Read` on `techleek/agent-context`) if `sync-ci-secret` was not run.
     - Mention one-time Codex `/hooks` trust if `.codex/hooks.json` was installed, and enabling GitHub Discussions if using `github-discussions`.
   - **LLM secret status**:
     - If `sync-llm-secret` succeeded (or found an existing repo/org secret), confirm which secret is configured (`ANTHROPIC_API_KEY`, `OPENAI_API_KEY`, or `GEMINI_API_KEY`).
     - If `sync-llm-secret` exited `3` and the user has **not** explicitly opted into `heuristic` mode, do **not** close with a passive note saying curation will run in heuristic mode unless they add a secret manually—immediately walk them through **First-time LLM key setup** from Step 3 (with the three direct provider links, Gemini free-tier callout, and raw credential prompt / hidden-input CLI command) so they can create and sync a key right now.
   - If you are editing this skill itself inside a shared skills repository, remember to sync the updated skill to your agent environments (`ai-skills update`, or `/sync-ai-common` in cloud sessions).
