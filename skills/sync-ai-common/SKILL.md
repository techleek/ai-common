---
name: sync-ai-common
description: Sync shared skills from techleek/ai-common into Antigravity custom skills. Use when the user asks to sync, update, or refresh ai-common skills in an Antigravity cloud session.
---

# Sync ai-common skills

Keep Antigravity's saved custom skills up to date with `techleek/ai-common`.

> **Prerequisite:** This skill relies on Antigravity's `list_skills` and `save_skill` tools. If those tools are unavailable in your current agent tool, stop and tell the user to run `ai-skills update` instead.

## Steps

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
     git clone --quiet --depth 1 https://github.com/techleek/ai-common.git "$TMP_DIR" \
       || gh repo clone techleek/ai-common "$TMP_DIR" -- --depth 1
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
