---
name: sync-ai-common
description: Sync, install, update, or refresh shared skills from techleek/ai-common in Claude Code, Codex, Cursor, Gemini CLI, OpenCode, Antigravity, or other Agent Skills clients. Use when the user asks to sync ai-common skills locally or in a cloud session.
---

# Sync ai-common skills

Choose one destination. For Antigravity cloud custom skills, use the saved-skill
workflow below when both `list_skills` and `save_skill` are available. Otherwise
use the shell workflow. If the user specifically wants saved custom skills and
the API is missing, explain that shell links only affect the current environment.
If neither workflow is available, give the user the applicable shell commands.

## Shell workflow

Use the existing per-user installer. It links whole skill directories, including
bundled files. Codex, Cursor and OpenCode read the shared hub. Claude Code,
Gemini CLI and Antigravity IDE/CLI get links when detected. Keep saved targets
and skill selections unless the user asks to change them. Explicit `--target`
flags replace the target list and can cause duplicates for hub readers.

1. **Verify the source before running it.** Use Python 3.11+ and the intended
   user's home. If `AI_SKILLS_HOME_DIR` points elsewhere, stop to clarify
   the destination because the bootstrap script uses `HOME`. Set
   `dest="$HOME/.agents/ai-common"`. A missing `$HOME/.agents/ai-common.json`
   means first install. Stop on unreadable or invalid state.
   - Check `AI_COMMON_HOME` first, then `$dest`. Validate each configured or
     existing path as a trusted techleek/ai-common Git checkout with `skills/`,
     `install.sh`, `bin/ai-skills` and `scripts/ai_skills.py`. Stop on an
     invalid override, dangling link, conflicting checkouts or unexpected
     origin. Never overwrite a foreign path, including `$HOME/.local/bin/ai-skills`.
   - **Existing state:** preserve the original logical checkout path. For an
     installation using `AI_COMMON_HOME` directly, keep the override and set
     `repo="$AI_COMMON_HOME"` even if `$dest` is absent. Otherwise use
     `repo="$dest"` and unset the override for this sync. Check hub symlink
     targets without resolving them to distinguish these layouts. Stop if
     the original root is missing or ambiguous. Run `"$repo/bin/ai-skills" status`
     and verify the reported checkout matches. Skip the bootstrap.
   - **First install:** use `repo="$dest"` when present. Otherwise set `repo`
     to a verified persistent source (the override or a workspace checkout
     the user wants linked). If neither exists, create the default checkout:
     ```sh
     mkdir -p "$HOME/.agents" &&
       git clone --branch main https://github.com/techleek/ai-common.git "$dest"
     ```
     Set `repo="$dest"` after cloning. Never link to a temporary clone.
     Unset `AI_COMMON_HOME` for bootstrap so links go through `$dest`.
     Whenever using this layout, tell the user to remove any persistent
     override or set it to the literal default path before future updates,
     since a physical source path can make managed links appear foreign.
2. **Choose whether to pull.** Check `git -C "$repo" branch --show-current`
   and `git -C "$repo" status --porcelain --untracked-files=no`. Stop on
   inspection errors. For tracked changes, detached HEAD or a branch other
   than main, leave links unchanged and explain that syncing would expose
   local work unless the user explicitly requested that source. For requested
   local work skip all pulls. Never reset or switch branches.
3. **First install.** On pre-existing clean main, unless using local work,
   run `GIT_TERMINAL_PROMPT=0 git -C "$repo" pull --ff-only` before selecting skills. Stop and
   report a failed pull. A fresh clone needs no pull. Use the bootstrap
   script to create the launcher and configure automatic updates. In cloud
   or ephemeral sessions **and for any requested local work**, prefix the
   bootstrap with `AI_SKILLS_NO_AUTOUPDATE=1` to avoid enabling future pulls.
   Before either command, require `$HOME/.local/bin/ai-skills` to be absent
   (including no dangling link) or a symlink already targeting exactly
   `$dest/bin/ai-skills`. Otherwise stop because bootstrap replaces it.
   If `$dest` exists, require `$dest/.git` to be a directory. For a linked
   worktree with a Git file there, stop and explain that bootstrap would
   attempt to clone into the occupied path. A worktree outside an absent
   destination can use the external source command below.
   - Default checkout (including an existing link): `sh "$dest/install.sh"`.
   - External source with absent destination:
     `sh "$repo/install.sh" --source "$repo"`. This establishes the default
     link before creating hub links. Never install directly from the source.
   - Append one `-s NAME` per requested skill, otherwise install all.
