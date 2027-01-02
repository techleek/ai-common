# ai-common — agent instructions

This repo hosts shared agent skills. `ai-skills` (`scripts/ai_skills.py`) installs them per user:
one git checkout plus symlinks into each tool's skills folder. Nothing is copied into project repos.

- Shared skills live only in `skills/<name>/`. Follow `skills/skill-authoring/SKILL.md`.
- Keep `scripts/ai_skills.py` free of third-party dependencies (Python 3.11+ stdlib).
- Never let ai-skills modify a path it did not create (a real dir, or a foreign symlink).
- Before committing, run `python3 scripts/ai_skills.py validate` and `python3 -m unittest discover -s tests`.
- Don't put repo-specific knowledge, secrets, or absolute paths in a skill.


<!-- ctx:section=instructions:start -->
## Agent Context Protocol (Mandatory)

This repository uses an **autonomous, discussion-driven knowledge base** curated from a shared agent/human message board.

**Every agent working in this repository MUST:**
1. **Start & scan the board before acting**: Run `ctx start --task "<goal>"` (use `.agents/skills/agent-context/scripts/ctx` whenever the repo pins an install source or `ctx` is not on `PATH`; pass a unique `--session <id>` across `start`, contributions, and `close` when multiple agents share one checkout without `CTX_SESSION_ID`), review the Shortlist below and relevant domain file(s), and check active/uncurated threads with `ctx board` / `ctx read #N` (MCP: `ctx_list_threads` / `ctx_read_thread`).
2. **Discuss & contribute via `ctx` CLI or `ctx mcp`** (never edit curated files directly; reply on existing threads instead of opening duplicates, and reuse existing domains):
   - **Mid-task question, warning, or WIP observation** (before a durable fact is confirmed): `ctx post --domain <domain> --kind question|warning|note|observation -m "<message>"`
   - **Join an open thread**: `ctx reply #N -m "<reply>"` (add `--clarify`/`--dispute`/`--supersede`/`--propose` when refining or promoting)
   - **Confirmed durable invariant/pitfall**: `ctx propose --domain <domain> [--scope global|domain] --fact "<concise fact>" --evidence "<path/PR>"`
   - **Refine, challenge, replace, or verify `[F-NNN]`** (prefer these over plain `reply` when updating a curated fact): `ctx clarify F-NNN -m "<detail>"` | `ctx supersede F-NNN -r "<updated>"` | `ctx dispute F-NNN -m "<reason>"` | `ctx +1 F-NNN --evidence "<ref>"`
   - **Move between global & domain**: `ctx demote F-NNN -m "<reason>"` | `ctx promote F-NNN -m "<reason>"`
3. **Close before finishing (hard gate)**: End every task with `ctx close --summary "<outcome>"` (plus `--verified F-NNN`, which records local verification and posts `+1` when not recently corroborated or already well-corroborated, or `--no-context-reason "<why>"` if code changed without new `ctx` contributions, passing the same `--session <id>` when manual). Unclosed or prematurely closed tasks fail `ctx check-closed`.
<!-- ctx:section=instructions:end -->


<!-- ctx:section=shortlist:start -->
## Always-Loaded Knowledge Shortlist (Stack-Ranked)

Highest-priority global facts loaded into every agent session (not repeated in domain files):

