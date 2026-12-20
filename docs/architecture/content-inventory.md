# Bounded content inventory (internal candidate)

## Status and scope

This document describes the internal `cw.content-inventory.v1` candidate
introduced during C1.5.6-B.2. It is not a public CLI/API promise and is not
connected to Artifact Adoption, readiness, reviews, gates, or Completion. The
engine measures filesystem content and structure; it does not classify
dependencies, establish authenticity or provenance, establish writer
exclusivity, or prove offline dependency closure.

The engine has no technology adapters, project-controlled commands, AI calls,
network access, installation behavior, or workflow authority. A digest over an
unauthorized tree remains an unauthorized digest. Callers must bind an expected
reference to a trusted source independently.

## Data model

`inventory_content_tree` returns a compact evidence object containing:

- Schema version, scan status, and whether traversal completed.
- A caller-supplied root reference, a host-local root identity, and a
  deterministic content root digest.
- Counts of descendant entries, files, directories, bytes read, and bytes
  successfully hashed.
- Reference integrity status and additional, missing, and modified node
  counts, with bounded diagnostic samples.
- Unsupported entries, errors, reached limits, the active limits, stability
  observations, and temporary storage usage.
- Explicit `authority_effect: none`, and explicit
  `provenance/authenticity/dependency_closure: NOT_ASSESSED`.

`InventoryReferenceEntry` describes one expected non-root node. Directories
are emitted after their descendants (canonical post-order). A trusted internal
`entry_sink` can stream records out of the scan without accumulating the whole
tree in engine memory. The sink is caller code, must not mutate the tree, and
must discard partial output unless the returned scan is `COMPLETE` and the
reference is independently authorized. A sink failure makes the result
`UNKNOWN`.

Counts in the evidence object cover descendants and exclude the root. Counts
inside a node record include that node. Difference counts refer to nodes, so a
changed file and its changed ancestor directory can both be reported. Sample
lists are bounded and are not an exhaustive audit log.

## Canonical encoding

All digest inputs use SHA-256, domain-separation strings, fixed-width
big-endian unsigned integers, and an eight-byte big-endian length prefix for
variable-length byte strings. Paths use forward-slash relative components,
strict UTF-8, NFC form, no empty/`.`/`..` components, no controls, no backslash,
and fixed limits for path and component bytes. Actual directory names outside
that representation fail closed. Sorting uses Unicode scalar order, which is
order-preserving with UTF-8 byte order.

The node encoding is:

```text
file_node = SHA256(
  "cw-content-file-v1\0" || mode:u32 || size:u64 || SHA256(file_bytes)
)

directory_content = SHA256(
  "cw-content-directory-v1\0" || mode:u32 || child_count:u64 ||
  for each child sorted by UTF-8 name:
    frame(name) || kind_tag || child_node_sha256 ||
    child_entry_count:u64 || child_file_count:u64 ||
    child_directory_count:u64 || child_size_bytes:u64
)

directory_node = SHA256(
  "cw-content-directory-node-v1\0" || directory_content ||
  entry_count:u64 || file_count:u64 || directory_count:u64 || size_bytes:u64
)

root_sha256 = SHA256(
  "cw-content-root-v1\0" || frame(root_reference) || root_node_sha256 ||
  root_entry_count:u64 || root_file_count:u64 ||
  root_directory_count:u64 || root_size_bytes:u64
)
```

The reference-manifest digest uses the domain
`cw-content-reference-v1\0`, an explicit marker for whether an expected root
digest was supplied, and length-framed canonical post-order entries. Each
entry includes its relative path, node kind, node digest, mode, byte size, and
subtree counts. The root identity is separate from the content digest and
includes the caller's root reference plus device, inode, and mode. It is a
local observation, not portable provenance.

File and directory permission bits are part of identity. Ownership, timestamps,
ACLs, extended attributes, and filesystem-specific metadata are not part of
this format. A future contract that needs those properties must version and
test them explicitly.

## Bounds and resource behavior

The current Core ceilings are:

