// P51-PRODUCT-58: what the Task page says while a Task runs and after it failed.
import { act } from 'react';
import { createRoot } from 'react-dom/client';
import { MemoryRouter, Route, Routes } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { SessionRecoveryCard } from '@/components/SessionDetailSections';
import TaskDetail from '@/pages/TaskDetail';
import { projectsAPI, tasksAPI } from '@/api/client';
import type { SessionRecoveryContext, Task } from '@/types/api';
import product16 from './fixtures/p50_product16_held_candidate_api.json';

vi.mock('@/api/client', () => ({
  tasksAPI: {
    getById: vi.fn(), getChangeSet: vi.fn(), getChangeSetDiff: vi.fn(), retry: vi.fn(),
    withdraw: vi.fn(), acceptWorkspace: vi.fn(), requestWorkspaceChanges: vi.fn(), rejectChangeSet: vi.fn(),
  },
  projectsAPI: { getById: vi.fn() },
}));

beforeEach(() => { vi.useFakeTimers(); });
afterEach(() => { vi.useRealTimers(); vi.restoreAllMocks(); vi.clearAllMocks(); });

const attempt = {
  task_execution_id: 7, status: 'running', backend: 'openai_chat_completions', model: 'model-a',
  duration_seconds: null, model_requests: null, tokens_in: null, tokens_out: null,
  failure_explanation: null,
};
const running = {
  ...product16.task, status: 'running', workspace_status: 'not_created', promotion_note: null,
  current_step: 0, latest_attempt: attempt,
} as unknown as Task;
const failed = {
  ...running, status: 'failed', error_message: 'Invalid bounded debug repair output: no_content_change',
  latest_attempt: {
    ...attempt, status: 'failed', duration_seconds: 63.5, model_requests: 3, tokens_in: 10080, tokens_out: 2203,
    failure_explanation: 'A step or its check failed and could not be corrected automatically.',
  },
} as unknown as Task;
const noChanges = {
  task_id: 1, task_execution_id: null, recorded_at: null,
  change_set: { changed_count: 0, warning_flags: [], added_files: [], modified_files: [], deleted_files: [] },
};

async function mount(element: React.ReactElement) {
  const container = document.createElement('div');
  document.body.appendChild(container);
  const root = createRoot(container);
  await act(async () => { root.render(element); });
  return { container, unmount: async () => { await act(async () => { root.unmount(); }); container.remove(); } };
}

const page = (
  <MemoryRouter initialEntries={['/projects/1/tasks/1']}>
    <Routes><Route path="/projects/:projectId/tasks/:taskId" element={<TaskDetail />} /></Routes>
  </MemoryRouter>
);

describe('TaskDetail follows the attempt', () => {
  it('does not judge a stopped correction by the older change, and says what Run ignores', async () => {
    vi.mocked(tasksAPI.getById).mockResolvedValue({ data: {
      ...running, status: 'cancelled', promotion_note: 'Raise TypeError.',
      latest_attempt: { ...attempt, task_execution_id: 9999, status: 'cancelled', stopped_by_user: true },
    } } as never);
    vi.mocked(tasksAPI.getChangeSet).mockResolvedValue({ data: product16.change_set } as never);
    vi.mocked(projectsAPI.getById).mockResolvedValue({ data: { id: 1, name: 'p' } } as never);
    const { container, unmount } = await mount(page);
    expect(container.textContent).not.toContain('Needs Review');
    expect(container.textContent).toContain('does not follow this note');
    await unmount();
  });

  it('shows a running Task as running, then its end without a reload, and stops asking', async () => {
    vi.mocked(tasksAPI.getById).mockResolvedValue({ data: running } as never);
    vi.mocked(tasksAPI.getChangeSet).mockResolvedValue({ data: noChanges } as never);
    vi.mocked(projectsAPI.getById).mockResolvedValue({ data: { id: 1, name: 'p' } } as never);
    const view = await mount(page);
    try {
      expect(view.container.textContent).toContain('This Task is running');
      expect(view.container.textContent).toContain('Preparing the plan');
      expect(view.container.textContent).not.toContain('No file changes were recorded');

      vi.mocked(tasksAPI.getById).mockResolvedValue({ data: failed } as never);
      await act(async () => { await vi.advanceTimersByTimeAsync(5000); });
      const text = view.container.textContent || '';
      expect(text).toContain('A step or its check failed and could not be corrected automatically.');
      expect(text).toContain('Recorded detail: Invalid bounded debug repair output: no_content_change');
      expect(text).toContain('1 min 4 s · 3 model requests');
      expect(text).toContain('model-a');

      const asked = vi.mocked(tasksAPI.getById).mock.calls.length;
      await act(async () => { await vi.advanceTimersByTimeAsync(20000); });
      expect(vi.mocked(tasksAPI.getById).mock.calls.length).toBe(asked);
    } finally { await view.unmount(); }
  });
});

