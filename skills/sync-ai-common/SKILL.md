---
name: sync-ai-common
description: Sync shared skills from techleek/ai-common into Antigravity custom skills. Use when the user asks to sync, update, or refresh ai-common skills in an Antigravity cloud session.
---

# Sync ai-common skills

Keep Antigravity's saved custom skills up to date with `techleek/ai-common`.

## Steps

1. **Locate or fetch `techleek/ai-common`**:
   - Check if an `ai-common` checkout is already present in the workspace (e.g., current working directory or `$HOME/*/ai-common` with a `skills/` directory and `scripts/ai_skills.py`).
     - If present and the working tree is clean (`git -C <repo> status --porcelain` is empty), run `git -C <repo> pull --ff-only` to get the latest commits. If it has uncommitted changes, skip pulling and warn the user that local files are being synced as-is.
   - Otherwise, shallow-clone into a temporary directory created with `mktemp -d`:
     ```bash
     TMP_DIR=$(mktemp -d)
     git clone --quiet --depth 1 https://github.com/techleek/ai-common.git "$TMP_DIR" \
       || gh repo clone techleek/ai-common "$TMP_DIR" -- --depth 1
     ```

2. **Discover skills**:
   - List subdirectories in `<repo>/skills/` that contain a `SKILL.md` file.

3. **Import/update each skill**:
   - Call `list_skills` first so you can report which skills are newly added vs. updated.
   - For each `<repo>/skills/<name>`, call `save_skill` with:
     - `skill_dir`: `<repo>/skills/<name>`
     - `overwrite`: `true`
   - Using `skill_dir` preserves bundled `references/`, `scripts/`, `assets/`, and other files.

4. **Clean up and report**:
   - If you cloned into `TMP_DIR`, remove it (`rm -rf "$TMP_DIR"`).
   - Summarize the synced skills (created vs. updated) and note that they are now saved in Antigravity Customizations for future cloud sessions.
