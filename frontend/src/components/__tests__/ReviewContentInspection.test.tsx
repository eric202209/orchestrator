// P50-CORE-18-R1: read-only content inspection in TaskDetail.
// Diff fixtures are responses recorded from GET /tasks/{id}/change-set/diff on scratch
// canonical-root candidates (backend: test_p50_core18_r1_review_inspection_authority.py).
// The task and change-set payloads are the recorded PRODUCT-16 candidate (CORE-18 fixture).
import { act } from 'react';
import { createRoot } from 'react-dom/client';
import { MemoryRouter, Route, Routes } from 'react-router-dom';
import { afterEach, describe, expect, it, vi } from 'vitest';
import TaskDetail from '@/pages/TaskDetail';
import { projectsAPI, tasksAPI } from '@/api/client';
import type { ChangeSetDiffResponse, Task, TaskExecutionChangeSetResponse } from '@/types/api';
import product16 from './fixtures/p50_product16_held_candidate_api.json';
import completeDiff from './fixtures/p50_core18_r1_diff_complete.json';
import driftedDiff from './fixtures/p50_core18_r1_diff_drifted.json';
import deletionDiff from './fixtures/p50_core19_r1_diff_deletion_scope.json';

vi.mock('@/api/client', () => ({
  tasksAPI: {
    getById: vi.fn(), getChangeSet: vi.fn(), getChangeSetDiff: vi.fn(), retry: vi.fn(),
    acceptWorkspace: vi.fn(), requestWorkspaceChanges: vi.fn(), rejectChangeSet: vi.fn(),
  },
  projectsAPI: { getById: vi.fn() },
}));

afterEach(() => { vi.restoreAllMocks(); vi.clearAllMocks(); });

const task = product16.task as unknown as Task;
const changeSet = product16.change_set as unknown as TaskExecutionChangeSetResponse;

async function renderWithDiff(
  diff: unknown, candidate: TaskExecutionChangeSetResponse = changeSet, shownTask: Task = task,
) {
  vi.mocked(tasksAPI.getById).mockResolvedValue({ data: shownTask } as never);
  vi.mocked(tasksAPI.getChangeSet).mockResolvedValue({ data: candidate } as never);
  vi.mocked(tasksAPI.getChangeSetDiff).mockResolvedValue({ data: diff as ChangeSetDiffResponse } as never);
  vi.mocked(projectsAPI.getById).mockResolvedValue({ data: { id: 1, name: 'p' } } as never);
  const container = document.createElement('div');
  document.body.appendChild(container);
  const root = createRoot(container);
  await act(async () => {
    root.render(<MemoryRouter initialEntries={['/projects/1/tasks/1']}><Routes><Route path="/projects/:projectId/tasks/:taskId" element={<TaskDetail />} /></Routes></MemoryRouter>);
  });
  const click = async (label: string) => {
    const button = Array.from(container.querySelectorAll('button')).find((b) => (b.textContent || '').trim() === label);
    expect(button, label).toBeDefined();
    await act(async () => { button!.click(); });
  };
  return { container, click, unmount: async () => { await act(async () => { root.unmount(); }); container.remove(); } };
}

