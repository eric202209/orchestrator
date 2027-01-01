import { describe, expect, it } from 'vitest';

import {
  deriveDeletionReview,
  deriveReviewActions,
  deriveRunState,
  deriveRunStateFromSession,
  deriveRunStateFromTask,
  describeVerificationEvidence,
  getRunStateDisplay,
} from './runState';

describe('deriveRunState', () => {
  it('maps accepted workspace state to accepted product language', () => {
    expect(
      deriveRunState({ taskStatus: 'done', workspaceStatus: 'promoted' })
    ).toBe('accepted');
  });

  it('maps held change sets to needs_review', () => {
    expect(
      deriveRunState({
        taskStatus: 'done',
        workspaceStatus: 'ready',
        reviewDecision: { held_for_review: true },
      })
    ).toBe('needs_review');
  });

  it('maps requested changes to rejected', () => {
    expect(
      deriveRunState({ taskStatus: 'done', workspaceStatus: 'changes_requested' })
    ).toBe('rejected');
  });

  it('maps failed runs with restore state to rollback_available', () => {
    expect(
      deriveRunState({ taskStatus: 'failed', rollbackAvailable: true })
    ).toBe('rollback_available');
  });

  it('names each Session state for what it is', () => {
    const state = (status: string, attempt_status?: string) =>
      deriveRunStateFromSession({
        status,
        orchestration_state: { attempt_status },
      } as Parameters<typeof deriveRunStateFromSession>[0]);
    expect(state('running')).toBe('running');
    expect(state('awaiting_input')).toBe('waiting_for_user');
    expect(state('paused', 'pending')).toBe('paused');
    expect(state('paused', 'failed')).toBe('failed');
    expect(state('stopped', 'cancelled')).toBe('stopped');
    expect(state('stopped', 'failed')).toBe('failed');
  });

  it('tells work that waits from work that runs', () => {
    expect(deriveRunStateFromSession({ status: 'pending' })).toBe('waiting');
    expect(getRunStateDisplay('waiting').label).toBe('Not Running');
    expect(getRunStateDisplay('running').label).toBe('Active');
  });

  it('does not map stopped sessions to running', () => {
    expect(deriveRunStateFromSession({ status: 'stopped' })).toBe('stopped');
  });

  it('does not map completed sessions to running', () => {
    expect(deriveRunStateFromSession({ status: 'completed' })).toBe('completed');
    expect(getRunStateDisplay('completed').label).toBe('Completed');
  });

  it('maps task data without exposing change-set terms', () => {
    expect(
      deriveRunStateFromTask({ status: 'done', workspace_status: 'ready', task_subfolder: null })
    ).toBe('needs_review');
  });

  it('does not infer acceptance from DONE alone', () => {
    expect(
      deriveRunStateFromTask({ status: 'done', workspace_status: 'not_created', task_subfolder: null })
    ).toBe('completed');
    expect(getRunStateDisplay('completed').label).not.toBe('Accepted');
  });
});

describe('deriveReviewActions', () => {
  const canonicalTask = { status: 'done' as const, workspace_status: 'ready' as const, task_subfolder: null };
  const captured = { changed_count: 1, snapshot_exists: true, disposition: 'captured' };

  it('permits review of a canonical-root candidate without task_subfolder', () => {
    expect(
      deriveReviewActions({ task: canonicalTask, changeSet: captured, taskExecutionId: 7 })
    ).toEqual({ canAccept: true, canRequestChanges: true, canReject: true });
  });

  it.each([
    ['rejected', { ...captured, disposition: 'rejected' }, 7, canonicalTask],
    ['promoted disposition', { ...captured, disposition: 'promoted' }, 7, canonicalTask],
    ['no execution identity', captured, null, canonicalTask],
    ['no changes', { ...captured, changed_count: 0 }, 7, canonicalTask],
    ['published task', captured, 7, { ...canonicalTask, workspace_status: 'promoted' as const }],
    ['running task', captured, 7, { ...canonicalTask, status: 'running' as const }],
  ])('grants no review authority for %s', (_label, changeSet, taskExecutionId, task) => {
    const actions = deriveReviewActions({ task, changeSet, taskExecutionId });
    expect(actions.canAccept).toBe(false);
    expect(actions.canRequestChanges).toBe(false);
  });

  it.each(['failed', 'cancelled', 'pending'] as const)(
    'lets a %s attempt be corrected from its kept changes, never accepted',
    (status) => {
      expect(
        deriveReviewActions({
          task: { ...canonicalTask, status },
          changeSet: captured,
          taskExecutionId: 7,
        })
      ).toEqual({ canAccept: false, canRequestChanges: true, canReject: true });
    }
  );

  it('withholds Accept while the evaluator is pending and Request Changes without a snapshot', () => {
    expect(
      deriveReviewActions({
        task: canonicalTask,
        changeSet: { ...captured, snapshot_exists: false },
        taskExecutionId: 7,
        acceptanceRefusal: 'Evaluator assessment is still pending for this change set',
      })
    ).toEqual({ canAccept: false, canRequestChanges: false, canReject: true });
  });

  it('keeps the legacy subfolder workspace actions when no candidate is recorded', () => {
    expect(
      deriveReviewActions({
        task: { status: 'done', workspace_status: 'ready', task_subfolder: 'task-1' },
        changeSet: null,
      })
    ).toEqual({ canAccept: true, canRequestChanges: true, canReject: false });
  });
});

