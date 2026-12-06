# Protocol: briefs, file formats, routing, verdicts

Workers exchange data only through files in WORKDIR. Briefs point to files and
don't inline code, which keeps every prompt small. Each worker replies with
**one line** (counts and the file it wrote) so the planner's context doesn't grow.

## File formats

**Finder** → `r<N>-find-<angle>[-<area>].json`: an object with what was checked and the findings
(a bare array of findings is also accepted). `checked` goes into the report's coverage section,
which matters most when `findings` is empty:

```json
{"checked": ["every access to _items and reserved_total", "pool usage in server.py"],
 "findings": [ ...finding objects as below... ]}
```

A finding:

```json
[{"angle": "concurrency",
  "title": "reserved_total updated outside the lock",
  "file": "inventory/store.py", "line": 23, "severity": "high",
  "scenario": "Two reserve() calls on the 16-worker pool both read reserved_total=5 and both write 6; one reservation is lost.",
  "evidence": "store.py:23 increment runs after the `with self._lock` block (18-22); handlers use ThreadPoolExecutor (server.py:14).",
  "suggested_fix": "Move the increment inside the locked block."}]
```

Keep `scenario` to at most 2 sentences and `evidence` to `file:line` references
with a short gloss. Never paste code; judges open the files themselves.
Severity: critical (data loss, breach, crash in a common path) · high (wrong
result or outage in a realistic case) · medium (edge-case bug or real
maintenance trap) · low · nit. Severity rates the **impact on users of the code**, not
the importance to your angle:
- a missing test, a style problem or a maintainability problem is at most **medium**,
  unless it hides a concrete bug (then report the bug, rated by its impact);
- a change that breaks existing callers or behaviour (pickling, copying, an import, a
  CLI flag, a serialized format) is rated by who breaks, usually **high**, even when
  you found it from a compatibility or tests angle.

**Refuter** → `r<N>-refute-<judge>[-k].json`, one entry per finding in its packet:

```json
[{"id": "F4", "stance": "refute", "note": "Fill happens under the lock.",
  "evidence": "store.py:27-30", "severity_adjust": null, "conflicts_with": null}]
```

`stance` is `refute` | `endorse` | `conflict` | `abstain`. A non-abstain stance
with an empty `evidence` is counted as abstain. `conflicts_with` names the
finding ID or the concern the suggested fix collides with.

**Owner** → `r<N>-owner-<angle>.json`:

```json
[{"id": "F4", "decision": "retract", "reason": "Refuter is right: store.py:27 holds the lock.",
  "amended": null}]
```

`decision` is `uphold` | `amend` | `retract` | `unsure`. `amended` holds the changed
fields (`severity`, `scenario`, `suggested_fix`, `title`, `line`).

## Probes

Grep shows where code *is called*; it can't show what the code *does*. When a claim about
behaviour can be settled by running something small, run it instead of arguing from reading.
Any worker may probe: finders to prove a finding, refuters and owners to settle one, the
planner to arbitrate.

- **Allowed:** a short snippet or one targeted existing test, finishing in about a minute,
  offline, without installing anything or modifying the repo. Write scratch files only to
  `WORKDIR/probes/<role>-<name>.*`. No full test suites, servers or network.
- **Regressions:** run the same probe against head (the repo) and base (`WORKDIR/base`, by
  pointing the import path or working directory there). "Fails on head, passes on base" is the
  strongest evidence a finding can carry.
- **Evidence:** cite it as `probe WORKDIR/probes/<file>: <one-line result>`, for example
  `probe .../probes/compat-pickle.py: head TypeError cannot pickle 'mappingproxy'; base ok`. A
  probe counts as a citation. A probe that couldn't run (missing dependency, no runtime) proves
  nothing either way; say so and fall back to reading.
- **Typical probes:** round-trips (pickle, copy, deepcopy, equality, hashing, JSON) of a changed
  type; the parser or function on the boundary input from the scenario; the exact interleaving
  forced with events or sleeps; the error message a bad input now produces.

## Briefs

Fill in the `{...}` placeholders. Model and effort per role: `runtime.md`.

### Finder

