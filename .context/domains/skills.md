# Domain: skills
<!-- ctx:domain=skills char_limit=12000 -->

> Curated knowledge and conventions for the `skills` domain.

## Facts (Stack-Ranked)

_Always-loaded `skills` facts in `AGENTS.md`: `F-004`, `F-005`, `F-006`._

- **[F-011]** `skills/local-review/scripts/ledger.py` (`record-run`, `init`/`rev-start --model`, revision-scoped `export-state`) and `skills/local-review/scripts/gh_bridge.py` (fenced JSON envelopes after empty `local-review:(review|author):v1` markers, `post-author --model/--roles` rejecting placeholders with env fallback) emit review/author telemetry. `[+1 | scope:domain | 2027-01-02 | refs:#18]`
- **[F-009]** local-review guide evolution uses `skills/local-review/scripts/ledger.py` (survival gating, G-IDs) and `skills/local-review/scripts/guide.py` (`--repo-root` before `ctx`; `--shared-root` worktree keeps main clean). `[+1 | scope:domain | 2026-12-27 | refs:#10]`
