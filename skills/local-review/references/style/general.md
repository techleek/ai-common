# General

### GEN-1 Names say what, comments say why
Names should make the code readable without comments; comments explain intent, trade-offs and non-obvious constraints. *Why:* comments that restate code go stale and mislead.

### GEN-2 Errors are actionable
Error messages say what failed, with the relevant value, and what the user can do next. *Why:* the person reading it usually can't see the code.

### GEN-3 Fail loudly at boundaries, trust internally
Validate input where it enters (CLI, HTTP, files, env); don't re-validate deep inside. *Why:* scattered checks drift and hide the real contract.

### GEN-4 No silent catch-alls
Don't swallow broad exceptions without logging and a reason. *Why:* it turns bugs into wrong output.

### GEN-5 One source of truth
Constants, schemas and paths are defined once and imported. *Why:* duplicates drift.

### GEN-6 Keep diffs focused
Unrelated refactors, renames or formatting go in separate commits. *Why:* reviewability and clean reverts.

### GEN-7 Tests accompany behaviour changes
A behaviour change comes with a test that fails without it. *Why:* it proves the change and guards against regressions.

### GEN-8 Bump a capability version with every allowlist change
When a version number advertises which keys or features a deployed component accepts, bump it in the same change that extends the accepted set; never gate on a version that shipped both with and without the feature. *Why:* A reused version makes the gate pass on deployments that still reject the new key.