> You are the **{angle}** finder in an adversarial code review. Your lens:
> {that angle's section of angles.md}
>
> The change under review is in `{WORKDIR}/diff.patch` (repo root: `{repo}`).
> House rules and style guides are listed in `{WORKDIR}/context.md`. Read the
> style guides only if you're the style or maintainability finder. Read the
> surrounding code, callers and tests as needed; bugs often sit just outside the diff.
> {Round ≥ 2: Known findings, which you shouldn't re-report: {output of `ledger.py summary`}. Focus: {focus}.}
>
> Report the plausible issues from your angle, each with a concrete failure
> scenario and `file:line` evidence. Where a quick probe can show the behaviour, run it
> (`protocol.md` → "Probes"; scratch files go in `{WORKDIR}/probes/`). Reviewers from other angles will try to
> refute your findings, so favour recall over caution on *bugs*. Budget: about 40 tool calls. Report **at most
> 10 findings**, most severe first. If there are more, add `"more": "<one line: how
> many, what kind>"` to the file instead of listing them. A flood of minor items
> buries the important ones and multiplies the refutation cost. Stay in your lane:
> issues outside your angle belong to other finders. Don't modify the repo.
> Write `{"checked": [...], "findings": [...]}` to `{WORKDIR}/r{N}-find-{angle}.json` in the finder format
> (`{SKILL_DIR}/references/protocol.md`), then reply with one line: the count, and
> the main things you checked.

### Refuter

> You are a **{judge angle}** reviewer judging other reviewers' findings. Read
> `{WORKDIR}/r{N}-packet-refute-{judge}.json` and, for each finding, the code
> it cites in `{repo}` (and `{WORKDIR}/diff.patch`).
> For each finding take one stance, from your angle's point of view:
> `refute`: it's wrong or harmless. Cite what shows it: the guard, the lock,
> the invariant, the caller that never passes that input, the test that covers
> it, the guide that allows it, or a probe (`protocol.md` → "Probes") whose output shows
> it. "No caller in this repo" refutes only for a private or internal symbol; for a public or
> widely held type it can lower the severity, but it doesn't refute. `endorse`: it holds; add evidence, and raise the
> severity if you can show it's worse. `conflict`: its suggested fix would cause
> a problem from your angle; state the trade-off. `abstain`: you can't verify it either way; don't guess. Your angle is
> the lens you start from, not a limit: if you can verify a finding outside
> your angle (for example a plain logic bug), refute or endorse it with a citation.
> Be honest in both directions. A wrong refutation hides a real bug, and a wrong
> endorsement wastes the user's time. A stance with no `file:line` or guide
> citation counts as abstain. Budget: about 5 tool calls per finding. Don't modify the repo. Write
> `{WORKDIR}/r{N}-refute-{judge}.json` in the refuter format and reply with one
> line of counts per stance.

### Owner

> You are the **{angle}** owner in an adversarial code review. Your lens:
> {that angle's section of angles.md}
> Reviewers from other angles have refuted some {angle} findings. They're in
> `{WORKDIR}/r{N}-packet-owner-{angle}.json`, each with its refutations and
> endorsements. You didn't write these findings; judge them on the evidence.
> For each one, read the cited code on both sides, and run a quick probe if the two sides
> disagree about what the code does (`protocol.md` → "Probes"). Then decide: `uphold` (the
> refutation is wrong; say exactly why, citing `file:line`), `amend` (partly
> right; change severity, scope or fix), `retract` (the refutation holds), or
> `unsure` (it depends on intent or information not in the code; say what
> would decide it). Retracting is a good outcome when the critics are right. Budget: about 8
> tool calls per finding.
> Don't modify the repo. Write `{WORKDIR}/r{N}-owner-{angle}.json` and reply
> with one line of counts per decision.

### Arbiter

> You are the arbiter in an adversarial code review. The findings below are disputed: an owner
> was unsure, nobody could judge them, or an owner upheld a high or critical finding over a
> refutation. For each: {id, title, file:line, the finding, the refutations and the owner's
> reason}. Read the cited code on both sides and settle it, with a probe where one can decide
> it (`protocol.md` → "Probes"; scratch files in `{WORKDIR}/probes/`). Decide `confirmed`
> (with the severity you'd give it), `rejected`, or `disputed` only if it turns on intent that
> only the user can answer (say what to ask). Budget: about 8 tool calls per finding. Don't
> modify the repo. Write `[{"id", "status", "severity", "note"}]` to
> `{WORKDIR}/r{N}-arbiter.json` and reply with one line of counts.

The planner then runs `L resolve` for each entry, using `note` as the note.

## Routing (what `ledger.py route` does)

For each pending finding of at least `--min-severity`, choose 2 judges (3 for a critical
finding; `--max-judges` changes the base number) from the panel, never from the finding's own
angles, in this order. In the evals, a third judge changed the verdict of 1 finding in 38, and
only its severity:
1. one generalist (correctness-reliability or bug-hunter);
2. angles with findings in the **same file**, which is where competing advice comes from;
3. the angles most likely to disagree (e.g. performance ↔ maintainability, security → api-compat);
4. anyone left.

Findings below the threshold go to one low-severity batch judge (fast tier):
refuted means rejected, otherwise confirmed, and no owner is involved. Critical findings,
and concurrency or security findings at high or above, go into separate `-deep` packets for
deep-tier refuters. Packets of more than 10 findings are split.

## Verdict rules (`ledger.py triage` and the owner ingest)

| After refute | After owner | Status |
|---|---|---|
| no cited refutation, ≥1 endorse or conflict | none needed | **confirmed** (severity raised if an endorser showed it's worse) |
| only abstentions | none needed | **disputed**: planner checks the evidence |
| ≥1 cited refutation | retract | **rejected** |
| | uphold / amend | **confirmed** (amended); planner spot-checks high and critical |
| | unsure | **disputed**: planner arbitrates, or asks the user if it's about intent |
| low-severity batch | none | refuted → rejected, else confirmed |

A conflict never rejects a finding. It's recorded as a trade-off, and the planner
recommends a resolution in the report.
