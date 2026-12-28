// P50-CORE-18: canonical-root review workflow, driven by recorded production API payloads.
// product16: PRODUCT-16 incomplete candidate (sha256 c5f9b711…). billing: CORE-15 replay-b3
// independently correct candidate (sha256 edb700fa…). Both are copied verbatim; neither has a
// task_subfolder.
import { act, type ReactElement } from 'react';
import { createRoot } from 'react-dom/client';
import { MemoryRouter, Route, Routes } from 'react-router-dom';
import { afterEach, describe, expect, it, vi, type Mock } from 'vitest';
import TaskDetail from '@/pages/TaskDetail';
import ProjectDetail from '@/pages/ProjectDetail';
import { SessionTasksPanel } from '@/components/SessionDetailSections';
import { projectsAPI, sessionsAPI, tasksAPI } from '@/api/client';
import type { Session, Task, TaskExecutionChangeSetResponse } from '@/types/api';
import product16 from './fixtures/p50_product16_held_candidate_api.json';
import billingRecorded from './fixtures/p50_core15_billing_held_candidate_api.json';
import deletionDiff from './fixtures/p50_core19_r1_diff_deletion_scope.json';

vi.mock('@/api/client', () => ({
  tasksAPI: {
    getById: vi.fn(), getChangeSet: vi.fn(), retry: vi.fn(), acceptWorkspace: vi.fn(),
    requestWorkspaceChanges: vi.fn(), rejectChangeSet: vi.fn(), getByProject: vi.fn(),
    getChangeSetDiff: vi.fn(),
  },
  projectsAPI: { getById: vi.fn(), getWorkspaceOverview: vi.fn() },
  sessionsAPI: { getByProject: vi.fn() },
  guidanceAPI: { getReadiness: vi.fn() },
}));

afterEach(() => { vi.restoreAllMocks(); vi.clearAllMocks(); });

const product16Task = product16.task as unknown as Task;
const product16ChangeSet = product16.change_set as unknown as TaskExecutionChangeSetResponse;
const billingTask = billingRecorded['/api/v1/tasks/1'][1] as unknown as Task;
const billingChangeSet = billingRecorded['/api/v1/tasks/1/change-set'][1] as unknown as TaskExecutionChangeSetResponse;

async function mount(element: ReactElement, path: string, route: string) {
  const container = document.createElement('div');
  document.body.appendChild(container);
  const root = createRoot(container);
  await act(async () => {
    root.render(<MemoryRouter initialEntries={[path]}><Routes><Route path={route} element={element} /></Routes></MemoryRouter>);
  });
  return {
    container,
    buttons: () => Array.from(container.querySelectorAll('button')).map((b) => (b.textContent || '').trim()),
    click: async (label: string) => {
      const button = Array.from(container.querySelectorAll('button')).find((b) => (b.textContent || '').trim() === label);
      expect(button, label).toBeDefined();
      await act(async () => { button!.click(); });
    },
    unmount: async () => { await act(async () => { root.unmount(); }); container.remove(); },
  };
}

async function renderTaskDetail(task: Task, changeSet: TaskExecutionChangeSetResponse) {
  vi.mocked(tasksAPI.getById).mockResolvedValue({ data: task } as never);
  vi.mocked(tasksAPI.getChangeSet).mockResolvedValue({ data: changeSet } as never);
  vi.mocked(projectsAPI.getById).mockResolvedValue({ data: { id: 1, name: 'p' } } as never);
  return mount(<TaskDetail />, '/projects/1/tasks/1', '/projects/:projectId/tasks/:taskId');
}

function setTextArea(textarea: HTMLTextAreaElement, value: string) {
  const setter = Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value')!.set!;
  setter.call(textarea, value);
  textarea.dispatchEvent(new Event('input', { bubbles: true }));
}