describe('TaskDetail content inspection', () => {
  it('A/B/M: requests the diff for the reviewed execution and shows all change kinds', async () => {
    const view = await renderWithDiff(completeDiff);
    try {
      await view.click('Show content changes');
      expect(tasksAPI.getChangeSetDiff).toHaveBeenCalledWith(1, changeSet.task_execution_id);
      const text = view.container.textContent || '';
      expect(text).toContain('Complete diff against the baseline this candidate was built from.');
      for (const label of ['Added', 'Modified', 'Deleted']) expect(text).toContain(label);
      expect(text).toContain('-    return 1');
      expect(text).toContain('+    return 2');
      expect(text).toContain('-OLD = True');
      // Inspection confers nothing: the candidate is still held and reviewable.
      expect(text).toContain('Needs Review');
      expect(text.toLowerCase()).not.toMatch(/independent(ly)? (verified|correct)|known to be correct/);
      expect(tasksAPI.acceptWorkspace).not.toHaveBeenCalled();
    } finally { await view.unmount(); }
  });

  it('shows the kept changes of a failed attempt and how to continue from them', async () => {
    const failed = {
      ...changeSet,
      review_decision: {
        ...changeSet.review_decision,
        outcome: 'execution_not_completed',
        held_for_review: false,
        publication_eligible: false,
      },
    } as unknown as TaskExecutionChangeSetResponse;
    const view = await renderWithDiff(completeDiff, failed, {
      ...task, status: 'failed', workspace_status: 'blocked',
    } as Task);
    try {
      await view.click('Show content changes');
      const text = view.container.textContent || '';
      expect(text).toContain('they are not verified and cannot be accepted. Use Request Changes to continue from them.');
      expect(text).toContain('+    return 2');
      expect(text).not.toContain('Accept Changes');
    } finally { await view.unmount(); }
  });

  it('renders candidate content as inert text', async () => {
    const view = await renderWithDiff(completeDiff);
    try {
      await view.click('Show content changes');
      expect(view.container.textContent).toContain('+<script>alert(1)</script>');
      expect(view.container.querySelector('pre script')).toBeNull();
    } finally { await view.unmount(); }
  });

  it('D/E: states a drifted baseline instead of showing a substitute', async () => {
    const view = await renderWithDiff(driftedDiff);
    try {
      await view.click('Show content changes');
      const text = view.container.textContent || '';
      expect(text).toContain('Incomplete: some content cannot be shown.');
      expect(text).toContain("The published file has changed since this candidate's run");
      expect(text).not.toContain('return 99');
    } finally { await view.unmount(); }
  });

  // P50-CORE-19-R1: a deleting candidate needs explicit, candidate-bound consent.
  // deletionDiff is a response recorded from the corrected backend
  // (test_p50_core19_r1_candidate_deletion_authority.py fixture).
  const deletingChangeSet = {
    ...changeSet,
    change_set: { ...changeSet.change_set, deleted_files: ['old.py'], deleted_count: 1 },
  } as unknown as TaskExecutionChangeSetResponse;

  const renderDeleting = (diff: unknown) => renderWithDiff(diff, deletingChangeSet);

  it('T/S: lists every deletion and sends the inspected identity and scope', async () => {
    const confirm = vi.spyOn(window, 'confirm').mockReturnValue(true);
    vi.spyOn(window, 'prompt').mockReturnValue('ok');
    vi.mocked(tasksAPI.acceptWorkspace).mockResolvedValue({ status: 200, data: task } as never);
    const view = await renderDeleting(deletionDiff);
    try {
      await view.click('Accept Changes');
      expect(confirm.mock.calls[0][0]).toContain('removes these 1 file(s) from the published project');
      expect(confirm.mock.calls[0][0]).toContain('old.py');
      expect(tasksAPI.acceptWorkspace).toHaveBeenCalledWith(1, {
        note: 'ok',
        task_execution_id: deletingChangeSet.task_execution_id,
        deletion_confirmation: {
          candidate_delta_identity: deletionDiff.identity.candidate_delta_identity,
          deleted_files: ['old.py'],
        },
      });
    } finally { await view.unmount(); }
  });

  it('declining the deletion confirmation publishes nothing', async () => {
    vi.spyOn(window, 'confirm').mockReturnValue(false);
    const prompt = vi.spyOn(window, 'prompt').mockReturnValue('ok');
    const view = await renderDeleting(deletionDiff);
    try {
      await view.click('Accept Changes');
      expect(prompt).not.toHaveBeenCalled();
      expect(tasksAPI.acceptWorkspace).not.toHaveBeenCalled();
    } finally { await view.unmount(); }
  });

  it('S: an incomplete deletion scope cannot be confirmed', async () => {
    const confirm = vi.spyOn(window, 'confirm').mockReturnValue(true);
    const incomplete = {
      ...deletionDiff,
      identity: { ...deletionDiff.identity, verified: false },
      deletion_scope: { ...deletionDiff.deletion_scope, complete: false },
    };
    const view = await renderDeleting(incomplete);
    try {
      await view.click('Accept Changes');
      expect(confirm).not.toHaveBeenCalled();
      expect(tasksAPI.acceptWorkspace).not.toHaveBeenCalled();
      expect(view.container.textContent).toContain(
        'The complete deletion list for this candidate cannot be established'
      );
    } finally { await view.unmount(); }
  });

  it('T: shows the server refusal instead of a silent success', async () => {
    vi.spyOn(window, 'confirm').mockReturnValue(true);
    vi.spyOn(window, 'prompt').mockReturnValue('');
    const view = await renderDeleting(deletionDiff);
    vi.mocked(tasksAPI.acceptWorkspace).mockRejectedValue({
      response: {
        status: 403,
        data: {
          detail:
            'DELETION_AUTHORITY_REQUIRED: accepting this candidate deletes 1 published file(s); only the project owner or an administrator may authorize that',
        },
      },
    });
    try {
      await view.click('Accept Changes');
      expect(view.container.textContent).toContain(
        'only the project owner or an administrator may authorize that'
      );
    } finally { await view.unmount(); }
  });

  it('P: a candidate without deletions keeps the existing accept experience', async () => {
    const confirm = vi.spyOn(window, 'confirm').mockReturnValue(true);
    vi.spyOn(window, 'prompt').mockReturnValue('');
    vi.mocked(tasksAPI.acceptWorkspace).mockResolvedValue({ status: 200, data: task } as never);
    const view = await renderWithDiff(completeDiff);
    try {
      await view.click('Accept Changes');
      expect(confirm).not.toHaveBeenCalled();
      expect(tasksAPI.getChangeSetDiff).not.toHaveBeenCalled();
      expect(tasksAPI.acceptWorkspace).toHaveBeenCalledWith(1, {
        note: undefined,
        task_execution_id: changeSet.task_execution_id,
      });
    } finally { await view.unmount(); }
  });
});
