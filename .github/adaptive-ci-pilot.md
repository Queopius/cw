# Adaptive CI/CD pilot

Status: isolated feature branch, not approved for integration. Parent: 406a3e96b737340cc11c050e3bbdca0bdcfe51f0.

Phase 2 moves only static link, source-link policy and navigation checks from
the five Python matrix jobs to the existing Documentation job for PRs targeting
dev. Those checks already execute there; all five full unit suites, CLI/error
reference, public version, demo and plugin/remote controls remain in the
matrix. Pushes and staging/release/prod PRs still use make check; the native
matrix is untouched. No job skips, check-name changes, privilege changes or
branch protection changes. The observer remains advisory.

Q-SEC / ENG-06/07/08: do not infer acceptance from the shadow classifier.
Preserve documentation job as required; verify external protection before
merge. Q-PERF / Q-ECO: 3 static commands x 5 avoided repetitions = 15 fewer
direct invocations per dev PR. Runner minutes and billing N/D. Q-RES:
fallback full check outside dev PRs; exact pre/post dry-run command multiset
for make check and make docs-check. Full command order changes by grouping
static documentation checks last, not their coverage. Isolated local tests
18/18 with Python 3.12: five new target/workflow regressions and 13 classifier
tests. No full Core suite or GitHub acceptance run. Review any dependencies
on ordering or interpreter-specific behavior; compare real outcomes before
approval. Roll back with a reviewed revert of this isolated commit.

Do not open or merge the PR while 0.20.0 promotion remains active. Before
any documentation-only job omission, implement and approve a trusted gate,
validated impact policy and fail-closed evidence; never authorize from PR
controlled data or a skipped status alone.
