# Review angles

Each angle is a lens and a mandate. Hand a finder or owner only its own section. Every
finding still needs a concrete failure scenario. An angle that finds nothing
says so plainly and lists what it checked. An empty result with a checklist is
useful; an empty result with no checklist suggests the finder didn't look.

Severity scale (shared): **critical** (data loss, security breach, crash in a
common path) · **high** (wrong results or outage in a realistic case) ·
**medium** (wrong in an edge case, or a real maintenance trap) · **low** (minor,
unlikely) · **nit** (taste or polish).

---

## correctness-reliability
*Does it do what it claims, under every input it will really get, and does it
fail safely?*
- Logic against intent: read the commit message, PR text, docstrings and tests,
  and check that the code actually implements them.
- Boundaries: empty, one item, max, off-by-one, unicode, timezone/DST, float precision,
  integer overflow, None/null/undefined.
- Error paths: exceptions swallowed or too broad, partial failure that leaves
  state half-written, missing rollback/cleanup, retries without idempotency.
- Resources: files, sockets, locks and subprocesses closed on every path, including errors.
- Reliability: timeouts on network/IO, behaviour when dependencies are down,
  degradation instead of a crash.

## bug-hunter
*Assume there is at least one bug. Find it.* Be creative and adversarial; this
angle exists to find what the checklists miss.
- Trace data from entry to sink and ask what each step assumes.
- Look at the code the diff *didn't* change but now behaves differently: callers,
  overrides, config that is read elsewhere.
- Copy-paste mistakes, swapped arguments, inverted conditions, stale variable
  reuse, shadowing, wrong variable in a loop, mutable default arguments.
- Look for the mirror image: if `encode` changed, check `decode`; if `create`, check `delete`.
- When you suspect a behaviour change, probe it: run the input from your scenario on head and
  on base (`protocol.md` → "Probes").

## concurrency
*What happens when two of these run at once, or in a different order?*
- Shared mutable state without synchronization; check-then-act (TOCTOU) on
  files, DB rows and caches.
- Lock ordering and deadlocks, locks held across I/O or `await`, missing
  `finally` on release.
- Async: un-awaited coroutines, blocking calls on the event loop,
  cancellation leaving state inconsistent, fire-and-forget tasks that swallow errors.
- Retries and at-least-once delivery: is the handler idempotent?
- To prove it, describe the exact interleaving (thread A does X, B does Y, A does Z).

## security
*How would an attacker or a careless caller abuse this?*
- Injection: shell (`shell=True`, string-built commands), SQL, HTML/JS, path
  traversal, template injection, unsafe deserialization (`pickle`, `yaml.load`).
- Secrets in code/logs/errors; overly broad permissions; authz checks missing
  on new paths.
- Untrusted input reaching filesystem/network/exec without validation.
- Supply chain: new dependencies, unpinned downloads, `curl | sh`.

## performance
*Will this be fast enough at real scale?*
- Complexity: N+1 queries, quadratic loops over growing data, repeated work
  that could be hoisted out of a loop.
- I/O in loops, unbounded reads into memory, missing pagination or streaming.
- Caches without bounds or invalidation; allocation in hot paths.
- Only report it with a plausible size estimate. "Could be slow" is not a finding.

## api-compat
*Who else depends on this, and did it just break for them?*
- Public signatures, CLI flags, config keys, env vars, file formats, wire
  schemas, DB migrations: is the change backward compatible? Is the migration reversible?
- Defaults that changed silently; removed or renamed things with no deprecation path.
- Value semantics of changed types: when a class gains wrapped or read-only fields (mapping
  proxies, locks, handles, generators), cached properties, `__slots__`, a new `__init__`
  signature or validation in `__post_init__`, **probe** pickle, copy, deepcopy, equality,
  hashing and serialization on base and head. An empty grep for `pickle` proves little: a
  type held by many objects gets copied and pickled through its holders, by frameworks,
  multiprocessing and caches.
- Docs, changelog and examples that no longer match the behaviour.

## tests  (part of **quality** for diffs under ~800 lines)
*Would the tests catch a regression of this change?*
- New behaviour without a test; tests that assert nothing meaningful or mock
  the very thing under test.
- Missing edge-case or failure-path tests that correspond to the other angles' concerns.
- Flakiness: sleeps, real time/network, order dependence, shared temp paths.
- Suggest the specific test to add, as a name plus what it asserts.

## maintainability (prose + structure)  (part of **quality**)
*Will the next engineer understand this and change it safely?*
- Names that lie or mislead; comments and docstrings that are wrong or now
  stale; missing "why" on non-obvious code.
- Prose in docs, messages, errors and logs: accurate, specific, actionable;
  error messages that tell the user what to do next.
- Structure: functions doing too many things, duplicated logic that will drift,
  dead code, hidden coupling, magic numbers.
- Severity is about future cost. Don't let a nit inflate to medium unless there's a concrete trap.

## style (best practice)  (part of **quality**)
*Does it follow the guides we maintain?*
- Load the style guides you were given (shared ones from ai-common, then the
  repo's own, which win on conflict), the repo instructions, and any
  `agent-context` facts (`AGENTS.md` / `.context/domains/*.md`, cited as `F-NNN`).
- Every finding **cites the guide section or `[F-NNN]` fact** it violates. With no citation,
  it's at most a `nit`.
- Idiomatic use of the language and framework where the guides are silent: mark
  these `nit` unless they cause a real problem. If a recurring non-linter pattern belongs in
  the guide, or a cited rule needs an exception/update, attach an optional `"guide"` field
  (`protocol.md` → "Optional `guide` field").
- Don't report what a formatter or linter in the repo would already fix
  automatically; say "run <tool>" once instead.
