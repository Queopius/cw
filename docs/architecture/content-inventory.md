# Bounded content inventory (internal candidate)

## Status and scope

This document describes the internal `cw.content-inventory.v1` engine
introduced during C1.5.6-B.2 and the closed Cargo snapshot adapter from B.3.
The engine remains an internal evidence format. B.4.1 adds a separate
governed-reference record that binds a B.3 Cargo snapshot and its hierarchical
entries to an exact existing phase scope. B.4.2 lets Artifact Adoption
explicitly select that current reference for a complete hierarchical
comparison. This connects identity evidence to an adoption proposal; it does
not connect inventory success to readiness, reviews, gates, or Completion.
The engine and reference record measure or identify content; they do not
establish authenticity or provenance, writer exclusivity, or offline
dependency closure. See
[Governed content references](../operations-recovery/governed-content-references.md)
for the B.4.1 authorization boundary.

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

The internal execution change snapshot has one opt-in use for dense project
trees. `fingerprint_symlinks=True` reads a symlink target through
`readlink(..., dir_fd=...)`, checks the link identity before and after the
read, and hashes the bounded target bytes as a distinct node type. It never
opens or follows the target. `fingerprint_hardlinks=True` hashes each regular
file through an `O_NOFOLLOW` descriptor and binds the node to its observed
link count; it checks file identity before and after the read. These modes
cannot emit governed references or use inventory sinks. Special entries,
device crossings, and traversal limits still fail closed. Link counts are
reported separately, and symlink entries also count as leaf files in tree
totals. The additional counters and coverage values appear only in opt-in mode;
the default result and reference encoding remain unchanged. Candidate
references and Artifact Adoption use the default mode and continue to reject
symlinks and hardlinks. A changed compacted subtree is never submitted as
semantic evidence from a directory digest alone: out-of-scope changes remain
blocked, and in-scope hierarchical changes require governed candidate
adoption, which rebuilds the exact reviewed content context.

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

## C1.5.6-B.3 Cargo snapshot adapter (internal candidate)

`cw.checks.cargo_vendor_inventory.verify_cargo_vendor_snapshot` is a closed,
read-only adapter over the generic tree engine. It has no standalone CLI,
preflight, readiness, review, gate, or Completion authority. B.4.2 invokes it
only when an adoption proposal explicitly selects a current governed Cargo
reference. Its `cw.cargo-vendor-inventory.v1` result remains technical
evidence, not a dependency trust decision.

The supported static subset is intentionally narrow:

- One non-workspace package with simple string dependency requirements from a
  bounded SemVer subset (no path/table specs, features, or target sections).
- Cargo lock format version 4, one root package, and registry packages from
  the canonical crates.io index only.
- Explicit canonical project-relative manifest and lock paths may be nested,
  but must end in `Cargo.toml` and `Cargo.lock` and share one directory. The
  adapter does not discover manifests or infer workspace membership.
- A project-local `.cargo/config.toml` containing only source replacement from
  crates.io to one relative vendor directory.
- No Cargo environment overrides (except `CARGO_HOME`), no additional
  effective Cargo config files, and no symlinked config paths.
- Every locked registry package has one matching vendor directory and a
  `.cargo-checksum.json` whose package checksum matches the lock entry. The
  checksum file list must exactly cover the package files and each listed
  digest must match bytes observed by the same generic inventory traversal.
- Project metadata and vendor tree match a separately supplied reference,
  including the full vendor tree digest and canonical entry manifest.

Workspaces, target-specific or feature declarations, patches, replacements,
path/Git/non-crates.io dependencies, alternate lock formats, additional Cargo
configuration, and unknown metadata remain `UNSUPPORTED` or `UNKNOWN`. A
missing parser or reference, incomplete tree, stale reference, unsafe path,
checksum mismatch, or inventory limit cannot produce `COMPLETE`.

The caller supplies both the reference document and its expected digest from
outside the project tree. The adapter verifies byte/digest equality; it has no
signature, authorization store, or trusted-key mechanism. Consequently a
matching reference means only that the observed bytes match the supplied
reference. It does not establish who authorized that reference. A hash is
identity evidence, not authenticity, author identity, or provenance.

Before canonical reference hashing, the adapter copies a bounded snapshot of
the exact reference fields and at most 10,000 package records. The serialized
reference body is capped at 8 MiB. Later caller mutation cannot change the
snapshot being compared. Package names, versions, digests, identifiers and
paths also have field-level limits; this bounds reference hashing before JSON
serialization rather than relying on a post-allocation size check.

The output keeps these properties separate: static compatibility and checksum
coverage may match; authenticity and provenance remain `NOT_ASSESSED`; Cargo
dependency resolution is not executed; availability and offline closure stay
`UNKNOWN`. No command, install, script, network request, or AI call occurs.
The adapter cannot approve a candidate or change workflow authority.

For Python 3.10, the package metadata declares `tomli` as a conditional runtime
dependency because the standard library TOML parser starts in Python 3.11.
No dependency was installed during this work. If the parser is unavailable,
the adapter reports `UNKNOWN` rather than implementing a partial TOML parser.

The generic engine gained an internal streaming file-digest callback so a
closed adapter can check per-file checksum maps during the original read pass.
The callback does not change `cw.content-inventory.v1` output. A callback
failure makes the inventory `UNKNOWN`; callers must discard partial records.

### Trust-property distinctions

