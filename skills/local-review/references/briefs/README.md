# Worker briefs

Each worker gets a short dispatch prompt from the planner and reads its brief here. The
planner never copies a brief into its own context. Dispatch prompt (one line per value):

```
You are a local-review {role}. Read and follow {SKILL_DIR}/references/briefs/{role}.md.
SKILL_DIR={SKILL_DIR}
WORKDIR={WORKDIR}
REPO={repo root}
ROUND={N}
ANGLE={angle}            (finder, owner; the judge's angle for a refuter)
PACKET={file name}       (refuter, owner)
IDS={F3,F9}              (arbiter)
FOCUS={one or two lines} (round ≥ 2 finders, optional)
```

Roles: `finder`, `refuter`, `owner`, `arbiter`. Formats and the probe rules are in
`../protocol.md`; each angle's lens is its section of `../angles.md`.
