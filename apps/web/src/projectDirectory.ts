import { t } from './i18n';
import { useCallback, useEffect, useRef, useState } from 'react';
import { ApiError, apiMessage } from './apiError';
import { projectEntryRoute, projectRequest, type Project } from './project';
import { projectBackupMessage, readProjectRestoreResume, type ProjectRestoreResumeView } from './projectBackup';

/** Every registered project, most recently opened first. */
export async function readProjectDirectory(signal: AbortSignal): Promise<Project[]> {
  const { items } = await projectRequest<{ items: Project[] }>('/projects', { signal });
  return [...items].sort((a, b) => b.last_opened_at.localeCompare(a.last_opened_at) || a.id.localeCompare(b.id));
}

/**
 * Opens one registered project and moves to its editing screen. A restored project that has not
 * started yet (409) offers its restore result instead; starting it stays an explicit choice there.
 */
export function useProjectOpen(navigate: (path: string, replace?: boolean) => unknown) {
  const [busy, setBusy] = useState<string | null>(null);
  const [error, setError] = useState('');
  const [resume, setResume] = useState<ProjectRestoreResumeView | null>(null);
  const active = useRef<AbortController | null>(null);
  const cancel = useCallback(() => { active.current?.abort(); active.current = null; setBusy(null); setError(''); setResume(null); }, []);
  useEffect(() => () => { active.current?.abort(); active.current = null; }, []);
  const open = useCallback(async (item: Pick<Project, 'id'>, replace = false) => {
    if (active.current) return;
    const controller = new AbortController(); active.current = controller;
    const location = window.location.pathname + window.location.search;
    // A late answer must not move a user who already went somewhere else.
    const current = () => active.current === controller && !controller.signal.aborted && window.location.pathname + window.location.search === location;
    setBusy(item.id); setError(''); setResume(null);
    try {
      const opened = await projectRequest<Project>(`/projects/${encodeURIComponent(item.id)}/open`, { key: crypto.randomUUID(), body: {}, signal: controller.signal });
      if (current()) { active.current = null; setBusy(null); navigate(projectEntryRoute(opened), replace); }
    } catch (problem) {
      if (!current()) return;
      if (problem instanceof ApiError && problem.status === 409) {
        try {
          const value = await readProjectRestoreResume(item.id, controller.signal);
          if (current()) { setResume(value); setError(t('복원된 프로젝트의 상태를 확인했습니다. 복원 결과에서 작업 시작을 명시적으로 선택해 주세요.')); }
        } catch (lookup) { if (current()) setError(lookup instanceof ApiError && lookup.status === 404 ? apiMessage(problem) : projectBackupMessage(lookup)); }
      } else setError(apiMessage(problem));
    } finally { if (active.current === controller) { active.current = null; setBusy(null); } }
  }, [navigate]);
  return { busy, error, resume, open, cancel };
}
