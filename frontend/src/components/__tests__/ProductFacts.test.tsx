import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { settingsAPI } from '@/api/client';
import { FailingTests } from '@/components/FailingTests';
import { RuntimeForTasks } from '@/components/RuntimeForTasks';
import { SessionConnectionNotice, SessionStats } from '@/components/SessionDetailSections';
import type { AppSettings, Session } from '@/types/api';

let container: HTMLDivElement;
let root: Root;

beforeEach(() => {
  container = document.createElement('div');
  root = createRoot(container);
});
afterEach(() => act(() => root.unmount()));

const text = (element: React.ReactElement): string => {
  act(() => root.render(element));
  return container.textContent ?? '';
};

describe('RuntimeForTasks', () => {
  const roles = [
    { label: 'Planning', backend: 'Server A', model: 'model-a', configured: true, problem: null },
    { label: 'Execution', backend: null, model: null, configured: false, problem: 'EXECUTION_MODEL is missing' },
  ];

  it('shows what each kind of work uses and why it cannot run', () => {
    const shown = text(
      <RuntimeForTasks
        system={{
          runtime_roles: roles,
          generated_code_execution: { status: 'unavailable', action: 'Connect it.' },
        } as unknown as AppSettings['system']}
      />
    );
    expect(shown).toContain('model-a • Server A');
    expect(shown).toContain('Cannot run: EXECUTION_MODEL is missing');
    expect(shown).toContain('Not set up');
    expect(shown).toContain('Connect it.');
  });

  it('asks the servers only when the user wants it, and says what was observed', async () => {
    const check = vi.spyOn(settingsAPI, 'checkModelServers').mockResolvedValue({
      data: { roles: [{ label: 'Planning', status: 'model_missing' }] },
    } as never);
    text(
      <RuntimeForTasks
        system={{
          runtime_roles: roles,
          generated_code_execution: { status: 'configured', action: '' },
        } as unknown as AppSettings['system']}
      />
    );
    expect(check).not.toHaveBeenCalled();
    const button = Array.from(container.querySelectorAll('button')).find((b) => b.textContent === 'Check servers');
    await act(async () => { button!.click(); });
    expect(container.textContent).toContain('does not offer this model');
    expect(container.textContent).not.toMatch(/ready/i);
    check.mockRejectedValue(new Error('no'));
    await act(async () => { button!.click(); });
    expect(container.textContent).toContain('The check could not be made');
    expect(container.textContent).not.toContain('does not offer this model');
  });
});

const session = (fields: Partial<Session>) =>
  ({
    status: 'stopped',
    started_at: '2026-01-01T10:00:00',
    execution_mode: 'automatic',
    ...fields,
  }) as Session;

describe('Session facts after Stop, Start, Pause and Resume', () => {
  const stats = (fields: Partial<Session>) =>
    text(<SessionStats formatDateTime={(v) => String(v)} session={session(fields)} tasksCount={1} />);

  it('ignores the end of an earlier run', () => {
    const shown = stats({
      status: 'paused',
      stopped_at: '2026-01-01T09:00:00',
      paused_at: '2026-01-01T10:00:06',
    });
    expect(shown).toContain('6s');
    expect(shown).toContain('Paused2026-01-01T10:00:06');
    expect(shown).not.toContain('09:00:00');
  });

  it('shows no end while running', () => {
    expect(stats({ status: 'running', stopped_at: '2026-01-01T10:00:09' })).not.toContain('Ended');
  });

  it('offers Resume only where the backend does', () => {
    const notice = (allowed_actions: string[]) =>
      text(
        <SessionConnectionNotice
          checkpointCount={1}
          session={session({ orchestration_state: { allowed_actions } as Session['orchestration_state'] })}
          wsConnected={false}
        />
      );
    expect(notice(['start_session'])).not.toContain('Resume is available');
    expect(notice(['resume_session'])).toContain('Resume is available');
  });
});

describe('FailingTests', () => {
  it('states what was observed and leaves the conclusion to the user', () => {
    const tests = Array.from({ length: 7 }, (_, i) => `t.py::test_${i}`);
    const shown = text(<FailingTests failing={{ tests, check_passed_before: true }} />);
    expect(shown).toContain('t.py::test_4');
    expect(shown).toContain('and 2 more');
    expect(shown).toContain('passed before the change');
    expect(text(<FailingTests failing={{ tests, check_passed_before: false }} />)).not.toContain(
      'passed before'
    );
  });
});