describe('TaskDetail with recorded canonical-root candidates', () => {
  it('A/B/C: PRODUCT-16 candidate (task_subfolder null) is reviewable, Needs Review, regression-only', async () => {
    expect(product16Task.task_subfolder).toBeNull();
    const view = await renderTaskDetail(product16Task, product16ChangeSet);
    try {
      expect(view.buttons()).toEqual(expect.arrayContaining(['Accept Changes', 'Request Changes', 'Reject']));
      const text = view.container.textContent || '';
      expect(text).toContain('Needs Review');
      expect(text).not.toContain('Accepted');
      expect(text).toContain('Existing checks passed, but the requested behavior has not been fully verified.');
      expect(text).toContain('not published until accepted');
      expect(text).toContain('Tests on the changed code: Existing tests passed');
      expect(text).toContain('Checks run');
      expect(text).toContain('-m pytest tests/test_frontmatter.py');
      expect(text).toContain('Accept publishes these changes into the project files.');
      expect(text).toContain('continues from the changes you reviewed');
      expect(text).not.toContain('POST /tasks');
    } finally { await view.unmount(); }
  });

  it('D: the independently correct Billing candidate stays reviewable without claiming correctness', async () => {
    expect(billingTask.task_subfolder).toBeNull();
    const view = await renderTaskDetail(billingTask, billingChangeSet);
    try {
      expect(view.buttons()).toEqual(expect.arrayContaining(['Accept Changes', 'Request Changes']));
      const text = view.container.textContent || '';
      expect(text).toContain('Needs Review');
      expect(text).toContain('the requested behavior has not been fully verified');
      expect(text.toLowerCase()).not.toMatch(/independent(ly)? (verified|correct)|known to be correct/);
    } finally { await view.unmount(); }
  });

  it('H: Accept sends the recorded execution identity to the existing endpoint', async () => {
    vi.spyOn(window, 'prompt').mockReturnValue('looks right');
    vi.mocked(tasksAPI.acceptWorkspace).mockResolvedValue({ data: product16Task } as never);
    const view = await renderTaskDetail(product16Task, product16ChangeSet);
    try {
      await view.click('Accept Changes');
      expect(tasksAPI.acceptWorkspace).toHaveBeenCalledWith(1, {
        note: 'looks right',
        task_execution_id: product16ChangeSet.task_execution_id,
      });
    } finally { await view.unmount(); }
  });

  it('I: Request Changes keeps the note and queues no run unless asked (P50-CORE-20)', async () => {
    vi.mocked(tasksAPI.requestWorkspaceChanges).mockResolvedValue({ data: product16Task } as never);
    vi.mocked(tasksAPI.retry).mockResolvedValue({ data: {} } as never);
    const view = await renderTaskDetail(product16Task, product16ChangeSet);
    try {
      await view.click('Request Changes');
      const rerun = view.container.querySelector('input[type=checkbox]') as HTMLInputElement;
      expect(rerun.checked).toBe(false);
      const textarea = Array.from(view.container.querySelectorAll('textarea')).pop()!;
      await act(async () => { setTextArea(textarea, 'Also handle tag lists'); });
      await view.click('Save Request');
      expect(tasksAPI.requestWorkspaceChanges).toHaveBeenCalledWith(1, 'Also handle tag lists');
      expect(tasksAPI.retry).not.toHaveBeenCalled();
    } finally { await view.unmount(); }
  });

  it('I: an explicitly selected rerun queues the request_changes retry', async () => {
    vi.mocked(tasksAPI.requestWorkspaceChanges).mockResolvedValue({ data: product16Task } as never);
    vi.mocked(tasksAPI.retry).mockResolvedValue({ data: {} } as never);
    const view = await renderTaskDetail(product16Task, product16ChangeSet);
    try {
      await view.click('Request Changes');
      const rerun = view.container.querySelector('input[type=checkbox]') as HTMLInputElement;
      await act(async () => { rerun.click(); });
      const textarea = Array.from(view.container.querySelectorAll('textarea')).pop()!;
      await act(async () => { setTextArea(textarea, 'Also handle tag lists'); });
      await view.click('Save Request');
      expect(tasksAPI.retry).toHaveBeenCalledWith(1, {
        execution_scope: 'new_session', create_new_session: true, retry_intent: 'request_changes',
      });
    } finally { await view.unmount(); }
  });

  it('an earlier change is continued by naming its execution (P51-CORE-55)', async () => {
    vi.mocked(tasksAPI.requestWorkspaceChanges).mockResolvedValue({ data: product16Task } as never);
    vi.mocked(tasksAPI.retry).mockResolvedValue({ data: {} } as never);
    const view = await renderTaskDetail({ ...product16Task, status: 'failed' }, {
      ...product16ChangeSet,
      change_set: {
        ...product16ChangeSet.change_set,
        changed_count: 0, added_files: [], modified_files: [], deleted_files: [],
      },
      earlier_candidate: { task_execution_id: 7, changed_count: 2 },
    });
    try {
      expect(view.buttons()).not.toContain('Accept Changes');
      expect(view.container.textContent).toContain('Execution 7 kept 2 changed file(s)');
      await view.click('Request Changes to Execution 7');
      const rerun = view.container.querySelector('input[type=checkbox]') as HTMLInputElement;
      await act(async () => { rerun.click(); });
      const textarea = Array.from(view.container.querySelectorAll('textarea')).pop()!;
      await act(async () => { setTextArea(textarea, 'Also handle tag lists'); });
      await view.click('Save Request');
      expect(tasksAPI.requestWorkspaceChanges).toHaveBeenCalledWith(1, 'Also handle tag lists', 7);
      expect(tasksAPI.retry).toHaveBeenCalledWith(1, expect.objectContaining({
        retry_intent: 'request_changes', source_task_execution_id: 7,
      }));
    } finally { await view.unmount(); }
  });

  it('an unresolved publication offers no review action and explains why (P50-CORE-20)', async () => {
    const view = await renderTaskDetail(product16Task, {
      ...product16ChangeSet,
      publication_unresolved: { task_execution_id: 9 },
    } as never);
    try {
      expect(view.container.textContent).toContain('Publication unresolved');
      const buttons = view.buttons();
      // P50-CORE-20-R1: no run that the Worker would refuse is offered either.
      for (const label of ['Accept Changes', 'Request Changes', 'Reject', 'Run Again', 'Run']) {
        expect(buttons).not.toContain(label);
      }
      expect(view.container.textContent).toContain('alone is not recovery');
    } finally { await view.unmount(); }
  });

  it('J: Reject uses the recorded execution identity', async () => {
    vi.spyOn(window, 'prompt').mockReturnValue('wrong approach');
    vi.mocked(tasksAPI.rejectChangeSet).mockResolvedValue({ data: {} } as never);
    const view = await renderTaskDetail(product16Task, product16ChangeSet);
    try {
      await view.click('Reject');
      expect(tasksAPI.rejectChangeSet).toHaveBeenCalledWith(1, {
        task_execution_id: product16ChangeSet.task_execution_id, note: 'wrong approach',
      });
    } finally { await view.unmount(); }
  });

  it.each([
    ['rejected', { workspace_status: 'changes_requested' }, { disposition: 'rejected' }],
    ['accepted', { workspace_status: 'promoted' }, { disposition: 'promoted' }],
    ['running retry', { status: 'running', workspace_status: 'not_created' }, {}],
  ])('E/F: a %s candidate gains no review authority', async (_label, taskPatch, changeSetPatch) => {
    const task = { ...product16Task, ...taskPatch } as Task;
    const changeSet = {
      ...product16ChangeSet,
      change_set: { ...product16ChangeSet.change_set, ...changeSetPatch },
    } as TaskExecutionChangeSetResponse;
    const view = await renderTaskDetail(task, changeSet);
    try {
      const buttons = view.buttons();
      expect(buttons).not.toContain('Accept Changes');
      expect(buttons).not.toContain('Request Changes');
      expect(buttons).not.toContain('Reject');
      if (_label === 'accepted') expect(view.container.textContent).toContain('Accepted');
      else expect(view.container.textContent).not.toContain('Accepted');
    } finally { await view.unmount(); }
  });

  it('G: a legacy subfolder workspace without a recorded candidate keeps Accept and Request Changes', async () => {
    const legacy = { ...product16Task, task_subfolder: 'task-1' } as Task;
    const empty = {
      ...product16ChangeSet,
      task_execution_id: null,
      change_set: { ...product16ChangeSet.change_set, changed_count: 0, modified_files: [], modified_count: 0 },
      review_decision: { ...product16ChangeSet.review_decision, held_for_review: false },
    } as unknown as TaskExecutionChangeSetResponse;
    const view = await renderTaskDetail(legacy, empty);
    try {
      expect(view.buttons()).toEqual(expect.arrayContaining(['Accept Changes', 'Request Changes']));
      expect(view.buttons()).not.toContain('Reject');
    } finally { await view.unmount(); }
  });
});

