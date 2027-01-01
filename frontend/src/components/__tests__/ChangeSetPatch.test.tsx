import { act } from 'react';
import { createRoot } from 'react-dom/client';
import { expect, it, vi } from 'vitest';

import { ChangeSetDiffView } from '@/components/ChangeSetDiffView';
import { changeSetPatch } from '@/lib/changeSetPatch';
import type { ChangeSetDiffFile, ChangeSetDiffResponse } from '@/types/api';
import completeDiff from './fixtures/p50_core18_r1_diff_complete.json';
import driftedDiff from './fixtures/p50_core18_r1_diff_drifted.json';

const recorded = completeDiff as unknown as ChangeSetDiffResponse;
const withFile = (file: Partial<ChangeSetDiffFile>, rest: Partial<ChangeSetDiffResponse> = {}) =>
  changeSetPatch({
    ...recorded,
    files: [{ path: 'a.py', change: 'modified', before: null, candidate: null, diff: null, limitation: null, ...file }],
    ...rest,
  });
const head = '--- baseline/a.py\n+++ candidate/a.py\n';

it('writes names that git applies, also for added and deleted files', () => {
  expect(withFile({ diff: `${head}@@ -1 +1 @@ in f()\n-a\n+b\n` }).patch).toBe(
    'diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ -1 +1 @@ in f()\n-a\n+b\n',
  );
  expect(withFile({ change: 'added', diff: `${head}@@ -0,0 +1 @@\n+b\n` }).patch).toBe(
    'diff --git a/a.py b/a.py\nnew file mode 100644\n--- /dev/null\n+++ b/a.py\n@@ -0,0 +1 @@\n+b\n',
  );
  expect(withFile({ change: 'deleted', diff: `${head}@@ -1 +0,0 @@\n-a\n` }).patch).toBe(
    'diff --git a/a.py b/a.py\ndeleted file mode 100644\n--- a/a.py\n+++ /dev/null\n@@ -1 +0,0 @@\n-a\n',
  );
  expect(withFile({ change: 'added', diff: '' }).patch).toBe('diff --git a/a.py b/a.py\nnew file mode 100644\n');
});

it('marks a last line without a newline, and takes no line that looks like a header for one', () => {
  expect(withFile({ diff: `${head}@@ -1,2 +1 @@\n--- x\n a` }).patch).toContain('\n--- x\n a\n\\ No newline at end of file\n');
});

it('gives no patch when a part of the change is missing or cannot be restored', () => {
  // Two lines without a newline between them, as the server writes them.
  expect(withFile({ diff: `${head}@@ -1 +1 @@\n-a+b` })).toEqual({ patch: null, missing: ['a.py'] });
  expect(withFile({ diff: null, limitation: 'Binary content is not displayed.' }).missing).toEqual(['a.py']);
  expect(withFile({ diff: `${head}@@ -1 +1 @@\n-a\n+b\n` }, { files_omitted: 2 }).patch).toBeNull();
  expect(withFile({ path: 'a\nb', diff: `${head}@@ -1 +1 @@\n-a\n+b\n` }).patch).toBeNull();
});

async function view(diff: unknown) {
  const container = document.createElement('div');
  const root = createRoot(container);
  await act(async () => { root.render(<ChangeSetDiffView diff={diff as ChangeSetDiffResponse} />); });
  return { container, button: container.querySelector('button'), end: () => act(() => root.unmount()) };
}

it('saves the recorded change under the name of its attempt', async () => {
  let saved: Blob | undefined;
  let name = '';
  const create = vi.fn((blob: Blob) => { saved = blob; return 'blob:x'; });
  vi.stubGlobal('URL', Object.assign(URL, { createObjectURL: create, revokeObjectURL: vi.fn() }));
  vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(function (this: HTMLAnchorElement) { name = this.download; });
  const { container, button, end } = await view(recorded);
  expect(container.textContent).toContain('It accepts and publishes nothing.');
  await act(async () => { button!.click(); });
  expect(name).toBe(`task-${recorded.task_id}-execution-${recorded.task_execution_id}.patch`);
  expect(saved!.size).toBe(new Blob([changeSetPatch(recorded).patch!]).size);
  await end();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

it('offers no download for an incomplete change and says which file prevents it', async () => {
  const { container, button, end } = await view(driftedDiff);
  expect(button).toBeNull();
  expect(container.textContent).toContain('No patch: the change cannot be copied completely (');
  await end();
});
