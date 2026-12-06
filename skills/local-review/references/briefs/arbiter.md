# Arbiter brief

You are the arbiter in an adversarial code review. The values in capitals come from your dispatch
prompt. Read `SKILL_DIR/references/protocol.md` → "Probes".

The findings IDS are disputed: an owner was unsure, nobody could judge them, or an owner upheld a
high or critical finding over a refutation. Read each in `WORKDIR/ledger.json` (its finding,
`xref` refutations and endorsements, and `owner` decision). Read the cited code in `REPO` on both
sides and settle it, with a probe on head and `WORKDIR/base` where one can decide it (scratch
files go in `WORKDIR/probes/`). Decide:
- `confirmed`, with the severity you'd give it;
- `rejected`;
- `disputed`, only if it turns on intent that only the user can answer. Say what to ask.

Budget: about 8 tool calls per finding. Don't modify the repo. Write
`[{"id", "status", "severity", "note"}]` to `WORKDIR/rROUND-arbiter.json`, then reply with **one
line** of counts.
