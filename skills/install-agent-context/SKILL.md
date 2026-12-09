---
name: install-agent-context
description: Install and configure the agent-context (ctx) knowledge framework in a new or existing repository. Use when the user asks to install, set up, bootstrap, or add agent-context, ctx, AGENTS.md context protocol, .context/, harness projections (CLAUDE.md, Cursor rules, per-repo SKILL.md), or context curation/validation workflows in the current repository.
---

# Install `agent-context` (`ctx`) in the Current Repository

Bootstrap the discussion-driven `agent-context` knowledge framework (`AGENTS.md`, `.context/`, optional GitHub Actions curation/validation workflows, harness projections, and session completion gate hooks) in a new or existing repository without polluting project dependencies.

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

- **Existing installation (`already_initialized: true`)**: Do **not** run `ctx init --force` without explicit user approval (it overwrites `.context/config.toml`, `.context/state.json`, and—unless `--no-workflows` is passed—`.github/workflows/context-*.yml`). Use `ctx sync` for missing harnesses and `post-init` for safe updates.
- **Dirty working tree (`dirty: true`)**: Note uncommitted changes so you don't overwrite or commit unrelated work.
- **GitHub remote & default branch**: Check `github_repo` (`owner/repo`) and `default_branch` (`main`, `master`, etc.).
- **Existing `AGENTS.md` (`agents_md_chars`)**: Default budget is `8000` chars (`budgets.top_level_chars`). If existing `AGENTS.md` is close to or above `8000` chars, plan to raise `top_level_chars` in `.context/config.toml` or move long prose into linked docs before validating.
- **Existing `CLAUDE.md` & harness hooks**: If `CLAUDE.md` is already a real non-managed file, `ctx sync` preserves it and appends a managed `@AGENTS.md` block rather than replacing it with a symlink. With `agent-context >= 0.2.0` (`ctx hook --help` succeeds), `ctx hooks --harnesses ...` merges JSON non-destructively across `.claude/settings.json`, `.agents/hooks.json`, `.cursor/hooks.json`, and `.codex/hooks.json` (while removing legacy `session-start.sh`/`stop-gate.sh` entries). Preserve `install_helper.py merge-claude-hooks` only when running pre-0.2 `ctx`.
- **Python, `ctx`, & token availability**: Verify `python_ok` (`Python 3.11+`), check whether `ctx_path` is already present, and check the `env` booleans: `env.AGENT_CONTEXT_TOKEN` (`true` means `ensure-ctx` and `sync-ci-secret` can authenticate against private `techleek/agent-context` without extra setup) plus LLM API key availability (`env.ANTHROPIC_API_KEY`, `env.OPENAI_API_KEY`, `env.GEMINI_API_KEY`, `env.GOOGLE_API_KEY`).
- **Existing `agent-context` issues (if `github_repo` is set)**: Run `gh issue list --label agent-context --state open` (when `gh` is available) so you know if proposal threads already exist before seeding new ones.

## Step 1 — Confirm configuration (ask only when needed)

Propose sensible defaults from `inspect` and ask the user only for choices that are ambiguous or invasive:

1. **Discussion medium**: Default `github-issues` when `github_repo` is non-empty, otherwise `local` (`.context/discussions.json`). Ask if the user prefers `github-discussions` (requires GitHub Discussions enabled in repo settings) or `local`.
2. **Harnesses**: Default `all` (`claude`, `cursor`, `skill`), creating `CLAUDE.md -> AGENTS.md`, `.cursor/rules/ctx-*`, `.agents/skills/agent-context/` (with self-bootstrapping `scripts/ctx`), and `.claude/skills/agent-context`.
3. **GitHub Actions workflows & SHA pinning**: Enabled by default when `github_repo` is present (`--no-workflows` for local/non-GitHub repos). Recommend pinning `agent-context` to an immutable commit SHA via `post-init --pin` so privileged workflows (`context-curate.yml`) do not float on `main`. Also ask before running `install_helper.py enable-actions-pr` to turn on **Allow GitHub Actions to create and approve pull requests** (`enable-actions-pr` refuses when default permissions are `write` unless the user chooses `--set-read-default` [recommended] or `--allow-write-default`).
4. **Curation LLM provider (`[llm] provider`) & API key sync**: Keep default `auto` (uses `ANTHROPIC_API_KEY`, `OPENAI_API_KEY`, or `GEMINI_API_KEY` when configured in CI and falls back automatically to deterministic `heuristic` mode when no key is set). Switch to `heuristic` only if the user explicitly wants zero-LLM curation even when API keys exist. Ask before uploading any ambient LLM key from the shell via `sync-llm-secret` (matching `sync-ci-secret`, and `--provider auto` never auto-uploads `GOOGLE_API_KEY` without explicit `--provider gemini`). If no key exists in the repo, org, or shell and the user wants one set up, follow the first-time setup steps in `references/configuration.md` (never paste keys in chat).
5. **Session hooks**: Ask before wiring harness hooks. Recommend concurrency-safe per-session hooks (`ctx hooks --harnesses all` or a subset of `claude,antigravity,cursor,codex`), which gate `git push` / `gh pr create` via `PreToolUse`/`beforeShellExecution` (`--if-touched`) with zero overhead on read-only or iterative turns and no clone-wide `.git/hooks/pre-push` blocking human pushes. Note that `--with-stop` and `--git-pre-push` are opt-in, and Codex CLI prompts once via `/hooks` to trust new `.codex/hooks.json` entries.
6. **Private `agent-context` CI secret**: `techleek/agent-context` may be a private repository. If generating GitHub Actions workflows, ask whether CI needs a token secret (for example `AGENT_CONTEXT_TOKEN`) passed via `post-init --private-source-secret AGENT_CONTEXT_TOKEN`. If `AGENT_CONTEXT_TOKEN` is already set in the environment and `gh` is available, `install_helper.py sync-ci-secret` can configure the repository's Actions secret automatically.
7. **Optional initial seeding**: Ask if the user wants 3–6 initial architectural/workflow facts proposed and curated right away.

