import { useEffect, useState, type MouseEvent } from 'react';
import { apiMessage } from './apiError';
import { projectRequest, projectRoute, type Project } from './project';
import { t } from './i18n';

type Token = { id: string; name: string; scope: 'read' | 'write'; last_used_at: string | null; created_at: string };
type Row = { project: Project; tokens: Token[] | null; error: string };

/** How many projects the overview reads; more are counted, not queried. */
export const localMcpProjectLimit = 20;

/**
 * Settings overview of the MCP tokens of each project (read-only).
 * Issuing and revoking stay on each project's page (LocalPlanningTokens); this only
 * reads the existing project list and token list endpoints and links to the project.
 */
export default function LocalMcpOverview({ navigate }: { navigate: (path: string) => void }) {
  const [rows, setRows] = useState<Row[] | null>(null);
  const [total, setTotal] = useState(0);
  const [state, setState] = useState<'loading' | 'ready' | 'error'>('loading');
  const [error, setError] = useState('');
  const [revision, setRevision] = useState(0);
  useEffect(() => {
    const controller = new AbortController();
    setState('loading'); setError('');
    async function load() {
      const projects = (await projectRequest<{ items: Project[] }>('/projects', { signal: controller.signal })).items;
      const shown = projects.slice(0, localMcpProjectLimit);
      const loaded = await Promise.all(shown.map(async (project): Promise<Row> => {
        try {
          const result = await projectRequest<{ items: Token[] }>(`/projects/${encodeURIComponent(project.id)}/planning/local/tokens`, { signal: controller.signal });
          return { project, tokens: result.items, error: '' };
        } catch (problem) { return { project, tokens: null, error: apiMessage(problem) }; }
      }));
      if (!controller.signal.aborted) { setRows(loaded); setTotal(projects.length); setState('ready'); }
    }
    void load().catch(problem => {
      if (controller.signal.aborted) return;
      setError(apiMessage(problem)); setState('error');
    });
    return () => controller.abort();
  }, [revision]);
  function follow(event: MouseEvent<HTMLAnchorElement>, to: string) {
    if (event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
    event.preventDefault(); navigate(to);
  }
  return <section className="settings-panel settings-local-mcp" aria-labelledby="local-mcp-heading">
    <h3 id="local-mcp-heading">{t('로컬 MCP 연결')}</h3>
    <p>{t('프로젝트마다 토큰을 발급해 외부 AI를 연결합니다. 토큰은 발급할 때 한 번만 표시되며, 발급과 철회는 각 프로젝트 화면에서 합니다.')}</p>
    {state === 'loading' && <p role="status">{t('프로젝트와 토큰을 확인하는 중입니다…')}</p>}
    {state === 'error' && <div className="error" role="alert"><p>{error}</p><button type="button" onClick={() => setRevision(value => value + 1)}>{t('다시 확인')}</button></div>}
    {state === 'ready' && rows && (rows.length ? <ul className="settings-local-projects">{rows.map(({ project, tokens, error: rowError }) => {
      const href = projectRoute(project);
      return <li key={project.id}>
        <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.7" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true"><path d="M3 7V5.5A2 2 0 0 1 5 3.5h5l2 3h7a2 2 0 0 1 2 2V19H3zM3 9h18" /></svg>
        <div><strong>{project.name}</strong><small>{rowError ? t('토큰을 확인하지 못했습니다 · {error}', { error: rowError }) : tokens!.length ? (tokens!.length > 2 ? t('토큰 {count}개 · {names} 외', { count: tokens!.length, names: tokens!.slice(0, 2).map(item => item.name).join(', ') }) : t('토큰 {count}개 · {names}', { count: tokens!.length, names: tokens!.slice(0, 2).map(item => item.name).join(', ') })) : t('발급한 토큰 없음')}</small></div>
        <a href={href} className="settings-button-link" onClick={event => follow(event, href)}>{tokens?.length ? t('토큰 관리') : t('토큰 발급')} <span aria-hidden="true">→</span></a>
      </li>;
    })}</ul> : <p className="settings-help">{t('아직 프로젝트가 없습니다. 프로젝트를 만든 뒤 프로젝트 화면에서 토큰을 발급할 수 있습니다.')}</p>)}
    {state === 'ready' && total > localMcpProjectLimit && <p className="settings-help">{t('프로젝트 {total}개 중 {limit}개를 표시합니다. 나머지는 상단 PROJECT 메뉴에서 열어 주세요.', { total, limit: localMcpProjectLimit })}</p>}
  </section>;
}
