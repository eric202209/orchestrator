import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi, type Mock } from 'vitest';
import { MemoryRouter } from 'react-router-dom';

import TasksList from '@/pages/TasksList';
import { projectsAPI, tasksAPI } from '@/api/client';

vi.mock('@/api/client', () => ({
  tasksAPI: { getAll: vi.fn() },
  projectsAPI: { getById: vi.fn() },
}));

const makeTask = (id: number, title: string, projectId = 901) => ({
  id,
  title,
  project_id: projectId,
  status: 'pending',
  created_at: '2026-06-27T00:00:00Z',
});

const makePage = (tasks: ReturnType<typeof makeTask>[]) => ({
  data: {
    items: tasks,
    page: 1,
    per_page: 25,
    total: tasks.length,
    total_pages: 1,
    has_next: false,
    has_previous: false,
  },
});

/** An answer that arrives when the test says so. */
function deferred() {
  let resolve!: (value: unknown) => void;
  let reject!: (reason: unknown) => void;
  const promise = new Promise((res, rej) => { resolve = res; reject = rej; });
  return { promise, resolve, reject };
}

let container: HTMLDivElement;
let root: Root;

beforeEach(() => {
  (tasksAPI.getAll as Mock).mockResolvedValue(makePage([makeTask(1, 'Alpha')]));
  (projectsAPI.getById as Mock).mockImplementation((id: number) =>
    Promise.resolve({ data: { id, name: `Project ${id}` } }),
  );
  container = document.createElement('div');
  document.body.appendChild(container);
  root = createRoot(container);
});

afterEach(() => {
  act(() => { root.unmount(); });
  container.remove();
  vi.resetAllMocks();
});

async function render() {
  await act(async () => {
    root.render(<MemoryRouter initialEntries={['/tasks']}><TasksList /></MemoryRouter>);
  });
}

const searchField = () => container.querySelector('input')!;

async function type(value: string) {
  const input = searchField();
  await act(async () => {
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!.call(input, value);
    input.dispatchEvent(new Event('input', { bubbles: true }));
  });
}

async function press(label: string) {
  await act(async () => {
    Array.from(container.querySelectorAll('button'))
      .find((button) => button.textContent?.startsWith(label))!
      .click();
  });
}

describe('TasksList — search', () => {
  it('keeps heading, filters and the focused field while results load', async () => {
    await render();
    const field = searchField();
    field.focus();
    (tasksAPI.getAll as Mock).mockReturnValue(deferred().promise);
    await type('b');
    await type('be');

    expect(searchField()).toBe(field);
    expect(document.activeElement).toBe(field);
    expect(field.value).toBe('be');
    expect(container.querySelector('h1')).not.toBeNull();
    expect(container.textContent).toContain('Needs Review');
    expect(container.textContent).not.toContain('Alpha');
  });

  it('ignores an answer to an earlier search that arrives last', async () => {
    await render();
    const earlier = deferred();
    const latest = deferred();
    (tasksAPI.getAll as Mock)
      .mockReturnValueOnce(earlier.promise)
      .mockReturnValueOnce(latest.promise);
    await type('b');
    await type('be');
    await act(async () => { latest.resolve(makePage([makeTask(3, 'Beta')])); });
    await act(async () => { earlier.resolve(makePage([makeTask(2, 'Bravo')])); });

    expect(container.textContent).toContain('Beta');
    expect(container.textContent).not.toContain('Bravo');
  });

  it.each(['resolve', 'reject'] as const)(
    'keeps loading until the last search has answered, also when an earlier one %ss',
    async (outcome) => {
      vi.spyOn(console, 'error').mockImplementation(() => undefined);
      await render();
      const earlier = deferred();
      const latest = deferred();
      (tasksAPI.getAll as Mock)
        .mockReturnValueOnce(earlier.promise)
        .mockReturnValueOnce(latest.promise);
      await type('b');
      await type('be');
      await act(async () => { earlier[outcome](makePage([makeTask(2, 'Bravo')])); });

      expect(container.textContent).not.toContain('Alpha');
      expect(container.textContent).not.toContain('Bravo');
      expect(container.textContent).not.toContain('No matching tasks');

      await act(async () => { latest.resolve(makePage([makeTask(3, 'Beta')])); });
      expect(container.textContent).toContain('Beta');
    },
  );

  it('ignores an answer that belongs to another filter', async () => {
    await render();
    const failed = deferred();
    (tasksAPI.getAll as Mock).mockReturnValueOnce(failed.promise);
    await press('Failed');
    (tasksAPI.getAll as Mock).mockResolvedValue(makePage([makeTask(3, 'Beta')]));
    await press('Done');
    await act(async () => { failed.resolve(makePage([makeTask(2, 'Bravo')])); });

    expect(tasksAPI.getAll).toHaveBeenLastCalledWith(expect.objectContaining({ status: 'done' }));
    expect(container.textContent).toContain('Beta');
    expect(container.textContent).not.toContain('Bravo');
  });
});

describe('TasksList — project names', () => {
  it('shows the project of every row', async () => {
    (tasksAPI.getAll as Mock).mockResolvedValue(
      makePage([makeTask(1, 'Alpha', 901), makeTask(2, 'Beta', 902), makeTask(3, 'Gamma', 901)]),
    );
    await render();
    const rows = Array.from(container.querySelectorAll('a')).map((row) => row.textContent);
    expect(rows[0]).toContain('Project 901');
    expect(rows[1]).toContain('Project 902');
    expect(rows[2]).toContain('Project 901');
    expect(projectsAPI.getById).toHaveBeenCalledTimes(2);
  });

  it('shows a name that was still loading when the rows changed', async () => {
    const slow = deferred();
    (projectsAPI.getById as Mock).mockImplementation((id: number) =>
      id === 901 ? slow.promise : Promise.resolve({ data: { id, name: `Project ${id}` } }),
    );
    await render();
    (tasksAPI.getAll as Mock).mockResolvedValue(
      makePage([makeTask(1, 'Alpha', 901), makeTask(2, 'Beta', 902)]),
    );
    await type('a');
    await act(async () => { slow.resolve({ data: { id: 901, name: 'Project 901' } }); });
    expect(container.textContent).toContain('Project 901');
    expect(container.textContent).toContain('Project 902');
  });

  it('does not hold back the other names while one is slow', async () => {
    (projectsAPI.getById as Mock).mockImplementation((id: number) =>
      id === 901 ? deferred().promise : Promise.resolve({ data: { id, name: `Project ${id}` } }),
    );
    (tasksAPI.getAll as Mock).mockResolvedValue(
      makePage([makeTask(1, 'Alpha', 901), makeTask(2, 'Beta', 902)]),
    );
    await render();
    expect(container.textContent).toContain('Project 902');
  });

  it('still shows the Tasks when a name cannot be loaded', async () => {
    (projectsAPI.getById as Mock).mockRejectedValue(new Error('not found'));
    await render();
    expect(container.textContent).toContain('Alpha');
  });
});
