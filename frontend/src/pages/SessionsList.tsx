import { LIVE_REFRESH_MS, refreshWhileVisible } from '@/lib/refresh';
import { describeSessionRuntime } from '@/lib/attemptFacts';
import { apiDate } from '@/lib/apiDate';
import { useState, useEffect, useCallback } from 'react';
import { Link, useSearchParams } from 'react-router-dom';
import { sessionsAPI, projectsAPI } from '../api/client';
import type { Session, Project, Page } from '../types/api';
import { deriveRunStateFromSession, getRunStateDisplay, type ProductRunState } from '../lib/runState';
import {
  Terminal,
  Clock,
  Search,
  CheckCircle2,
} from 'lucide-react';
import { formatDistanceToNow } from 'date-fns';
import { EmptyState, LoadFailed, Skeleton } from '../components/ui';
import { PaginationControls } from '../components/PaginationControls';

const accentClasses: Partial<Record<ProductRunState, string>> = {
  completed: 'border-l-emerald-500/80',
  failed: 'border-l-red-500/80',
  paused: 'border-l-amber-500/80',
  waiting_for_user: 'border-l-amber-500/80',
  running: 'border-l-primary-500/80',
};

type SessionFilter = 'all' | 'active' | 'needs_attention' | 'completed' | 'stopped';

const sessionFilterLabels: Array<{ key: SessionFilter; label: string }> = [
  { key: 'all', label: 'All' },
  { key: 'active', label: 'Active' },
  { key: 'needs_attention', label: 'Needs attention' },
  { key: 'completed', label: 'Completed' },
  { key: 'stopped', label: 'Stopped' },
];

const getSessionTime = (session: Session): number => {
  const candidate =
    session.updated_at ||
    session.stopped_at ||
    session.paused_at ||
    session.resumed_at ||
    session.started_at ||
    session.created_at;
  return candidate ? apiDate(candidate).getTime() : 0;
};

function filterToParams(filter: SessionFilter): Record<string, unknown> {
  switch (filter) {
    case 'needs_attention': return { needs_attention: true };
    case 'active': return { is_active: true };
    case 'completed': return { status: 'completed' };
    case 'stopped': return { status: 'stopped' };
    default: return {};
  }
}

const PER_PAGE = 25;