describe('Session task list status', () => {
  it('B/L: mixed held, accepted, failed and running tasks keep distinct labels', async () => {
    const session = { id: 1, project_id: 1, status: 'running', name: 's' } as unknown as Session;
    const tasks = [
      { ...product16Task, id: 1, title: 'held' },
      { ...product16Task, id: 2, title: 'accepted', workspace_status: 'promoted' },
      { ...product16Task, id: 3, title: 'failed', status: 'failed', workspace_status: 'not_created' },
      { ...product16Task, id: 4, title: 'running', status: 'running', workspace_status: 'not_created' },
      { ...product16Task, id: 5, title: 'finished', workspace_status: 'not_created' },
    ] as Task[];
    const container = document.createElement('div');
    document.body.appendChild(container);
    const root = createRoot(container);
    await act(async () => {
      root.render(<MemoryRouter><SessionTasksPanel actionButtons={null} formatDateTime={(v) => v ?? ''} session={session} tasks={tasks} /></MemoryRouter>);
    });
    try {
      const rows = Array.from(container.querySelectorAll('.rounded-xl'));
      // The run-state badge is the only span carrying a description title.
      const labelFor = (title: string) =>
        rows.find((r) => r.querySelector('h3, a')?.textContent === title)!
          .querySelector('span[title]')!.textContent;
      expect(labelFor('held')).toBe('Needs Review');
      expect(labelFor('accepted')).toBe('Accepted');
      expect(labelFor('failed')).toBe('Failed');
      expect(labelFor('running')).toBe('Active');
      expect(labelFor('finished')).toBe('Completed');
    } finally {
      await act(async () => { root.unmount(); });
      container.remove();
    }
  });
});

