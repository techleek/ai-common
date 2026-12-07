# Domain: testing
<!-- ctx:domain=testing char_limit=12000 -->

> Curated knowledge and conventions for the `testing` domain.

## Facts (Stack-Ranked)

- **[F-001]** Tests in `tests/test_ai_skills.py` must isolate the user environment: the `Base` fixture sets AI_SKILLS_HOME_DIR (fake home) and AI_COMMON_HOME (temp checkout), which `home()`/`checkout()` in `scripts/ai_skills.py` honor. Without them tests would touch the real `~/.claude/skills` and settings.json. Script modules (including `skills/local-review/scripts/ledger.py`) are loaded by file path via importlib, not as packages. `[+1 | 2026-12-07 | refs:#8]`
