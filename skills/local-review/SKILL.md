---
name: local-review
description: Adversarial multi-agent code review of local changes. Fresh finder subagents each attack the diff from one angle (concurrency, correctness/reliability, bug hunting, security, performance, API/compat, tests, maintainability/prose, style/best practice). Routed refuter subagents try to knock each finding down, angle owners handle contested findings, and a planner resolves trade-offs across incremental rounds. Supports follow-up commit reviews, GitHub PR watch loops with address-feedback, and guide evolution proposals from converged findings. Use for /local-review, a "deep", "thorough", "adversarial" or "multi-angle" review of a diff, branch, commit range, PR or files. Works in Claude Code and other agent tools; degrades to sequential passes where subagents aren't available.
---

# Local review: adversarial, multi-angle, convergent

You are the **planner**. You don't investigate code yourself unless you're
arbitrating. You scope the change, dispatch small single-purpose workers, let
`scripts/ledger.py` do the bookkeeping, and read only summaries and disputes.

**Keep your own context small; it's the most expensive one in the review.** Every turn you
take re-reads all of it, so in the evals the planner cost more than any single worker.
- **Wait for a phase together.** Start every worker of a phase in one message and collect the
  results together. In Claude Code, pass `run_in_background: false` on every Agent call (the
  default may be background), and run long commands such as the test suite as blocking calls
  with a timeout, not as background tasks. Each background completion wakes you for a full
  re-read of your context (34 wakes at ~80k tokens in one eval run).
- **Dispatch with short prompts.** Workers read their own briefs (`references/briefs/`); you send
  only the parameters (`references/briefs/README.md`). Don't read or copy the briefs yourself.
- **Read outputs through the ledger** (`L summary`, `L status`), not by opening worker files or
  printing reports.

**The pipeline, per round:**

```
find (one finder per angle) ─► ledger ingest/route ─► refute (routed judges from other angles)
   ─► ledger triage ─► unrefuted: confirmed  |  refuted: owner of that angle  |  conflict: trade-off
   ─► owner decides (uphold / amend / retract) ─► planner arbitrates the rest ─► converge or next round
```

Why it's built this way:
- **Every worker is fresh and narrow.** Finders hold one angle, refuters hold
  only their routed batch, and owners hold only contested findings. Nobody
  carries another phase's context, which keeps each context small and stops
  workers anchoring on their own earlier conclusions.
- **Owners read details only when there's disagreement.** Most findings are
  settled by refuters alone.
- **Disagreement is resolved on the record.** Owners answer their critics, and
  competing advice between angles becomes an explicit trade-off, not two
  contradictory findings.
- **Bookkeeping lives in a script.** Merging, routing, triage and the report draft are
  deterministic, so the planner's context stays small however many findings there are.

Before you start, read `references/runtime.md`. It covers which model and effort
to give each role, and how to adapt to the tool you're running in (subagent
support, file access, missing Python).

## Invocation

`/local-review [target] [--angles a,b,...] [--rounds N] [--quick] [--min-severity low|medium|high] [--budget low|normal|high] [--followup [WORKDIR]] [--watch] [--pr <N|URL>] [--max-cycles N] [--wait-for author|push|any] [--allow-users u1,u2]`

- **target**: nothing (default) = uncommitted changes, including untracked files, plus
  the commits on this branch since it left the default branch. Otherwise a commit range
  (`A..B`), a branch, a PR number, or paths.
- `--quick`: one round, at most 4 angles, at most 2 judges per finding. **This is the default
  for small diffs** (under ~80 changed lines) unless the user passes `--rounds` or asks for a
  thorough review: on a small diff the full machinery costs more than it finds.
- `--rounds`: maximum number of rounds. Default 3.
- `--min-severity`: the threshold for full refutation and for convergence. Default `medium`.
- `--budget`: shifts the model tiers (`references/runtime.md`). Default `normal`.
- `--followup [WORKDIR]`: incremental follow-up review reusing `WORKDIR` (or PR comment state)
  to verify open findings, check author rebuttals/stale rejections, and hunt bugs only in `prev_head..HEAD`.
