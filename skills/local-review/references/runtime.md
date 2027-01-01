# Runtime: models, effort, and running in different tools

## Model tier and effort per role

Spend capability where judgment is hard, and save it where the task is narrow.

| Role | Tier | Effort | Why |
|---|---|---|---|
| Planner | the session's model | as configured | It arbitrates; you're already running it |
| Finder: correctness-reliability, bug-hunter, concurrency, security | **deep** | high | Open-ended search; the bugs that matter are subtle |
| Finder: performance, api-compat | standard | medium | A well-defined checklist plus reasoning |
| Finder: quality (or maintainability, style, tests when split) | standard | medium | Reading against guides and tests; little deep reasoning |
| Refuter | standard | medium | Checking a specific cited claim is narrower than finding one |
| Refuter of a `-deep` packet (critical findings; concurrency or security findings ≥ high) | **deep** | high | A wrong refutation of a serious bug costs the most; everything else is a narrow check |
| Arbiter | **deep** | high | Settles what owners and refuters couldn't; keeps that work out of the planner's context |
| Verifier | standard | medium | Checking whether an explicit fix or rebuttal resolves a cited finding is narrower than open-ended finding |
| Verifier (`-deep` packet) | **deep** | high | Re-checking critical findings, high concurrency/security items, or `disagree` author rebuttals |
| Low-severity batch judge | fast | low | Nits and low items; cheap to be wrong |
| Owner | **deep** | high | Contested findings are, by definition, the hard ones |

**Work budgets.** The briefs in `briefs/` state each budget. These are soft limits: a worker
may go over to finish a probe or a proof it has started, and says so in its reply.
- Finder: about 40 tool calls. Stop when the checklist for your angle is covered; don't
  re-read the whole repo.
- Refuter: about 5 tool calls per finding. You verify one cited claim; you don't re-review the code.
- Verifier: about 5–8 tool calls per finding.
- Owner: about 8 tool calls per finding.
- Sibling hunt (round ≥ 2): **one** finder, from the angle that found the original, at the
  finding's tier, focused on the named pattern. Not one per angle.

**Waiting on remote peers (`--watch`).** When watching a GitHub PR with `scripts/gh_bridge.py wait`, run it as a single blocking call (no prompt polling loops) and always pass `--state-file WORKDIR/wait.json` so timeouts resume with cached ETags and zero lost state. In Claude Code and Antigravity (foreground capped at 600s; a background command's exit wakes you automatically) run the one blocking wait as a background command with `--timeout 3300`. In Codex CLI/IDE and OpenCode there is no guaranteed completion notification (a yielded command must be resumed explicitly to get its exit code), so use short foreground waits (`--timeout 110`–`240`) and re-run on exit `2`. Elsewhere size `--timeout` just under the shell cap. Handle its exit code: `0` = wake up, `2` = timeout (re-run wait if still within session budget), `3` = terminal `ship`/`needs_human`/closed PR (stop). This burns zero LLM tokens while waiting.

**Why finders read code themselves.** Delegating code reading to cheaper helpers looks
tempting, but in Claude Code subagents can't start subagents, and a finder that reasons over
summaries misses the details subtle bugs hide in. Reading is the finder's work. Delegation
pays off for the planner, whose context is re-read on every turn: hand arbitration to an arbiter.

**Tier tests.** A bug-hunter finder on the standard tier (Sonnet) found Opus's unique bugs on a
small diff but missed them, and the main race, on a 32-file one. Keep bug-hunter deep
except under `--budget low`.

In the iteration-3 eval (32-file diff), deep refuters and a two-finder sibling round made up
most of an $18.80 run, against $3.19 for a single-agent review that found the same main bug.

**`--budget`** shifts this table:
- `low`: deep → standard, and standard → fast for maintainability and style finders. Use for small diffs.
- `high`: every worker is deep with high effort. Use before risky merges.

### Mapping tiers to models (by provider)

Tiers are deliberately abstract, because model names change every few months.
Below are **examples as of December 2026**. Check the tool's own model list (e.g.
`/model`) before relying on a name, and map by capability: *deep* = the
strongest reasoning model available, *standard* = the mid-tier workhorse,
*fast* = the small, cheap one.

