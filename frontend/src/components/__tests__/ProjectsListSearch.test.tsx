import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi, type Mock } from 'vitest';

import ProjectsList from '@/pages/ProjectsList';
import { projectsAPI } from '@/api/client';

vi.mock('@/api/client', () => ({
  projectsAPI: { getAll: vi.fn(), create: vi.fn(), update: vi.fn(), delete: vi.fn() },
  tasksAPI: { getAll: () => Promise.resolve({ data: [] }) },
}));

interface Query { page: number; per_page: number; search?: string }

/** A server with these projects, newest first. */
let names: string[];
const answer = ({ page, per_page, search = '' }: Query) => {
  const found = names.filter((name) => name.toLowerCase().includes(search.toLowerCase()));
  const total_pages = Math.max(1, Math.ceil(found.length / per_page));
  return {
    data: {
      items: found.slice((page - 1) * per_page, page * per_page).map((name) => ({
        id: 1 + Number(name.match(/\d+/)?.[0] ?? 900), name, branch: 'main', created_at: '2026-06-27T00:00:00Z',
      })),
      page, per_page, total: found.length, total_pages, has_next: page < total_pages, has_previous: page > 1,
    },
  };
};
const numbered = (count: number) =>
  Array.from({ length: count }, (_, i) => `Project ${String(count - 1 - i).padStart(3, '0')}`);

function deferred() {
  let resolve!: (value: unknown) => void;
  let reject!: (reason: unknown) => void;
  const promise = new Promise((res, rej) => { resolve = res; reject = rej; });
  return { promise, resolve, reject };
}

let container: HTMLDivElement;
let root: Root;

beforeEach(() => {
  names = numbered(60);
  (projectsAPI.getAll as Mock).mockImplementation((query: Query) => Promise.resolve(answer(query)));
  vi.spyOn(window, 'alert').mockImplementation(() => undefined);
  vi.spyOn(window, 'confirm').mockReturnValue(true);
  vi.spyOn(console, 'error').mockImplementation(() => undefined);
  container = document.createElement('div');
  document.body.appendChild(container);
  root = createRoot(container);
});

afterEach(() => {
  act(() => { root.unmount(); });
  container.remove();
  vi.restoreAllMocks();
  vi.resetAllMocks();
});

const text = () => container.textContent ?? '';
const shown = () => Array.from(container.querySelectorAll('h3')).map((title) => title.textContent);
const field = () => container.querySelector<HTMLInputElement>('input[placeholder="Search projects..."]')!;
const lastQuery = () => (projectsAPI.getAll as Mock).mock.lastCall![0] as Query;

async function render() {
  await act(async () => { root.render(<MemoryRouter><ProjectsList /></MemoryRouter>); });
}
async function type(input: HTMLInputElement, value: string) {
  await act(async () => {
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!.call(input, value);
    input.dispatchEvent(new Event('input', { bubbles: true }));
  });
}
async function press(label: string) {
  await act(async () => {
    Array.from(container.querySelectorAll('button'))
      .find((button) => button.textContent?.trim() === label || button.title === label)!
      .click();
  });
}

describe('ProjectsList — every project can be reached', () => {
  it('shows the total of the server and goes through all pages, newest first', async () => {
    await render();
    expect(text()).toContain('60 projects');
    expect(shown()[0]).toBe('Project 059');
    const seen = [...shown()];
    await press('Next');
    seen.push(...shown());
    await press('Next');
    seen.push(...shown());
    expect(seen).toEqual(names);
  });

  it('asks the server, from the first page on, and shows how many it found', async () => {
    await render();
    await press('Next');
    await type(field(), ' 00 ');
    expect(lastQuery()).toMatchObject({ page: 1, search: '00' });
    expect(shown()).toContain('Project 000');
    expect(text()).toContain('10 projects');
  });
});

