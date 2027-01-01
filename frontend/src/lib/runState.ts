import type {
  ChangeSetDiffResponse,
  ChangeSetReviewDecision,
  CodingWorkflow,
  DeletionConfirmation,
  Session,
  Task,
  TaskExecutionChangeSet,
  TypeCheckError,
} from '@/types/api';

/** What Request Changes does, for every place that offers it. */
export const REQUEST_CHANGES_EFFECT =
  'The new run continues from the changes you reviewed and follows your note. If they no longer fit the present project files, the Plan workflow plans again from those files and the iterative workflow stops and says so. Nothing is published until you accept it.';

/** The reviewer's own words in a promotion note, without the lines the product adds. */
export function reviewerNote(note?: string | null): string {
  return (note || '')
    .split('\n')
    .filter((line) => !/^(Runtime execution captured a change-set artifact|Changes recorded; awaiting operator review)/.test(line))
    .join('\n')
    .trim();
}

export type ProductRunState =
  | 'waiting'
  | 'running'
  | 'paused'
  | 'waiting_for_user'
  | 'stopped'
  | 'cancelled'
  | 'completed'
  | 'failed'
  | 'needs_review'
  | 'accepted'
  | 'rejected'
  | 'rollback_available';

export interface RunStateInput {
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

const waitingStatuses = new Set(['pending', 'queued']);
const runningStatuses = new Set([
  'running',
  'active',
  'awaiting_input',
  'paused',
]);
const failedStatuses = new Set([
  'failed',
  'error',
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

  if (runningStatuses.has(taskStatus)) {
    return 'running';
  }

  if (waitingStatuses.has(taskStatus)) {
    return 'waiting';
  }

  if (input.rollbackAvailable) {
    return 'rollback_available';
  }

  if (taskStatus === 'cancelled') {
    return 'cancelled';
  }

  if (failedStatuses.has(taskStatus)) {
    return 'failed';
  }

  // DONE is lifecycle completion, not acceptance: only 'promoted' or an
  // accepted disposition (handled above) is shown as Accepted.
  if (completedStatuses.has(taskStatus)) {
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

/** The backend's rule for "awaiting review". Sent-back or unfinished work is not. */
export const taskNeedsReview = (task: Pick<Task, 'workspace_status'>): boolean =>
  task.workspace_status === 'ready';

export interface ReviewActionInput {
  task: Pick<Task, 'status' | 'workspace_status' | 'task_subfolder'>;
  changeSet?: Partial<
    Pick<TaskExecutionChangeSet, 'changed_count' | 'snapshot_exists' | 'disposition'>
  > | null;
  taskExecutionId?: number | null;
  /** Why the server would refuse Accept for what was recorded; it alone decides. */
  acceptanceRefusal?: string | null;
  /** An unresolved publication blocks every review decision (backend 409). */
  publicationUnresolved?: boolean;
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
 * candidate keeps its existing workspace actions. An attempt that failed or was
 * stopped can be corrected from the changes it kept, never accepted. The backend stays
 * authoritative and repeats every check.
 */
export function deriveReviewActions(input: ReviewActionInput): ReviewActions {
  const { task, changeSet, taskExecutionId, acceptanceRefusal } = input;
  if (input.publicationUnresolved) {
    return { canAccept: false, canRequestChanges: false, canReject: false };
  }
  const done = normalize(task.status) === 'done';
  // Pending: the attempt was killed with its Worker and its changes were recovered.
  const ended = ['failed', 'cancelled', 'pending'].includes(normalize(task.status));
  const published = normalize(task.workspace_status) === 'promoted';
  const hasChanges = Number(changeSet?.changed_count || 0) > 0;
  const disposition = normalize(changeSet?.disposition);
  const candidateOpen =
    hasChanges &&
    taskExecutionId != null &&
    (disposition === '' || disposition === 'captured');
  const legacyWorkspace = !hasChanges && Boolean(task.task_subfolder);

  // Request Changes withdraws the candidate from acceptance (backend 409).
  const withdrawn = normalize(task.workspace_status) === 'changes_requested';

  return {
    canAccept:
      done &&
      !published &&
      !withdrawn &&
      ((candidateOpen && !acceptanceRefusal) || legacyWorkspace),
    canRequestChanges:
      !published &&
      ((candidateOpen && changeSet?.snapshot_exists === true && (done || ended)) ||
        (done && legacyWorkspace)),
    canReject: candidateOpen && !published && normalize(task.status) !== 'running',
  };
}

export interface DeletionReview {
  /** The complete deletion list, from the server's validated candidate. */
  deletedFiles: string[];
  /** What Accept sends; null when there is nothing to confirm or it cannot be. */
  confirmation: DeletionConfirmation | null;
  /** Why the deletions cannot be confirmed, if they cannot. */
  refusal: string | null;
}

/**
 * The deletion consent a reviewed candidate's diff allows.
 *
 * Presentation only: the backend derives the authoritative scope, checks the
 * operator's authority and recomputes the candidate identity before any write.
 * A truncated content preview never limits the deletion list, and an
 * incomplete or unverified scope cannot be confirmed.
 */
export function deriveDeletionReview(diff: ChangeSetDiffResponse | null): DeletionReview {
  const scope = diff?.deletion_scope;
  if (!diff || !scope) {
    return {
      deletedFiles: [],
      confirmation: null,
      refusal: 'The deletion list for this candidate could not be loaded.',
    };
  }
  const deletedFiles = [...scope.deleted_files];
  if (deletedFiles.length === 0) {
    return { deletedFiles, confirmation: null, refusal: null };
  }
  const identity = diff.identity?.candidate_delta_identity;
  if (!scope.complete || !diff.identity?.verified || !identity) {
    return {
      deletedFiles,
      confirmation: null,
      refusal:
        'The complete deletion list for this candidate cannot be established, so its deletions cannot be confirmed.',
    };
  }
  return {
    deletedFiles,
    confirmation: { candidate_delta_identity: identity, deleted_files: deletedFiles },
    refusal: null,
  };
}

export function deriveRunStateFromSession(
  session: Pick<Session, 'status' | 'orchestration_state'>
): ProductRunState {
  const status = normalize(session.status);
  switch (status) {
    case 'running':
      return 'running';
    case 'awaiting_input':
      return 'waiting_for_user';
    case 'pending':
      return 'waiting';
    case 'completed':
      return 'completed';
    case 'paused':
    case 'stopped':
      // A failure can leave a Session paused or stopped as well.
      return session.orchestration_state?.attempt_status === 'failed' ? 'failed' : status;
    default:
      return 'failed';
  }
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
    case 'waiting_for_user':
      return {
        label: 'Waiting for You',
        description: 'The run needs your answer to continue.',
        badgeClass: 'border-amber-500/30 bg-amber-500/10 text-amber-300',
      };
    case 'paused':
      return {
        label: 'Paused',
        description: 'The run is paused.',
        badgeClass: 'border-amber-500/30 bg-amber-500/10 text-amber-300',
      };
    case 'stopped':
      return {
        label: 'Stopped',
        description: 'The run was stopped before it finished.',
        badgeClass: 'border-slate-500/30 bg-slate-500/10 text-slate-300',
      };
    case 'cancelled':
      return {
        label: 'Cancelled',
        description: 'Stopped or withdrawn by a user. Not delivered, and not a failed run.',
        badgeClass: 'border-slate-500/30 bg-slate-500/10 text-slate-300',
      };
    case 'waiting':
      return {
        label: 'Not Running',
        description: 'Not started yet, or waiting in the queue.',
        badgeClass: 'border-slate-500/30 bg-slate-500/10 text-slate-300',
      };
    case 'running':
    default:
      return {
        label: 'Active',
        description: 'The run is in progress.',
        badgeClass: 'border-sky-500/30 bg-sky-500/10 text-sky-300',
      };
  }
}

export interface VerificationEvidenceLine {
  label: string;
  result: string;
  tests?: string[];
  report?: string;
}

const CANDIDATE_TEST_RESULT: Record<string, string> = {
  existing_tests_only: 'Existing tests passed',
  baseline_failure_resolved: 'Passed, including a test that failed before the change',
  model_declared_regression_test_passed: 'Passed, including tests written by the model',
  model_declared_behavioral_check_passed: 'Passed a check written by the model',
  explicit_acceptance_passed: 'Passed the acceptance checks of the Task',
  verification_failed: 'Failed',
  generated_tests_failing: 'Some tests written by the model fail; the original tests in the same run pass as before',
  environment_blocked: 'Could not complete',
};

export const CODING_WORKFLOWS: { value: CodingWorkflow; label: string }[] = [
  { value: 'plan', label: 'Plan (default)' },
  { value: 'iterative', label: 'Iterative' },
];

export const CODING_WORKFLOW_HELP =
  'Plan: the model writes a plan first and carries out its steps. ' +
  'Iterative: the model reads, edits and tests in turns, without a plan; every result waits for your review.';

const NOT_CORRECTNESS = 'This does not show that the Task is complete';

/** The recorded verification facts, one line each. Presentation only. */
export function describeVerificationEvidence(
  decision: ChangeSetReviewDecision | null | undefined
): VerificationEvidenceLine[] {
  const behavior = decision?.task_behavior_verification;
  const lines: VerificationEvidenceLine[] = [];
  const candidate = CANDIDATE_TEST_RESULT[behavior?.status || ''];
  if (candidate) lines.push({ label: 'Tests on the changed code', result: candidate });

  const baseline = behavior?.generated_test_baseline;
  if (baseline) {
    const label = 'New tests on the original code';
    if (baseline.status === 'fails_on_baseline') {
      lines.push({
        label,
        result: `The tests listed here failed, so they detect a difference. ${NOT_CORRECTNESS}`,
        tests: baseline.detecting_tests,
      });
    } else if (baseline.status === 'passes_on_baseline') {
      lines.push({
        label,
        result: 'Also passed, so they do not show that the behavior changed',
        tests: baseline.generated_tests,
      });
    } else {
      lines.push({
        label,
        result: `Comparison not established${baseline.cause ? ` (${baseline.cause.replace(/_/g, ' ')})` : ''}`,
        tests: baseline.generated_tests,
      });
    }
  }

  const untested = behavior?.untested_changes;
  if (untested?.status === 'not_established') {
    lines.push({
      label: 'Changed code the tests run',
      result: `Not known (${untested.cause.replace(/_/g, ' ')})`,
    });
  } else if (untested) {
    const { changed_statements: changed, untested_statements: missed } = untested;
    lines.push({
      label: 'Changed code the tests run',
      result:
        missed > 0
          ? `${missed} of ${changed} changed Python statements are never run by these tests. Check them, or use Request Changes to have them tested`
          : `Every changed Python statement was run at least once. ${NOT_CORRECTNESS}`,
      ...(missed > 0
        ? { tests: untested.places.map((place) => `${place.path}:${place.line} ${place.text}`) }
        : {}),
    });
  }

  // A record names the first tests of each kind and counts the rest.
  const left = (kind: string) => {
    const count = behavior?.not_named?.[kind] || 0;
    return count > 0 ? `. ${count} more are not listed` : '';
  };

  const newFailures = behavior?.new_failures || [];
  if (newFailures.length > 0) {
    lines.push({
      label: 'New failures',
      result:
        'These pass on the original code and fail on the changed code, so it cannot be accepted. Use Request Changes to have the change corrected, or the test if the Task asks for the new behavior' +
        left('new_failures'),
      tests: newFailures,
    });
  }

  const noLongerRun = behavior?.tests_no_longer_run || [];
  if (noLongerRun.length > 0) {
    lines.push({
      label: 'Tests that no longer run',
      result: 'These pass on the original code and give no result on the changed code. Check that the Task asks for this' + left('tests_no_longer_run'),
      tests: noLongerRun,
    });
  }

  const incomplete = behavior?.incomplete_run;
  if (incomplete) {
    const ended =
      incomplete.how === 'time_limit'
        ? `Reached its time limit${incomplete.running ? ` while ${incomplete.running} ran` : ''}`
        : incomplete.how === 'passed_when_repeated'
          ? 'Failed, then passed when it was repeated'
          : 'Ended without a complete result';
    lines.push({
      label: 'Test run without a complete result',
      result: `${ended}. The original code ${
        incomplete.original_passes ? 'passes' : 'gives a result for'
      } the same tests. Whether the change is the cause is not known`,
    });
  }

  const withoutModule = behavior?.tests_without_module;
  if (withoutModule) {
    lines.push({
      label: 'Tests that cannot run here',
      result: `The change needs ${withoutModule.missing.join(', ')}, which is not available here. Whether it works is not known`,
      tests: withoutModule.tests,
    });
  }

  const earlier = behavior?.earlier_failures;
  if (earlier) {
    const attempts = earlier.attempts.map((item) => item.task_execution_id).join(', ');
    lines.push({
      label: 'Failures of the earlier change',
      result:
        [
          earlier.pass_now.length > 0 ? `${earlier.pass_now.length} pass now` : '',
          earlier.still_fail.length > 0 ? `${earlier.still_fail.length} still fail` : '',
          earlier.not_known.length > 0
            ? `${earlier.not_known.length} gave no result on this change, so their state is not known`
            : '',
          earlier.unnamed && !earlier.unnamed.run_again
            ? `the tests in ${earlier.unnamed.files.join(', ')} have no complete result on this change`
            : '',
        ]
          .filter(Boolean)
          .join('; ') + ` (found in execution ${attempts})`,
      tests: [...earlier.still_fail, ...earlier.not_known],
    });
  }

  const olderFailures = behavior?.failures_before_task;
  if (olderFailures) {
    const affected = olderFailures.may_be_affected?.length;
    const missing = olderFailures.missing?.length;
    lines.push({
      label: 'Tests that already failed before',
      result:
        `${olderFailures.count} failed the same way on the original code and were not judged` +
        (affected ? `. The change may affect ${affected} of them` : '') +
        (missing ? `. Not available here: ${olderFailures.missing?.join(', ')}` : ''),
      tests: olderFailures.tests,
    });
  }

  const unsteady = behavior?.unsteady_tests || [];
  if (unsteady.length > 0) {
    lines.push({
      label: 'Tests with changing results',
      result: 'Failed, then passed when repeated. The test files are unchanged, but the changed code may be the cause',
      tests: unsteady,
    });
  }

  const ownFailing = behavior?.own_failing_tests || [];
  if (ownFailing.length > 0) {
    lines.push({
      label: 'New tests that still fail',
      result: 'Repair ended without correcting these. Either the test or the change is wrong, so it cannot be accepted. Use Request Changes to have it corrected' + left('own_failing_tests'),
      tests: ownFailing,
      ...(behavior?.own_failure_report ? { report: behavior.own_failure_report } : {}),
    });
  }

  const support = behavior?.changed_test_support;
  if (support) {
    lines.push({
      label: 'Changed test setup',
      result:
        support.status === 'hidden'
          ? `These original tests pass or are skipped only because of ${support.paths.join(', ')}`
          : `Whether ${support.paths.join(', ')} hides failures of the original tests could not be established`,
      tests: support.tests,
    });
  }

  const rewritten = behavior?.changed_original_tests || [];
  if (rewritten.length > 0) {
    lines.push({
      label: 'Original tests that were changed',
      result: 'They no longer show the original behavior. Check that the Task asks for each change',
      tests: rewritten,
    });
  }

  const originals = behavior?.original_test_versions;
  if (originals) {
    lines.push({
      label: 'Their original version on the changed code',
      result: {
        pass: `Still passes. ${NOT_CORRECTNESS}`,
        conflict:
          'Fails. Either the Task asks for the new behavior, or the change is wrong. Only you can decide this',
        not_established: 'Not known. The original tests could not be run on the changed code',
      }[originals.status],
      tests: originals.status === 'conflict' ? originals.tests : originals.files,
    });
  }

  if (behavior?.reviewer_request) {
    lines.push({
      label: 'You asked for',
      result: `${behavior.reviewer_request} (Not checked automatically)`,
    });
  }

  if (behavior?.status === 'attempt_incomplete' && behavior.limitation) {
    lines.push({ label: 'Attempt not finished', result: behavior.limitation });
  }

  const notExecuted = behavior?.checks_not_executed || [];
  if (notExecuted.length > 0) {
    lines.push({
      label: 'Project checks not run',
      result: notExecuted.map((check) => check.replace(/_/g, ' ')).join(', '),
    });
  }
  const types = behavior?.type_check;
  if (types) {
    const named = (errors: TypeCheckError[]) =>
      errors.map((error) => `${error.path}:${error.line} TS${error.code}: ${error.message}`);
    const older = types.older_count + types.changed_count;
    lines.push({
      label: types.version ? `Type check (TypeScript ${types.version})` : 'Type check',
      result: [
        types.new_count > 0
          ? `${types.new_count} new error(s), so it cannot be accepted. Use Request Changes to have them corrected`
          : '',
        types.incomplete ? `Not complete: ${types.incomplete.message}` : '',
        types.new_count === 0 && !types.incomplete ? "The project's own compiler reports no new errors. This does not show correct behavior" : '',
        older > 0 ? `${older} error(s) are older than this change` : '',
        types.resolved_count > 0 ? `${types.resolved_count} earlier error(s) are gone` : '',
        types.changed_configuration ? `The change edits ${types.changed_configuration.join(', ')}, which decides what is checked` : '',
        types.earlier_not_known ? `${types.earlier_not_known.length} error(s) of an earlier attempt could not be checked again` : '',
      ]
        .filter(Boolean)
        .join('. '),
      tests: named([...types.new_errors, ...(types.earlier_not_known || []), ...types.changed_errors, ...types.older_errors]),
    });
  }
  const unchecked = behavior?.files_without_check || [];
  if (unchecked.length > 0) {
    lines.push({
      label: 'Changed without any check',
      result: 'No check can run for these files. Test them yourself',
      tests: unchecked,
    });
  }
  const retired = behavior?.retired_tests || [];
  if (retired.length > 0) {
    lines.push({
      label: 'New tests removed by repair',
      result: 'These kept failing and were removed. Check that the change is right without them',
      tests: retired,
    });
  }
  if (decision?.verification_insufficient) {
    lines.push({
      label: 'Automatic promotion',
      result: 'Not allowed, because verification is insufficient',
    });
  }
  return lines;
}
