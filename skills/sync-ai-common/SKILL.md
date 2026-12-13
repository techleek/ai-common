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

1. Locate `ai-skills` on PATH or in `$HOME/.local/bin`. Run `ai-skills status`
   to identify the checkout. Without a launcher, look for `$AI_COMMON_HOME`,
   then `$HOME/.agents/ai-common`, then a trusted persistent ai-common checkout
   in the workspace. Verify it contains `skills/` and `scripts/ai_skills.py`.
   If none exists, clone as described in step 2 first.
   Use `python3 "$repo/scripts/ai_skills.py"` in place of `ai-skills` throughout
   (Python 3.11+) when the launcher is missing. Set `repo` to the checkout
   reported by `status`. Verify its origin is the intended repository
   before making changes.
2. **First install** (no `$HOME/.agents/ai-common.json`): if no checkout
   exists, clone into an unused persistent location. For the default location run
   ```sh
   mkdir -p "$HOME/.agents"
   git clone --branch main https://github.com/techleek/ai-common.git "$HOME/.agents/ai-common"
   ```
   Never overwrite an existing path or link skills to a temporary clone.
   Run `ai-skills install` to select all by default, or supply the requested
   `-s NAME` flags. A fresh clone needs no pull. For a pre-existing checkout,
   apply the safeguards in step 3 before installing, then run update on clean main.
3. **Refresh** an existing installation with `ai-skills update` on clean
   `main`. This pulls and reconciles links, including newly detected tools.
   Check `git -C "$repo" status --short --branch` first. For dirty, detached
   or non-main checkouts, warn and leave the checkout untouched unless the
   user requested local changes. To sync those changes use `ai-skills install`
   without pulling, preserving any explicitly empty selection by skipping install
   if the existing selection is empty. Never reset or switch branches.
4. Run `ai-skills status` again. Report revision, targets, reachable skills,
   conflicts, invalid or broken links and command failures. A pull warning
   means only local skills were reconciled even if update exited successfully.
   Leave foreign files and links alone. Mention that ephemeral environments
   may lose links on teardown and clients may need a new session to reload.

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
