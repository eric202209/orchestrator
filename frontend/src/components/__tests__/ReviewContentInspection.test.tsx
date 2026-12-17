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

async function renderWithDiff(diff: unknown) {
  vi.mocked(tasksAPI.getById).mockResolvedValue({ data: task } as never);
  vi.mocked(tasksAPI.getChangeSet).mockResolvedValue({ data: changeSet } as never);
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

  it('reports a deletion approval hold instead of a silent success', async () => {
    vi.spyOn(window, 'prompt').mockReturnValue('');
    const view = await renderWithDiff(completeDiff);
    vi.mocked(tasksAPI.acceptWorkspace).mockResolvedValue({
      status: 202,
      data: { status: 'pending_approval', message: 'Promotion blocked: 1 file deletion(s) require operator approval.' },
    } as never);
    try {
      await view.click('Accept Changes');
      expect(view.container.textContent).toContain('Promotion blocked: 1 file deletion(s) require operator approval.');
    } finally { await view.unmount(); }
  });
});
