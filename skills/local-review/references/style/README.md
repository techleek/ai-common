# Shared style guides

The **style** and **maintainability** angles of `local-review` load every `*.md`
here (except this README), then the repo's own guides
(`.agents/review/style/*.md` or `docs/style*.md`), which win on conflict.

Conventions, so reviewers can cite precisely:
- One file per language or area (`general.md`, `python.md`, `shell.md`, ...).
- Each rule gets a stable ID heading, e.g. `### PY-3 Prefer pathlib`, and reviewers
  cite it as `python.md#PY-3`. Don't renumber; retire IDs instead.
- Each rule says **why** in one line, so reviewers can judge edge cases.
- Only include what a linter or formatter can't enforce. Name the tool for the rest.

## Evolving guides over time

`/local-review` proposes updates from converged findings and resolved trade-offs in its
report, then applies approved updates via `../../scripts/guide.py` (see `../guide-evolution.md`):
- **Repo-local:** uses `agent-context` (`ctx propose`, `+1`, `clarify`, `dispute`, `supersede`)
  when `.context/config.toml` is configured, falling back to `.agents/review/style/*.md` (or
  existing `docs/style*.md`).
- **Shared (`ai-common`):** updates `*.md` files here via an isolated `ai-common` worktree and
  PR (never dirtying `~/.agents/ai-common`'s `main` branch).
- **Retiring rules:** retired Markdown rules keep their ID with `*(Retired)*` in the heading
  (`### PY-2 ... *(Retired)*`) so existing citations never break or renumber.
