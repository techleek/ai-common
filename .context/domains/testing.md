# Domain: testing
<!-- ctx:domain=testing char_limit=12000 -->

> Curated knowledge and conventions for the `testing` domain.

## Facts (Stack-Ranked)

_Always-loaded `testing` facts in `AGENTS.md`: `F-002`._

- **[F-010]** Tests mutating `os.environ` (see `tests/test_install_agent_context.py`) must snapshot and restore every `GIT_CONFIG_KEY_n`/`VALUE_n`, not just `GIT_CONFIG_COUNT`, or later `git` calls fail in cloud containers. `[+1 | scope:domain | 2026-12-27 | refs:#42]`