| Resource | Ceiling |
| --- | ---: |
| Descendant entries | 100,000 |
| Directory depth below root | 128 |
| Entries in one directory | 100,000 |
| One file | 1 GiB |
| Bytes read in one scan | 16 GiB |
| Pending directory-name weight | 64 MiB |
| Difference samples per class | 100 |
| File read block | 64 KiB |
| Temporary engine storage | 0 bytes |

Callers can lower but cannot raise these ceilings. Directory names are listed
and sorted in memory per open directory; active ancestor lists count toward a
64 MiB weight budget of UTF-8 name bytes plus a conservative 256-byte
per-entry allowance. The allowance bounds this representation but is not an
exact RSS guarantee. Total entries, depth, file bytes, aggregate bytes, and
samples also have independent limits. Limit exhaustion returns `INCOMPLETE`;
coverage is not reduced to claim success.

Traversal opens canonical path components and children relative to directory
descriptors with no-follow flags, checks opened identities, rejects symlinks,
hardlinks, special entries, and device crossings, and opens regular files with
nonblocking mode to fail safely if a regular-file-to-FIFO race occurs. It reads
files in blocks, requests no more than the remaining byte limit plus one
detection byte, and compares before/after metadata. Namespace-race errors
(`ENOENT`, `ENOTDIR`, `ELOOP`) are `INCOMPLETE`; access and I/O errors are
`UNKNOWN`. Directory ordering
requires one bounded name list; no temporary spool is used. A reference stream
is consumed incrementally. A platform lacking the descriptor-relative no-follow
primitives returns `INCOMPLETE`; no weaker path-based fallback is used.

## Result semantics and trust boundary

- `COMPLETE` means the lexical subtree was traversed and hashed without a
  detected mutation or read failure. It does **not** prove an atomic snapshot
  or exclude external writers. `stability.external_writer_exclusion` remains
  `NOT_ESTABLISHED`.
- `INCOMPLETE` means a known unsupported entry, changed identity, unsafe path,
  or an operational limit prevented complete traversal.
- `UNKNOWN` means access, resolution, recorder, or other observation failure
  leaves the content uncertain.
- A reference may be `UNVERIFIED`, `HASH_MATCHED`, `HASH_MISMATCHED`, or
  `INVALID`. Matching a caller-provided digest does not establish who created
  the reference or whether it was authorized.
- `comparison: MATCH` is a byte/metadata comparison against the supplied
  reference only. If that reference was locally rewritten together with its
  digest, the result can still be `MATCH`; provenance remains unassessed.
- A scan may be complete while its reference comparison is `UNKNOWN` or
  unverified. Neither result grants workflow authority.

`coverage.same_device_mounts` is explicitly `NOT_ASSESSED`. Device changes are
rejected, but a same-device mount or bind mount cannot be excluded by this
portable descriptor walk. `UNCHANGED_OBSERVED` is also a bounded observation:
a writer can mutate bytes after a file was read or within timestamp
granularity. Environments that require a stable snapshot or mount exclusion
must establish those preconditions outside this engine or treat this evidence
as insufficient. The engine does not claim that its descriptor walk supplies
administrative exclusivity.

## Validation and measurements

Focused deterministic tests cover canonical ordering, framing, reference
comparison, locally rewritten references, path rejection, symlinks, hardlinks,
special files, inaccessible files, regular-file-to-FIFO replacement, limits,
bounded samples, sink failures, and mutations during file and directory
traversal. The standalone `scripts/measure_content_inventory.py` is Linux
specific; it uses `resource`, `statvfs`, and `/proc`, creates temporary fixtures,
and launches one worker process per run. It records the worker's own maximum
RSS and CPU,
samples worker-tree RSS/PSS from `/proc`, and observes process I/O. Fixture
creation and the parent sampler are reported separately. It never flushes the
system page cache. OS page-cache residency is not directly measured. A zero
`read_bytes` value is reported as observed, not interpreted as proof of cache
state. Each worker has a 300-second watchdog; on timeout the harness terminates
only the new worker process group it created, records a failed run, and does
not target unrelated host processes.

