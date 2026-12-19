# Core engineering instructions

Read and follow [`docs/architecture/quality-attributes.md`](docs/architecture/quality-attributes.md)
for every Core, adapter, public contract, test, and release change. Changes must
identify affected Q-SEC, Q-PERF, Q-ECO, and Q-RES requirements and link them to
tests or measured evidence. Preserve security and integrity guarantees when
optimizing; report unavailable metrics as unavailable, never as zero.
