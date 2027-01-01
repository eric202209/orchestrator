import type { ChangeSetDiffFile, ChangeSetDiffResponse } from '@/types/api';

const HUNK = /^@@ -\d+(?:,(\d+))? \+\d+(?:,(\d+))? @@/;
const NO_NEWLINE = '\\ No newline at end of file\n';

/**
 * The hunks of a displayed diff, or null if they are not exactly what their
 * headers count. The server writes no mark for a file that ends without a
 * newline: at the end of the text it is added here, anywhere else two lines
 * have run together and the change cannot be restored from the text.
 */
function patchHunks(diff: string): string | null {
  const open = !diff.endsWith('\n');
  const lines = (open ? diff : diff.slice(0, -1)).split('\n').slice(2);
  let before = 0;
  let after = 0;
  for (const line of lines) {
    const header = before === 0 && after === 0 ? HUNK.exec(line) : null;
    if (header) {
      before = Number(header[1] ?? 1);
      after = Number(header[2] ?? 1);
    } else if (line.startsWith(' ')) {
      before -= 1;
      after -= 1;
    } else if (line.startsWith('-')) {
      before -= 1;
    } else if (line.startsWith('+')) {
      after -= 1;
    } else {
      return null;
    }
    if (before < 0 || after < 0) return null;
  }
  if (lines.length === 0 || before !== 0 || after !== 0) return null;
  return lines.join('\n') + '\n' + (open ? NO_NEWLINE : '');
}

function patchFile(file: ChangeSetDiffFile): string | null {
  // Git quotes such names in a way of its own.
  // eslint-disable-next-line no-control-regex
  if (file.diff === null || /[\u0000-\u001f"\\\u007f-\uffff]/.test(file.path)) return null;
  const from = `a/${file.path}`;
  const to = `b/${file.path}`;
  const mode = { added: 'new file mode 100644\n', deleted: 'deleted file mode 100644\n', modified: '' }[file.change];
  const head = `diff --git ${from} ${to}\n${mode}`;
  // An added or deleted file without content has no hunks.
  if (file.diff === '') return file.change === 'modified' ? '' : head;
  const hunks = patchHunks(file.diff);
  if (hunks === null) return null;
  // The tab ends a name that contains spaces.
  const end = file.path.includes(' ') ? '\t\n' : '\n';
  return (
    head +
    `--- ${file.change === 'added' ? '/dev/null\n' : from + end}` +
    `+++ ${file.change === 'deleted' ? '/dev/null\n' : to + end}` +
    hunks
  );
}

/** A patch for `git apply` with every recorded change, or the paths that prevent a complete one. */
export function changeSetPatch(diff: ChangeSetDiffResponse): { patch: string | null; missing: string[] } {
  const files = diff.files.map((file) => ({ path: file.path, text: patchFile(file) }));
  const missing = files.filter((file) => file.text === null).map((file) => file.path);
  const patch = files.map((file) => file.text).join('');
  return { patch: missing.length || diff.files_omitted || !patch ? null : patch, missing };
}