| Property | B.3 result | What is established |
| --- | --- | --- |
| Classification | Narrow static subset | Parsed metadata fits the explicitly supported form. |
| Identity/integrity | Match or mismatch | Observed project/vendor bytes match supplied digest references. |
| Checksum coverage | Match or mismatch | `.cargo-checksum.json` entries cover the scanned package files and agree with their observed SHA-256 values. |
| Authenticity | `NOT_ASSESSED` | No trusted signature or identity system is present. |
| Provenance | `NOT_ASSESSED` | The adapter cannot establish who produced the reference or vendor tree. |
| Compatibility | Narrow static subset only | Static source replacement and package directory forms match; Cargo resolution itself is not run. |
| Reproducibility | `NOT_ASSESSED` | No Cargo invocation or independent rebuild is performed. |
| Availability/offline closure | `UNKNOWN` | Cache contents, source retrieval, target/features, build scripts, and effective toolchain are not proven. |

Even where local Cargo checksums and package checksums agree, the same tree
could have been changed together with those checksums. The external expected
reference detects such a rewrite only if the expected digest is itself
obtained from an independently trusted source; the adapter cannot establish
that fact. Same-device mounts, atomic snapshotting, and external-writer
exclusion remain unproven environmental preconditions.

### C1.5.6-B.3 validation and limits

Synthetic fixtures cover exact matching, added/missing/modified files,
coordinated local content/checksum changes, stale references, malformed and
unsupported metadata, workspaces/patches/features, ambiguous config, unsafe
checksum paths, incomplete checksum maps, resource limits, absent parser, and
absence of a trust reference. These tests demonstrate adapter behavior, not a
real Cargo project, authenticated supply chain, or offline installability.

No production Cargo project or registry was consulted. The adapter does not
support all valid Cargo projects, does not verify registry archives against
an independently authenticated registry record, and does not resolve lockfile
dependency edges. Do not treat `COMPLETE` as Cargo build readiness, an
Artifact Adoption scope exemption, or workflow acceptance. No adapter for
Composer, npm, Go, Python, Maven, Gradle, NuGet, Conan, or vcpkg is implemented.

## Quality attributes and engineering requirements — B.3

- **Q-SEC:** The adapter is read-only, rejects unsafe paths and unsupported
  config/source forms, checks the complete vendor tree against an external
  reference, and grants no workflow authority. The trust reference itself is
  not authenticated; this remains a blocking limit wherever authenticity is
  required.
- **Q-PERF:** The generic tree is read once for node and raw file hashes. The
  adapter bounds metadata to 8 MiB per file, 32 MiB total, 10,000 lock
  packages, and 100,000 checksum entries, in addition to generic inventory
  limits. No B.3 benchmark is claimed; B.2 timings do not cover the added
  callback or Cargo adapter.
- **Q-ECO:** No AI, Cargo process, build, install, download, or network access
  is used. No monetary saving is claimed. Python 3.10 uses a declared
  conditional TOML parser dependency, but package installation was not run.
- **Q-RES:** Unknown, unsupported, stale, malformed, incomplete, and limit
  results fail closed. No workflow state is mutated; callback failure
  invalidates the scan.
- **ENG-01/02/03:** The Cargo parser is isolated from the generic engine; the
  small internal digest callback reuses the already-read bytes and avoids a
  second file walk.
- **ENG-04/05/06:** Cargo parsing is a separate closed adapter with fixed
  paths/fields and no project commands. Other technology adapters remain
  unimplemented.
- **ENG-07/08:** Evidence is technical only and tests are deterministic
  synthetic fixtures. The full local acceptance run passed (1,255 tests,
  2 skips); an independent static review found no remaining blocking findings
  and did not execute tests. B.3 is `PASS_LOCAL` only for this narrow synthetic
  subset, not for an authenticated Cargo supply chain or offline closure.

The B.2 measurements were preserved without rerunning during this draft. The
generic engine source changed to add the digest callback, so the recorded B.2
engine hash and timing evidence no longer identify the current implementation;
the B.2 figures remain historical observations, not current-engine results.

After that engine change, the generic harness was rerun three times for each
of its six existing fixtures. The 18 raw runs are preserved in
`benchmarks/content-inventory-b3-linux-cpython310.json`; the harness did not
exercise a callback and did not inventory a Cargo tree. Times are worker-only.
RSS is the maximum worker `ru_maxrss`; PSS is the largest process-tree sample
at 20 ms intervals, so it can miss shorter peaks. The process tree contained
one process in every run; fixture creation and the parent sampler are separate.

| Fixture | Median worker wall / CPU (s) | Maximum worker RSS | Sampled tree PSS maximum | Runs |
| --- | ---: | ---: | ---: | ---: |
| 100 small files | 0.0042 / 0.0042 | 19.8 MiB | 11.6 MiB | 3/3 complete |
| 1,000 small files | 0.0417 / 0.0385 | 19.9 MiB | 11.7 MiB | 3/3 complete |
| 10,000 small files | 0.3635 / 0.3627 | 20.6 MiB | 12.4 MiB | 3/3 complete |
| 21,070 small files | 0.7988 / 0.7988 | 21.2 MiB | 13.2 MiB | 3/3 complete |
| 100,000 small files | 5.5790 / 5.5786 | 27.3 MiB | 18.9 MiB | 3/3 complete |
| 8 × 8 MiB files | 0.1676 / 0.1676 | 36.3 MiB | 11.7 MiB | 3/3 complete |

The 100,000-file worker times were 5.723, 5.579, and 4.009 seconds. This is
slower at the median than the three historical B.2 runs (3.932 seconds), with
overlapping memory observations and substantial within-sample variation. The
three-run local sample cannot attribute that difference to the optional
callback branch or distinguish it from host/cache variability. Treat it as an
observed performance question, not a measured regression or improvement. No
RSS/PSS for the Cargo adapter itself, full CW process, other platform, cold
cache, or external writer is available. The B.2 experimental memory figures
remain non-normative.
