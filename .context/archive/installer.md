# Archive: installer
<!-- ctx:archive=installer -->

> Lowest-ranked, superseded, or disputed facts archived when the domain file reached capacity.
> Facts here can be revived if newly corroborated via `ctx upvote <FACT_ID>`.

- **[F-006]** Target detection in `scripts/ai_skills.py`: with no `--target`, state `targets` is null and is re-evaluated on every reconcile, linking only DEFAULT_TARGETS (claude, gemini, antigravity, antigravity-cli) whose tool home exists. gemini is detected only via `.gemini/settings.json` or `.gemini/skills` because Antigravity also creates `~/.gemini`; codex and cursor are opt-in since they already read `~/.agents/skills`. `[+1 | 2026-12-07 | refs:#3 | reason:superseded (Superseded in #9)]`