| Provider | deep | standard | fast |
|---|---|---|---|
| **Anthropic** (Claude) | Opus (`opus`, Claude Opus 5.5) | Sonnet (`sonnet`, Claude Sonnet 5.5) | Haiku (`haiku`, Claude Haiku 5.5) |
| **OpenAI** (GPT) | Sol (e.g. `gpt-6.2-sol`) | Terra (e.g. `gpt-6.2-terra`) | Luna (e.g. `gpt-6.2-luna`) |
| **Google** (Gemini) | Neon (Gemini 4 Neon) | Hydrogen (Gemini 4 Hydrogen) | Flash (e.g. Gemini 3.8 Flash) |

Use the provider your tool runs. Some tools offer more than one provider (for
example, Antigravity also offers Claude models); then pick per tier from
whichever the user's session already uses, rather than mixing providers.

### Setting model and effort per worker (by tool)

| Tool | How |
|---|---|
| **Claude Code** | Agent/Task tool: `model: "opus"`, `effort: "high"` (levels `low`/`medium`/`high`/`xhigh`/`max`) |
| **Codex** (CLI/IDE) | Model picker or `codex --model gpt-6.2-sol`; effort via `model_reasoning_effort` (`low`/`medium`/`high`/`xhigh`) in `~/.codex/config.toml` or a profile |
| **Antigravity** (agy) | Model selector plus Low/Medium/High thinking; subagent tiers `pro` / `flash` / `inherit` |
| **Gemini CLI** | `--model` / `/model` with the Google names above |
| **OpenCode** | Reads `~/.agents/skills/`; per-agent model/effort controls if configured, else inherits the session model |

Effort per tier: deep → high, standard → medium, fast → low (see the role table).

Notes:
- **Claude Code**: this skill asks for per-role effort explicitly, which is what
  permits setting `effort`. Avoid `max` and `xhigh` for workers unless the user asked
  for `--budget high`; `high` is enough for deep roles. Use a general-purpose agent
  type, because workers must write their JSON file; read-only agent types can't
  (see "File access" below).
- **Codex**: if your Codex build can't spawn subagents, use the sequential or
  in-context mode below. Don't start `codex exec` processes as workers (see
  "What counts as a worker").
- **Antigravity**: where per-subagent choice is limited to `pro`/`flash`/`inherit`, map
  deep → `pro` (Neon), standard → `inherit` when the session runs Hydrogen (else `pro`),
  fast → `flash`. Claude models in Antigravity may need an admin to enable
  them and use a separate quota. If one is refused, use the Gemini equivalent.
- **OpenCode**: discovers shared skills from `~/.agents/skills/`. If your OpenCode setup
  supports subagent model overrides, map deep/standard/fast from your provider; otherwise
  workers inherit the active session model and still follow the role briefs.
- **Any other tool**: use whatever per-agent model and reasoning-effort controls the
  spawn mechanism offers. If models can't be set per worker, everything inherits
  the session model. Keep the role briefs anyway, and add one line to the report
  saying tiers weren't applied.
- Don't upgrade past what the user's plan or organization allows. If a tier is
  refused or a name doesn't exist, fall back to the nearest tier you have, and note
  it in the report.