function SessionsList() {
  const [sessions, setSessions] = useState<Session[]>([]);
  const [projects, setProjects] = useState<Record<number, Project>>({});
  const [loading, setLoading] = useState(true);
  const [searchParams, setSearchParams] = useSearchParams();
  const requested = searchParams.get('filter');
  const filter = sessionFilterLabels.find((item) => item.key === requested)?.key ?? 'all';
  const projectId = Number(searchParams.get('project_id')) || null;
  const [query, setQuery] = useState('');
  const [page, setPage] = useState(1);
  const [pageData, setPageData] = useState<Omit<Page<Session>, 'items'>>({
    page: 1,
    per_page: PER_PAGE,
    total: 0,
    total_pages: 1,
    has_next: false,
    has_previous: false,
  });

  const [loadFailed, setLoadFailed] = useState(false);

  const fetchSessions = useCallback(async (currentPage: number, currentFilter: SessionFilter, currentQuery: string) => {
    try {
      const filterParams = filterToParams(currentFilter);
      const res = await sessionsAPI.getAll({
        page: currentPage,
        per_page: PER_PAGE,
        order_by: 'updated_at',
        order_dir: 'desc',
        ...(currentQuery.trim() ? { search: currentQuery.trim() } : {}),
        ...filterParams,
        ...(projectId ? { project_id: projectId } : {}),
      } as Record<string, unknown>);
      const data = res.data as Page<Session>;
      setSessions(data.items ?? []);
      setLoadFailed(false);
      setPageData({
        page: data.page,
        per_page: data.per_page,
        total: data.total,
        total_pages: data.total_pages,
        has_next: data.has_next,
        has_previous: data.has_previous,
      });
    } catch (error) {
      console.error('Failed to fetch sessions:', error);
      setLoadFailed(true);
    }
  }, [projectId]);

  // Initial projects fetch (small — used for project name display only)
  useEffect(() => {
    projectsAPI.getAll({ page: 1, per_page: 200, order_by: 'name', order_dir: 'asc' }).then((res) => {
      const data = res.data;
      const list = Array.isArray(data) ? data : (data as Page<Project>).items ?? [];
      const map: Record<number, Project> = {};
      list.forEach((p) => { map[p.id] = p; });
      setProjects(map);
    }).catch(() => {});
  }, []);

  // Re-fetch sessions when filter or search changes → reset to page 1
  useEffect(() => {
    setPage(1);
  }, [filter, projectId, query]);

  // Fetch sessions when page, filter, or query changes
  useEffect(() => {
    const load = async () => {
      setLoading(true);
      await fetchSessions(page, filter, query);
      setLoading(false);
    };
    load();
    return refreshWhileVisible(() => fetchSessions(page, filter, query), LIVE_REFRESH_MS);
  }, [page, filter, query, fetchSessions]);

  const handleFilterChange = (newFilter: SessionFilter) => {
    // page reset happens via the effect above
    setSearchParams({
      ...(newFilter === 'all' ? {} : { filter: newFilter }),
      ...(projectId ? { project_id: String(projectId) } : {}),
    });
  };

  return (
    <div className="space-y-6">
      <div className="flex flex-col gap-4 sm:flex-row sm:items-center sm:justify-between">
        <div>
          <h1 className="text-lg font-semibold text-white">Runs</h1>
          <p className="mt-0.5 text-xs text-slate-400">
            {pageData.total} run{pageData.total !== 1 ? 's' : ''}
            {projectId && (
              <>
                {` in ${projects[projectId]?.name ?? `Project ${projectId}`} · `}
                <button
                  type="button"
                  onClick={() => setSearchParams(filter === 'all' ? {} : { filter })}
                  className="text-primary-400 hover:text-primary-300"
                >
                  Show all projects
                </button>
              </>
            )}
          </p>
        </div>
        <div className="flex flex-col gap-2 sm:flex-row sm:items-center">
          <div className="relative">
            <Search className="absolute left-2.5 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-slate-500" />
            <input
              value={query}
              onChange={(event) => setQuery(event.target.value)}
              placeholder="Search..."
              className="w-full rounded-md border border-[color:var(--oc-border-soft)] bg-[color:var(--oc-surface)] py-1.5 pl-8 pr-3 text-xs text-white placeholder-slate-400 hover:border-[color:var(--oc-border)] focus:border-primary-500 focus:outline-none sm:w-44"
            />
          </div>
        </div>
      </div>

      <div className="flex flex-wrap gap-2">
        {sessionFilterLabels.map((item) => {
          const selected = filter === item.key;
          return (
            <button
              key={item.key}
              type="button"
              onClick={() => handleFilterChange(item.key)}
              className={`rounded-full border px-3 py-1 text-xs transition-colors ${
                selected
                  ? 'border-primary-500 bg-primary-500/10 text-white'
                  : 'border-[color:var(--oc-border-soft)] bg-[color:var(--oc-surface)] text-slate-300 hover:border-[color:var(--oc-border)] hover:text-white'
              }`}
            >
              {item.label}
              {selected && pageData.total > 0 && (
                <span className="ml-1 text-primary-200/80">{pageData.total}</span>
              )}
            </button>
          );
        })}
      </div>

      {/* Sessions List */}
      {loading ? (
        <div className="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-3 gap-3">
          {[1, 2, 3].map((i) => (
            <div key={i} className="rounded-lg border border-[color:var(--oc-border-soft)] bg-[color:var(--oc-surface)] p-4">
              <Skeleton className="h-5 w-3/4 mb-2" />
              <Skeleton className="h-4 w-1/2 mb-3" />
              <Skeleton className="h-8 w-full" />
            </div>
          ))}
        </div>
      ) : sessions.length === 0 && loadFailed ? (
        <LoadFailed what="Runs" onRetry={() => void fetchSessions(page, filter, query)} />
      ) : pageData.total === 0 && page === 1 ? (
        filter === 'needs_attention' && !query.trim() ? (
          <div className="rounded-lg border border-[color:var(--oc-border-soft)] bg-[color:var(--oc-surface)] p-8 text-center">
            <CheckCircle2 className="mx-auto mb-3 h-8 w-8 text-emerald-500/50" />
            <h2 className="text-sm font-medium text-white">No sessions need attention.</h2>
            <p className="mt-1 text-sm text-slate-400">
              <button
                type="button"
                onClick={() => handleFilterChange('all')}
                className="text-primary-400 hover:text-primary-300 transition-colors"
              >
                View all sessions
              </button>
            </p>
          </div>
        ) : sessions.length === 0 && filter === 'all' && !query.trim() ? (
          <EmptyState
            icon={Terminal}
            title="No runs yet"
            description="Runs are created from a project so each execution stays tied to project context."
          />
        ) : (
          <div className="rounded-lg border border-[color:var(--oc-border-soft)] bg-[color:var(--oc-surface)] p-8 text-center">
            <Terminal className="mx-auto mb-3 h-8 w-8 text-slate-500" />
            <h2 className="text-sm font-medium text-white">No matching runs</h2>
            <p className="mt-1 text-sm text-slate-400">
              Adjust the status filter or search text to inspect another run.
            </p>
          </div>
        )
      ) : (
        <>
          <div className="overflow-hidden rounded-lg border border-[color:var(--oc-border-soft)] bg-[color:var(--oc-surface)] divide-y divide-[color:var(--oc-border-soft)]">
            {sessions.map((session) => {
              const project = projects[session.project_id || 0];
              const runState = deriveRunStateFromSession(session);
              const accentClass = accentClasses[runState] || 'border-l-slate-600';
              const isMuted = runState === 'stopped';
              const runDisplay = getRunStateDisplay(runState);
              return (
                <Link
                  key={session.id}
                  to={`/sessions/${session.id}`}
                  className={`group grid gap-3 border-l-[3px] px-4 py-3 transition-colors md:grid-cols-[minmax(0,1.4fr)_minmax(160px,0.8fr)_minmax(120px,0.5fr)] md:items-center ${accentClass} ${
                    isMuted
                      ? 'opacity-70 hover:bg-[color:var(--oc-surface-raised)] hover:opacity-100'
                      : 'hover:bg-[color:var(--oc-surface-raised)]'
                  }`}
                >
                  <div className="min-w-0">
                    <div className="mb-1 flex flex-wrap items-center gap-2">
                      <span className={`rounded-full border px-2.5 py-0.5 text-xs font-medium ${runDisplay.badgeClass}`}>
                        {runDisplay.label}
                      </span>
                      <span className="rounded-full border border-[color:var(--oc-border-soft)] px-2 py-0.5 text-xs text-slate-400">
                        Run #{session.id}
                      </span>
                    </div>
                    <h3 className="truncate text-sm font-medium text-slate-100 transition-colors group-hover:text-white">
                      {session.name}
                    </h3>
                    {session.description && (
                      <p className="mt-1 line-clamp-1 text-xs text-slate-400">
                        {session.description}
                      </p>
                    )}
                  </div>

                  <div className="min-w-0 text-xs text-slate-400">
                    <p className="truncate text-slate-300">{project?.name || 'Unknown project'}</p>
                    <p className="mt-1 text-slate-400">
                      {session.execution_mode ? `${session.execution_mode} mode` : 'workflow session'}
                    </p>
                    <p className="mt-1 truncate text-slate-500">
                      {describeSessionRuntime(session)}
                    </p>
                  </div>

                  <div className="flex items-center justify-between gap-3 text-xs text-slate-400 md:justify-end">
                    <span>{formatDistanceToNow(new Date(getSessionTime(session)), { addSuffix: true })}</span>
                    {session.started_at && (
                      <span className="flex items-center gap-1">
                        <Clock className="h-3 w-3" />
                        Started
                      </span>
                    )}
                  </div>
                </Link>
              );
            })}
          </div>
          {pageData.total_pages > 1 && (
            <PaginationControls
              page={pageData.page}
              total_pages={pageData.total_pages}
              has_next={pageData.has_next}
              has_previous={pageData.has_previous}
              total={pageData.total}
              per_page={pageData.per_page}
              onPrev={() => setPage((p) => p - 1)}
              onNext={() => setPage((p) => p + 1)}
            />
          )}
        </>
      )}
    </div>
  );
}

export default SessionsList;