describe('getRunStateDisplay', () => {
  it('returns product-facing labels for review states', () => {
    expect(getRunStateDisplay('needs_review').label).toBe('Needs Review');
    expect(getRunStateDisplay('rejected').label).toBe('Changes Requested');
  });
});

// P50-CORE-19-R1: deletion consent is derived from the server's complete scope.
describe('deriveDeletionReview', () => {
  const diff = {
    task_id: 1,
    task_execution_id: 2,
    change_set_id: 3,
    disposition: 'captured',
    identity: { verified: true, refusal: null, candidate_delta_identity: 'sha256:abc' },
    status: 'incomplete' as const,
    files: [],
    files_omitted: 60,
    limits: { max_files: 50, max_file_bytes: 1, max_diff_chars: 1 },
    deletion_scope: { deleted_files: ['a.py', 'b.py'], count: 2, complete: true },
  };

  it('confirms the complete list even when the content preview is truncated', () => {
    expect(deriveDeletionReview(diff)).toEqual({
      deletedFiles: ['a.py', 'b.py'],
      confirmation: { candidate_delta_identity: 'sha256:abc', deleted_files: ['a.py', 'b.py'] },
      refusal: null,
    });
  });

  it('refuses an incomplete or unverified scope', () => {
    for (const changed of [
      { deletion_scope: { ...diff.deletion_scope, complete: false } },
      { identity: { ...diff.identity, verified: false } },
      { identity: { ...diff.identity, candidate_delta_identity: null } },
    ]) {
      const review = deriveDeletionReview({ ...diff, ...changed });
      expect(review.confirmation).toBeNull();
      expect(review.refusal).toContain('cannot be established');
    }
    expect(deriveDeletionReview(null).refusal).toContain('could not be loaded');
  });

  it('has nothing to confirm without deletions', () => {
    const review = deriveDeletionReview({
      ...diff,
      deletion_scope: { deleted_files: [], count: 0, complete: true },
    });
    expect(review).toEqual({ deletedFiles: [], confirmation: null, refusal: null });
  });
});

describe('deriveReviewActions after Request Changes', () => {
  it('withholds Accept from a withdrawn candidate', () => {
    const actions = deriveReviewActions({
      task: { status: 'done', workspace_status: 'changes_requested', task_subfolder: null },
      changeSet: { changed_count: 2, snapshot_exists: true, disposition: 'captured' },
      taskExecutionId: 7,
    });
    expect(actions.canAccept).toBe(false);
    expect(actions.canReject).toBe(true);
  });
});

