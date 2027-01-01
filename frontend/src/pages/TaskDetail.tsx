import { apiDate } from '@/lib/apiDate';
import { apiErrorMessage } from '@/lib/apiError';
import { useCallback, useEffect, useMemo, useState } from 'react';
import { Link, useParams, useNavigate } from 'react-router-dom';
import { projectsAPI, tasksAPI } from '@/api/client';
import type { CodingWorkflow, Project, Task } from '@/types/api';
import { describeAttemptUsage } from '@/lib/attemptFacts';
import {
  CODING_WORKFLOW_HELP,
  CODING_WORKFLOWS,
  deriveDeletionReview,
  deriveReviewActions,
  deriveRunStateFromTask,
  REQUEST_CHANGES_EFFECT,
  reviewerNote,
  getRunStateDisplay,
  describeVerificationEvidence,
} from '@/lib/runState';
import { 
  ArrowLeft, 
  ChevronDown,
  Edit3, 
  Save, 
  X, 
  Calendar,
  AlertCircle,
  FileJson,
  FileWarning,
  RotateCcw
} from 'lucide-react';
import { LoadingSpinner, Button, TextArea, Alert, LoadFailed } from '@/components/ui';
import { FailingTests } from '@/components/FailingTests';
import type {
  ChangeSetDiffResponse,
  DeletionConfirmation,
  TaskExecutionChangeSetResponse,
} from '@/types/api';
import { ChangeSetDiffView } from '@/components/ChangeSetDiffView';

const TASK_REFRESH_MS = 5000;