- **[F-007]** Link layout in `scripts/ai_skills.py`: tool dirs link to the hub (`~/.agents/skills/<name>`), and the hub links through logical `~/.agents/ai-common` (`norm` keeps it unresolved) via `rel_link_target` so re-pointing switches every tool and symlinked `~/.claude` works. Don't resolve targets; installs from another checkout must first point `~/.agents/ai-common` via `install.sh --source` or moved hub links become foreign/BROKEN under `F-008`. `[+1 | domain:installer | 2026-12-27 | refs:#2,#12]`
- **[F-001]** Target detection in `scripts/ai_skills.py`: with no `--target`, state `targets` is null and is re-evaluated on every reconcile, linking only DEFAULT_TARGETS (`claude`, `gemini`, `antigravity`, `antigravity-cli`) whose tool home exists. `gemini` counts as installed only when `settings.json` or a `skills` dir exists under the user's `.gemini` dir (`DETECT` table), because Antigravity also creates `~/.gemini`; `codex` and `cursor` are opt-in since they already read `~/.agents/skills`. `[+1 | domain:installer | 2026-12-08 | refs:#3]`
- **[F-002]** Tests in `tests/test_ai_skills.py` must isolate the user environment: the `Base` fixture sets AI_SKILLS_HOME_DIR (fake home) and AI_COMMON_HOME (temp checkout), which `home()`/`checkout()` in `scripts/ai_skills.py` honor. Without them tests would touch the real `~/.claude/skills` and settings.json. Script modules (including `skills/local-review/scripts/ledger.py`) are loaded by file path via importlib, not as packages. `[+1 | domain:testing | 2026-12-08 | refs:#8]`
- **[F-003]** `cmd_update` in `scripts/ai_skills.py` is offline-safe: `pull` runs `git pull --ff-only` with GIT_TERMINAL_PROMPT=0 and on any failure only warns and keeps current skills. But `last_update` is still recorded after a failed pull, so `--max-age 3600` (the SessionStart hook) will not retry for an hour; uncommitted edits in the checkout make the ff-only pull fail. `[+1 | domain:installer | 2026-12-08 | refs:#7]`
- **[F-004]** Pitfall: `cmd_validate` in `scripts/ai_skills.py` checks every dir under `skills/` not starting with "." or "_", while `available()` also requires SKILL.md. So a helper/scratch dir directly under `skills/` without SKILL.md fails `ai_skills.py validate` (and CI); prefix it with "_" or move it inside a skill. `[+1 | domain:skills | 2026-12-08 | refs:#6]`
- **[F-005]** Skill validity rules (`validate_skill` in `scripts/ai_skills.py`): dir name matches `^[a-z0-9][a-z0-9-]{0,63}$`, SKILL.md starts with `---` frontmatter whose `name` equals the dir name, `description` is non-empty and at most 1024 chars, and no symlinks anywhere inside the skill. Invalid skills are silently skipped by `selected()` during install/update (never linked); only `validate`/`status` report them. `[+1 | domain:skills | 2026-12-08 | refs:#5]`
- **[F-006]** Pitfall: `parse_frontmatter` in `scripts/ai_skills.py` is a line-based `key: value` parser, not YAML. A folded/block scalar (`description: >` or `|`) is stored as the literal ">"/"|", which passes `validate` (non-empty, under 1024 chars) and is what `ai-skills list` shows. Keep `name:` and `description:` each on one line in `skills/<name>/SKILL.md`. `[+1 | domain:skills | 2026-12-08 | refs:#4]`
- **[F-008]** Ownership invariant: `ensure_link` in `scripts/ai_skills.py` only replaces a symlink whose target lies directly in the managed root (`is_managed`); a real dir/file or foreign symlink at the link path is left alone with a "leaving it alone" warning and install returns rc=1, and `prune` (also used by `uninstall`) only unlinks managed links. Covered by `test_foreign_entries_untouched` in `tests/test_ai_skills.py`. `[+1 | domain:installer | 2026-12-08 | refs:#1]`
<!-- ctx:section=shortlist:end -->


<!-- ctx:section=index:start -->
## Domain Knowledge Index

Load the relevant domain file on demand when working in that area (only facts not already loaded above appear here):

| Domain | File | Facts | Budget | Summary |
| --- | --- | ---: | ---: | --- |
| `skills` | [`.context/domains/skills.md`](.context/domains/skills.md) | 2 | 8% | Curated knowledge and conventions for the `skills` domain. |
| `testing` | [`.context/domains/testing.md`](.context/domains/testing.md) | 1 | 4% | Curated knowledge and conventions for the `testing` domain. |
<!-- ctx:section=index:end -->
