"""Public CLI regression for repairing a historical producer's review coverage."""
from __future__ import annotations

import io
import json
import os
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from cw.cli.main import main
from cw.core.revisions import persist_revision, revision_payload
from cw.core.state import load_state, save_state
from cw.core.utils import sha256_file
from cw.core.workflow import _read_document, workflow_hash, write_workflow
from cw.execution.events import ExecutionState
from cw.execution.runs import RunRecorder, new_run_id
from tests.helpers import TempRepo

REQUIREMENTS = (
    'REF-PROVENANCE', 'DESIGN-SYSTEM', 'SHELL-NAV', 'MULTI-PROJECT-CONTEXT',
    'DEMO-VIEWS', 'ACCESSIBILITY', 'SECURITY-OFFLINE-HONEST', 'DEPENDENCIES-LOCAL',
    'NATIVE-DEB', 'VISUAL-HUMAN', 'QUALITY-TRACEABILITY', 'SCOPE-GOVERNANCE',
)


class ProducerReviewCoverageTests(unittest.TestCase):
    def setUp(self):
        self.repo = TempRepo(name='producer-coverage')
        self.root = self.repo.root
        self.paths = ['assets/light.txt', 'assets/dark.txt']
        self.workflow_path = self.root / '.codex/workflow/phases.yaml'
        self.state_path = self.root / '.cw/state.json'
        document = _read_document(self.workflow_path)
        document['phases'][0]['artifacts'].extend(self.paths)
        document['phases'][1]['review_paths'].extend(self.paths)
        document['completion_target'] = json.loads(
            (Path(__file__).parent / 'fixtures/plan-amend/producer-completion.json').read_text()
        )
        self.assertEqual(list(REQUIREMENTS), [r['id'] for r in document['completion_target']['requirements']])
        for path in self.paths:
            output = self.root / path
            output.parent.mkdir(exist_ok=True)
            output.write_text('existing producer output\n')
        write_workflow(self.workflow_path, document)
        self.bind_snapshot(document)
        self.original = document
        recorder = RunRecorder(self.root, run_id=new_run_id(), phase_id="01-phase-1", role="implementer")
        recorder.finish(status=ExecutionState.ERROR, elapsed_seconds=0.01)

    def tearDown(self):
        self.repo.close()

    def bind_snapshot(self, document):
        payload = revision_payload(self.root, document, parent_revision_id=None,
                                   actor_id='fixture', actor_origin='human_cli')
        persist_revision(self.root, payload)
        state = load_state(self.root)
        state['workflow_sha256'] = workflow_hash(self.workflow_path)
        state['active_plan_revision'] = payload['plan_revision_id']
        state['active_plan_revision_sha256'] = payload['canonical_workflow_sha256']
        save_state(self.root, state)

    def snapshot(self):
        return {p.relative_to(self.root).as_posix(): (p.read_bytes(), p.stat().st_mtime_ns)
                for p in self.root.rglob('*') if p.is_file() and '.git' not in p.relative_to(self.root).parts}

    def cli(self, *args):
        old = Path.cwd()
        output = io.StringIO()
        try:
            os.chdir(self.root)
            with redirect_stdout(output):
                code = main((*args, '--json'))
        finally:
            os.chdir(old)
        return code, json.loads(output.getvalue())

    def preview_args(self, paths=None, *, mode='--dry-run', state_sha=None):
        args = ['plan', 'amend', '--phase', '01-phase-1', '--reason', 'Restore producer review coverage',
                '--expected-workflow-sha256', workflow_hash(self.workflow_path),
                '--expected-state-sha256', state_sha or sha256_file(self.state_path), mode]
        for path in self.paths if paths is None else paths:
            args += ['--add-review-path', path, '--justification', path+'=Review its existing producer output']
        return args

    def test_public_dry_run_preserves_exact_tree_and_active_revision(self):
        before = self.snapshot()
        code, result = self.cli(*self.preview_args())
        self.assertEqual(0, code, result)
        self.assertEqual(before, self.snapshot())
        self.assertEqual(self.original['completion_target'], _read_document(self.workflow_path)['completion_target'])

    def test_public_proposal_apply_preserves_ownership_downstream_and_contract(self):
        code, result = self.cli(*self.preview_args(mode='--propose'))
        self.assertEqual(0, code, result)
        proposal = result.get('result', result.get('data', result))
        code, applied = self.cli('plan', 'amend', '--proposal-id', proposal['proposal_id'],
                                 '--proposal-sha256', proposal['proposal_sha256'], '--apply',
                                 '--authorize', '--non-interactive', '--yes')
        self.assertEqual(0, code, applied)
        after = _read_document(self.workflow_path)
        self.assertEqual(self.original['completion_target'], after['completion_target'])
        self.assertEqual(self.original['phases'][1], after['phases'][1])
        for before_phase, after_phase in zip(self.original['phases'], after['phases']):
            self.assertEqual(before_phase['artifacts'], after_phase['artifacts'])
            self.assertEqual(before_phase['acceptance_criteria'], after_phase['acceptance_criteria'])
        self.assertTrue(set(self.paths) <= set(after['phases'][0]['review_paths']))
        code, audit = self.cli('history', '--all')
        self.assertEqual(0, code, audit)
        self.assertFalse(any((self.root/'.cw/gates').glob('*.json')))

    def test_missing_duplicate_protected_and_stale_requests_do_not_mutate(self):
        cases = [self.preview_args(['missing.txt']), self.preview_args([self.paths[0], self.paths[0]]),
                 self.preview_args(['.codex/hooks.json']), self.preview_args(state_sha='sha256:'+'0'*64)]
        for args in cases:
            with self.subTest(args=args):
                before = self.snapshot()
                code, result = self.cli(*args)
                self.assertNotEqual(0, code, result)
                self.assertEqual(before, self.snapshot())

    def test_rebuild_dry_run_is_rejected_without_writes(self):
        before = self.snapshot()
        code, result = self.cli('plan', 'rebuild', '--goal', 'Replace plan', '--dry-run')
        self.assertNotEqual(0, code, result)
        self.assertEqual(before, self.snapshot())

    def test_existing_dependency_must_be_valid(self):
        document = _read_document(self.workflow_path)
        document['phases'][1]['depends_on'] = []
        write_workflow(self.workflow_path, document)
        self.bind_snapshot(document)
        before = self.snapshot()
        code, result = self.cli(*self.preview_args())
        self.assertNotEqual(0, code, result)
        self.assertEqual(before, self.snapshot())

    def test_active_operation_blocks_preview_without_writes(self):
        before = self.snapshot()
        with patch('cw.execution.runs.load_active_run', return_value={'supervisor_pid': 99999999, 'process_pid': 99999999}):
            code, result = self.cli(*self.preview_args())
        self.assertNotEqual(0, code, result)
        self.assertEqual(before, self.snapshot())

    def test_proposal_requires_exact_authorization(self):
        code, result = self.cli(*self.preview_args(mode='--propose'))
        self.assertEqual(0, code, result)
        proposal = result.get('result', result.get('data', result))
        before = (self.workflow_path.read_bytes(), self.state_path.read_bytes())
        code, result = self.cli('plan', 'amend', '--proposal-id', proposal['proposal_id'],
                                '--proposal-sha256', proposal['proposal_sha256'], '--apply')
        self.assertNotEqual(0, code, result)
        self.assertEqual(before, (self.workflow_path.read_bytes(), self.state_path.read_bytes()))
        code, result = self.cli('plan', 'amend', '--proposal-id', proposal['proposal_id'],
                                '--proposal-sha256', 'sha256:'+'0'*64, '--apply',
                                '--authorize', '--non-interactive', '--yes')
        self.assertNotEqual(0, code, result)
        self.assertEqual(before, (self.workflow_path.read_bytes(), self.state_path.read_bytes()))

    def test_interrupted_apply_rolls_back_workflow_state_and_revision(self):
        from cw.core.plan_amendment import apply_active_review_scope_amendment

        code, result = self.cli(*self.preview_args(mode='--propose'))
        self.assertEqual(0, code, result)
        proposal = result.get('result', result.get('data', result))
        before = (self.workflow_path.read_bytes(), self.state_path.read_bytes())
        def fail(stage):
            if stage == 'workflow_activated':
                raise RuntimeError('fixture interrupted write')
        def interrupted(*args, **kwargs):
            return apply_active_review_scope_amendment(*args, **kwargs, failure_injector=fail)
        with patch('cw.cli.commands.lifecycle.apply_active_review_scope_amendment', side_effect=interrupted):
            code, result = self.cli('plan', 'amend', '--proposal-id', proposal['proposal_id'],
                                    '--proposal-sha256', proposal['proposal_sha256'], '--apply',
                                    '--authorize', '--non-interactive', '--yes')
        self.assertNotEqual(0, code, result)
        self.assertEqual(before, (self.workflow_path.read_bytes(), self.state_path.read_bytes()))
        code, result = self.cli('history', '--all')
        self.assertEqual(0, code, result)

    def test_rebuild_with_active_revision_rejected_before_planning(self):
        before = (self.workflow_path.read_bytes(), self.state_path.read_bytes())
        revisions = set((self.root / '.cw/plan-revisions').iterdir())
        with patch('cw.cli.commands.lifecycle.Planner') as planner:
            code, result = self.cli('plan', 'rebuild', '--goal', 'Replace historical plan')
        self.assertNotEqual(0, code, result)
        self.assertEqual('PLAN_REBASELINE_REQUIRED', result['error']['code'])
        planner.assert_not_called()
        self.assertEqual(before, (self.workflow_path.read_bytes(), self.state_path.read_bytes()))
        self.assertEqual(revisions, set((self.root / '.cw/plan-revisions').iterdir()))

    def test_incompatible_controller_remains_rejected_by_doctor(self):
        hook = self.root / '.codex/hooks.json'
        hook.write_text('{}\n', encoding='utf-8')
        before = self.snapshot()
        code, result = self.cli(*self.preview_args())
        self.assertEqual(0, code, result)
        self.assertEqual(before, self.snapshot())
        code, result = self.cli('doctor')
        self.assertNotEqual(0, code, result)
        self.assertTrue(any(check['status'] == 'error' and 'hook' in check['name'].lower()
                            for check in result['checks']), result)
        self.assertEqual('{}\n', hook.read_text(encoding='utf-8'))