The measured table is updated only from raw output of that script. These are
local development measurements, not formal C1.7 benchmarks or release
budgets. See the run data below.

The 18 individual runs and their raw process/I/O observations are preserved in
`benchmarks/content-inventory-b2-linux-cpython310.json`. That file records the
baseline and SHA-256 identities of the engine and measurement harness used.

### C1.5.6-B.2 local run

Run data was captured from the final engine revision on Linux, CPython 3.10,
with three worker executions per fixture. Each worker ran in a separate
process; the parent created fixtures and sampled the worker tree separately.
All 18 scans returned code 0 and `COMPLETE`; the observed process-tree size was
one process for every run. No descendant was created by the engine. Cache
state was not flushed or directly measured. `/proc/<pid>/io` reported
`read_bytes=0` in every run; this is only the kernel observation for those
processes, not a proof of page-cache state. Times are seconds. RSS maximum is
the larger of worker `ru_maxrss` and sampled simultaneous tree RSS. PSS is the
maximum of samples taken at 20 ms intervals, so it can miss shorter peaks.

| Fixture | Files / payload | Fixture creation | Worker wall runs (1 / 2 / 3), median | CPU median | RSS max | PSS sampled max (sample count range) | `rchar` range; `read_bytes` | Compact evidence | Engine temp |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| many-small-100 | 100 / 12,800 B | 0.0037 | 0.0045 / 0.0039 / 0.0040; **0.0040** | 0.0040 | 20.5 MiB | 11.6 MiB (4–4) | 1,866,078–1,878,622 B; 0 B | 1,697 B | 0 B |
| many-small-1,000 | 1,000 / 128,000 B | 0.0365 | 0.0386 / 0.0374 / 0.0366; **0.0374** | 0.0374 | 20.5 MiB | 11.7 MiB (6–6) | 1,994,078 B; 0 B | 1,703 B | 0 B |
| many-small-10,000 | 10,000 / 1,280,000 B | 0.4179 | 0.4150 / 0.3722 / 0.3807; **0.3807** | 0.3807 | 21.1 MiB | 12.4 MiB (22–24) | 3,116,126–3,145,822 B; 0 B | 1,709 B | 0 B |
| many-small-21,070 | 21,070 / 2,696,960 B | 0.8779 | 1.1687 / 0.7662 / 0.9065; **0.9065** | 0.9044 | 21.4 MiB | 13.2 MiB (41–61) | 4,559,582–4,563,038 B; 0 B | 1,709 B | 0 B |
| many-small-100,000 | 100,000 / 12,800,000 B | 3.8749 | 3.9325 / 3.7325 / 4.1551; **3.9325** | 3.9203 | 27.2 MiB | 18.8 MiB (184–203) | 14,666,078 B; 0 B | 1,715 B | 0 B |
| few-large-8x8MiB | 8 / 67,108,864 B | 0.9705 | 0.2165 / 0.2054 / 0.1576; **0.2054** | 0.2050 | 37.0 MiB | 11.8 MiB (12–16) | 66,419,038–68,974,942 B; 0 B | 1,696 B | 0 B |

All fixtures were flat (maximum descendant depth 1); nested-path behavior is
covered by unit tests, not by these scale timings. The 100k case passed a
preflight with approximately 42.57 GB free disk, 26.477 million available
inodes, and 6.43 GB `MemAvailable`, above the harness's 512 MiB minimum. The
largest observed pending-name weight was 27.1 MB at 100k entries. Fixture
payload size is not allocated-block usage; exact filesystem allocation was
not measured. Harness process cost is not included in worker RSS/CPU. Results
vary by run; the 21,070 and 100,000 fixtures showed visible timing spread.
These measurements do not establish cold-cache performance or a general
scaling guarantee.

The experimental reference figures of 150 MiB for normal Core operation and
250 MiB for a 100,000-route inventory are proposals, not normative release
budgets. The measurements above describe the isolated inventory worker and
exclude the parent harness; they are not total CW Core consumption and cannot
establish compliance with a whole-Core budget.