describe('TaskDetail withdrawal', () => {
  const waiting = { ...running, status: 'pending', latest_attempt: null } as unknown as Task;
  const choice = (container: HTMLElement) =>
    container.querySelector<HTMLSelectElement>('select[aria-label="Withdraw Task"]');

  beforeEach(() => {
    vi.mocked(tasksAPI.getChangeSet).mockResolvedValue({ data: noChanges } as never);
    vi.mocked(projectsAPI.getById).mockResolvedValue({ data: { id: 1, name: 'p' } } as never);
  });

  it('withdraws a Task that was never run, and does not show it as failed', async () => {
    vi.mocked(tasksAPI.getById).mockResolvedValue({ data: waiting } as never);
    vi.mocked(tasksAPI.withdraw).mockResolvedValue({ data: waiting } as never);
    vi.spyOn(window, 'prompt').mockReturnValue('in another checkout');
    const { container, unmount } = await mount(page);
    try {
      const message = 'Withdrawn: done outside Orchestrator. Orchestrator did not run or check it.';
      vi.mocked(tasksAPI.getById).mockResolvedValue({
        data: { ...waiting, status: 'cancelled', error_message: message },
      } as never);
      const select = choice(container)!;
      await act(async () => {
        select.value = 'completed_elsewhere';
        select.dispatchEvent(new Event('change', { bubbles: true }));
      });
      expect(tasksAPI.withdraw).toHaveBeenCalledWith(waiting.id, 'completed_elsewhere', 'in another checkout');
      expect(container.textContent).toContain(message);
      expect(container.textContent).toContain('Cancelled');
      expect(container.textContent).not.toMatch(/Failed|No file changes were recorded/);
      expect(choice(container)).toBeNull();
    } finally { await unmount(); }
  });

  it('changes nothing when the question is cancelled', async () => {
    vi.mocked(tasksAPI.getById).mockResolvedValue({ data: waiting } as never);
    vi.spyOn(window, 'prompt').mockReturnValue(null);
    const { container, unmount } = await mount(page);
    try {
      const select = choice(container)!;
      await act(async () => {
        select.value = 'no_longer_needed';
        select.dispatchEvent(new Event('change', { bubbles: true }));
      });
      expect(tasksAPI.withdraw).not.toHaveBeenCalled();
    } finally { await unmount(); }
  });

  it('is not offered for a Task that has an attempt', async () => {
    vi.mocked(tasksAPI.getById).mockResolvedValue({ data: { ...failed, status: 'pending' } } as never);
    const { container, unmount } = await mount(page);
    try { expect(choice(container)).toBeNull(); } finally { await unmount(); }
  });
});

describe('TaskDetail that cannot be loaded', () => {
  it.each([[502, 'This Task could not be loaded'], [404, 'Task not found']] as const)(
    'tells an unreachable server from a missing Task (%s)',
    async (status, words) => {
      vi.spyOn(console, 'error').mockImplementation(() => undefined);
      vi.mocked(tasksAPI.getById).mockRejectedValue({ response: { status } });
      const view = await mount(page);
      try { expect(view.container.textContent).toContain(words); } finally { await view.unmount(); }
    }
  );
});

describe('SessionRecoveryCard after a failure', () => {
  const context = (kept: boolean) => ({
    session_id: 1, session_name: 's', session_status: 'failed', stop_reasons: ['r'], stop_category: 'failed',
    last_checkpoint_id: null, last_checkpoint_age_minutes: null, branch: null,
    tasks: [{ task_id: 1, title: 't', status: 'failed', files_changed: [], repair_attempts: 1, committed: false, changes_kept: kept }],
    tasks_total: 1, tasks_completed: 0, tasks_failed: 1, tasks_not_started: 0,
    preserved: {
      completed_tasks_checkpointed: false, conversation_history_resumable: false,
      failed_task_rolled_back: !kept, failed_task_changes_kept: kept, remaining_plan_intact: false,
    },
    recommended_actions: [], source_note: '',
  } as unknown as SessionRecoveryContext);

  it.each([[true, 'kept for review, not published'], [false, 'none kept']] as const)(
    'says whether the changes were kept (%s) and never that they were rolled back',
    async (kept, words) => {
      const view = await mount(<SessionRecoveryCard context={context(kept)} loading={false} onAction={() => undefined} />);
      try {
        expect(view.container.textContent).toContain(words);
        expect(view.container.textContent).not.toMatch(/rolled back|paused because/);
      } finally { await view.unmount(); }
    }
  );

  it.each([[true, 'not finished · changes kept'], [false, 'not finished']] as const)(
    'does not call interrupted work "not started" (%s)',
    async (kept, words) => {
      const interrupted = context(kept);
      interrupted.tasks[0] = { ...interrupted.tasks[0], status: 'not_started', ended_early: true };
      const view = await mount(<SessionRecoveryCard context={interrupted} loading={false} onAction={() => undefined} />);
      try {
        expect(view.container.textContent).toContain(words);
        expect(view.container.textContent).not.toContain('not started');
      } finally { await view.unmount(); }
    }
  );
});
