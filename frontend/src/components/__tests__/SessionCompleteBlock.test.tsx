import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it } from 'vitest';
import { MemoryRouter } from 'react-router-dom';

import { SessionCompleteBlock, SessionDigestPanel } from '@/components/SessionDetailSections';

// ── test harness ──────────────────────────────────────────────────────────────

let container: HTMLDivElement;
let root: Root;

beforeEach(() => {
  container = document.createElement('div');
  document.body.appendChild(container);
  root = createRoot(container);
});

afterEach(() => {
  act(() => { root.unmount(); });
  container.remove();
});

type BlockProps = React.ComponentProps<typeof SessionCompleteBlock>;

function render(props: BlockProps) {
  act(() => {
    root.render(
      <MemoryRouter>
        <SessionCompleteBlock {...props} />
      </MemoryRouter>,
    );
  });
}

// ── completed session ─────────────────────────────────────────────────────────

describe('SessionCompleteBlock — completed session', () => {
  it('shows "Session complete" heading', () => {
    render({ reviewCount: 0, projectId: 1 });
    expect(container.textContent).toContain('Session complete');
  });

  it('shows Review Queue link when reviewCount > 0', () => {
    render({ reviewCount: 3, projectId: 1 });
    expect(container.textContent).toContain('Review Queue');
    expect(container.textContent).toContain('3 task outputs');
  });

  it('shows singular "task output" when reviewCount is 1', () => {
    render({ reviewCount: 1, projectId: 1 });
    expect(container.textContent).toContain('Review Queue');
    expect(container.textContent).toContain('1 task output');
  });

  it('hides Review Queue link when reviewCount is 0', () => {
    render({ reviewCount: 0, projectId: 1 });
    expect(container.textContent).not.toContain('Review Queue');
  });

  it('shows "Check system health"', () => {
    render({ reviewCount: 0, projectId: 1 });
    expect(container.textContent).toContain('Check system health');
  });

  it('shows "Start next session" when projectId is provided', () => {
    render({ reviewCount: 0, projectId: 42 });
    expect(container.textContent).toContain('Start next session');
  });

  it('shows "Return to Sessions" instead of start-next-session when projectId is null', () => {
    render({ reviewCount: 0, projectId: null });
    expect(container.textContent).not.toContain('Start next session');
    expect(container.textContent).toContain('Return to Sessions');
  });

  it('shows "Return to Sessions" instead of start-next-session when projectId is undefined', () => {
    render({ reviewCount: 0 });
    expect(container.textContent).not.toContain('Start next session');
    expect(container.textContent).toContain('Return to Sessions');
  });

  it('does not show "Return to Sessions" when projectId available', () => {
    render({ reviewCount: 0, projectId: 1 });
    expect(container.textContent).not.toContain('Return to Sessions');
  });

});

describe('SessionDigestPanel — verification limitation', () => {
  it('shows insufficient task-specific evidence as blocked review evidence', () => {
    render({
      reviewCount: 0,
      projectId: 1,
    });
    act(() => {
      root.render(
        <SessionDigestPanel
          loading={false}
          onGenerate={() => undefined}
          digest={{
            session_id: 1,
            session_name: 'session',
            session_status: 'completed',
            generated_at: '2026-01-01T00:00:00Z',
            summary: 'Completed',
            tasks_total: 1,
            tasks_completed: 1,
            tasks_failed: 0,
            changed_files: ['app.py'],
            why_stopped: 'Completed',
            preserved: {
              completed_tasks_checkpointed: true,
              conversation_history_resumable: true,
              failed_task_rolled_back: true,
              remaining_plan_intact: true,
            },
            last_checkpoint_id: null,
            last_checkpoint_age_minutes: null,
            next_actions: [],
            command_quality: 'regression_test',
            verification_insufficient: true,
          }}
        />,
      );
    });
    const button = container.querySelector('button');
    expect(button).not.toBeNull();
    act(() => { button!.click(); });
    expect(container.textContent).toContain('Verification blocked');
    expect(container.textContent).toContain('Task-specific behavioral evidence is insufficient');
    expect(container.textContent).toContain('candidate remains available for operator review');
  });
});

// ── Review Queue terminology ──────────────────────────────────────────────────

describe('SessionCompleteBlock — Review Queue terminology', () => {
  it('uses "Review Queue" not "Tasks"', () => {
    render({ reviewCount: 2, projectId: 1 });
    expect(container.textContent).toContain('Review Queue');
    expect(container.textContent).not.toContain('Tasks —');
  });
});
