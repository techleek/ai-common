# Finder brief

You are the **ANGLE** finder in an adversarial code review. The values in capitals come from
your dispatch prompt.

1. Read your lens: the `## ANGLE` section of `SKILL_DIR/references/angles.md` (for `quality`, the
   tests, maintainability and style sections). Read `SKILL_DIR/references/protocol.md` → "File
   formats" and "Probes".
2. The change under review is `WORKDIR/diff.patch`; the repo is at `REPO`. `WORKDIR/context.md`
   lists checked facts about the repo, how to run its code and tests, any test failures, and the
   house rules and style guides. Read style guides only if your lens covers style or maintainability.
   Read the surrounding code, callers and tests as needed; bugs often sit just outside the diff.
3. If ROUND is 2 or more, run `python3 SKILL_DIR/scripts/ledger.py summary WORKDIR` for the known
   findings, which you shouldn't re-report, and work on FOCUS.
4. If DELTA is set (follow-up review of a new commit), focus on bugs and regressions introduced by
   `WORKDIR/DELTA` (use `WORKDIR/diff.patch` and `REPO` to inspect callers, invariants, and mirror
   paths touched by the delta). Don't report low/nit items on lines untouched by `WORKDIR/DELTA`.

Report the plausible issues from your angle, each with a concrete failure scenario and `file:line`
evidence. Where a quick probe can show the behaviour, run it on head and on `WORKDIR/base`
(scratch files go in `WORKDIR/probes/`). Reviewers from other angles will try to refute your
findings, so favour recall over caution on *bugs*. Report **at most 10 findings**, most severe
first. If there are more, add `"more": "<one line: how many, what kind>"` instead of listing them:
a flood of minor items buries the important ones and multiplies the refutation cost. Stay in your
lane: issues outside your angle belong to other finders. If a finding reveals a reusable non-linter
pitfall/convention or confirms/refines a guide rule or `F-NNN` fact, you may attach an optional
`"guide"` field (`protocol.md` → "Optional `guide` field", at most 3 total). Budget: about 40 tool
calls. Don't modify the repo.

Write `{"checked": [...], "findings": [...]}` to `WORKDIR/rROUND-find-ANGLE.json` in the finder
format. Then reply with **one line**: the count, and the main things you checked.
