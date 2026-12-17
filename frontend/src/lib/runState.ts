import type {
  ChangeSetReviewDecision,
  Session,
  Task,
  TaskExecutionChangeSet,
} from '@/types/api';

export type ProductRunState =
  | 'running'
  | 'completed'
  | 'failed'
  | 'needs_review'
  | 'accepted'
  | 'rejected'
  | 'rollback_available';

export interface RunStateInput {
  sessionStatus?: string | null;
  taskStatus?: string | null;
  workspaceStatus?: string | null;
  reviewDecision?: Pick<ChangeSetReviewDecision, 'held_for_review'> | null;
  changeDisposition?: string | null;
  rollbackAvailable?: boolean;
}

export interface ProductRunStateDisplay {
  label: string;
  description: string;
  badgeClass: string;
}

const runningStatuses = new Set([
  'pending',
  'queued',
  'running',
  'active',
  'awaiting_input',
  'paused',
]);
const failedStatuses = new Set([
  'failed',
  'error',
  'cancelled',
  'canceled',
  'stop',
  'stopped',
]);
const completedStatuses = new Set(['done', 'completed', 'complete', 'success']);
const acceptedDispositions = new Set(['accepted', 'promoted']);
const rejectedDispositions = new Set(['rejected', 'changes_requested']);

const normalize = (value?: string | null) => (value || '').trim().toLowerCase();

export function deriveRunState(input: RunStateInput): ProductRunState {
  const workspaceStatus = normalize(input.workspaceStatus);
  const changeDisposition = normalize(input.changeDisposition);
  const taskStatus = normalize(input.taskStatus);
  const sessionStatus = normalize(input.sessionStatus);

  if (workspaceStatus === 'promoted' || acceptedDispositions.has(changeDisposition)) {
    return 'accepted';
  }

  if (workspaceStatus === 'changes_requested' || rejectedDispositions.has(changeDisposition)) {
    return 'rejected';
  }

  // 'ready' is the backend's retained-for-review state (completion and the
  // Review Queue use it); it does not depend on task_subfolder or on the
  // caller having fetched the Change Set.
  if (
    input.reviewDecision?.held_for_review ||
    workspaceStatus === 'ready'
  ) {
    return 'needs_review';
  }

  if (runningStatuses.has(taskStatus) || runningStatuses.has(sessionStatus)) {
    return 'running';
  }

  if (input.rollbackAvailable) {
    return 'rollback_available';
  }

  if (failedStatuses.has(taskStatus) || failedStatuses.has(sessionStatus)) {
    return 'failed';
  }

  // DONE is lifecycle completion, not acceptance: only 'promoted' or an
  // accepted disposition (handled above) is shown as Accepted.
  if (completedStatuses.has(taskStatus) || completedStatuses.has(sessionStatus)) {
    return 'completed';
  }

  return 'failed';
}

export function deriveRunStateFromTask(
  task: Pick<Task, 'status' | 'workspace_status' | 'task_subfolder'>,
  reviewDecision?: Pick<ChangeSetReviewDecision, 'held_for_review'> | null
): ProductRunState {
  return deriveRunState({
    taskStatus: task.status,
    workspaceStatus: task.workspace_status,
    reviewDecision,
    rollbackAvailable: Boolean(task.task_subfolder && task.status === 'failed'),
  });
}

export interface ReviewActionInput {
  task: Pick<Task, 'status' | 'workspace_status' | 'task_subfolder'>;
  changeSet?: Partial<
    Pick<TaskExecutionChangeSet, 'changed_count' | 'snapshot_exists' | 'disposition'>
  > | null;
  taskExecutionId?: number | null;
  reviewDecision?: Partial<
    Pick<ChangeSetReviewDecision, 'held_for_review' | 'evaluator_pending'>
  > | null;
}

export interface ReviewActions {
  canAccept: boolean;
  canRequestChanges: boolean;
  canReject: boolean;
}

/**
 * Review actions the backend contract permits for a Task's latest Change Set.
 *
 * Mirrors POST /tasks/{id}/accept, /request-changes and /change-set/reject.
 * A recorded candidate (changed_count > 0) is the review boundary whether or
 * not the Task has a task_subfolder; a legacy subfolder without a recorded
 * candidate keeps its existing workspace actions. The backend stays
 * authoritative and repeats every check.
 */
export function deriveReviewActions(input: ReviewActionInput): ReviewActions {
  const { task, changeSet, taskExecutionId, reviewDecision } = input;
  const done = normalize(task.status) === 'done';
  const published = normalize(task.workspace_status) === 'promoted';
  const hasChanges = Number(changeSet?.changed_count || 0) > 0;
  const disposition = normalize(changeSet?.disposition);
  const candidateOpen =
    hasChanges &&
    taskExecutionId != null &&
    (disposition === '' || disposition === 'captured');
  const legacyWorkspace = !hasChanges && Boolean(task.task_subfolder);

  return {
    canAccept:
      done &&
      !published &&
      ((candidateOpen && !reviewDecision?.evaluator_pending) || legacyWorkspace),
    canRequestChanges:
      done &&
      !published &&
      ((candidateOpen && changeSet?.snapshot_exists === true) || legacyWorkspace),
    canReject: candidateOpen && !published && normalize(task.status) !== 'running',
  };
}

export function deriveRunStateFromSession(
  session: Pick<Session, 'status'>
): ProductRunState {
  return deriveRunState({ sessionStatus: session.status });
}

export function getRunStateDisplay(state: ProductRunState): ProductRunStateDisplay {
  switch (state) {
    case 'accepted':
      return {
        label: 'Accepted',
        description: 'Changes are published into the project workspace.',
        badgeClass: 'border-emerald-500/30 bg-emerald-500/10 text-emerald-300',
      };
    case 'completed':
      return {
        label: 'Completed',
        description: 'Execution finished. This alone does not mean changes were accepted or published.',
        badgeClass: 'border-emerald-500/30 bg-emerald-500/10 text-emerald-300',
      };
    case 'rejected':
      return {
        label: 'Changes Requested',
        description: 'Changes were sent back for revision.',
        badgeClass: 'border-amber-500/30 bg-amber-500/10 text-amber-300',
      };
    case 'needs_review':
      return {
        label: 'Needs Review',
        description: 'Review the generated changes before accepting them.',
        badgeClass: 'border-primary-500/30 bg-primary-400/10 text-primary-300',
      };
    case 'rollback_available':
      return {
        label: 'Rollback Available',
        description: 'The run failed and a restore point is available.',
        badgeClass: 'border-purple-500/30 bg-purple-500/10 text-purple-200',
      };
    case 'failed':
      return {
        label: 'Failed',
        description: 'The run stopped without accepted changes.',
        badgeClass: 'border-red-500/30 bg-red-500/10 text-red-300',
      };
    case 'running':
    default:
      return {
        label: 'Active',
        description: 'Work is not in a terminal state.',
        badgeClass: 'border-sky-500/30 bg-sky-500/10 text-sky-300',
      };
  }
}
