import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { MemoryRouter, Route, Routes } from 'react-router-dom';
import { projectsAPI, sessionsAPI, tasksAPI } from '@/api/client';
import SessionDetail from '@/pages/SessionDetail';

const diagnostics = [
  'getDecisionTimeline',
  'getSessionDivergenceCompare',
  'getReplay',
  'getKnowledgeUsage',
] as const;

let container: HTMLDivElement;
let root: Root;

const open = async (status: string, state?: unknown) => {
  const reply = (data: unknown) => Promise.resolve({ data, status: 200 }) as never;
  for (const name of Object.keys(sessionsAPI) as Array<keyof typeof sessionsAPI>) {
    vi.spyOn(sessionsAPI, name as never).mockImplementation((() => reply(null)) as never);
  }
  vi.mocked(sessionsAPI.getById).mockImplementation(() =>
    reply({ id: 7, project_id: 1, name: 's', status, execution_mode: 'automatic', created_at: '2026-01-01T10:00:00', orchestration_state: state })
  );
  vi.mocked(sessionsAPI.getLogs).mockImplementation(() => reply({ logs: [{ id: 1, message: 'hello', level: 'INFO' }] }));
  vi.mocked(sessionsAPI.getDecisionTimeline).mockImplementation(() => reply({ events: [] }));
  vi.mocked(sessionsAPI.getKnowledgeUsage).mockImplementation(() => reply({ phases: {} }));
  vi.mocked(sessionsAPI.getLogsStream).mockRejectedValue(new Error('no stream'));
  vi.spyOn(tasksAPI, 'getByProject').mockImplementation(() => reply([]));
  vi.spyOn(projectsAPI, 'getById').mockImplementation(() => reply({ id: 1, name: 'p' }));
  await act(async () => {
    root.render(
      <MemoryRouter initialEntries={['/sessions/7']}>
        <Routes><Route path="/sessions/:sessionId" element={<SessionDetail />} /></Routes>
      </MemoryRouter>
    );
  });
};
const press = async (words: string) => {
  const button = Array.from(container.querySelectorAll('button')).find((b) => b.textContent?.trim().startsWith(words));
  expect(button, words).toBeDefined();
  await act(async () => { button!.click(); });
};

beforeEach(() => {
  Element.prototype.scrollTo = () => undefined; // not in jsdom
  vi.spyOn(console, 'log').mockImplementation(() => undefined);
  vi.spyOn(console, 'error').mockImplementation(() => undefined);
  container = document.createElement('div');
  document.body.appendChild(container);
  root = createRoot(container);
});
afterEach(() => {
  vi.useRealTimers();
  act(() => root.unmount());
  container.remove();
  vi.restoreAllMocks();
});

const wait = (ms: number) => act(async () => { await vi.advanceTimersByTimeAsync(ms); });
const show = async (hidden: boolean) => {
  vi.spyOn(document, 'hidden', 'get').mockReturnValue(hidden);
  await act(async () => { document.dispatchEvent(new Event('visibilitychange')); });
};
const asked = () => vi.mocked(sessionsAPI.getById).mock.calls.length;

it.each([
  ['running', 12],
  ['awaiting_input', 12],
  ['pending', 12],
  ['completed', 2],
  ['failed', 2],
  ['stopped', 2],
  ['paused', 2],
])('refreshes a %s Session %i times a minute, and never in a hidden tab', async (status, times) => {
  vi.useFakeTimers();
  await open(status);
  const opened = asked();
  const checkpoints = vi.mocked(sessionsAPI.listCheckpoints).mock.calls.length;
  await wait(60_000);
  expect(asked() - opened).toBe(times);
  expect(sessionsAPI.listCheckpoints).toHaveBeenCalledTimes(checkpoints);

  await show(true);
  const hidden = asked();
  await wait(60_000);
  expect(asked()).toBe(hidden);
  await show(false);
  expect(asked()).toBe(hidden + 1);
});

it('keeps the short interval while the product will continue by itself', async () => {
  vi.useFakeTimers();
  await open('failed', { continuation_pending: true, allowed_actions: [] });
  const opened = asked();
  await wait(60_000);
  expect(asked() - opened).toBe(12);
});

it('loads the timeline when its tab is opened, not before', async () => {
  await open('completed');
  expect(sessionsAPI.getNarrativeTimeline).not.toHaveBeenCalled();
  await press('Timeline');
  expect(sessionsAPI.getNarrativeTimeline).toHaveBeenCalledTimes(1);
});

it('says when the page could not be updated, until it can', async () => {
  vi.useFakeTimers();
  await open('running');
  const works = vi.mocked(sessionsAPI.getById).getMockImplementation()!;
  vi.mocked(sessionsAPI.getById).mockRejectedValue({ code: 'ERR_NETWORK' });
  await wait(5_000);
  expect(container.querySelector('[role=alert]')?.textContent).toContain('may be out of date');
  vi.mocked(sessionsAPI.getById).mockImplementation(works);
  await wait(5_000);
  expect(container.querySelector('[role=alert]')).toBeNull();
});

it('shows why an action was refused and keeps the true state', async () => {
  const said = vi.spyOn(window, 'alert').mockImplementation(() => undefined);
  await open('running');
  vi.mocked(sessionsAPI.pause).mockRejectedValue({ response: { data: { detail: 'Session is not running' } } });
  const before = asked();
  await press('Pause');
  expect(said).toHaveBeenCalledWith('Session is not running');
  expect(asked()).toBe(before + 1);
});

it('can force a stop while another action hangs', async () => {
  await open('running');
  vi.mocked(sessionsAPI.pause).mockReturnValue(new Promise(() => undefined) as never);
  await press('Pause');
  await press('Force Stop');
  expect(sessionsAPI.stop).toHaveBeenCalledWith(7, true);
});

it('loads the diagnostics when their panel is opened, not before', async () => {
  await open('completed');
  for (const name of diagnostics) expect(sessionsAPI[name], name).not.toHaveBeenCalled();
  expect(sessionsAPI.getSessionDispatchWatchdog).not.toHaveBeenCalled();

  await press('Timeline');
  const panel = Array.from(container.querySelectorAll('details')).find((d) => d.textContent?.includes('Diagnostics'))!;
  await act(async () => {
    panel.open = true;
    panel.dispatchEvent(new Event('toggle'));
  });
  for (const name of diagnostics) expect(sessionsAPI[name], name).toHaveBeenCalledTimes(1);
});

it('still asks the dispatch watchdog for a running Session, which raises its alert', async () => {
  await open('running');
  expect(sessionsAPI.getSessionDispatchWatchdog).toHaveBeenCalled();
});

it('does not reload the Session when the log view changes', async () => {
  await open('completed');
  await press('Logs');
  const before = vi.mocked(sessionsAPI.getById).mock.calls.length;
  const view = Array.from(container.querySelectorAll('select')).slice(-1)[0];
  await act(async () => {
    view.value = 'oldest';
    view.dispatchEvent(new Event('change', { bubbles: true }));
  });
  expect(view.value).toBe('oldest');
  expect(sessionsAPI.getById).toHaveBeenCalledTimes(before);
});