4. **Existing install.** For clean main, unless using local work, run
   `"$repo/bin/ai-skills" update --strict`. It pulls under the installer's
   lock, so it cannot race background auto-updates, and exits 1 without
   relinking if the pull fails. If the checkout predates `--strict`, it exits 2
   with `unrecognized arguments`: run `GIT_TERMINAL_PROMPT=0 git -C "$repo" pull --ff-only`
   once, stop and report if that fails, then rerun `update --strict`.
   Proceed to Step 5 only when `update --strict` exits 0, or exits 1 with
   stderr containing solely `leaving it alone` link-conflict warnings (the pull
   succeeded; report the conflicts). For anything else, stop before Step 5 and
   report: `git pull failed`, a second exit 2 after the one-off pull, or any
   other non-zero exit or traceback. Plain `update` would only warn and keep
   stale skills.
   For explicitly requested local work use `"$repo/bin/ai-skills" install`
   without arguments to reconcile without pulling. Skip that no-pull command
   only if the existing state's `skills` is `[]`, since install would select all.
   Warn that existing hooks, plugins or cron jobs can still pull local work
   later. Do not change existing auto-update preferences without a request.
5. **Verify.** Capture stderr and exit codes from each bootstrap, install or
   update. After bootstrap use `repo="$dest"`. If bootstrap failed, report
   that saved state alone does not confirm auto-update setup. If only link
   conflicts interrupted a normal persistent main install after state was
   saved, report the conflicts and run `"$dest/bin/ai-skills" autoupdate on`
   to finish setup. Skip this for local work, cloud, ephemeral sessions,
   explicit opt-outs or other failures. Report any setup errors.
   Report conflicts even when `status` shows reachable files. Run
   `"$repo/bin/ai-skills" status` if available and report revision, targets,
   reachable skills, invalid or broken links and failures. Leave foreign files
   and links alone. Ephemeral links may disappear on teardown and clients
   may need a new session to reload.

## Antigravity cloud saved skills

1. **Locate or fetch `techleek/ai-common`**:
   - Check for an existing `ai-common` checkout (containing `skills/` and `scripts/ai_skills.py`) in:
     - `$AI_COMMON_HOME` (if set)
     - current working directory
     - `$HOME/.agents/ai-common` or `$HOME/*/ai-common`
   - If a local checkout is found:
     - Check its branch (`git -C <repo> rev-parse --abbrev-ref HEAD`) and cleanliness (`git -C <repo> status --porcelain`).
     - If on `main` and clean, run `git -C <repo> pull --ff-only`.
     - If detached HEAD, on a non-`main` branch, dirty, or if `git pull --ff-only` fails, warn the user and fall back to a fresh temporary clone below (unless the user explicitly asked to sync their local branch/uncommitted changes).
   - Otherwise (or on fallback), shallow-clone `main` into a temporary directory created with `mktemp -d`:
     ```bash
     TMP_DIR=$(mktemp -d)
     git clone --quiet --branch main --depth 1 https://github.com/techleek/ai-common.git "$TMP_DIR" \
       || gh repo clone techleek/ai-common "$TMP_DIR" -- --branch main --depth 1
     ```
     Always clean up `"$TMP_DIR"` (`rm -rf "$TMP_DIR"`) even if cloning or syncing fails.

2. **Discover skills**:
   - List subdirectories in `<repo>/skills/` that contain a `SKILL.md` file, skipping any directory whose name starts with `.` or `_`.

3. **Import/update each skill**:
   - Call `list_skills` first to inspect currently available skills. Note that `list_skills` includes workspace-loaded skills, so when syncing from a workspace checkout, avoid claiming newly added vs. updated status based solely on `list_skills`.
   - For each `<repo>/skills/<name>`, call `save_skill` with:
     - `skill_dir`: `<repo>/skills/<name>`
     - `overwrite`: `true`
   - Using `skill_dir` preserves bundled `references/`, `scripts/`, `assets/`, and other files.
   - If `save_skill` fails for one skill, record the error and continue syncing the remaining skills.

4. **Clean up and report**:
   - Remove `TMP_DIR` if created (`rm -rf "$TMP_DIR"`).
   - Report the synced skills, any per-skill errors, and any local-checkout warnings, noting that saved custom skills persist in Antigravity Customizations for future cloud sessions.
