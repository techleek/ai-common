# Eval results: real PRs

Each `pr-*` case replays a merged PR that a later PR had to fix. The review runs on a branch with
only that PR squashed onto its base, so the fix can't leak in. **Recall** means the review reports
the bug that the fix PR fixed. **Precision** means its confirmed findings at medium or above are
real. Harness: headless `claude -p` on Opus, with the skill loaded as a plugin (with_skill) or
without it (baseline, one agent with the same prompt). Costs are list prices.

| Iter | Case | Arm | Recall | Precision | Cost | Time (s) | Note |
|---|---|---|---|---|---:|---:|---|
| 3 | pr-mindroom-runtimepaths | with_skill | ❌ | ✅ | $7.60 | 630 |  |
| 3 | pr-mindroom-runtimepaths | without_skill | ❌ | ✅ | $1.78 | 3406 |  |
| 3 | pr-orca-screencast-race | with_skill | ✅ | ✅ | $18.80 | 1333 |  |
| 3 | pr-orca-screencast-race | without_skill | ✅ | ✅ | $3.19 | 422 |  |
| 3 | pr-sqlglot-teradata-title | with_skill | ✅ | ✅ | $3.85 | 474 |  |
| 3 | pr-sqlglot-teradata-title | without_skill | ✅ | ✅ | $0.44 | 130 |  |
| 4 | pr-argus-loop-supervision | with_skill | ✅ | ✅ | $6.83 | 619 |  |
| 4 | pr-argus-loop-supervision | without_skill | ✅ | ✅ | $1.03 | 359 |  |
| 4 | pr-mindroom-runtimepaths | with_skill | ✅ | — | $6.21 | 487 | partial run: cut off by the usage limit after the owner phase; graded from WORKDIR ledger |
| 4 | pr-relay-query-guard | with_skill | ✅ | ✅ | $7.75 | 675 |  |
| 4 | pr-relay-query-guard | without_skill | ✅ | ✅ | $1.19 | 385 |  |
| 4 | pr-skrub-default-score | with_skill | ✅ | ✅ | $7.65 | 991 |  |
| 4 | pr-skrub-default-score | without_skill | ✅ | ✅ | $1.36 | 767 |  |

**with_skill** (complete runs, n=6): recall 5/6, mean cost $8.75, mean time 787 s

**without_skill** (complete runs, n=6): recall 5/6, mean cost $1.50, mean time 912 s

The mean time for the baseline is skewed by one mindroom run that ran the full test suite (3406 s).

## What this shows (December 2026)

- **Recall is no better than a single Opus review** on these cases; both missed only mindroom,
  whose bug was mostly already present on main. The skill costs about 6× more.
- **The skill adds depth**: 1–3 extra real medium or high findings per PR that the baseline
  missed. Examples: relay's transaction-leak wedge and its SQLite write lock; skrub's stale
  scorer kwargs and a missing `score()` method hidden as NaN; sqlglot's silent `FROM f(title)`
  mis-parse; orca's dropped taps.
- **The skill adds noise**: 10–17 low findings per report. From 0.3.0 the report lists them one
  line each.
- **Probes matter.** Baselines settled questions by running code. After probes were added
  (fa79070), skill runs cited base-vs-head probes (relay, skrub, argus, mindroom). On mindroom,
  a probe let the owner scope the RuntimePaths finding correctly.

## Changes driven by these runs
- c394079: a combined quality finder, at most 10 findings per finder, and severity
  calibration (iteration 2: orca produced 42 quality findings).
- fa79070: probes on head vs `WORKDIR/base` (iteration 3: mindroom finders grepped instead of running code).
- 96ad6d5: narrower deep-tier refuters, work budgets, one-finder sibling hunts (iteration 3: orca $18.80, 94% Opus).
- 0.3.0: low and nit findings listed one line each in the report.

## Cost breakdown and follow-up tests (December 6, 2026)

Where the money goes (relay $7.75 / skrub $7.65, current version): finders $3.6 / $3.5 (+$1.1
sibling round), **planner $2.3 / $2.5**, refuters $2.1 / $0.9. The planner was woken 16 times by
background workers, at ~80k tokens of context each wake, and ran 11–13 probes in its own context.

- **Bug-hunter on Sonnet** (same brief, high effort; one run each): relay found both of Opus
  bug-hunter's unique bugs ($0.39 against ~$0.92); sqlglot missed its unique medium finding;
  orca (32 files) missed its unique finding and the ground-truth race, and wrote a malformed
  file ($0.91 against ~$3.56). Verdict: keep bug-hunter on the deep tier.
- **Overlap of correctness and bug-hunter**: of 39 confirmed findings at medium or above, 15 came
  from both, 8 from only correctness, 8 from only bug-hunter. Don't merge them.
- **Judges per finding**: replaying 38 three-judge findings, the first two judges alone gave the same
  verdict in 37 (one judge alone: 33). The one difference changed only the final severity.

Changes: 2 judges per finding (3 for critical); `-deep` packets so only serious findings get
deep-tier refuters; the planner waits for each phase together and hands probes for disputes to one arbiter.

### Validation runs on relay (same case, one run each)

| Version | Cost | Time | Recall | Planner | Refuters | Notes |
|---|---:|---:|---|---:|---:|---|
| 0.3 (iteration 4) | $7.75 | 675 s | yes | $2.26 | $2.10 | |
| 0.4.0: two judges, `-deep` packets, phase waits, arbiter | $6.77 | 456 s | **no** | $1.28 | $1.62 | context.md wrongly said "Postgres"; no finder saw the SQLite bug |
| 0.4.1: + verified context.md, tests run in step 0 | $5.89 | 674 s | yes | $2.04 | $1.15 | test run found the budget failure (head fails, base passes); 3 of the top 4 findings are the known bugs |
| 0.5.0: workers read own briefs, foreground waits, report edited in place | $5.41 | 660 s | yes | **$1.05** | $0.96 | planner 26 turns (was 37); all 14 workers foreground; finders now $3.83 of the total |
| 0.5.1: stricter rules for conditional angles (4ec0b5c) + trial claims board | **$3.78** | 740 s | yes | $0.95 | $0.42 | panel dropped concurrency and security (−$1.5); the SQLite write lock wasn't reported this time; query budget still high |

Lesson: `context.md` is a premise every finder shares. A wrong fact in it is a correlated failure.

### Which finders earn their cost (all saved ledgers)

Confirmed findings at medium or above that only one finder reported:

| Angle | Runs on panel | Medium+ confirmed | Unique |
|---|---:|---:|---:|
| concurrency | 8 | 16 | **0** (every high it found, bug-hunter also found, including the orca race) |
| security | 3 | 4 | 1 (not a security issue: a missing throttle) |
| performance | 5 | 6 | 2 |
| api-compat | 8 | 9 | 1 |

None of these PRs was security- or concurrency-centred, so this says the generalists cover
*incidental* races and security issues. It says nothing about diffs whose core is locking or auth.

### Tried and dropped: a shared claims board

Finders reported the same bug in 30–47% of their reports (the most serious bugs by 4–6 finders,
each re-proving them). We tried `WORKDIR/claims.md`: finders append bugs they've proven and cite
the board instead of re-proving. In the relay run every finder read the board at its first step,
when it was empty, and bug-hunter wrote its claims in one batch at the end. No finding cited the
board, and duplication stayed at 45%. Parallel finders prove the obvious bugs at the same time,
so a board can't help unless finders are staggered, which would double the wall time. Removed.