describe('describeVerificationEvidence', () => {
  const describeBehavior = (behavior: object, insufficient = true) =>
    describeVerificationEvidence({
      workspace_review_policy: 'hold_nontrivial',
      held_for_review: true,
      reason: null,
      changed_count: 1,
      warning_flags: [],
      verification_insufficient: insufficient,
      task_behavior_verification: behavior,
    });
  const generated = { status: 'model_declared_regression_test_passed' };

  it('keeps candidate, baseline, unexecuted and promotion evidence apart', () => {
    const lines = describeBehavior({
      ...generated,
      checks_not_executed: ['flake8'],
      files_without_check: ['web/app.js'],
      generated_test_baseline: { status: 'fails_on_baseline', detecting_tests: ['tests/t.py::test_new'] },
    });
    expect(lines.map((line) => line.label)).toEqual([
      'Tests on the changed code',
      'New tests on the original code',
      'Project checks not run',
      'Changed without any check',
      'Automatic promotion',
    ]);
    expect(lines[1].result).toContain('does not show that the Task is complete');
    expect(lines[1].tests).toEqual(['tests/t.py::test_new']);
  });

  it('tells new, older and unestablished type errors apart', () => {
    const error = { path: 'web/a.ts', line: 3, code: 2322, message: 'Type mismatch' };
    const none = {
      version: '5.9.3', new_errors: [], new_count: 0, changed_errors: [], changed_count: 0,
      older_errors: [], older_count: 0, resolved_count: 0,
    };
    const line = (record: object) =>
      describeBehavior({ ...generated, type_check: { ...none, ...record } })[1];
    const wrong = line({ status: 'new_errors', new_errors: [error], new_count: 1 });
    expect(wrong.label).toBe('Type check (TypeScript 5.9.3)');
    expect(wrong.result).toContain('cannot be accepted');
    expect(wrong.tests).toEqual(['web/a.ts:3 TS2322: Type mismatch']);
    const older = line({ status: 'older_errors_only', older_errors: [error], older_count: 1, resolved_count: 2 }).result;
    expect(older).toContain("The project's own compiler reports no new errors. This does not show correct behavior");
    expect(older).toContain('1 error(s) are older than this change. 2 earlier error(s) are gone');
    const open = line({
      status: 'not_established', version: null,
      incomplete: { causes: ['time_limit'], message: 'the type check did not finish in time' },
    });
    expect(open.label).toBe('Type check');
    expect(open.result).toBe('Not complete: the type check did not finish in time');
  });

  it('distinguishes a baseline pass from an unestablished comparison', () => {
    const baseline = (value: object) =>
      describeBehavior({ ...generated, generated_test_baseline: value })[1].result;
    expect(baseline({ status: 'passes_on_baseline' })).toContain('Also passed');
    expect(baseline({ status: 'not_established', cause: 'collection_error' })).toBe(
      'Comparison not established (collection error)'
    );
  });

  it('names changed statements that no test runs', () => {
    const line = (untested: number, places: object[]) =>
      describeBehavior({
        ...generated,
        untested_changes: { changed_statements: 9, untested_statements: untested, places, place_count: places.length },
      })[1];
    const missed = line(2, [{ path: 'app.py', line: 7, last_line: 8, text: 'raise ValueError' }]);
    expect(missed.label).toBe('Changed code the tests run');
    expect(missed.result).toContain('2 of 9 changed Python statements are never run');
    expect(missed.tests).toEqual(['app.py:7 raise ValueError']);
    expect(line(0, []).result).toContain('does not show that the Task is complete');
    expect(line(0, []).tests).toBeUndefined();
    const unknown = describeBehavior({
      ...generated,
      untested_changes: { status: 'not_established', cause: 'tests_too_slow_to_repeat' },
    })[1];
    expect(unknown.result).toBe('Not known (tests too slow to repeat)');
  });

  it('names the tests that failed before the Task and were not judged', () => {
    const line = describeBehavior({
      ...generated,
      failures_before_task: { count: 16, tests: ['tests/t.py::test_run'] },
    })[1];
    expect(line.label).toBe('Tests that already failed before');
    expect(line.result).toContain('16 failed the same way on the original code');
    expect(line.tests).toEqual(['tests/t.py::test_run']);
  });

  it('separates new failures from older ones and names what is missing', () => {
    const lines = describeBehavior({
      ...generated,
      new_failures: ['tests/t.py::test_new'],
      failures_before_task: {
        count: 2,
        tests: ['tests/t.py::test_run'],
        missing: ['fixture data_regression'],
        may_be_affected: ['tests/t.py::test_run'],
      },
    });
    const line = (label: string) => lines.find((item) => item.label === label);
    expect(line('New failures')?.tests).toEqual(['tests/t.py::test_new']);
    const older = line('Tests that already failed before');
    expect(older?.result).toContain('may affect 1 of them');
    expect(older?.result).toContain('Not available here: fixture data_regression');
  });

  it('shows what the original version of changed tests says, and the request', () => {
    const line = (status: string) =>
      describeBehavior({
        ...generated,
        original_test_versions: { status, files: ['tests/t.py'], tests: ['tests/t.py::test_a'] },
      }).find((item) => item.label === 'Their original version on the changed code');
    expect(line('conflict')?.result).toContain('Only you can decide');
    expect(line('conflict')?.tests).toEqual(['tests/t.py::test_a']);
    expect(line('pass')?.result).toContain('does not show that the Task is complete');
    expect(line('not_established')?.result).toContain('Not known');
    const asked = describeBehavior({ ...generated, reviewer_request: 'Keep the old name' });
    expect(asked.find((item) => item.label === 'You asked for')?.result).toBe('Keep the old name (Not checked automatically)');
  });

  it('names changed test setup that original tests depend on', () => {
    const line = (status: string) =>
      describeBehavior({
        ...generated,
        changed_test_support: { status, paths: ['tests/conftest.py'], tests: ['tests/t.py::test_old'] },
      }).find((item) => item.label === 'Changed test setup');
    expect(line('hidden')?.result).toContain('only because of tests/conftest.py');
    expect(line('hidden')?.tests).toEqual(['tests/t.py::test_old']);
    expect(line('not_established')?.result).toContain('could not be established');
  });

  it('names original tests that were changed, and an attempt that ended early', () => {
    const lines = describeBehavior({
      status: 'attempt_incomplete',
      limitation: 'The attempt ended early (iterative_request_limit).',
      changed_original_tests: ['tests/t.py::test_old'],
    });
    const line = (label: string) => lines.find((item) => item.label === label);
    expect(line('Original tests that were changed')?.tests).toEqual(['tests/t.py::test_old']);
    expect(line('Attempt not finished')?.result).toContain('iterative_request_limit');
  });

  it('names tests that failed once and passed when repeated', () => {
    const line = describeBehavior({ ...generated, unsteady_tests: ['tests/t.py::test_speed'] })[1];
    expect(line.label).toBe('Tests with changing results');
    expect(line.tests).toEqual(['tests/t.py::test_speed']);
  });

  it('does not offer to publish a change whose own tests fail', () => {
    const actions = deriveReviewActions({
      task: { status: 'done', workspace_status: 'ready', task_subfolder: null },
      changeSet: { changed_count: 1, snapshot_exists: true, disposition: 'captured' },
      taskExecutionId: 7,
      acceptanceRefusal: '1 test(s) fail',
    });
    expect(actions).toEqual({ canAccept: false, canRequestChanges: true, canReject: true });
  });

  it('leaves the decision about Accept to the server', () => {
    const allowed = (acceptanceRefusal?: string | null) =>
      deriveReviewActions({
        task: { status: 'done', workspace_status: 'ready', task_subfolder: null },
        changeSet: { changed_count: 1, snapshot_exists: true, disposition: 'captured' },
        taskExecutionId: 7,
        acceptanceRefusal,
      }).canAccept;
    expect(allowed('1 test(s) fail')).toBe(false);
    expect(allowed(null)).toBe(true);
    expect(allowed()).toBe(true);
  });

  it('says what a record leaves out and claims no cause for a run without a result', () => {
    const lines = describeBehavior({
      ...generated,
      new_failures: ['tests/t.py::test_a'],
      not_named: { new_failures: 6 },
      incomplete_run: { how: 'time_limit', running: 'tests/t.py::test_slow', original_passes: true },
    });
    const line = (label: string) => lines.find((item) => item.label === label)?.result;
    expect(line('New failures')).toContain('6 more are not listed');
    expect(line('Test run without a complete result')).toContain('while tests/t.py::test_slow ran');
    expect(line('Test run without a complete result')).toContain('not known');
  });

  it('says what is known now of the failures of an earlier change', () => {
    const lines = describeBehavior({
      ...generated,
      tests_without_module: { tests: ['tests/t.py::test_m'], missing: ['httpx'] },
      earlier_failures: {
        attempts: [{ task_execution_id: 12, candidate_identity: 'sha256:a', tests: ['a', 'b', 'c'] }],
        pass_now: ['a'],
        still_fail: ['b'],
        not_known: ['c'],
      },
    });
    const line = lines.find((item) => item.label === 'Failures of the earlier change');
    expect(line?.result).toContain('1 pass now; 1 still fail; 1 gave no result');
    expect(line?.result).toContain('execution 12');
    expect(line?.tests).toEqual(['b', 'c']);
    expect(lines.find((item) => item.label === 'Tests that cannot run here')?.result).toContain('httpx');
  });

  it('names new tests that still fail and claims no pass', () => {
    const lines = describeBehavior({
      status: 'generated_tests_failing',
      own_failing_tests: ['tests/t.py::test_new'],
    });
    expect(lines[0].result).toContain('fail');
    const line = lines.find((item) => item.label === 'New tests that still fail');
    expect(line?.tests).toEqual(['tests/t.py::test_new']);
  });

  it('claims nothing when nothing was recorded', () => {
    expect(describeVerificationEvidence(null)).toEqual([]);
    expect(describeBehavior({ status: 'task_specific_evidence_unavailable' }, false)).toEqual([]);
  });
});
