import { useEffect, useRef, useState } from 'react';
import { projectsAPI } from '@/api/client';
import type { Project } from '@/types/api';

/** Loads project names on demand for the given ids, caching each id once. */
export function useProjectNames(ids: Array<number | null | undefined>) {
  const cacheRef = useRef(new Map<number, Project>());
  const pendingRef = useRef(new Set<number>());
  const failedRef = useRef(new Set<number>());
  const [, setVersion] = useState(0);

  const uniqueIds = [...new Set(ids.filter((id): id is number => Boolean(id)))];

  useEffect(() => {
    const missing = uniqueIds.filter((id) => !cacheRef.current.has(id) && !pendingRef.current.has(id) && !failedRef.current.has(id));
    if (missing.length === 0) return;
    missing.forEach((id) => pendingRef.current.add(id));
    // No cancellation: a fetch started for an id must still update the
    // cache (and re-render) even if the id list changes while it is in
    // flight, otherwise the name would never appear for a still-listed row.
    missing.forEach((id) => {
      projectsAPI.getById(id).then((res) => {
        const project = res.data as Project;
        if (project?.id) cacheRef.current.set(project.id, project);
      }).catch(() => {
        failedRef.current.add(id);
      }).finally(() => {
        pendingRef.current.delete(id);
        // One by one: a slow answer must not hold back the other names.
        setVersion((v) => v + 1);
      });
    });
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [uniqueIds.join(',')]);

  const projects: Record<number, Project> = {};
  cacheRef.current.forEach((project, id) => { projects[id] = project; });
  return projects;
}
