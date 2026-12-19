# Readiness Recovery

`cw retry` can resume a review or verification failure without rerunning
implementation when the declared artifacts and checks prove the work is ready.
It evaluates only the active phase's configured deterministic checks before
recreating readiness.

When an existing readiness manifest is invalid or an implementer session is
stale, CW preserves the exact prior files under `.cw/readiness-history/`, refuses
to replace a session whose owner process is still alive, and records a recovery
receipt under `.cw/readiness-recoveries/`. The receipt links the workflow and
phase, archived input hashes, generated session, readiness hash, and verification
receipt. A failed recovery restores the prior active files and state bytes.

This path does not restart implementation, change attempt counters, approve a
gate, or make an undeclared command authorized. If the required artifacts or
checks fail, or the state is inconsistent for another reason, recovery stops and
reports the failing checks. Review remains independent and approval remains a
separate gate.

```bash
cw status
cw retry
cw history
```