describe('ProjectDetail Review Queue with the recorded candidate', () => {
  it('A/H/I: exposes Accept and Request Changes and queues the request_changes retry', async () => {
    const recordedChangeSet = product16ChangeSet;
    (projectsAPI.getById as Mock).mockResolvedValue({ data: { id: 1, name: 'blog-generator', branch: 'main', created_at: '2026-12-17T00:00:00Z', updated_at: '2026-12-17T00:00:00Z' } });
    (tasksAPI.getByProject as Mock).mockResolvedValue({ data: { items: [product16Task], page: 1, per_page: 25, total: 1, total_pages: 1, has_next: false, has_previous: false } });
    (tasksAPI.getById as Mock).mockResolvedValue({ data: product16Task });
    (sessionsAPI.getByProject as Mock).mockResolvedValue({ data: { items: [], page: 1, per_page: 25, total: 0, total_pages: 1, has_next: false, has_previous: false } });
    // The workspace-overview pending item is composed by the backend from the same latest Change Set.
    (projectsAPI.getWorkspaceOverview as Mock).mockResolvedValue({ data: {
      counts: { ready: 1 }, baseline: { exists: true, file_count: 0, promoted_task_count: 0, path: null },
      promoted_tasks: [], ready_task_ids: [1],
      pending_change_sets: [{
        task_id: 1, title: product16Task.title, workspace_status: 'ready',
        task_execution_id: recordedChangeSet.task_execution_id, recorded_at: recordedChangeSet.recorded_at,
        change_set: recordedChangeSet.change_set, review_decision: recordedChangeSet.review_decision,
      }],
    } });
    (tasksAPI.requestWorkspaceChanges as Mock).mockResolvedValue({ data: { ...product16Task, workspace_status: 'changes_requested' } });
    (tasksAPI.retry as Mock).mockResolvedValue({ data: {} });
    const view = await mount(<ProjectDetail />, '/projects/1?tab=review', '/projects/:projectId');
    try {
      expect(view.buttons()).toEqual(expect.arrayContaining(['Accept', 'Request Changes', 'Reject']));
      await view.click('Request Changes');
      const rerun = Array.from(view.container.querySelectorAll('input[type=checkbox]')).pop() as HTMLInputElement;
      expect(rerun.checked).toBe(false);
      await act(async () => { rerun.click(); });
      const textarea = Array.from(view.container.querySelectorAll('textarea')).pop()!;
      await act(async () => { setTextArea(textarea, 'Also handle tag lists'); });
      await view.click('Save Request');
      expect(tasksAPI.requestWorkspaceChanges).toHaveBeenCalledWith(1, 'Also handle tag lists');
      expect(tasksAPI.retry).toHaveBeenCalledWith(1, {
        execution_scope: 'new_session', create_new_session: true, retry_intent: 'request_changes',
      });
    } finally { await view.unmount(); }
  });
});

