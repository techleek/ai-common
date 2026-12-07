# Domain: skills
<!-- ctx:domain=skills char_limit=12000 -->

> Curated knowledge and conventions for the `skills` domain.

## Facts (Stack-Ranked)

- **[F-003]** Pitfall: `cmd_validate` in `scripts/ai_skills.py` checks every dir under `skills/` not starting with "." or "_", while `available()` also requires SKILL.md. So a helper/scratch dir directly under `skills/` without SKILL.md fails `ai_skills.py validate` (and CI); prefix it with "_" or move it inside a skill. `[+1 | 2026-12-07 | refs:#6]`
- **[F-004]** Skill validity rules (`validate_skill` in `scripts/ai_skills.py`): dir name matches `^[a-z0-9][a-z0-9-]{0,63}$`, SKILL.md starts with `---` frontmatter whose `name` equals the dir name, `description` is non-empty and at most 1024 chars, and no symlinks anywhere inside the skill. Invalid skills are silently skipped by `selected()` during install/update (never linked); only `validate`/`status` report them. `[+1 | 2026-12-07 | refs:#5]`
- **[F-005]** Pitfall: `parse_frontmatter` in `scripts/ai_skills.py` is a line-based `key: value` parser, not YAML. A folded/block scalar (`description: >` or `|`) is stored as the literal ">"/"|", which passes `validate` (non-empty, under 1024 chars) and is what `ai-skills list` shows. Keep `name:` and `description:` each on one line in `skills/<name>/SKILL.md`. `[+1 | 2026-12-07 | refs:#4]`