For all scenarios, the observed pending-name weights were 27,100 B at 100
files, 271,000 B at 1,000, 2,710,000 B at 10,000, 5,709,970 B at 21,070,
27,100,000 B at 100,000, and 2,144 B for eight large files. The engine's
`write_bytes` observation was 0 for each run. `rchar` includes Python startup
and module reads as well as inventory reads; worker CPU and wall timers begin
inside the worker immediately before the inventory call.

## Quality attributes and engineering requirements

- **Q-SEC:** Descriptor-relative no-follow opens, path canonicalization,
  hardlink/special-entry rejection, identity checks, independent reference
  binding, bounded samples, and fail-closed limits are covered by focused
  negative tests. Same-device mounts, an atomic snapshot, and writer exclusion
  are explicitly unproven; this engine cannot authorize a security-sensitive
  operation requiring those properties.
- **Q-PERF:** The local harness records inventory wall/CPU time and process
  memory across 100 to 100,000 entries and a 64 MiB payload. Q-PERF-04 remains
  a proposed engineering consideration, not a normative threshold. No cold
  cache or general performance claim is made.
- **Q-ECO:** The engine makes zero AI calls and performs no install, build,
  network, or external dependency operation. No monetary savings are claimed.
- **Q-RES:** Limits, unsupported entries, mutations, inaccessible files, bad
  references, and sink failures produce non-success evidence. No temporary
  engine files require cleanup. A partially written external sink must be
  discarded by its trusted caller unless the full scan succeeds.
- **ENG-01/02/03:** The implementation is isolated in one cohesive module,
  uses explicit errors and a narrow internal record, and does not refactor
  existing workflow components.
- **ENG-04/05/06:** The engine is ecosystem-agnostic and accepts no
  project-declared commands or policies. No technology adapter is implemented.
- **ENG-07/08:** Inventory output grants no readiness, review, gate, or
  completion authority. The schema, limits, runtime identity, reference hash,
  and result are recorded; validation and measurements are reproducible.

An independent read-only review of the engine and measurement harness found no
blocking correctness or security issue. It checked the reference-path
validation boundary, traversal and reference comparison, bounds, and watchdog
scope; the reviewer did not run tests. A dedicated watchdog regression was
then added and passed separately. The production implementation was unchanged
after that review.

## C1.5.6-B.3 recommendation

Before a Cargo adapter, establish an independently trusted reference for the
resolved package sources. Cargo manifests and `Cargo.lock` describe dependency
resolution inputs; a local vendor directory and its local checksum metadata
can identify bytes but cannot, by themselves, authenticate those bytes. The
spike should separately test registry packages, Git sources, path dependencies,
patches/overrides, workspace members, and additional vendor files without
executing Cargo, downloading packages, or running dependency scripts.

The next decision should select an acceptable trust root and supported source
classes. Only then should a closed, versioned Cargo adapter be proposed to
parse approved manifests/lockfiles, validate source identities and every
vendored file against that trust root, report extra/modified/missing files,
and state explicitly which cases remain `UNKNOWN`. Dependency closure and
offline availability must remain separate results. If a trustworthy root or
complete coverage cannot be demonstrated, do not implement an adapter that
returns a false `PASS`.

## Limits and next research

This inventory does not interpret Cargo manifests or lockfiles, validate
package checksums against an independent trust root, resolve local patches,
classify vendored code, establish authenticity, or prove offline closure. It
does not integrate with Artifact Adoption or alter existing fail-closed scope
rules. Same-device mounts and external-writer exclusion remain environmental
preconditions. These limitations are inputs to C1.5.6-B.3, which must establish
a trust-root model before considering a Cargo adapter.

The design supports future adapters only as separate, closed, versioned
components. It does not declare support for Cargo, Composer, npm, Go, Python,
Maven, Gradle, NuGet, Conan, vcpkg, or any other ecosystem.
