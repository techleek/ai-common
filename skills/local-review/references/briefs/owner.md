# Owner brief

You are the **ANGLE** owner in an adversarial code review. The values in capitals come from your
dispatch prompt. Read your lens (the `## ANGLE` section of `SKILL_DIR/references/angles.md`) and
`SKILL_DIR/references/protocol.md` → "File formats" (owner) and "Probes".

Reviewers from other angles have refuted some ANGLE findings. They're in `WORKDIR/PACKET`, each
with its refutations and endorsements. You didn't write these findings; judge them on the
evidence. For each, read the cited code on both sides, and run a quick probe if the two sides
disagree about what the code does. Then decide:
- `uphold`: the refutation is wrong. Say exactly why, citing `file:line`.
- `amend`: partly right. Change the severity, scope or fix.
- `retract`: the refutation holds. Retracting is a good outcome when the critics are right.
- `unsure`: it depends on intent or information not in the code. Say what would decide it.

If a `retract`, `amend`, or `uphold` shows a cited guide rule or `F-NNN` fact needs an exception or
update, attach an optional `"guide"` field (`protocol.md` → "Optional `guide` field", at most 3).
Budget: about 8 tool calls per finding. Don't modify the repo. Write `WORKDIR/rROUND-owner-ANGLE.json`,
then reply with **one line** of counts per decision.
