import { describe, expect, it } from 'vitest';

import {
  deriveReviewActions,
  deriveRunState,
  deriveRunStateFromSession,
  deriveRunStateFromTask,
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

  it('maps active sessions to running', () => {
    expect(deriveRunStateFromSession({ status: 'awaiting_input' })).toBe('running');
  });

  it('maps pending sessions to the active state', () => {
    expect(deriveRunStateFromSession({ status: 'pending' })).toBe('running');
    expect(getRunStateDisplay('running').label).toBe('Active');
  });

  it('does not map stopped sessions to running', () => {
    expect(deriveRunStateFromSession({ status: 'stopped' })).toBe('failed');
    expect(deriveRunState({ sessionStatus: 'stop' })).toBe('failed');
  });

  it('does not map completed sessions to running', () => {
    expect(deriveRunStateFromSession({ status: 'completed' })).toBe('completed');
    expect(deriveRunState({ sessionStatus: 'done' })).toBe('completed');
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

  it('withholds Accept while the evaluator is pending and Request Changes without a snapshot', () => {
    expect(
      deriveReviewActions({
        task: canonicalTask,
        changeSet: { ...captured, snapshot_exists: false },
        taskExecutionId: 7,
        reviewDecision: { evaluator_pending: true },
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
