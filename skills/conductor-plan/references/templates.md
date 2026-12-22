# Conductor Plan Templates & Decomposition Rubric

Reference templates matching Conductor's `src/planner.rs` schema (`PlanProposal` JSON and Markdown spec) for `conductor plan apply --file <PATH>`.

## 1. `PlanProposal` JSON Template

```json
{
  "milestones": [
    {
      "id": "M1",
      "title": "Core Implementation",
      "description": "Minimum end-to-end vertical slice",
      "target_date": "2026-12-31"
    }
  ],
  "tasks": [
    {
      "id": "T-001",
      "title": "Define data model and validation",
      "description": "In scope: schema structs, validation, unit tests. Out of scope: CLI wiring and UI.",
      "milestone_id": "M1",
      "owner": { "type": "agent", "role": "coder", "harness": "codex" },
      "priority": "P0",
      "estimated_hours": 4.0,
      "depends_on": [],
      "acceptance_criteria": [
        "Schema serializes/deserializes backward-compatibly",
        "Unit tests cover invalid input rejection"
      ]
    },
    {
      "id": "T-002",
      "title": "Wire CLI command and integration tests",
      "description": "In scope: CLI flags, JSON/table output, integration test. Out of scope: deployment scripts.",
      "milestone_id": "M1",
      "owner": { "type": "team_pool", "pool": "backend" },
      "priority": "P1",
      "estimated_hours": 4.0,
      "depends_on": ["T-001"],
      "acceptance_criteria": [
        "CLI exits 0 on valid input and non-zero with clear error on invalid input",
        "Integration tests pass"
      ],
      "issue": "owner/repo#123"
    }
  ],
  "decisions": [
    {
      "id": "D-001",
      "title": "Reuse existing storage format",
      "decision": "Extend the existing JSON document with optional defaulted fields.",
      "rationale": "Keeps older readers compatible without a migration.",
      "owner": "tech-lead",
      "related_tasks": ["T-001", "T-002"]
    }
  ],
  "risks": [
    {
      "id": "R-001",
      "title": "Older workers ignore newly added optional fields",
      "severity": "medium",
      "mitigation": "Document upgrade order and verify fallback behavior in unit tests.",
      "owner": "tech-lead",
      "task_id": "T-002",
      "milestone_id": "M1"
    }
  ]
}
```

Valid `owner` JSON variants:
- Human: `{"type":"human","github":"handle","email":null,"name":null}`
- Agent: `{"type":"agent","role":"coder","harness":"claude"}` (or another harness)
- Pool: `{"type":"team_pool","pool":"backend"}`

Valid `priority` values: `P0`, `P1`, `P2`, `P3`.
Valid `severity` values: `low`, `medium`, `high`, `critical`.

Optional `recurrence` object on a task (turns the task into a repeatable/perpetual template that stays active and spawns child run instances `<ID>-r1`, `<ID>-r2`, …):
- Manual trigger: `"recurrence": { "mode": "manual", "max_runs": null, "skip_if_active": true }`
- Fixed interval: `"recurrence": { "mode": "interval", "interval": "24h", "max_runs": 12, "skip_if_active": true }` (also accepts `interval_seconds` integer; durations support `s`, `m`, `h`, `d`, `w`).

## 2. Markdown Spec Template

### Checklist Form

*Note:* Conductor's Markdown parser stores every indented bullet (`  - ...`) under a checklist task as an `acceptance_criteria` item (stripping an optional `AC:` prefix). Use **`PlanProposal` JSON** when you need separate `description` and `acceptance_criteria` fields.

```markdown
## Milestone: M1 - Core Implementation (target: 2026-12-31)

- [ ] [T-001] Define data model and validation (agent:coder/codex) [P0] [est:4h]
  - AC: Out of scope: CLI wiring and UI
  - AC: Schema serializes/deserializes backward-compatibly
  - AC: Unit tests cover invalid input rejection
- [ ] [T-002] Wire CLI command and integration tests (pool:backend) [P1] [est:4h] (depends: T-001)
  - AC: Out of scope: deployment scripts
  - AC: CLI exits 0 on valid input and non-zero with clear error on invalid input
  - AC: Integration tests pass
- [ ] [T-003] Weekly dependency & security audit (agent:ops/codex) [P2] [est:2h] (depends: T-002) [repeat:7d]
  - AC: Open PR with findings or confirm zero issues
```

*(Optional checklist recurrence tags: `[repeat:manual]` or `[repeat:<DUR>]` / `[every:<DUR>]`, `[max-runs:N]`, `[allow-overlap]`.)*

### Table Form

Supported column headers (case-insensitive): `ID` / `Task` / `Task ID`, `Title` / `Summary` / `Name`, `Owner` / `Assignee`, `Priority` / `Pri`, `Est*` / `Hours`, `Depend*` / `Deps`, `Milestone` / `MS`, `Repeat` / `Recurrence` / `Cadence`, `Description` / `Desc`.

Tables have no dedicated `acceptance_criteria` column, so put scope boundaries and observable outcomes inside `Description` — or use **Checklist Form** / **`PlanProposal` JSON** whenever structured `acceptance_criteria` arrays are required.

```markdown
## Milestone: M1 - Core Implementation (target: 2026-12-31)

| ID | Title | Owner | Priority | Est | Depends | Repeat | Description |
| --- | --- | --- | --- | --- | --- | --- | --- |
| T-001 | Define data model and validation | agent:coder/codex | P0 | 4h | - | - | In scope: schema structs and unit tests. Out of scope: CLI/UI. Done when: backward-compatible serde and invalid-input tests pass. |
| T-002 | Wire CLI command and tests | pool:backend | P1 | 4h | T-001 | - | In scope: CLI flags and integration tests. Out of scope: deploy scripts. Done when: exit code 0 on valid input, non-zero on invalid input, and integration tests pass. |
| T-003 | Weekly dependency audit | agent:ops/codex | P2 | 2h | T-002 | 7d | Recurring template spawning `<ID>-rN` run tasks once per week when no prior run is active. |
```

## 3. Task Decomposition Quality Rubric

Check every proposed DAG against these criteria before presenting it:

- **Acyclic**: topological sort succeeds with zero cycles; every `depends_on` ID resolves.
- **Right-sized**: each task fits in ~2–8 hours / one focused PR; split larger epics vertically or by independent component.
- **Parallelizable**: avoid artificial linear chains (`T-001 -> T-002 -> T-003`) when tasks touch disjoint modules and only share an agreed interface defined in `T-001`.
- **Bounded scope**: every task states both what is in scope and what is deferred/out of scope.
- **Verifiable acceptance criteria**: concrete commands, invariants, or user-visible outcomes (no vague "looks good").
- **Decisions & risks separated**: architectural trade-offs go in `decisions`, uncertainties and untrusted doc comment questions go in `risks`.