function TaskDetail() {
  const { projectId, taskId } = useParams<{ projectId: string; taskId: string }>();
  const navigate = useNavigate();
  const [task, setTask] = useState<Task | null>(null);
  const [project, setProject] = useState<Project | null>(null);
  const [loading, setLoading] = useState(true);
  const [loadFailed, setLoadFailed] = useState(false);
  const [editing, setEditing] = useState(false);
  const [saveError, setSaveError] = useState<string | null>(null);
  const [allowCurrentStepEdit, setAllowCurrentStepEdit] = useState(false);
  const [runInNewSession, setRunInNewSession] = useState(false);
  const [rerunningTask, setRerunningTask] = useState(false);
  const [withdrawing, setWithdrawing] = useState(false);
  const [requestChangesOpen, setRequestChangesOpen] = useState(false);
  const [requestChangesNote, setRequestChangesNote] = useState('');
  const [requestChangesRerun, setRequestChangesRerun] = useState(false);
  const [requestChangesSubmitting, setRequestChangesSubmitting] = useState(false);
  const [changeSet, setChangeSet] = useState<TaskExecutionChangeSetResponse | null>(null);
  const [changeSetRejecting, setChangeSetRejecting] = useState(false);
  const [contentDiff, setContentDiff] = useState<ChangeSetDiffResponse | null>(null);
  const [contentDiffLoading, setContentDiffLoading] = useState(false);
  const [contentDiffError, setContentDiffError] = useState<string | null>(null);
  const [editForm, setEditForm] = useState({
    title: '',
    description: '',
    coding_workflow: 'plan' as CodingWorkflow,
    steps: '',
    current_step: 0
  });

  const fetchTask = useCallback(async () => {
    try {
      setChangeSet(null);
      setContentDiff(null);
      setContentDiffError(null);
      const response = await tasksAPI.getById(Number(taskId));
      setTask(response.data);
      setLoadFailed(false);
      try {
        const changeSetResponse = await tasksAPI.getChangeSet(Number(taskId));
        setChangeSet(changeSetResponse.data);
      } catch {
        setChangeSet(null);
      }
      if (response.data?.project_id) {
        try {
          const projectResponse = await projectsAPI.getById(response.data.project_id);
          setProject(projectResponse.data);
        } catch (error) {
          console.error('Failed to fetch task project:', error);
          setProject(null);
        }
      }
      const steps = response.data?.steps ? JSON.stringify(JSON.parse(response.data.steps), null, 2) : '';
      setEditForm({
        title: response.data?.title || '',
        description: response.data?.description || '',
        coding_workflow: response.data?.coding_workflow || 'plan',
        steps: steps,
        current_step: response.data?.current_step || 0
      });
      setAllowCurrentStepEdit(false);
    } catch (error) {
      console.error('Failed to fetch task:', error);
      setSaveError('Failed to load task details');
      setLoadFailed((error as { response?: { status?: number } })?.response?.status !== 404);
    } finally {
      setLoading(false);
    }
  }, [taskId]);

  useEffect(() => {
    fetchTask();
  }, [fetchTask]);

  // Follow a Task that waits or runs. The end of the attempt loads everything.
  const taskStatus = task?.status ?? '';
  const taskIsOpen = taskStatus === 'running' || taskStatus === 'pending';
  useEffect(() => {
    if (!taskIsOpen || editing) return;
    let stopped = false;
    let busy = false;
    const timer = window.setInterval(async () => {
      if (busy || document.hidden) return;
      busy = true;
      try {
        const { data } = await tasksAPI.getById(Number(taskId));
        if (stopped) return;
        if (data.status === taskStatus) setTask(data);
        else await fetchTask();
      } catch {
        // The next round asks again; what is shown stays.
      } finally {
        busy = false;
      }
    }, TASK_REFRESH_MS);
    return () => {
      stopped = true;
      window.clearInterval(timer);
    };
  }, [taskIsOpen, taskStatus, editing, taskId, fetchTask]);

  const startEditing = async () => {
    // The plan may have been written since the page was opened.
    await fetchTask();
    setEditing(true);
  };

  const handleSave = async () => {
    try {
      setSaveError(null);
      
      // Parse steps JSON
      let stepsJson = null;
      if (editForm.steps.trim()) {
        try {
          stepsJson = JSON.stringify(JSON.parse(editForm.steps));
        } catch {
          setSaveError('Invalid JSON format for steps. Please check your syntax.');
          return;
        }
      }
      
      await tasksAPI.update(Number(taskId), {
        title: editForm.title,
        description: editForm.description,
        ...(editForm.coding_workflow !== (task?.coding_workflow || 'plan')
          ? { coding_workflow: editForm.coding_workflow }
          : {}),
        steps: stepsJson,
        current_step: editForm.current_step
      });
      await fetchTask();
      setEditing(false);
    } catch (error) {
      console.error('Failed to update task:', error);
      setSaveError(apiErrorMessage(error, 'Failed to save changes'));
    }
  };

  const handleCancel = () => {
    setEditing(false);
    setAllowCurrentStepEdit(false);
    fetchTask();
  };

  const handleWithdraw = async (reason: 'no_longer_needed' | 'completed_elsewhere') => {
    if (!task) return;
    const note = window.prompt(
      (reason === 'completed_elsewhere'
        ? 'Withdraw this Task because it was done outside Orchestrator.'
        : 'Withdraw this Task because it is no longer needed.') +
        ' Its record stays, and no session starts it. Optional note:',
      ''
    );
    if (note === null) return;
    setWithdrawing(true);
    setSaveError(null);
    try {
      await tasksAPI.withdraw(task.id, reason, note.trim() || undefined);
      await fetchTask();
    } catch (error) {
      setSaveError(apiErrorMessage(error, 'Failed to withdraw the Task'));
    } finally {
      setWithdrawing(false);
    }
  };

  const handleAccept = async () => {
    if (!task) return;
    const candidate = changeSet?.change_set;
    const executionId = changeSet?.task_execution_id;
    let deletionConfirmation: DeletionConfirmation | undefined;
    if (
      executionId &&
      ((candidate?.deleted_files || []).length > 0 || Number(candidate?.deleted_count || 0) > 0)
    ) {
      // Deletions need explicit consent to this candidate's complete list.
      let deletion;
      try {
        deletion = deriveDeletionReview(
          (await tasksAPI.getChangeSetDiff(task.id, executionId)).data
        );
      } catch (error) {
        setSaveError(apiErrorMessage(error, 'Failed to load the deletion list'));
        return;
      }
      if (!deletion.confirmation) {
        setSaveError(deletion.refusal);
        return;
      }
      const confirmed = window.confirm(
        `Accepting removes these ${deletion.deletedFiles.length} file(s) from the published project:\n\n` +
          deletion.deletedFiles.join('\n') +
          '\n\nConfirm these deletions and continue?'
      );
      if (!confirmed) return;
      deletionConfirmation = deletion.confirmation;
    }
    const note = window.prompt(
      'Accepting publishes these changes into the project files. Optional acceptance note:',
      reviewerNote(task.promotion_note)
    );
    if (note === null) return;
    try {
      await tasksAPI.acceptWorkspace(task.id, {
        note: note || undefined,
        task_execution_id: executionId || undefined,
        ...(deletionConfirmation ? { deletion_confirmation: deletionConfirmation } : {}),
      });
      await fetchTask();
    } catch (error) {
      console.error('Failed to accept task workspace:', error);
      setSaveError(apiErrorMessage(error, 'Failed to accept task workspace'));
    }
  };

  const openRequestChanges = () => {
    if (!task) return;
    setRequestChangesNote(
      task.workspace_status === 'changes_requested' ? reviewerNote(task.promotion_note) : ''
    );
    setRequestChangesRerun(false);
    setRequestChangesOpen(true);
  };

  const submitRequestChanges = async () => {
    if (!task || !requestChangesNote.trim()) return;
    try {
      setRequestChangesSubmitting(true);
      const earlierId = changeSet?.earlier_candidate?.task_execution_id;
      await tasksAPI.requestWorkspaceChanges(
        task.id,
        requestChangesNote.trim(),
        ...(earlierId ? [earlierId] : [])
      );
      if (requestChangesRerun) {
        await tasksAPI.retry(task.id, {
          execution_scope: 'new_session',
          create_new_session: true,
          retry_intent: 'request_changes',
          ...(earlierId ? { source_task_execution_id: earlierId } : {}),
        });
      }
      await fetchTask();
      setRequestChangesOpen(false);
    } catch (error) {
      console.error('Failed to request workspace changes:', error);
      setSaveError('Failed to mark workspace as needing changes');
    } finally {
      setRequestChangesSubmitting(false);
    }
  };

  const handleRerun = async (isolated = false) => {
    if (!task || task.status === 'running' || rerunningTask) return;
    try {
      setRerunningTask(true);
      setSaveError(null);
      const sentBack = task.workspace_status === 'changes_requested';
      const earlierId = changeSet?.earlier_candidate?.task_execution_id;
      await tasksAPI.retry(
        task.id,
        {
          ...(isolated ? { execution_scope: 'new_session' as const, create_new_session: true } : {}),
          retry_intent: sentBack ? 'request_changes' : 'ordinary',
          ...(sentBack && earlierId ? { source_task_execution_id: earlierId } : {}),
        }
      );
      await fetchTask();
    } catch (error) {
      console.error('Failed to rerun task:', error);
      setSaveError(apiErrorMessage(error, 'Failed to queue the task for another run'));
    } finally {
      setRerunningTask(false);
    }
  };

  const extractArchivePath = (targetTask: Task) => {
    const match = (targetTask.promotion_note || '').match(
      /Archived (?:retained|previous) workspace(?: for repair rerun)? at (.+?)(?:\n|$)/
    );
    return match?.[1]?.trim() || null;
  };

  const handleRestoreArchivedWorkspace = async () => {
    if (!task) return;
    const archivePath = extractArchivePath(task);
    if (!archivePath) {
      setSaveError('No archived workspace path was found for this task.');
      return;
    }
    try {
      setSaveError(null);
      await projectsAPI.restoreWorkspaceArchive(task.project_id, {
        task_id: task.id,
        archive_path: archivePath,
      });
      await fetchTask();
    } catch (error) {
      console.error('Failed to restore archived workspace:', error);
      setSaveError('Failed to restore archived workspace');
    }
  };

  const loadContentDiff = async () => {
    if (!task || !changeSet?.task_execution_id) return;
    try {
      setContentDiffLoading(true);
      setContentDiffError(null);
      const response = await tasksAPI.getChangeSetDiff(task.id, changeSet.task_execution_id);
      setContentDiff(response.data);
    } catch (error) {
      setContentDiffError(apiErrorMessage(error, 'Failed to load the content changes'));
    } finally {
      setContentDiffLoading(false);
    }
  };

  const handleRejectChangeSet = async () => {
    if (!task || !changeSet?.task_execution_id) return;
    const note = window.prompt('Reason for rejecting these changes:', 'needs review');
    if (note === null) return;
    try {
      setSaveError(null);
      setChangeSetRejecting(true);
      await tasksAPI.rejectChangeSet(task.id, {
        task_execution_id: changeSet.task_execution_id,
        note: note.trim() || 'operator_rejected_change_set',
      });
      await fetchTask();
    } catch (error) {
      console.error('Failed to roll back changes:', error);
      setSaveError('Failed to roll back these changes');
    } finally {
      setChangeSetRejecting(false);
    }
  };

  const isArchivedPromotedWorkspace = (targetTask: Task) =>
    targetTask.workspace_status === 'promoted' &&
    (targetTask.task_subfolder || '').startsWith('.openclaw/promoted-workspace-archive/');

  const stepsJsonState = useMemo(() => {
    if (!editForm.steps.trim()) {
      return { valid: true, message: 'No step plan' };
    }
    try {
      const parsed = JSON.parse(editForm.steps);
      return {
        valid: true,
        message: Array.isArray(parsed) ? `${parsed.length} JSON step${parsed.length === 1 ? '' : 's'}` : 'Valid JSON',
      };
    } catch (error) {
      return {
        valid: false,
        message: error instanceof Error ? error.message : 'Invalid JSON',
      };
    }
  }, [editForm.steps]);
  const promotedWorkspace = task?.workspace_status === 'promoted';
  const note = reviewerNote(task?.promotion_note);
  const failureExplanation = task?.latest_attempt?.failure_explanation || null;
  // Only withdrawing cancels a Task that has no attempt.
  const withdrawn = task?.status === 'cancelled' && !task.latest_attempt;
  const latestChangeSet = changeSet?.change_set || null;
  const reviewDecision = changeSet?.review_decision || null;
  const taskBehaviorVerification = reviewDecision?.task_behavior_verification || null;
  const verificationInsufficient = reviewDecision?.verification_insufficient === true;
  const verificationStatus = taskBehaviorVerification?.status || null;
  const verificationMessage = verificationStatus === 'existing_tests_only'
    ? 'Existing checks passed, but the requested behavior has not been fully verified.'
    : verificationStatus === 'baseline_failure_resolved'
      ? 'An existing baseline test failure was resolved; full Task acceptance remains unverified.'
      : verificationStatus === 'model_declared_regression_test_passed' || verificationStatus === 'model_declared_behavioral_check_passed'
        ? 'Model-supplied checks passed; full Task acceptance remains unverified.'
    : verificationStatus === 'environment_blocked'
      ? 'Task-specific verification was blocked by the execution environment.'
      : verificationStatus === 'verification_failed'
        ? 'Task-specific verification failed.'
      : verificationStatus === 'generated_tests_failing'
        ? 'Some tests written for this change still fail. Either the tests or the change is wrong.'
        : 'Task-specific behavioral verification is insufficient.';
  const heldForReview = Boolean(
    task?.workspace_status === 'ready' &&
      latestChangeSet &&
      reviewDecision?.held_for_review
  );
  // A newer attempt without changes leaves the decision of an older one here.
  const decidesLatestAttempt =
    !task?.latest_attempt || task.latest_attempt.task_execution_id === changeSet?.task_execution_id;
  const runDisplay = task
    ? getRunStateDisplay(deriveRunStateFromTask(task, decidesLatestAttempt ? reviewDecision : null))
    : null;
  const reviewActions = task
    ? deriveReviewActions({
        task,
        changeSet: latestChangeSet,
        taskExecutionId: changeSet?.task_execution_id,
        acceptanceRefusal: changeSet?.acceptance_refusal,
        publicationUnresolved: Boolean(changeSet?.publication_unresolved),
      })
    : null;
  const publicationUnresolved = changeSet?.publication_unresolved ?? null;
  const executedChecks = taskBehaviorVerification?.executed_commands || [];
  const stepResults = taskBehaviorVerification?.step_verification_results || [];
  // How the attempt shown here worked, whatever the Task is set to now.
  const iterativeAttempt =
    (task?.latest_attempt ? task.latest_attempt.coding_workflow : task?.coding_workflow) === 'iterative';
  const verificationEvidence = describeVerificationEvidence(reviewDecision);
  const evidenceList = verificationEvidence.length > 0 && (
                    <div className="mt-3 text-xs text-amber-100/80">
                      <p className="font-medium text-amber-200">Verification evidence</p>
                      <dl className="mt-1 space-y-1">
                        {verificationEvidence.map(({ label, result, tests, report }) => (
                          <div key={label}>
                            <dt className="inline font-medium">{label}: </dt>
                            <dd className="inline">{result}</dd>
                            {tests && tests.length > 0 && (
                              <dd className="break-all font-mono text-amber-100/60">{tests.join(', ')}</dd>
                            )}
                            {report && (
                              <dd>
                                <pre className="mt-1 max-h-40 overflow-auto whitespace-pre-wrap font-mono text-amber-100/60">{report}</pre>
                              </dd>
                            )}
                          </div>
                        ))}
                      </dl>
                    </div>
                  );
  const renderChangeSetFiles = (label: string, files: string[]) => {
    if (!files.length) return null;
    return (
      <div>
        <h4 className="text-xs font-medium uppercase tracking-wide text-slate-400">{label}</h4>
        <ul className="mt-1 max-h-28 overflow-y-auto rounded-md border border-[color:var(--oc-border-soft)] bg-[color:var(--oc-surface-deep)] p-2 text-xs text-slate-300">
          {files.slice(0, 20).map((file) => (
            <li key={`${label}-${file}`} className="truncate font-mono">{file}</li>
          ))}
          {files.length > 20 && (
            <li className="pt-1 text-slate-500">+{files.length - 20} more</li>
          )}
        </ul>
      </div>
    );
  };

  if (loading) {
    return (
      <div className="flex items-center justify-center min-h-[400px]">
        <LoadingSpinner size="lg" />
      </div>
    );
  }

  if (!task) {
    return (
      <div className="flex items-center justify-center min-h-[400px]">
        {loadFailed ? <LoadFailed what="This Task" onRetry={() => { setSaveError(null); void fetchTask(); }} /> : <Alert
          variant="destructive"
          title="Task not found"
          description="The task you're looking for doesn't exist or has been removed."
        />}
      </div>
    );
  }

  return (
    <div className="max-w-4xl mx-auto space-y-6">
      {/* Header */}
      <div className="flex items-center justify-between">
        <div className="flex items-center gap-4">
          <Button
            variant="ghost"
            size="sm"
            onClick={() => navigate('/tasks')}
            className="gap-2"
          >
            <ArrowLeft className="h-4 w-4" />
            Back to Tasks
          </Button>
          {/* Hidden back button for reliable navigation */}
          <button
            onClick={() => navigate('/tasks')}
            className="sr-only"
            aria-label="Back to tasks"
            style={{ position: 'absolute', left: '-9999px', width: '1px', height: '1px', overflow: 'hidden' }}
          >
            Back to tasks
          </button>
          <h1 className="text-2xl font-bold text-slate-100">Task</h1>
        </div>
        {!editing ? (
          <Button
            variant="outline"
            size="sm"
            onClick={() => void startEditing()}
            className="gap-2"
          >
            <Edit3 className="h-4 w-4" />
            Edit Task
          </Button>
        ) : (
          <div className="flex items-center gap-2">
            <Button
              variant="ghost"
              size="sm"
              onClick={handleCancel}
              className="gap-2"
            >
              <X className="h-4 w-4" />
              Cancel
            </Button>
            <Button
              variant="default"
              size="sm"
              onClick={handleSave}
              className="gap-2"
            >
              <Save className="h-4 w-4" />
              Save Changes
            </Button>
          </div>
        )}
      </div>

      {/* Error Alert */}
      {saveError && (
        <Alert
          variant="destructive"
          title="Error"
          description={saveError}
        />
      )}

      {/* Task Content */}
      <div className="bg-[color:var(--oc-surface)] rounded-lg border border-[color:var(--oc-border-soft)] p-6">
        <div className="flex items-start justify-between mb-6">
          <div>
            <h2 className="text-xl font-bold text-white">
              {task.title}
            </h2>
            <div className="mt-2 flex flex-wrap items-center gap-2">
              {runDisplay && (
                <span
                  className={`rounded-full border px-3 py-1 text-xs font-medium ${runDisplay.badgeClass}`}
                  title={runDisplay.description}
                >
                  {runDisplay.label}
                </span>
              )}
            </div>
          </div>
          {task.created_at && (
            <div className="flex items-center gap-2 text-sm text-slate-400">
              <Calendar className="h-4 w-4" />
              <span>
                Created {apiDate(task.created_at).toLocaleDateString()}
              </span>
            </div>
          )}
        </div>

        {/* Edit Mode */}
        {editing ? (
          <div className="space-y-6">
            <div className="rounded-lg border border-amber-500/30 bg-amber-500/10 p-4">
              <p className="text-sm font-medium text-amber-300">Editing the stored plan can affect future runs.</p>
              <p className="mt-1 text-sm text-amber-200/90">
                Changing steps or moving the current step backward may cause earlier work to run again.
                That can overwrite files, duplicate routes/endpoints, or conflict with existing project state.
                Resume/checkpoint state may also override these values during recovery.
              </p>
            </div>

            <div>
              <label className="block text-sm font-medium text-slate-300 mb-2">
                Title
              </label>
              <input
                value={editForm.title}
                onChange={(e) => setEditForm({ ...editForm, title: e.target.value })}
                placeholder="Task title"
                className="w-full px-3 py-2 bg-[color:var(--oc-surface-deep)] border border-[color:var(--oc-border-soft)] rounded-lg text-white focus:outline-none focus:ring-1 focus:ring-primary-500/60"
              />
            </div>

            <div>
              <label className="block text-sm font-medium text-slate-300 mb-2">
                Description
              </label>
              <TextArea
                value={editForm.description}
                onChange={(e) => setEditForm({ ...editForm, description: e.target.value })}
                placeholder="Task description"
                className="bg-[color:var(--oc-shell)] border-[color:var(--oc-border-soft)] min-h-[150px]"
              />
            </div>

            <div>
              <label htmlFor="coding-workflow" className="block text-sm font-medium text-slate-300 mb-2">
                Workflow
              </label>
              <select
                id="coding-workflow"
                value={editForm.coding_workflow}
                onChange={(e) => setEditForm({ ...editForm, coding_workflow: e.target.value as CodingWorkflow })}
                className="w-full px-3 py-2 bg-[color:var(--oc-surface-deep)] border border-[color:var(--oc-border-soft)] rounded-lg text-white focus:outline-none focus:ring-1 focus:ring-primary-500/60"
              >
                {CODING_WORKFLOWS.map(({ value, label }) => (
                  <option key={value} value={value}>{label}</option>
                ))}
              </select>
              <p className="mt-1 text-xs text-slate-500">
                {CODING_WORKFLOW_HELP} The choice applies to the next new run. A resumed run keeps its own.
              </p>
            </div>

            <div>
              <label className="block text-sm font-medium text-slate-300 mb-2">
                Step-by-Step Plan (JSON)
              </label>
              <p className="text-xs text-slate-500 mb-2">
                Define task steps as a JSON array. Each step should have: <code className="rounded bg-[color:var(--oc-surface-raised)] px-1">{"{"} "action": "...", "description": "..." {"}"}</code>
              </p>
              <TextArea
                value={editForm.steps}
                onChange={(e) => setEditForm({ ...editForm, steps: e.target.value })}
                placeholder='[{"action": "setup", "description": "Initialize project"}, {"action": "code", "description": "Write main code"}]'
                className={`bg-[color:var(--oc-shell)] min-h-[300px] font-mono text-sm ${
                  stepsJsonState.valid
                    ? 'border-emerald-700/70 focus:ring-emerald-500'
                    : 'border-red-700/80 focus:ring-red-500'
                }`}
              />
              <p
                className={`mt-2 text-xs ${
                  stepsJsonState.valid ? 'text-emerald-300' : 'text-red-300'
                }`}
              >
                {stepsJsonState.valid ? 'Valid JSON' : 'Invalid JSON'} · {stepsJsonState.message}
              </p>
            </div>

            <details className="rounded-lg border border-[color:var(--oc-border-soft)] bg-[color:var(--oc-surface-deep)] p-4">
              <summary className="cursor-pointer text-sm font-medium text-slate-300">
                Advanced / Dangerous
              </summary>
              <div className="mt-4 space-y-3">
                <label className="flex items-start gap-3 rounded-lg border border-amber-500/30 bg-amber-500/10 p-3 text-sm text-amber-100">
                  <input
                    type="checkbox"
                    checked={allowCurrentStepEdit && !promotedWorkspace}
                    disabled={promotedWorkspace}
                    onChange={(event) => setAllowCurrentStepEdit(event.target.checked)}
                    className="mt-0.5 h-4 w-4 rounded border-amber-500 bg-[color:var(--oc-surface-deep)] disabled:cursor-not-allowed disabled:opacity-50"
                  />
                  <span>
                    {promotedWorkspace
                      ? 'Accepted task workspaces cannot lower the current step. Request changes or rerun in a new isolated session.'
                      : 'I understand lowering this step may re-run earlier work and can overwrite or duplicate project files.'}
                  </span>
                </label>
                <div>
                  <label className="block text-sm font-medium text-slate-300 mb-2">
                    Current Step
                  </label>
                  <input
                    type="number"
                    min={0}
                    disabled={!allowCurrentStepEdit || promotedWorkspace}
                    value={editForm.current_step}
                    onChange={(e) =>
                      setEditForm({ ...editForm, current_step: parseInt(e.target.value) || 0 })
                    }
                    className="w-full px-3 py-2 bg-[color:var(--oc-surface-deep)] border border-[color:var(--oc-border-soft)] rounded-lg text-white disabled:cursor-not-allowed disabled:opacity-50 focus:outline-none focus:ring-1 focus:ring-primary-500/60"
                  />
                </div>
              </div>
            </details>
          </div>
        ) : (
          /* View Mode */
          <div className="space-y-6">
            {task.description && (
              <div>
                <h3 className="text-sm font-medium text-slate-300 mb-2">Description</h3>
                <p className="text-slate-400 whitespace-pre-wrap">{task.description}</p>
              </div>
            )}

            {task.latest_attempt?.stopped_by_user && (
              <p className="rounded-lg border border-[color:var(--oc-border)] bg-[color:var(--oc-surface-raised)] p-4 text-sm text-slate-300">
                This attempt was stopped by the user.
              </p>
            )}

            {withdrawn && task.error_message && (
              <p className="break-words rounded-lg border border-[color:var(--oc-border)] bg-[color:var(--oc-surface-raised)] p-4 text-sm text-slate-300">
                {task.error_message}
              </p>
            )}

            {task.error_message && !withdrawn && !task.latest_attempt?.stopped_by_user && (
              <div className="flex items-start gap-3 p-4 bg-red-500/10 border border-red-500/20 rounded-lg">
                <AlertCircle className="h-5 w-5 text-red-400 mt-0.5" />
                <div>
                  <h3 className="text-sm font-medium text-red-400 mb-1">
                    {failureExplanation || 'Error'}
                  </h3>
                  <p className={failureExplanation ? 'break-words text-xs text-red-300/80' : 'break-words text-sm text-red-300'}>
                    {failureExplanation && 'Recorded detail: '}
                    {task.error_message}
                  </p>
                  {task.latest_attempt?.failing_tests && (
                    <FailingTests failing={task.latest_attempt.failing_tests} />
                  )}
                </div>
              </div>
            )}

            <div className="rounded-lg border border-[color:var(--oc-border)] bg-[color:var(--oc-surface-raised)] p-4">
              <div className="flex flex-wrap items-center gap-2">
                {iterativeAttempt && (
                  <span
                    className="rounded-full border border-[color:var(--oc-border-soft)] px-3 py-1 text-xs text-slate-300"
                    title={CODING_WORKFLOW_HELP}
                  >
                    Iterative workflow, no plan steps
                  </span>
                )}
                {task.latest_attempt && (
                  <span className="text-xs text-slate-300">
                    {[
                      `Attempt ${task.latest_attempt.task_execution_id}`,
                      ...describeAttemptUsage(task.latest_attempt),
                      task.latest_attempt.model,
                    ]
                      .filter(Boolean)
                      .join(' · ')}
                  </span>
                )}
                {task.task_subfolder && !isArchivedPromotedWorkspace(task) && (
                  <span className="rounded-full border border-[color:var(--oc-border-soft)] px-3 py-1 text-xs text-slate-400">
                    {task.task_subfolder}
                  </span>
                )}
              </div>
              {note && <p className="mt-3 text-sm text-slate-400">Review note: {note}</p>}
              {note &&
                task.workspace_status === 'not_created' &&
                ['pending', 'failed', 'cancelled'].includes(taskStatus) && (
                  <p className="mt-1 text-sm text-amber-300">
                    Run starts again from the description and does not follow this note. Request Changes does.
                  </p>
                )}
              {taskStatus === 'running' && (
                <p className="mt-3 text-sm text-slate-400">
                  This Task is running. The page updates itself; its changes appear when it ends.
                </p>
              )}
              {task.promoted_at && (
                <p className="mt-2 text-xs text-emerald-400">
                  Accepted {apiDate(task.promoted_at).toLocaleString()}
                </p>
              )}
              {publicationUnresolved && (
                <div className="mt-3 rounded-md border border-red-500/40 bg-red-500/10 p-3">
                  <p className="text-sm font-medium text-red-200">Publication unresolved</p>
                  <p className="mt-1 text-xs text-red-100/80">
                    A publication into this project
                    {publicationUnresolved.task_execution_id != null
                      ? ` (execution ${String(publicationUnresolved.task_execution_id)})`
                      : ''}{' '}
                    did not record an outcome, so the project files may be partially published.
                    Accept, Reject, Request Changes and new runs in this project are refused, so
                    running this task again is not offered. Removing the publication witness
                    (.agent/publication-attempt.json) alone is not recovery: an operator first
                    reconciles the project files with the recorded candidate and outcome (see the
                    manual reconciliation procedure in OPERATIONS.md).
                  </p>
                </div>
              )}
              {heldForReview && (
                <div className="mt-3 rounded-md border border-amber-500/30 bg-amber-500/10 p-3">
                  <p className="text-sm font-medium text-amber-200">Held for review</p>
                  <p className="mt-1 text-xs text-amber-100/80">
                    Review policy {reviewDecision?.workspace_review_policy || 'unknown'} held these changes{reviewDecision?.reason ? `: ${reviewDecision.reason.replace(/_/g, ' ')}` : ''}.
                    Execution finished and the changes are ready for review. They are not published until accepted.
                  </p>
                  <ul className="mt-2 list-disc space-y-0.5 pl-4 text-xs text-amber-100/80">
                    <li>
                      {reviewActions?.canAccept
                        ? 'Accept publishes these changes into the project files.'
                        : `These changes cannot be accepted as they are. ${changeSet?.acceptance_refusal || ''}`}
                    </li>
                    <li>Request Changes records your note. You can queue a new run with it. {REQUEST_CHANGES_EFFECT}</li>
                    <li>Reject withdraws and archives these changes. The project files are not changed.</li>
                  </ul>
                  {verificationInsufficient && (
                    <div className="mt-3 rounded border border-red-500/30 bg-red-500/10 p-2 text-xs text-red-100">
                      <p className="font-medium">Verification evidence limitation</p>
                      <p className="mt-1">{verificationMessage}</p>
                      {taskBehaviorVerification?.limitation && (
                        <p className="mt-1 text-red-100/80">{taskBehaviorVerification.limitation}</p>
                      )}
                      {reviewActions?.canAccept && (
                        <p className="mt-1 text-red-100/80">The candidate remains available for operator review and approval.</p>
                      )}
                    </div>
                  )}
                  {evidenceList}
                  {(executedChecks.length > 0 || (stepResults.length > 0 && !iterativeAttempt)) && (
                    <div className="mt-3 text-xs text-amber-100/80">
                      <p className="font-medium text-amber-200">Checks run</p>
                      {executedChecks.length > 0 && (
                        <ul className="mt-1 space-y-0.5">
                          {executedChecks.map((command) => (
                            <li key={command} className="truncate font-mono" title={command}>{command}</li>
                          ))}
                        </ul>
                      )}
                      {stepResults.length > 0 && !iterativeAttempt && (
                        <p className="mt-1">
                          {stepResults
                            .map((result) => `Step ${result.step_number}: ${result.status}`)
                            .join(' · ')}
                        </p>
                      )}
                    </div>
                  )}
                </div>
              )}
              <div className="mt-4 flex flex-wrap gap-2">
                {task.status !== 'running' && !publicationUnresolved && (
                  <div className="flex items-center overflow-hidden rounded-md border border-primary-500/40">
                    <Button
                      size="sm"
                      onClick={() => handleRerun(runInNewSession)}
                      disabled={rerunningTask}
                      className="rounded-none border-0"
                    >
                      {rerunningTask ? 'Queueing...' : task.status === 'done' ? 'Run Again' : 'Run'}
                    </Button>
                    <label className="flex items-center gap-1 border-l border-primary-500/30 bg-[color:var(--oc-shell)] px-2 text-xs text-slate-300">
                      <ChevronDown className="h-3.5 w-3.5 text-slate-500" />
                      <select
                        value={runInNewSession ? 'new_session' : 'workflow'}
                        onChange={(event) => setRunInNewSession(event.target.value === 'new_session')}
                        disabled={rerunningTask}
                        className="bg-transparent py-1.5 text-xs text-slate-300 focus:outline-none"
                        aria-label="Run mode"
                      >
                        <option value="workflow">Workflow session</option>
                        <option value="new_session">New isolated session</option>
                      </select>
                    </label>
                  </div>
                )}
                {task.status === 'pending' && !task.latest_attempt && (
                  <select
                    value=""
                    onChange={(event) =>
                      void handleWithdraw(
                        event.target.value as 'no_longer_needed' | 'completed_elsewhere'
                      )
                    }
                    disabled={withdrawing}
                    className="rounded-md border border-[color:var(--oc-border-soft)] bg-[color:var(--oc-shell)] px-2 py-1.5 text-xs text-slate-300 focus:outline-none"
                    aria-label="Withdraw Task"
                  >
                    <option value="" disabled>
                      {withdrawing ? 'Withdrawing...' : 'Withdraw…'}
                    </option>
                    <option value="no_longer_needed">No longer needed</option>
                    <option value="completed_elsewhere">Done outside Orchestrator</option>
                  </select>
                )}
                {reviewActions?.canAccept && (
                  <Button size="sm" onClick={handleAccept}>
                    Accept Changes
                  </Button>
                )}
                {(reviewActions?.canRequestChanges ||
                  (changeSet?.earlier_candidate && !publicationUnresolved)) && (
                  <Button size="sm" variant="outline" onClick={openRequestChanges}>
                    {changeSet?.earlier_candidate
                      ? `Request Changes to Execution ${changeSet.earlier_candidate.task_execution_id}`
                      : 'Request Changes'}
                  </Button>
                )}
                {!task.task_subfolder && extractArchivePath(task) && (
                  <Button size="sm" variant="outline" onClick={handleRestoreArchivedWorkspace}>
                    Restore Archived Changes
                  </Button>
                )}
              </div>
            </div>

            {latestChangeSet && !((taskIsOpen || withdrawn) && latestChangeSet.changed_count === 0) && (
              <div className="rounded-lg border border-[color:var(--oc-border)] bg-[color:var(--oc-surface-raised)] p-4">
                <div className="flex flex-wrap items-start justify-between gap-3">
                  <div>
                    <h3 className="flex items-center gap-2 text-sm font-medium text-slate-200">
                      <FileWarning className="h-4 w-4 text-amber-300" />
                      {heldForReview ? 'Changes Need Review' : 'Generated Changes'}
                    </h3>
                    <p className="mt-1 text-xs text-slate-500">
                      {latestChangeSet.task_execution_id != null && `Execution ${latestChangeSet.task_execution_id} · `}
                      {latestChangeSet.changed_count} changed file{latestChangeSet.changed_count === 1 ? '' : 's'}
                    </p>
                  </div>
                  {reviewActions?.canReject && (
                    <Button
                      size="sm"
                      variant="outline"
                      onClick={handleRejectChangeSet}
                      disabled={changeSetRejecting}
                      className="gap-2 border-red-500/40 text-red-200 hover:bg-red-500/10"
                    >
                      <RotateCcw className="h-4 w-4" />
                      {changeSetRejecting ? 'Rejecting...' : 'Reject'}
                    </Button>
                  )}
                </div>
                {latestChangeSet.warning_flags.length > 0 && (
                  <div className="mt-3 flex flex-wrap gap-1.5">
                    {latestChangeSet.warning_flags.map((flag) => (
                      <span
                        key={flag}
                        className="rounded-full border border-amber-500/30 bg-amber-500/10 px-2 py-0.5 text-xs text-amber-200"
                      >
                        {flag.replace(/_/g, ' ')}
                      </span>
                    ))}
                  </div>
                )}
                <div className="mt-4 grid gap-3 md:grid-cols-3">
                  {renderChangeSetFiles('Added', latestChangeSet.added_files)}
                  {renderChangeSetFiles('Modified', latestChangeSet.modified_files)}
                  {renderChangeSetFiles('Deleted', latestChangeSet.deleted_files)}
                </div>
                {latestChangeSet.changed_count > 0 &&
                  reviewDecision?.outcome === 'execution_not_completed' && (
                    <p className="mt-3 text-sm text-slate-400">
                      This attempt did not finish. Its changes are kept, but they are not verified
                      and cannot be accepted.
                      {reviewActions?.canRequestChanges &&
                        ' Use Request Changes to continue from them. If the change is already complete, a note such as "finish it as it is" is enough. The result is then held for your review.'}
                    </p>
                  )}
                {latestChangeSet.changed_count > 0 &&
                  reviewDecision?.outcome === 'execution_not_completed' &&
                  evidenceList}
                {latestChangeSet.changed_count === 0 && (
                  <p className="mt-3 text-sm text-slate-400">
                    No file changes were recorded for this execution.
                    {changeSet?.earlier_candidate &&
                      ` Execution ${changeSet.earlier_candidate.task_execution_id} kept ${changeSet.earlier_candidate.changed_count} changed file(s); they can be continued with Request Changes.`}
                  </p>
                )}
                {latestChangeSet.changed_count > 0 && changeSet?.task_execution_id && (
                  <div className="mt-4">
                    {contentDiff ? (
                      <ChangeSetDiffView diff={contentDiff} />
                    ) : (
                      <Button
                        size="sm"
                        variant="outline"
                        onClick={loadContentDiff}
                        disabled={contentDiffLoading}
                      >
                        {contentDiffLoading ? 'Loading...' : 'Show content changes'}
                      </Button>
                    )}
                    {contentDiffError && (
                      <p className="mt-2 text-xs text-red-300">{contentDiffError}</p>
                    )}
                  </div>
                )}
              </div>
            )}

            {task.steps && (
              <div>
                <h3 className="text-sm font-medium text-slate-300 mb-2 flex items-center gap-2">
                  <FileJson className="h-4 w-4" />
                  Step-by-Step Plan
                </h3>
                <pre className="bg-[color:var(--oc-surface-deep)] border border-[color:var(--oc-border-soft)] p-4 rounded-lg text-sm text-slate-300 overflow-x-auto font-mono">
                  {typeof task.steps === 'string' ? task.steps : JSON.stringify(task.steps, null, 2)}
                </pre>
              </div>
            )}

            <div className="grid grid-cols-2 gap-4 pt-4 border-t border-[color:var(--oc-border)]">
              <div>
                <h3 className="text-sm font-medium text-slate-300 mb-1">Project</h3>
                {task.project_id ? (
                  <Link
                    to={`/projects/${task.project_id || projectId}`}
                    className="text-sm text-primary-300 hover:text-primary-200"
                  >
                    {project?.name || `Project ${task.project_id}`}
                  </Link>
                ) : (
                  <p className="text-slate-400 text-sm">N/A</p>
                )}
              </div>
              <div>
                <h3 className="text-sm font-medium text-slate-300 mb-1">Latest execution session</h3>
                {task.session_id ? (
                  <Link
                    to={`/sessions/${task.session_id}`}
                    className="text-sm text-primary-300 hover:text-primary-200"
                  >
                    Session {task.session_id}
                  </Link>
                ) : task.project_id ? (
                  <Link
                    to={`/projects/${task.project_id}`}
                    className="text-sm text-slate-400 hover:text-primary-300"
                  >
                    View project sessions
                  </Link>
                ) : (
                  <p className="text-slate-400 text-sm">N/A</p>
                )}
              </div>
              <div>
                <h3 className="text-sm font-medium text-slate-300 mb-1">Current Step</h3>
                <p className="text-slate-400 text-sm">
                  {task.current_step > 0
                    ? `Step ${task.current_step}`
                    : taskStatus === 'running'
                      ? 'Preparing the plan'
                      : 'No step started'}
                </p>
              </div>
            </div>
          </div>
        )}
      </div>
      {requestChangesOpen && (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/60 px-4 backdrop-blur-sm">
          <div className="w-full max-w-lg rounded-lg border border-[color:var(--oc-border-soft)] bg-[color:var(--oc-surface)] p-5 shadow-2xl">
            <h3 className="text-sm font-semibold text-white">Request Changes</h3>
            <div className="mt-4 space-y-4">
              <div>
                <label className="mb-1.5 block text-xs font-medium text-slate-300">
                  Change request
                </label>
                <TextArea
                  value={requestChangesNote}
                  onChange={(event) => setRequestChangesNote(event.target.value)}
                  className="min-h-[120px] bg-[color:var(--oc-surface-deep)] border-[color:var(--oc-border-soft)]"
                  placeholder="Describe what must change before this workspace can be accepted."
                />
              </div>
              <label className="flex items-start gap-3 rounded-md border border-[color:var(--oc-border-soft)] bg-[color:var(--oc-surface-deep)] p-3 text-sm text-slate-300">
                <input
                  type="checkbox"
                  checked={requestChangesRerun}
                  onChange={(event) => setRequestChangesRerun(event.target.checked)}
                  className="mt-0.5 h-4 w-4 rounded border-[color:var(--oc-border)] bg-[color:var(--oc-shell)]"
                />
                <span>
                  Queue a new run in a new session after saving this request. {REQUEST_CHANGES_EFFECT}
                </span>
              </label>
              <div className="flex gap-2 pt-1">
                <Button
                  type="button"
                  variant="outline"
                  className="flex-1"
                  onClick={() => setRequestChangesOpen(false)}
                  disabled={requestChangesSubmitting}
                >
                  Cancel
                </Button>
                <Button
                  type="button"
                  className="flex-1"
                  onClick={submitRequestChanges}
                  disabled={!requestChangesNote.trim() || requestChangesSubmitting}
                >
                  {requestChangesSubmitting ? 'Saving...' : 'Save Request'}
                </Button>
              </div>
            </div>
          </div>
        </div>
      )}
    </div>
  );
}

export default TaskDetail;
