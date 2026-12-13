# Guide evolution: contributing to style & best-practice guides

`/local-review` feeds converged lessons back into the guides reviewers read next time—both
repo-local conventions and shared guides in `ai-common`—without turning the review itself into
a write operation or bloating guides with one-off noise.

## 1. When to evolve a guide

Only **converged, reusable** lessons qualify (`ledger.py` enforces this automatically):

1. **New reusable pitfalls or conventions (`propose`)** from *any* angle (not only `style`):
   confirmed bugs or traps that recur across files/PRs and a linter or formatter doesn't catch.
2. **Corroborations (`corroborate`)** of existing repo `agent-context` facts (`F-NNN`) or
   style guide rules (`house.md#HOUSE-1`, `python.md#PY-3`): automatically inferred when a
   confirmed finding cites `F-NNN` in `evidence`, or emitted explicitly when an existing rule
   caught a real issue.
3. **Rule edge cases or stale rules (`clarify` / `dispute` / `supersede`)**: when a refutation
   or owner `retract`/`amend` reveals an undocumented exception or an outdated rule.
   Refuter `guide` signals only survive when the refutation stood (finding `rejected` or owner
   `amend`); never when an owner upheld unmodified.
4. **Resolved trade-offs & intent calls**: when the planner settles a recurring conflict or
   disputed intent question (`L guide WORKDIR add ... --tradeoff ...`).

## 2. Planner curation & anti-bloat filter (Step 5)

Run `L guide WORKDIR list`. Before putting proposals in the report, prune aggressively:
- **Deduplicate** against existing repo `ctx` facts, repo Markdown rules, and shared guides
  from `context.md`. If a `propose` duplicates an existing rule/`F-NNN`, drop it or convert it
  to `corroborate`.
- **Drop linter/formatter rules**: anything `ruff`, `black`, `eslint`, `prettier`, or `gofmt`
  enforces belongs in tool config, not a prose guide.
- **Drop one-off bugs**: local logic slips with no generalizable pattern stay in the review only.
- **Cap volume**: keep at most ~5–8 high-signal proposals per review (`L guide WORKDIR drop G... --reason "..."`).

## 3. Scope routing (`repo` vs `shared`)

Default to **`repo`** whenever unsure.

| Scope | Put here when… | Hygiene check |
|---|---|---|
| `repo` | Architecture invariants, repo-specific house rules, logging/CLI conventions, framework/library choices, resolved repo trade-offs | May cite repo paths (verify anchors exist!) and `F-NNN` IDs |
| `shared` | Language idioms or universal engineering traps (`general.md`, `python.md`, `shell.md`, ...) useful in *any* repo | Must contain **zero** repo-specific paths, project symbols, secrets, or `F-NNN` IDs |

## 4. Hybrid backend execution (Step 8 — only after user approval)

Never edit guides, submit `ctx` threads, or open PRs during the review. Show `## Style & best-practice guide updates` in the report first, and apply **only** the IDs (`G1`, `G2`, ...) the user approves.

First preview the execution plan and check any anchor or shared-hygiene warnings:

```bash
python3 SKILL_DIR/scripts/guide.py plan WORKDIR --repo REPO --skill-dir SKILL_DIR --ids G1,G2
```

### Repo-local (`ctx` or Markdown fallback)

- **When `agent-context` (`ctx`) is configured and runnable** (`.context/config.toml` + `ctx` bin):
  `guide.py` routes `propose` and `F-NNN` targets (`corroborate`/`clarify`/`dispute`/`supersede`)
  through `ctx --repo-root REPO ... --agent local-review`. Remember: `ctx` writes to the
  discussion queue (`ctx propose` / `+1` / `clarify` / `dispute` / `supersede`) for periodic
  `ctx curate`; **never edit checked-in `.context/domains/*.md` directly**.
- **Fallback** (no `ctx`, or updating an existing Markdown rule ID like `house.md#HOUSE-1`):
  `guide.py` atomically updates `REPO/.agents/review/style/*.md` (or existing `REPO/docs/style*.md`),
  assigning monotonic IDs (`HOUSE-N`) and marking retired rules `*(Retired)*` without renumbering.

Apply approved repo proposals:

```bash
python3 SKILL_DIR/scripts/guide.py apply WORKDIR --repo REPO --skill-dir SKILL_DIR \
  --ids <repo_ids> --scope repo --execute [--session "$CTX_SESSION_ID"]
```

### Shared (`ai-common`) safe worktree PR flow

**Never dirty `~/.agents/ai-common`'s `main` branch** (that breaks `ai-skills update` fast-forward
pulls for all tools). `guide.py apply --execute` refuses to edit `SKILL_DIR` directly or write to a
checkout on `main`/`master`.

1. Create an isolated worktree from `origin/main` (or shallow-clone if no local `ai-common` checkout exists):
   ```bash
   WT=$(mktemp -d) && git -C <ai-common> fetch origin main && \
     git -C <ai-common> worktree add -b style/<slug> "$WT" origin/main
   ```
   *(If you are already inside an `ai-common` checkout on a feature branch, pass `--shared-root <ai-common>` instead.)*
2. Apply approved shared proposals into `"$WT"`:
   ```bash
   python3 SKILL_DIR/scripts/guide.py apply WORKDIR --repo REPO --skill-dir SKILL_DIR \
     --ids <shared_ids> --scope shared --shared-root "$WT" --execute
   ```
3. Validate inside `"$WT"`:
   ```bash
   (cd "$WT" && python3 scripts/ai_skills.py validate && python3 -m unittest discover -s tests)
   ```
4. Commit, push, open a PR with `gh pr create`, and remove the worktree:
   `git -C <ai-common> worktree remove "$WT"`.
5. **Offline / no-push fallback:** print the exact rule snippet and target file (`skills/local-review/references/style/<area>.md`) so the user can commit and open a PR later.