## Step 2 — Ensure the `ctx` CLI is available

Locate an existing `agent-context` CLI or install it into an isolated cache venv (`~/.cache/agent-context/venv` by default):

```bash
CTX="$(python3 SKILL_DIR/scripts/install_helper.py ensure-ctx)"
```

- Pass `--source <git-url-or-local-checkout>` if installing from a local checkout or custom fork.
- For private `git+https://github.com/...` sources, `ensure-ctx` automatically reads `$AGENT_CONTEXT_TOKEN` (override with `--token-env <VAR>`, or pass `--token-env ""` to disable) and passes auth via in-memory `GIT_CONFIG_COUNT` without touching `~/.gitconfig` or requiring the private repo to be cloned locally.
- **Never** add `agent-context` to the target repository's `pyproject.toml`, `requirements.txt`, or project virtualenv.

## Step 3 — Initialize or update the repository

From `"$REPO_ROOT"` (or passing `--repo-root "$REPO_ROOT"`):

For a **fresh repository** (`already_initialized: false`):

```bash
"$CTX" init --medium <medium> --harnesses <harnesses> [--repo "<owner/repo>"] [--no-workflows]
```

For an **already-initialized repository** (`already_initialized: true`):

```bash
"$CTX" sync --harnesses <harnesses> --save
```

Then run `post-init` (pass `--pin` when CI workflows are enabled) to resolve and pin the 40-char commit SHA, rewrite legacy `ericlee88/agent-context` URLs to `techleek/agent-context`, align `default_branch` in `.context/config.toml` and `context-curate.yml`, harden `context-curate.yml` inputs via step `env:` (`INPUT_PROVIDER` / `INPUT_DRY_RUN`), add `permissions: contents: read` to `context-validate.yml`, add `.context/.session/` to `.gitignore`, and optionally wire private CI auth:

```bash
python3 SKILL_DIR/scripts/install_helper.py post-init \
  --pin \
  [--token-env AGENT_CONTEXT_TOKEN] \
  [--install-source <remote-git-url>] \
  [--default-branch <branch>] \
  [--private-source-secret AGENT_CONTEXT_TOKEN]
```

`post-init` never inherits ambient `CTX_INSTALL_SOURCE` (so local paths do not leak into CI) and only rewrites non-legacy URLs when `--install-source` or `--pin` is passed.

If you passed `--private-source-secret AGENT_CONTEXT_TOKEN` and `$AGENT_CONTEXT_TOKEN` is available in the environment, sync the repository's Actions secret via `gh` (skips cleanly if already configured; pass `--force` to overwrite; sends the secret over stdin without exposing it in command arguments):

```bash
python3 SKILL_DIR/scripts/install_helper.py sync-ci-secret \
  --repo-root "$REPO_ROOT" \
  --secret-name AGENT_CONTEXT_TOKEN
```

When GitHub Actions workflows are enabled, `gh` is available, and the user confirmed in Step 1, automate the repository's Actions PR permission and (unless `[llm] provider = "heuristic"` was chosen) its LLM curation secret:

```bash
python3 SKILL_DIR/scripts/install_helper.py enable-actions-pr \
  --repo-root "$REPO_ROOT"
python3 SKILL_DIR/scripts/install_helper.py sync-llm-secret \
  --repo-root "$REPO_ROOT"
```

- `enable-actions-pr` preserves `read` default permissions and turns on **Allow GitHub Actions to create and approve pull requests**; if defaults are `write`, it refuses unless you pass `--set-read-default` (recommended) or `--allow-write-default`. If it fails (for example missing admin access or HTTP `409` org/enterprise lock), report the manual fallback in Step 6.
- Skip `sync-llm-secret` when `heuristic` mode was selected (and when `--repo-root` is set, `sync-llm-secret` automatically skips `.context/config.toml` `[llm] provider = "heuristic"` and honors an explicit provider). Otherwise it checks both repo and org secrets first, and syncs the first configured `ANTHROPIC_API_KEY`, `OPENAI_API_KEY`, or `GEMINI_API_KEY` (`GOOGLE_API_KEY` requires explicit `--provider gemini`).
- If `sync-llm-secret` exits `3` (no LLM key configured on repo/org or in environment; exit `1` indicates a `gh`/API error), offer **first-time LLM key setup** (or deterministic `heuristic` mode): never ask the user to paste a key in chat; use a **raw** environment variable credential prompt in cloud sessions or shell export + `sync-llm-secret` in local CLI sessions (see `references/configuration.md` for provider key URLs).