- If the user names models (`--models deep=X,standard=Y,fast=Z`), those win over this table.
- **Explicit model selection & telemetry recording:** Whenever your tool's spawn mechanism accepts a model parameter, pass the resolved concrete model ID explicitly rather than leaving it implicit. Record the planner's actual concrete model ID (`L init ... --model <model>` / `L rev-start ... --model <model>`, reading it from your system prompt / runtime identity or `$ANTHROPIC_MODEL` / `$OPENAI_MODEL` / `$GEMINI_MODEL` when set) and log each phase's spawned subagents via `L record-run WORKDIR --round <N> --batch '[...]'` with `role`, `angle` (when applicable), `tier`, the actual selected `model` (concrete model ID such as `claude-opus-4-6`, `claude-sonnet-4-6`, `gpt-6.2-sol`, `gemini-4-neon`, or the exact spawn model parameter like `opus`/`sonnet`/`haiku` if the tool only exposes tier aliases), `effort`, and—when the tool reports subagent usage/cost—`usd`, `input_tokens`, `output_tokens`, and `cached_input_tokens`. **Never** emit placeholder strings such as `runtime-selected`, `default`, `auto`, `inherit`, `session`, or `unknown` as `model` (if a subagent inherits the session model or runs in-context, log the planner's actual concrete model ID; if truly unobservable, omit `model` rather than inventing a placeholder).

## Adapting to the tool

Check what you can do, then pick the matching mode.

**What counts as a worker.** Workers are subagents *inside this session*, started with
the tool's agent or task mechanism. Don't use mechanisms that start separate
sessions, cloud jobs or background CLI processes as workers: they have different
cost, permissions and lifetimes, and the user didn't ask for them. If those are all
you have, treat it as "no subagents". The same applies if you are yourself a
subagent with no spawn tool.

| Capability | Mode |
|---|---|
| Parallel subagents | As written: spawn each phase's workers in a single turn |
| Subagents, but one at a time | Same pipeline, sequentially. Order finders by tier: deep angles first |
| No subagents | **In-context fallback** (below) |
| Concurrency cap (e.g. at most K at once) | Spawn in waves of K; the ledger doesn't care about order |

**File access.** Workers read `WORKDIR/diff.patch` and `context.md`, so they don't
need git. If a worker can't write files, have it return the JSON as its final
message, then save it verbatim to the expected filename (e.g. with a shell
heredoc) without analysing it. The script does the reading.

**Probes need a shell.** Workers that can run commands may probe (`protocol.md` →
"Probes"). Where workers have no shell, they argue from reading and mark claims about
runtime behaviour as unprobed; the planner can then run the deciding probe itself while
arbitrating. A sandbox that blocks writes to WORKDIR doesn't block probing: run the snippet
inline (`python3 -c ...`, `node -e ...`) and cite its output.

**No Python 3.11+.** Do the ledger steps by hand, following the same rules
(`references/protocol.md` → "Verdict rules" and "Routing"). Keep the ledger as a
JSON or Markdown file in WORKDIR anyway, so the bookkeeping stays out of your head.

**In-context fallback** (no subagents): run each phase yourself as a separate,
written pass. Do each angle's find pass, then a refute pass per finding from the
routed angles, arguing against the finding, then an owner pass for anything
refuted. Write each pass to its file before starting the next, and run the
same ledger commands. Say in the report that the passes weren't independent,
since the main protection, separate contexts, is gone.

**Paths.** Resolve `SKILL_DIR` from where this skill was loaded. Never assume
`~/.claude/...`, because the same skill may be loaded from `~/.agents/skills`,
`~/.gemini/...` or elsewhere. WORKDIR goes in `${TMPDIR:-/tmp}` (or `%TEMP%` on
Windows). Never put it in the working tree, and avoid `.git/`, because Claude Code blocks
subagents from writing under it.

**Never downgrade because of file access.** If the shell can't write, write files with
your file-writing tool instead. If you can't write files at all, keep the pipeline
anyway: workers return their JSON in their final message, you keep the ledger as
JSON in your own notes, and you apply the routing and verdict rules by hand. Running
the review alone would throw away the independent finders and refuters, which are
the whole point of this skill. Only the lack of a way to spawn workers justifies the
in-context fallback.