describe('ProjectsList — while results load', () => {
  it('keeps the field, its text and focus, and shows no earlier rows', async () => {
    await render();
    const input = field();
    input.focus();
    (projectsAPI.getAll as Mock).mockReturnValue(deferred().promise);
    await type(input, 'sho');
    expect(field()).toBe(input);
    expect(document.activeElement).toBe(input);
    expect(input.value).toBe('sho');
    expect(shown()).toEqual([]);
    expect(text()).not.toContain('No matching projects');
  });

  it.each(['resolve', 'reject'] as const)('ignores an earlier search that %ss late', async (outcome) => {
    await render();
    const earlier = deferred();
    (projectsAPI.getAll as Mock).mockReturnValueOnce(earlier.promise);
    await type(field(), '0');
    await type(field(), '059');
    await act(async () => { earlier[outcome](answer({ page: 1, per_page: 24, search: '0' })); });
    expect(shown()).toEqual(['Project 059']);
    expect(text()).toContain('1 project');
  });

  it('does not show a failed search as an empty result, and can repeat it', async () => {
    await render();
    (projectsAPI.getAll as Mock).mockRejectedValueOnce(new Error('offline'));
    await type(field(), '059');
    expect(text()).toContain('Projects could not be loaded');
    expect(text()).not.toContain('No matching projects');
    await press('Try again');
    expect(shown()).toEqual(['Project 059']);
  });
});

describe('ProjectsList — nothing to show', () => {
  it('tells a search without a match from having no project', async () => {
    await render();
    await type(field(), 'zebra');
    expect(text()).toContain('No matching projects');
    expect(text()).not.toContain('No projects yet');
  });

  it('invites to create the first project', async () => {
    names = [];
    await render();
    expect(text()).toContain('No projects yet');
  });
});

describe('ProjectsList — changes during a search and on a later page', () => {
  it('shows a new project first, whatever was shown before', async () => {
    await render();
    await type(field(), 'Project');
    await press('Next');
    (projectsAPI.create as Mock).mockImplementation(({ name }: { name: string }) => {
      names = [name, ...names];
      return Promise.resolve({ data: { id: 901, name, branch: 'main', created_at: '2026-06-28T00:00:00Z' } });
    });
    await press('New Project');
    await type(container.querySelector<HTMLInputElement>('input[placeholder="My Project"]')!, 'Shop');
    await act(async () => {
      container.querySelector('form')!.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }));
    });
    expect(field().value).toBe('');
    expect(shown().slice(0, 2)).toEqual(['Shop', 'Project 059']);
    expect(text()).toContain('61 projects');
  });

  it('goes back a page when the last project of the last page is deleted', async () => {
    names = numbered(25);
    await render();
    await press('Next');
    expect(shown()).toEqual(['Project 000']);
    (projectsAPI.delete as Mock).mockImplementation(() => {
      names = names.slice(0, -1);
      return Promise.resolve({});
    });
    await press('Delete project');
    expect(projectsAPI.delete).toHaveBeenCalledWith(1);
    expect(shown()).toHaveLength(24);
    expect(text()).toContain('24 projects');
    expect(text()).not.toContain('No projects yet');
  });

  it('keeps a project that could not be deleted', async () => {
    await render();
    await type(field(), '059');
    (projectsAPI.delete as Mock).mockRejectedValue(new Error('busy'));
    await press('Delete project');
    expect(shown()).toEqual(['Project 059']);
  });

  it('does not bring rows of an earlier page back when a deletion fails late', async () => {
    await render();
    const deletion = deferred();
    (projectsAPI.delete as Mock).mockReturnValue(deletion.promise);
    await press('Delete project');
    await press('Next');
    const rows = shown();
    await act(async () => { deletion.reject(new Error('busy')); });
    expect(shown()).toEqual(rows);
  });

  it('renames a project on a later page, and restores the name when refused', async () => {
    names = numbered(25);
    await render();
    await press('Next');
    const rename = async (name: string) => {
      await press('Rename project');
      await type(container.querySelector<HTMLInputElement>('input.mb-2')!, name);
      await press('Save changes');
    };
    (projectsAPI.update as Mock).mockRejectedValueOnce(new Error('refused'));
    await rename('Shop');
    expect(projectsAPI.update).toHaveBeenCalledWith(1, { name: 'Shop' });
    await act(async () => {
      container.querySelector('input.mb-2')!.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }));
    });
    expect(shown()).toEqual(['Project 000']);

    (projectsAPI.update as Mock).mockResolvedValueOnce({
      data: { id: 1, name: 'Shop', branch: 'main', created_at: '2026-06-27T00:00:00Z' },
    });
    await rename('Shop');
    expect(shown()).toEqual(['Shop']);
  });
});
