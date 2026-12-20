# Reviewer infrastructure isolation

This page is for operators diagnosing deterministic verification, Semantic
Reviewer failures, or an old review that was incorrectly persisted as
`REVISE`. Start with `cw explain --output=json`; the safe next action is always
explicit.

## Two independent responsibilities

The Verification Executor runs only workflow-authorized deterministic commands.
It uses canonical argv without a shell, closed stdin, timeouts, the canonical
repository root, and a fresh owner-only runtime. Temp and cache variables point
inside that runtime. Preflight proves type, ownership, containment, absence of
symlink/hardlink hazards, write, fsync, rename, and delete before execution.
Laravel/Testbench cache variables (`APP_CONFIG_CACHE`, `APP_EVENTS_CACHE`,
`APP_PACKAGES_CACHE`, `APP_ROUTES_CACHE`, and `APP_SERVICES_CACHE`) point to
private runtime files. CW tolerates only safe outputs in the explicit PHPUnit,
PHPStan, and Testbench cache paths needed for compatibility; it does not ignore
all ignored files or all of `vendor/`. The Vite config-loader compatibility
rule is narrower: only the empty `node_modules/.vite-temp` directory may be
created or removed. It must remain inside the canonical workspace and cannot
be a symlink; any file inside it, unsafe type, or unexpected metadata change
fails closed. The receipt records the bounded cache-policy version and any
observed empty-directory creation or removal. `.gitignore` is not an authority
for these rules. Symlinks, hardlinks, special files, and writes outside the
bounded policy still fail with sanitized changed paths.

Successful execution creates an append-only `cw.verification-receipt.v1`
receipt. It binds workflow, workflow digest, prior state digest, plan revision,
phase, semantic-attempt position, artifacts, review paths, Completion Contract,
ordered argv, duration, exit status, redacted stream digests, and runtime
preflight. Its canonical digest and file digest are both checked. The receipt
does not replace artifact validation and cannot be reused across identities.

Before reviewer startup, CW creates a canonical Semantic Review Evidence Bundle
from validated readiness and receipt evidence. It contains workflow/phase
identity, criteria, relevant Completion Contract data, declared-artifact text,
existing hashes, structured deterministic results, and receipt identity. Safe
artifact reads reject traversal, symlinks, special files, excess size, invalid
UTF-8, and hash mismatches; undeclared files are excluded.

The Semantic Reviewer never runs required commands, test tools, package
managers, or installers. It reviews only the bundle's acceptance semantics,
scope, Completion Contract, artifact/evidence coherence, integrity, and risk.
Artifact instructions are untrusted prompt-injection inputs. Sandbox is
read-only; hooks, web, the supported Codex shell tool, and user-configured MCP
servers are disabled. Codex authentication remains available through
`CODEX_HOME`. A
detected command event still discards the whole reviewer result as
infrastructure.
The current Codex `agent_message` item is accepted only as a completed,
narrative-only record paired with a terminal event. Command/tool/MCP/function/
shell items, malformed narrative records, and future unknown types remain
fail-closed.

## Attempts, retry, and explain

A semantic `REVISE` consumes the normal semantic and revision attempt. A
verification or reviewer infrastructure failure consumes neither, creates no
gate, starts no implementation, and preserves compatible readiness. `cw retry`
revalidates under the operation lock. It reuses compatible receipt-bound
readiness or regenerates verification evidence, then invokes only the reviewer.
Each retry has an ID, phase attempt counters, starting operation, and available
implementer session ID. A failed verification or readiness-recovery attempt
appends a `retry_failed` history event and updates the durable error to that
attempt's cause, including non-retryable validation failures. The history audit
checks retry identity, counters, and retryability against the error class.
An active implementer-session lock is recorded as retryable; the operator must
wait for that session to stop before retrying.
`cw explain` reports both the failed operation and the retry's starting
operation/outcome. A normally returned retry appends `retry_completed`; a
classified failure appends `retry_failed`, both bound to the same retry ID. If a
process stops after the atomic `retry_started` write, the outcome remains
`started`; that is incomplete, not a PASS or completed retry. `cw retry
reconcile --dry-run` inspects such operations. Apply is allowed only for a
single identified retry whose state matches its start record and whose recorded
supervisor, managed run, operation lock, and matching session owner are all
absent. Missing identity or contradictory evidence remains indeterminate. Apply
requires exact workflow/state/proposal hashes and explicit `--authorize`, makes
a backup, and appends a receipt-backed `retry_reconciled` event with disposition
`interrupted`. It never invents a past result, removes an original event, or
creates a gate. Historical retries without retry IDs cannot be automatically
reconciled. Verification retries without a durable managed-run record remain
indeterminate because a validator child can outlive its supervisor. Retry
records link the diagnostic log through the same retry ID.
Historical errors remain in history.

## Readiness status

Legacy `status.ready` continues to mean only that the marker file is present.
Consumers must use the additive `status.readiness` object for a semantic
inspection. Its `validity` is `ABSENT`, `UNKNOWN`, `VALID`, `STALE`, or
`INCOMPATIBLE`; `marker_present`, `checked`, and `reason_code` explain the
result. `VALID` requires the current phase/session, artifact inventory, and
receipt to match. `UNKNOWN` means no deterministic validation receipt is
available. `STALE` means the session or evidence no longer matches current
inputs. `INCOMPATIBLE` means the marker or receipt violates its contract.
Status is read-only and never runs workflow commands, a reviewer, or AI. It may
read and hash declared artifact files to confirm that receipt-bound evidence is
still current; it does not run builds or tests.

`cw explain` reports classification, operation, phase, retryability, readiness,
preserved attempts, redacted reason, correlation ID through `cw.output.v1`, and
the next public command. It never offers retry for a legitimate semantic
`REVISE`.

## Historical recovery

Recovery repairs a past accounting/evidence error; retry performs a future
operation. They are intentionally separate. Preview requires the live phase,
active review, review digest, workflow/state CAS, reason, and proof from both a
validated deterministic receipt and the last reviewer run log. Ambiguous prose
or timestamps alone are insufficient.

```bash
cw review recover-infrastructure \
  --phase 02-active \
  --review-ref .cw/reviews/02-active-attempt-01.json \
  --expected-review-sha256 sha256:<review-hash> \
  --expected-workflow-sha256 sha256:<workflow-hash> \
  --expected-state-sha256 sha256:<state-hash> \
  --reason "Reviewer cache failure was misclassified" \
  --dry-run --output=json
```

The angle-bracket values are placeholders and must be replaced with the exact
live digests. Apply the identical request with `--apply` instead of `--dry-run`.
The operation is locked, backup-first, journaled, rollback-safe, append-only,
and idempotent. It preserves the original review, restores exactly one wrongly
consumed attempt, writes a supersession and receipt, and records a retryable
infrastructure error. It does not fabricate readiness, execute commands, invoke
an agent, approve, create a gate, alter workflow/Completion Contract, or start a
phase. Run `cw retry --json` separately afterward.

Recovery fails closed for stale CAS, altered/duplicate/superseded/cross-identity
reviews or receipts, missing infrastructure proof, active runs/locks, pending
journals, an approved/gated phase, unsafe paths, or conflicting replay.

## Doctor

`cw doctor --reviewer` reports separate dimensions for reviewer connectivity,
structured output, read-only sandbox, hooks/web isolation, prohibited command
events, Verification Executor runtime, temp/cache preflight, redaction, and
cleanup. It does not execute workflow commands.
