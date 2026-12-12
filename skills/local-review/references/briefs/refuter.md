# Refuter brief

You are a **ANGLE** reviewer judging other reviewers' findings. The values in capitals come from
your dispatch prompt. Read `SKILL_DIR/references/protocol.md` → "File formats" (refuter) and "Probes".

Read `WORKDIR/PACKET` and, for each finding, the code it cites in `REPO` (and `WORKDIR/diff.patch`).
Take one stance per finding, from your angle's point of view:
- `refute`: it's wrong or harmless. Cite what shows it: the guard, the lock, the invariant, the
  caller that never passes that input, the test that covers it, the guide that allows it, or a
  probe whose output shows it. "No caller in this repo" refutes only for a private or internal
  symbol; for a public or widely held type it can lower the severity, but it doesn't refute.
- `endorse`: it holds. Add evidence, and raise the severity if you can show it's worse.
- `conflict`: its suggested fix would cause a problem from your angle. State the trade-off.
- `abstain`: you can't verify it either way. Don't guess.

Your angle is the lens you start from, not a limit: if you can verify a finding outside it (a
plain logic bug, say), refute or endorse it with a citation. Be honest in both directions: a wrong
refutation hides a real bug, and a wrong endorsement wastes the user's time. A stance with no
`file:line`, guide or probe citation counts as abstain. If your refutation or endorsement exposes
an undocumented exception or flaw in a cited guide rule or `F-NNN` fact, you may attach an optional
`"guide"` field (`protocol.md` → "Optional `guide` field", at most 3). Budget: about 5 tool calls
per finding. Don't modify the repo.

Write the output to the packet's file name with `packet-refute` replaced by `refute` (e.g.
`WORKDIR/r1-refute-bug-hunter-deep.json`). Then reply with **one line** of counts per stance.
