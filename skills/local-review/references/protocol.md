# Protocol: file formats, probes, routing, verdicts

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

**Verifier** → `rev<R>-verify[-deep].json`, one entry per finding in its packet (copying `"head"` from the packet, or wrapping the list as `{"rev": R, "head": "<head_sha>", "packet": "rev<R>-verify[-deep].json", "results": [...]}`):

```json
[{"id": "F4", "head": "abc1234", "verdict": "fixed",
  "evidence": "store.py:18-24",
  "note": "Increment moved inside self._lock block."}]
```

`verdict` depends on `check_kind`:
- `verify`: `fixed` | `partially_fixed` | `still_open` | `regressed` | `withdrawn` | `disputed` (`withdrawn` requires both non-empty `evidence` and a current-revision `disagree`/`wontfix` `author_response`, else downgrades to `disputed`).
- `stale_rejection`: `still_rejected` | `regressed` (`still_rejected` is valid only for `stale_rejection`).
- `recheck_fixed`: `still_fixed` | `partially_fixed` | `still_open` | `regressed`.

`ledger.py verify-ingest` binds outputs to `(rev, head, packet)`, rejects stale heads, unmatching packets, or duplicate IDs before saving, marks missing or unrecognized verifier verdicts `disputed`, and downgrades `fixed`/`still_fixed` without `evidence` to `still_open` (or invalid verdicts for a `check_kind` to `disputed`). See `references/github-loop.md` for the follow-up and GitHub PR watch protocol.

### Optional `guide` field (finders, refuters, owners)

Any finder finding, non-abstain refuter entry, or owner decision may include `"guide"` (one
object or a list; **omit by default**, **at most 3 per worker**) when the issue reveals a
reusable rule or an update to an existing rule or `agent-context` fact:

```json
{"action": "propose|corroborate|clarify|dispute|supersede",
 "scope": "repo|shared",
 "target": "style|python|house.md#HOUSE-1|python.md#PY-3|F-006",
 "title": "Short rule title (optional for corroborate)",
 "rule": "Concise, actionable rule or clarification (no repo paths if scope=shared)",
 "why": "One-line rationale"}
```

- **Caps & scope:** Only propose rules a linter/formatter cannot enforce. Use `scope: "shared"`
  only for universal language/engineering practices with zero repo-specific paths, symbols, or
  `F-NNN` IDs; default to `"repo"`.
- **Adversarial survival gating (`ledger.py`):**
  - Finder `guide` signals survive only when the finding is `confirmed`.
  - Refuter `clarify`/`dispute`/`supersede` signals survive only when the refutation stood
    (finding `rejected`, or owner `amend`) or a `conflict` stayed live (`confirmed`/`disputed`);
    they are dropped if an owner upheld unmodified.
  - Owner `clarify`/`dispute`/`supersede` signals survive on `retract`/`amend`/`uphold` when
    resolved (`confirmed`/`rejected`).
  - Confirmed findings citing `[F-NNN]` in `evidence` auto-generate a `repo` `corroborate`
    proposal unless an explicit surviving signal already targets that `F-NNN`.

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

The worker briefs are in `briefs/` (`finder.md`, `refuter.md`, `owner.md`, `arbiter.md`), with
the dispatch prompt in `briefs/README.md`. Workers read them themselves, so the planner never
holds them in its context. After an arbiter, the planner runs `L resolve` for each entry in
`r<N>-arbiter.json`, using its `note`.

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
