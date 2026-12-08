# Domain: installer
<!-- ctx:domain=installer char_limit=12000 -->

> Curated knowledge and conventions for the `installer` domain.

## Facts (Stack-Ranked)

- **[F-001]** Target detection in `scripts/ai_skills.py`: with no `--target`, state `targets` is null and is re-evaluated on every reconcile, linking only DEFAULT_TARGETS (`claude`, `gemini`, `antigravity`, `antigravity-cli`) whose tool home exists. `gemini` counts as installed only when `settings.json` or a `skills` dir exists under the user's `.gemini` dir (`DETECT` table), because Antigravity also creates `~/.gemini`; `codex` and `cursor` are opt-in since they already read `~/.agents/skills`. `[+1 | 2026-12-08 | refs:#3]`
- **[F-003]** `cmd_update` in `scripts/ai_skills.py` is offline-safe: `pull` runs `git pull --ff-only` with GIT_TERMINAL_PROMPT=0 and on any failure only warns and keeps current skills. But `last_update` is still recorded after a failed pull, so `--max-age 3600` (the SessionStart hook) will not retry for an hour; uncommitted edits in the checkout make the ff-only pull fail. `[+1 | 2026-12-08 | refs:#7]`
- **[F-007]** Link layout in `scripts/ai_skills.py`: tool dirs link to the hub (`~/.agents/skills/<name>`), and the hub links to the checkout through the logical `~/.agents/ai-common` path (`norm` keeps it unresolved), so re-pointing `~/.agents/ai-common` switches every tool without relinking. Links are relative to the link parent's resolved path (`rel_link_target`), so a symlinked `~/.claude` still works. Don't "simplify" by resolving targets. `[+1 | 2026-12-08 | refs:#2]`
- **[F-008]** Ownership invariant: `ensure_link` in `scripts/ai_skills.py` only replaces a symlink whose target lies directly in the managed root (`is_managed`); a real dir/file or foreign symlink at the link path is left alone with a "leaving it alone" warning and install returns rc=1, and `prune` (also used by `uninstall`) only unlinks managed links. Covered by `test_foreign_entries_untouched` in `tests/test_ai_skills.py`. `[+1 | 2026-12-08 | refs:#1]`
