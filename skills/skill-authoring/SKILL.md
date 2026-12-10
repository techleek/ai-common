---
name: skill-authoring
description: Write, update, and publish a shared agent skill in the ai-common repo. Use when creating a new reusable skill, when changing a skill that lives under ~/.agents/skills (installed by ai-skills), or when `ai-skills status` reports an INVALID or BROKEN skill.
---

# Authoring shared skills (ai-common)

Shared skills live only in `ai-common/skills/<name>/`. Users install them with
`ai-skills`, which links `~/.agents/skills/<name>` (read by Codex, Cursor, and
OpenCode) as well as `~/.claude/skills/<name>` and `~/.gemini/skills/<name>`
to their ai-common checkout. Every installed copy
is that checkout, so an edit under `~/.agents/skills/<name>` is an edit to the
checkout. Commit it there and open a PR rather than leaving it uncommitted:
otherwise the next `git pull --ff-only` may fail and other users never get the change.

## Create a skill

1. `mkdir skills/<name>`: kebab-case, at most 64 chars, and must match `name:` below.
2. Write `skills/<name>/SKILL.md` (keep `name:` and `description:` each on one line—`ai-skills`
   uses a line-based parser, so multiline YAML `>`/`|` parses literally and still passes `validate`):
   ```markdown
   ---
   name: <name>
   description: <what it does + when to use it; <=1024 chars; this is what triggers it>
   ---

   # <Title>
   <concise instructions; push detail into references/*.md loaded on demand>
   ```
3. Optional: `scripts/` (executable helpers, stdlib-only), `references/`, `assets/`.
   No symlinks inside a skill.
4. Run `python3 scripts/ai_skills.py validate` and `python3 -m unittest discover -s tests`.
5. Open a PR. Once it's merged, users who installed with `--all` get the skill on their next update.

## Keep skills portable

- Work in Claude Code, Codex, Gemini CLI, Cursor, and OpenCode: plain Markdown
  with relative paths to bundled files, no tool-specific syntax unless guarded.
- Stdlib-only scripts; no machine-specific paths or secrets.
- Repo-specific knowledge belongs in that repo, not in ai-common.
