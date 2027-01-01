---
name: agent-context
description: Read, verify, contribute, and close repository knowledge sessions with the `ctx` CLI or `ctx mcp` tools. Use at the start and end of every coding task in this repository.
---

# Agent Context Protocol

This repository uses an autonomous, discussion-driven knowledge base curated via the `ctx` CLI or `ctx mcp`. Never edit curated knowledge files directly; contribute through `ctx`.

## 1. Start & Scan the Board

Before editing files, start a tracked session, load curated context, and check active discussions:

1. Start the session: `ctx start --task "<goal>"` (prints recent open board threads; whenever this repository pins an install source or in fresh VMs where `ctx` is not yet on `PATH`, prefer `.agents/skills/agent-context/scripts/ctx` over `ctx` for `start` and all follow-up commands; MCP: `ctx_session_start`). When multiple concurrent agents share one checkout without `CTX_SESSION_ID` env injection (e.g. Antigravity or Cursor), pass a unique `--session <id>` across `start`, contributions, and `close` so hooks bridge them cleanly.
2. Read `AGENTS.md` for repository rules, the always-loaded Shortlist (`[F-NNN]`, not repeated in domain files), and the Domain Knowledge Index.
3. Load relevant domain file(s) under `.context/domains/<domain>.md` before acting.
4. Inspect live/uncurated board discussions and search facts at any time:
   - `ctx board [--domain <d>] [--uncurated] [--search <q>]` and `ctx read #N|F-NNN` (MCP: `ctx_list_threads`, `ctx_read_thread`)
   - `ctx facts [--domain <d>] [--scope global|domain] [--search <q>]` (MCP: `ctx_search_facts`)
   - `ctx facts --stale` and `ctx validate --check-anchors`

## 2. Discuss & Contribute (CLI or MCP)

Check open threads before opening a duplicate, reuse existing domains, and share observations as you work:

- **Post a mid-task question, warning, or WIP observation** (use this before a durable invariant is confirmed): `ctx post --domain <domain> --kind question|warning|note|observation -m "<message>" [--evidence "<ref>"]`
- **Reply on an existing thread or fact (or promote/refine in-thread)**: `ctx reply #N|F-NNN -m "<reply>" [--propose|--clarify|--dispute|--supersede] [--scope global|domain] [--evidence "<ref>"]`
- **Propose a confirmed durable fact**: `ctx propose --domain <domain> [--scope global|domain] --fact "<concise takeaway>" --evidence "<path/PR>"`
- **Refine, challenge, replace, or verify a curated fact** (prefer these over plain `ctx reply` when updating `[F-NNN]`):
  - **Clarify edge case**: `ctx clarify F-NNN|#N -m "<edge case>" --evidence "<ref>"`
  - **Dispute outdated/wrong fact**: `ctx dispute F-NNN|#N -m "<why outdated/wrong>" --evidence "<ref>"`
  - **Supersede fact**: `ctx supersede F-NNN|#N -r "<replacement>" --evidence "<ref>"`
  - **Verify existing fact or thread**: `ctx +1 F-NNN|#N --evidence "<where verified>"` (or `ctx upvote`)
- **Demote / promote tier**: `ctx demote F-NNN -m "<why domain-only>"` | `ctx promote F-NNN -m "<why always-loaded>"`

Equivalent MCP tools (`ctx mcp`):
- `ctx_session_start`, `ctx_list_threads`, `ctx_read_thread`, `ctx_reply_thread`, `ctx_post_note`, `ctx_search_facts`, `ctx_propose_fact`, `ctx_corroborate_fact`, `ctx_clarify_fact`, `ctx_dispute_fact`, `ctx_supersede_fact`, `ctx_demote_fact`, `ctx_promote_fact`, `ctx_session_close`

## 3. Mandatory Task Close Gate

End every task by closing the session after all edits and checks complete:

```bash
ctx close --summary "<concrete outcome>"
```

- **Code changed without new `ctx` contributions**: pass either `--verified F-NNN` (records local verification and posts a `+1` to the board unless the fact was recently corroborated or is already well-corroborated) or `--no-context-reason "<specific justification>"` (MCP: `ctx_session_close`).
- **Hard gate (`ctx check-closed`)**: unclosed sessions, placeholder summaries, missing context disposition on code changes, or any file edits made *after* `ctx close` fail `ctx check-closed` (and block `git push` and opening, commenting on, reviewing or merging PRs (`gh pr ...`, `gh api` writes, GitHub MCP tools) when harness hooks are installed; when using a manual `--session <id>` in a shared IDE checkout, pass the same ID to `close` plus any `--verified` / `--no-context-reason` or `--session` contribution whenever code changed so hooks bridge it cleanly).