// P50-CORE-19-R1: the ProjectDetail accept dialog shows the complete deletion list and
// requires explicit confirmation before sending candidate-bound consent.
describe('ProjectDetail accept dialog with a deleting candidate', () => {
  it('T: Accept stays disabled until the listed deletions are confirmed', async () => {
    const candidate = {
      ...product16ChangeSet.change_set,
      deleted_files: ['old.py'],
      deleted_count: 1,
    };
    (projectsAPI.getById as Mock).mockResolvedValue({ data: { id: 1, name: 'blog-generator', branch: 'main', created_at: '2026-12-17T00:00:00Z', updated_at: '2026-12-17T00:00:00Z' } });
    (tasksAPI.getByProject as Mock).mockResolvedValue({ data: { items: [product16Task], page: 1, per_page: 25, total: 1, total_pages: 1, has_next: false, has_previous: false } });
    (tasksAPI.getById as Mock).mockResolvedValue({ data: product16Task });
    (sessionsAPI.getByProject as Mock).mockResolvedValue({ data: { items: [], page: 1, per_page: 25, total: 0, total_pages: 1, has_next: false, has_previous: false } });
    (projectsAPI.getWorkspaceOverview as Mock).mockResolvedValue({ data: {
      counts: { ready: 1 }, baseline: { exists: true, file_count: 0, promoted_task_count: 0, path: null },
      promoted_tasks: [], ready_task_ids: [1],
      pending_change_sets: [{
        task_id: 1, title: product16Task.title, workspace_status: 'ready',
        task_execution_id: product16ChangeSet.task_execution_id, recorded_at: product16ChangeSet.recorded_at,
        change_set: candidate, review_decision: product16ChangeSet.review_decision,
      }],
    } });
    (tasksAPI.getChangeSetDiff as Mock).mockResolvedValue({ data: deletionDiff });
    (tasksAPI.acceptWorkspace as Mock).mockResolvedValue({ status: 200, data: product16Task });
    const view = await mount(<ProjectDetail />, '/projects/1?tab=review', '/projects/:projectId');
    try {
      await view.click('Accept');
      expect(tasksAPI.getChangeSetDiff).toHaveBeenCalledWith(1, product16ChangeSet.task_execution_id);
      const text = view.container.textContent || '';
      expect(text).toContain('Accepting removes 1 file from the published project:');
      expect(text).toContain('old.py');
      const acceptButton = () => Array.from(view.container.querySelectorAll('button'))
        .find((b) => (b.textContent || '').trim() === 'Accept Changes') as HTMLButtonElement;
      expect(acceptButton().disabled).toBe(true);
      const checkbox = view.container.querySelector('input[type="checkbox"]') as HTMLInputElement;
      await act(async () => { checkbox.click(); });
      expect(acceptButton().disabled).toBe(false);
      await view.click('Accept Changes');
      expect(tasksAPI.acceptWorkspace).toHaveBeenCalledWith(1, {
        // The dialog pre-fills only a reviewer's own words; this note has none.
        note: undefined,
        task_execution_id: product16ChangeSet.task_execution_id,
        deletion_confirmation: {
          candidate_delta_identity: deletionDiff.identity.candidate_delta_identity,
          deleted_files: ['old.py'],
        },
      });
    } finally { await view.unmount(); }
  });
});