## Step 4 — Install hooks safely (if requested)

With `agent-context >= 0.2.0` (`"$CTX" hook --help >/dev/null 2>&1` succeeds), run `ctx hooks` with the selected harnesses (typically `claude,antigravity,cursor,codex` or `all`). This installs `.context/hooks/ctx-hook.sh` and merges non-destructively into `.claude/settings.json`, `.agents/hooks.json`, `.cursor/hooks.json`, and `.codex/hooks.json` without creating a clone-wide `.git/hooks/pre-push` gate (pass `--with-stop` or `--git-pre-push` only if explicitly requested):

```bash
"$CTX" hooks --harnesses claude,antigravity,cursor,codex [--with-stop] [--git-pre-push]
```

Multi-harness setups only need `.context/hooks/ctx-hook.sh` plus the selected harness config files. If an older `0.2.0` build created unused deprecated files (`.context/hooks/session-start.sh`, `.context/hooks/stop-gate.sh`, `.context/hooks/claude-settings.example.json`) and neither `--git-pre-push` nor legacy manual configs are used, delete those three unused files before committing.

If updating an older pre-0.2 `ctx` binary where `ctx hook --help` fails, run `"$CTX" hooks` **without** `--claude` and merge `.claude/settings.json` safely with:

```bash
python3 SKILL_DIR/scripts/install_helper.py merge-claude-hooks [--no-stop]
```

## Step 5 — Tune config & optional initial seeding

- **Budget check**: Compare `AGENTS.md` character count against `budgets.top_level_chars` in `.context/config.toml`; adjust `top_level_chars` or trim prose if needed.
- **Optional advanced configuration**: Read `references/configuration.md` if you need `[session] verify_command`, `[medium] trusted_users` / `trusted_associations`, `[sync.domain_globs]`, or `.mcp.json` setup for `ctx mcp`.
- **Initial fact seeding (only if requested)**:
  - Check `"$CTX" list` first; if valid `agent-context` proposal threads already exist, curate or `/supersede` them rather than opening duplicate issues.
  - Otherwise inspect the repository's key architecture, build/test commands, and conventions, propose 3–6 durable facts with evidence paths via `"$CTX" propose`, and run `"$CTX" curate --provider heuristic` (or `--provider auto` when an LLM API key is available in the environment). Note: when using `github-issues` or `github-discussions`, `propose` opens live issues/discussions in the repository.
  - **Anchor-safety pitfall**: `ctx validate --check-anchors` extracts relative paths with extensions (from backticks or bare `dir/file.ext` text) and verifies they exist in the repo. Do not put non-repo or home-relative file paths (such as `.gemini/settings.json`) in backticks or bare `dir/file.ext` form; phrase them in prose (for example, `` `settings.json` under the user's `.gemini` dir ``).
  - Because `ctx curate` (and `ctx sync`) regenerates `.agents/skills/agent-context/scripts/ctx` using upstream's default URL, re-run `python3 SKILL_DIR/scripts/install_helper.py post-init` (reusing the same `--pin`, `--token-env`, `--install-source`, and `--private-source-secret` flags from Step 3) immediately afterward.

## Step 6 — Verify and report

1. Run validation from `"$REPO_ROOT"`:
   ```bash
   "$CTX" validate --check-anchors
   ```
   This must exit `0`.
2. Verify all generated symlinks (`CLAUDE.md`, `.claude/skills/agent-context`, `.cursor/rules/ctx-*`) resolve to valid targets (`ls -la`, `readlink`) and review `git status`.
3. Report concisely to the user:
   - Files created or modified.
   - GitHub repository settings configured vs. remaining manual steps (refer to `references/configuration.md`):
     - Confirm **Allow GitHub Actions to create and approve pull requests** along with the actual `default_workflow_permissions` reported by `enable-actions-pr` (flagging `write` as a recommended change to `read` in **Settings → Actions → General**)—or report enabling it manually only if `enable-actions-pr` was skipped or failed.
     - Confirm whichever LLM secret is configured (`ANTHROPIC_API_KEY`, `OPENAI_API_KEY`, or `GEMINI_API_KEY`) if `sync-llm-secret` succeeded—or note that `[llm] provider = "auto"` runs in deterministic `heuristic` mode until a key is added (see `references/configuration.md` for first-time setup options).
     - Confirm `AGENT_CONTEXT_TOKEN` was synced via `sync-ci-secret`—or remind the user to add it (fine-grained PAT with `Contents: Read` on `techleek/agent-context`) if `sync-ci-secret` was not run.
     - Enable GitHub Discussions (and optional `Agent Context` category) if using `github-discussions`.
   - Remind the user to review `git diff` and commit the bootstrapped files.
   - If you are editing this skill itself inside a shared skills repository, remember to sync the updated skill to your agent environments (`ai-skills update`, or `/sync-ai-common` in cloud sessions).