- `--watch`, `--pr <N|URL>`, `--max-cycles N`, `--wait-for author|push|any`, `--allow-users u1,u2`:
  GitHub PR sync and cross-machine author↔reviewer watch loop (`--watch` auto-detects the current branch's PR when `--pr` is omitted; pass `--pr <N|URL>` to target any PR; `--max-cycles` defaults to 10).

**When `--followup`, `--pr`, or `--watch` is passed**, read `references/github-loop.md` first and
follow it using `scripts/gh_bridge.py` and `scripts/ledger.py`. For normal local reviews, continue
with Step 0 below.

`SKILL_DIR` below means the directory this file is in. Its location depends on
the tool, e.g. `~/.claude/skills/local-review` or `~/.agents/skills/local-review`.
`L` means `python3 SKILL_DIR/scripts/ledger.py`.

## Step 0: Scope (planner)

1. Resolve the diff. Default: `base=$(git merge-base HEAD origin/<default>)`
   (or the local default branch), then the diff against `base`, plus untracked files.
2. Make a work dir (WORKDIR) **outside the working tree**:
   `${TMPDIR:-/tmp}/local-review/<repo>-<shortsha>-<timestamp>/`. Don't use `.git/`: some
   tools block subagents from writing there. If the temp dir isn't writable, see
   `runtime.md` → "Never downgrade because of file access". Write into it:
   - `diff.patch`: the exact diff under review, so every worker reviews the same bytes,
     even in tools where workers can't run git;
   - `base/`: a pristine copy of the base commit for probes (`references/protocol.md` →
     "Probes"): `mkdir WORKDIR/base && git archive <base> | tar -x -C WORKDIR/base`. It
     doesn't touch the repo or `.git`. Skip it for a repo over ~1 GB and say so in `context.md`;
     workers then compare with `git show <base>:<path>` instead;
   - `context.md`: the target, base SHA, repo root, the base copy's path, the command that runs
     the repo's code or tests (e.g. `.venv/bin/python`, `npm test --`), and paths to house rules
     (`CLAUDE.md`, `AGENTS.md`, `CONTRIBUTING.md`), style guides (`SKILL_DIR/references/style/*.md`
     for the languages in the diff and the repo's `.agents/review/style/*.md` or `docs/style*.md`,
     which win on conflict), and any `.context/domains/*.md` facts (`agent-context`). Run
     `python3 SKILL_DIR/scripts/guide.py inspect --repo <REPO> --skill-dir SKILL_DIR` to
     discover these paths deterministically.
     **Write only facts you checked, each with the file it came from** (e.g. "default DB:
     SQLite, `transaction_mode=IMMEDIATE`, `relay/settings.py:296`"). Never describe the stack,
     the database or how tests run from a guess. Every finder starts from this file, so one
     wrong premise misleads them all at once. Point to where things are rather than summarising.
3. **Run the existing tests once** on head: the suite if it finishes in about 5 minutes,
   otherwise the tests for the changed modules. Keep only the summary in your context
   (e.g. `... 2>&1 | tail -15`). If anything fails, rerun those tests on `WORKDIR/base`.
   Record "fails on head, passes on base" in `context.md`, and as a finding in
   `WORKDIR/r1-find-test-run.json` (finder format, angle `test-run`), which `ingest` picks up
   with the finders' files. It's the cheapest strong evidence in the review. If tests can't run (no database,
   no network), say so in `context.md`.
4. Skim the diff yourself. You need enough of a picture to choose the panel and
   to arbitrate later; you don't need a full review.

## Step 1: Pick the panel

Read `references/angles.md`. These are always on the panel:
**correctness-reliability**, **bug-hunter**, and **quality**. Quality is one finder that
covers the maintainability, style and tests sections together. For diffs over ~800
changed lines, split quality into separate **maintainability**, **style** and **tests**
finders. Quality-type findings are cheap to produce and easy to over-produce, so one
finder at the standard tier keeps them proportionate.

Add another angle only when the diff **changes behaviour in its area**, not when code in that
area merely appears in it. The always-on generalists already catch the incidental cases: in the
evals, every high-severity concurrency finding was also found by bug-hunter, and the security
finder added one minor item in three runs. A deep-tier finder that finds nothing new still costs
about as much as a generalist.

| Angle | Add when the diff… | Not enough on its own |
|---|---|---|
| concurrency | adds or changes locking, threads, async tasks or cancellation, shared mutable state, queues or workers, retry/idempotency logic, or check-then-act on files, rows or caches | code that runs inside a web request, worker or async function, or calls a DB, without changing how it's synchronised |
| security | changes auth or permissions, handles secrets or tokens, parses untrusted input, builds shell/SQL/HTML/paths from input, deserializes, or adds dependencies or downloads | internal code that queries a DB through the ORM, sends email, or logs, with no new input from outside |
| performance | adds loops over unbounded data, queries or I/O in loops, caches, or code on a known hot path | a constant number of extra queries or calls (unless the repo has a budget for them) |
| api-compat | changes public functions or types, CLI flags, config keys, schemas, wire or file formats, or migrations | internal refactors with no exported surface |

When unsure, leave the angle out and say so in the panel line; ask the user only if the change
is centred on that area. `--angles` always wins.

Run `L init WORKDIR --base SHA [--head $(git rev-parse HEAD)] [--model <planner_model>] --target "<desc>" --panel a,b,... --min-severity <s>` (include `--head` whenever `HEAD` exists so follow-ups and exported state record the starting commit, and `--model` with your actual concrete model ID from your system prompt/runtime—never placeholders like `runtime-selected`, `default`, or `unknown`),
and tell the user the panel in one line, including what you skipped and why.

## Step 2: Find

Spawn **one finder per angle, all at once**: dispatch prompt from `references/briefs/README.md`
with role `finder`, explicitly selecting the concrete model and effort for that angle's tier from `references/runtime.md`. Each writes
`WORKDIR/r<N>-find-<angle>.json` and replies with a single line. For a diff over
about 1500 changed lines, give each angle several finders split by area
(`r<N>-find-<angle>-<area>.json`).
Record the spawned finders (with their explicit `model`, `tier`, `effort`, and `usd` / `input_tokens` / `output_tokens` if your tool surfaces subagent usage) in one call:
`L record-run WORKDIR --round N --batch '[{"role":"finder","angle":"...","tier":"...","model":"...","effort":"..."}]'`.

Then run `L ingest WORKDIR --round N --phase find`, which assigns IDs and merges
duplicates across angles. Skim `L summary WORKDIR`. If two findings are the same
issue and the script missed it, run `L merge WORKDIR F9 --into F4` (never
`resolve --status rejected`, which would list a real bug as rejected). Then run
`L route WORKDIR --round N`.

Routing sends each finding of at least `--min-severity` to 2 judges from other
angles (3 for a critical finding), chosen in this order:
- always one generalist;
- reviewers with findings in the same file, which is where competing advice comes from;
- the angles most likely to disagree.

Findings below the threshold go to a single low-severity batch judge. Critical findings, and
concurrency or security findings at high or above, go to separate packets ending in `-deep`,
so one serious finding doesn't move a whole packet to the deep tier. `route` prints the packet files.

## Step 3: Refute

Spawn **one refuter per packet, all at once** (role `refuter`, `PACKET` = the packet file), explicitly selecting the concrete model and effort for the packet's tier: deep tier for `-deep` packets,
standard for the rest, fast for `lowsev`. A refuter reads
its packet and the cited code, then takes one stance per finding: `refute` /
`endorse` / `conflict` / `abstain`. A stance without a `file:line` or guide
citation counts as `abstain`. It writes the packet name with `packet-refute` replaced by
`refute` (e.g. `r1-refute-bug-hunter-deep.json`).
Log the spawned refuters (plus optional `usd`/tokens if reported) in one `L record-run WORKDIR --round N --batch '[...]'` call.

Then run `L ingest WORKDIR --round N --phase refute` and `L triage WORKDIR --round N`.
Triage:
- confirms unrefuted findings (endorsed, or conflict-only);
- settles the low-severity batch;
- puts refuted findings into owner packets per angle;
- records conflicts as trade-offs;
- marks findings that nobody could judge for you to check.

## Step 4: Owners (only if triage produced owner packets)

Spawn **one owner per angle that has a packet**, all at once (role `owner`, deep tier with explicit model/effort). An
owner is a fresh agent with that angle's mandate. It weighs the finding against
its refutations and decides `uphold` (the refutation is wrong; say why with
evidence), `amend` (partly right; adjust severity, scope or fix), `retract`, or
`unsure`. It writes `r<N>-owner-<angle>.json`.
Log the spawned owners (plus optional `usd`/tokens) with `L record-run WORKDIR --round N --batch '[...]'`.

Then run `L ingest WORKDIR --round N --phase owner`.

## Step 5: Planner: arbitrate, resolve trade-offs, decide

1. Run `L status WORKDIR`. Read only what it lists: disputed findings (owner
   `unsure`, or nobody could judge) and pending ones.
2. **Arbitrate** each listed finding, then record the decision:
   `L resolve WORKDIR F7 --status confirmed|rejected|disputed --note "<one line>"`.
   If a finding can be settled by reading a line or two, do it yourself. Otherwise, or
   if a probe is needed, send all such findings to **one arbiter** (a deep-tier worker;
   role `arbiter` with `IDS`, explicit model/effort, logged via `L record-run`) and apply its decisions with `L resolve`. Your context is the most expensive
   one in the review, because every later turn re-reads it, so keep probe output and code out of it.
   Keep `disputed` only for questions about intent that only the user can answer.
   Also spot-check owner `uphold` decisions on high and critical findings, because
   owners are, by design, sympathetic to their own angle.
3. **Trade-offs**: for each conflict in the ledger, pick a recommendation with a
   one-line reason. You'll write these into the report. If a trade-off is genuinely
   hard, spawn one owner per side with both findings and let them propose a
   reconciled fix.
4. **Guide updates** (when converging): run `L guide WORKDIR list`. If proposals exist
   or a resolved trade-off / confirmed finding warrants a reusable non-linter rule, read
   `references/guide-evolution.md` and curate with `L guide add|edit|drop` (deduplicate,
   drop linter rules and one-offs; skip if nothing reusable emerged).
5. **Decide**: `status` reports whether the round converged. Run another round only if:
   - new confirmed findings ≥ `--min-severity` appeared, which suggests their
     siblings exist (the same mistake at other call sites, the mirror function,
     the other branch);
   - disputes remain that a targeted pass could settle;
   - a finder came back empty on code that clearly falls in its remit.

   Stop when it converged, at `--rounds`, or when only questions about intent remain.
   Tell the user in one line, e.g.
   "Round 2: sibling hunt for F3, recheck F9; bug-hunter + concurrency."

## Step 6: Incremental rounds

Set the panel for the round with `L panel WORKDIR --set ...`, listing only the
finders that are needed plus every angle that should judge. A sibling hunt is **one**
finder (the angle that found the original), not one per angle (`runtime.md` → "Work budgets"). Finders get:
- the output of `L summary WORKDIR` (one line per finding), so they don't re-report known items;
- a concrete **focus**: the siblings to hunt, the dispute to settle, the files not yet covered.

Repeat Steps 2–5 with `--round N+1`. Confirmed and rejected items are not
re-argued unless new evidence appears.

## Step 7: Report

Run `L report WORKDIR --out <where the user asked, else WORKDIR/report.md>`. It
drafts the verdict, the confirmed findings (with who found, endorsed or upheld
them; low and nit findings as one line each, so they don't bury the important ones), disputed findings, proposed style & best-practice guide updates (`G1`, `G2`, ...; read-only until approved), rejected and retracted findings with reasons, and
coverage (who judged each finding).
Don't print the draft and don't rewrite it whole. Edit it in place: add a short summary
under the verdict, fill in the trade-off recommendations, and add a coverage note for anything
not reviewed. Then show the user the report.

Don't edit the user's code or style guides during the review. Probes write only under `WORKDIR/probes/`. At the end, offer to fix confirmed findings and—when guide proposals exist—ask which proposals (`G1`, `G2`, ...) to submit or apply; only after user approval follow `references/guide-evolution.md` using `python3 SKILL_DIR/scripts/guide.py plan` and `apply --execute`.
