import type { ChangeSetDiffResponse } from '@/types/api';

const CHANGE_LABEL: Record<string, string> = {
  added: 'Added',
  modified: 'Modified',
  deleted: 'Deleted',
};

const lineClass = (line: string) => {
  if (line.startsWith('+++') || line.startsWith('---')) return 'text-slate-500';
  if (line.startsWith('@@')) return 'text-sky-300';
  if (line.startsWith('+')) return 'bg-emerald-500/10 text-emerald-200';
  if (line.startsWith('-')) return 'bg-red-500/10 text-red-200';
  return 'text-slate-300';
};

/** Read-only content diff of one recorded candidate. Content renders as text. */
export function ChangeSetDiffView({ diff }: { diff: ChangeSetDiffResponse }) {
  return (
    <div className="space-y-3">
      <p className="text-xs text-slate-400">
        Execution {diff.task_execution_id}
        {diff.change_set_id != null ? ` · change set ${diff.change_set_id}` : ''}
        {' · '}
        {diff.status === 'complete'
          ? 'Complete diff against the baseline this candidate was built from.'
          : 'Incomplete: some content cannot be shown. See the notes below.'}
      </p>
      {!diff.identity.verified && (
        <p className="rounded border border-amber-500/30 bg-amber-500/10 p-2 text-xs text-amber-100">
          The candidate's identity could not be verified against its accepted plan
          {diff.identity.refusal ? ` (${diff.identity.refusal.replace(/_/g, ' ')})` : ''}.
        </p>
      )}
      {diff.files.map((file) => (
        <div
          key={`${file.change}-${file.path}`}
          className="overflow-hidden rounded-md border border-[color:var(--oc-border-soft)]"
        >
          <div className="flex items-center gap-2 border-b border-[color:var(--oc-border-soft)] bg-[color:var(--oc-surface-deep)] px-3 py-1.5">
            <span className="text-[11px] uppercase tracking-wide text-slate-500">
              {CHANGE_LABEL[file.change] || file.change}
            </span>
            <span className="truncate font-mono text-xs text-slate-200">{file.path}</span>
          </div>
          {file.limitation && (
            <p className="border-b border-[color:var(--oc-border-soft)] px-3 py-1.5 text-xs text-amber-200">
              {file.limitation}
            </p>
          )}
          {file.diff ? (
            <pre className="max-h-96 overflow-auto bg-[color:var(--oc-shell)] py-1 font-mono text-xs leading-5">
              {file.diff.split('\n').map((line, index) => (
                <div key={index} className={`px-3 ${lineClass(line)}`}>
                  {line || ' '}
                </div>
              ))}
            </pre>
          ) : (
            !file.limitation && (
              <p className="px-3 py-1.5 text-xs text-slate-500">No content difference.</p>
            )
          )}
        </div>
      ))}
      {diff.files_omitted > 0 && (
        <p className="text-xs text-amber-200">
          {diff.files_omitted} more file{diff.files_omitted === 1 ? '' : 's'} not shown (limit{' '}
          {diff.limits.max_files} files).
        </p>
      )}
    </div>
  );
}
