import { useCallback, useEffect, useState, type MouseEvent, type ReactNode, type RefObject } from 'react';
import { apiMessage, formatDate } from './apiError';
import { changesUrl, historyUrl } from './gitChanges';
import { assetRoute } from './media';
import { projectEntryRoute, projectWrittenEvent, type Project, type ProjectWritten } from './project';
import ProjectBackupTrigger from './ProjectBackupTrigger';
import AssistantTrigger from './AssistantTrigger';
import ProjectDiagnosticsTrigger from './ProjectDiagnosticsTrigger';
import { projectInitial, projectTone, relativeTime } from './projectDisplay';
import { openDocumentImport } from './documentImport';
import { sheetUrl } from './sheet';
import { openSheetImport } from './sheetImport';
import { openProjectSettings, openSystemSettings } from './settingsDialog';
import { documentRoute, workspaceRequest, type GitStatus, type ResourceList, type ResourceSummary } from './workspace';
import { announceWorkspaceStatusSlot } from './WorkspaceStatusBar';
import { ChromeIcon, MenuButton } from './WorkspaceChrome';
import { WorkspaceModeSwitch } from './WorkspaceModeSwitch';
import { t } from './i18n';
import type { RecentChanges, RecentResource } from '../../../packages/contracts/http-types';
import './document-panels.css';
import './project-home.css';

type Loaded<T> = { state: 'loading' } | { state: 'ready'; value: T } | { state: 'error'; message: string };

const loading = { state: 'loading' } as const;
const statusNames: Record<string, string> = { idea: t('아이디어'), draft: t('초안'), review: t('검토 중'), approved: t('확정'), archived: t('보관') };
export type ResourceSlice = { items: ResourceSummary[]; total: number };
/** Documents newest change first (GET /resources/recent); `historyComplete` is false when older history was not scanned. */
export type RecentSlice = { items: RecentResource[]; total: number; historyComplete: boolean };

export interface ProjectHomeData {
  docs: Loaded<RecentSlice>;
  sheets: Loaded<ResourceSlice>;
  assets: Loaded<ResourceSlice>;
  git: GitStatus | null;
  gitError: boolean;
  reload: () => void;
}

/**
 * Writes that can change a home card: resource saves and imports, and a user Git commit. Searches
 * are POSTs too but change nothing, so they never refresh the cards.
 */
export function refreshesHome(path: string): boolean {
  return /^\/(?:documents|sheets|views|assets|document-imports|sheet-imports)(?:\/|$)/.test(path) || path === '/git/commit';
}

/** Reads the dashboard facts with read-only APIs; every card loads and fails on its own. */
export function useProjectHome(project: Project | null): ProjectHomeData {
  const [docs, setDocs] = useState<Loaded<RecentSlice>>(loading);
  const [sheets, setSheets] = useState<Loaded<ResourceSlice>>(loading);
  const [assets, setAssets] = useState<Loaded<ResourceSlice>>(loading);
  const [git, setGit] = useState<GitStatus | null>(null); const [gitError, setGitError] = useState(false);
  const [revision, setRevision] = useState(0);
  // `live` counts card-changing writes this page saw (a resource save, an import or a commit).
  // Those refresh the cards in place: values stay on screen and a failed refresh keeps the last one.
  const [live, setLive] = useState(0);
  const id = project?.id;
  useEffect(() => {
    if (!id) return;
    let timer = 0;
    const written = (event: Event) => {
      const detail = (event as CustomEvent<ProjectWritten>).detail;
      if (!detail || detail.projectId !== id || !refreshesHome(detail.path)) return;
      window.clearTimeout(timer); timer = window.setTimeout(() => setLive(value => value + 1), 250);
    };
    window.addEventListener(projectWrittenEvent, written);
    return () => { window.clearTimeout(timer); window.removeEventListener(projectWrittenEvent, written); };
  }, [id]);
  useEffect(() => { setLive(0); }, [id, revision]);
  const load = useCallback((quiet: boolean, signal: AbortSignal) => {
    if (!id) return;
    const scope = { projectId: id };
    const fail = (problem: unknown) => ({ state: 'error' as const, message: apiMessage(problem) });
    // A quiet refresh never blanks a card: it skips the loading state and keeps the last value on failure.
    const track = <T,>(set: (value: Loaded<T>) => void, request: Promise<T>) => {
      if (!quiet) set(loading);
      request.then(value => { if (!signal.aborted) set({ state: 'ready', value }); }).catch(problem => { if (!signal.aborted && !quiet) set(fail(problem)); });
    };
    const slice = (resource: 'doc' | 'sheet' | 'asset', limit: number, set: (value: Loaded<ResourceSlice>) => void) => track(set,
      workspaceRequest<ResourceList>(scope, `/resources?${new URLSearchParams({ kind: resource, limit: String(limit), offset: '0' })}`, { signal })
        .then(value => ({ items: value.items.filter(item => item.kind === resource), total: value.total })));
    track(setDocs, workspaceRequest<RecentChanges>(scope, `/resources/recent?${new URLSearchParams({ kind: 'doc', limit: '6' })}`, { signal })
      .then(value => ({ items: value.items, total: value.coverage.total, historyComplete: value.coverage.history_complete })));
    slice('sheet', 3, setSheets); slice('asset', 3, setAssets);
    if (!quiet) setGitError(false);
    workspaceRequest<GitStatus>(scope, '/git/status', { signal }).then(value => { if (!signal.aborted) { setGit(value); setGitError(false); } }).catch(() => { if (!signal.aborted && !quiet) { setGit(null); setGitError(true); } });
  }, [id]);
  useEffect(() => {
    const controller = new AbortController(); load(false, controller.signal);
    return () => controller.abort();
  }, [load, revision]);
  useEffect(() => {
    if (!live) return;
    const controller = new AbortController(); load(true, controller.signal);
    return () => controller.abort();
  }, [load, live]);
  const reload = useCallback(() => setRevision(value => value + 1), []);
  return { docs, sheets, assets, git, gitError, reload };
}

function follow(event: MouseEvent<HTMLAnchorElement>, href: string, navigate: (path: string) => void) {
  if (event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
  event.preventDefault(); navigate(href);
}

/** Project top bar: path, one real status chip, search and a management ⋯ menu. */
export function ProjectHomeBar({ project, data, navigate }: { project: Project; data: ProjectHomeData; navigate: (path: string) => void }) {
  useEffect(() => { announceWorkspaceStatusSlot(); return () => { window.setTimeout(announceWorkspaceStatusSlot); }; }, []);
  const scope = { projectId: project.id };
  return <header className="project-topbar project-home-bar">
    <WorkspaceModeSwitch navigate={navigate} />
    <nav className="project-home-crumb" aria-label={t('현재 위치')}><a href={projectEntryRoute(project)} onClick={event => follow(event, projectEntryRoute(project), navigate)}>{project.name}</a><span aria-hidden="true">/</span><strong>{t('프로젝트 정보')}</strong></nav>
    <div className="doc-status-slot" data-workspace-status-slot="" />
    <span className="project-home-spacer" />
    <MenuButton label={t('작업 메뉴')} className="project-home-menu">
      <button type="button" className="document-import-trigger click-outside-ignore" onMouseDown={event => event.preventDefault()} onClick={() => openDocumentImport({ projectId: project.id, projectName: project.name })}>{t('MD 가져오기')}</button>
      <button type="button" className="sheet-import-trigger click-outside-ignore" onMouseDown={event => event.preventDefault()} onClick={() => openSheetImport({ projectId: project.id, projectName: project.name })}>{t('CSV/TSV 가져오기')}</button>
      <ProjectBackupTrigger scope={scope} projectName={project.name} restore={false} />
      <AssistantTrigger scope={scope} />
      <ProjectDiagnosticsTrigger scope={scope} projectName={project.name} />
      <button type="button" className="click-outside-ignore" onMouseDown={event => event.preventDefault()} onClick={() => openProjectSettings(scope, project.name)}>{t('프로젝트 설정')}</button>
      <button type="button" className="click-outside-ignore" onMouseDown={event => event.preventDefault()} onClick={openSystemSettings}>{t('시스템 설정')}</button>
    </MenuButton>
  </header>;
}

/** The Git change time of a document's original, or the uncommitted state that comes before it. */
function ChangedAt({ item }: { item: RecentResource }) {
  if (item.modified_state === 'pending') return <small className="project-home-changed is-pending" title={t('저장했고 아직 커밋하지 않았습니다')}>{t('커밋 전')}</small>;
  if (item.modified_state === 'external') return <small className="project-home-changed is-external" title={t('앱 밖에서 바뀐 원본입니다. 저장 상태를 확인해 주세요.')}>{t('외부 변경')}</small>;
  if (!item.modified_at) return null;
  // The sentence is one phrase; the <time> element is placed where its placeholder falls so English can reorder it.
  const [before, after] = t('{time} 수정', { time: '\u0001' }).split('\u0001');
  return <small className="project-home-changed" title={t('원본 수정 {date}', { date: formatDate(item.modified_at) })}>{before}<time dateTime={item.modified_at}>{relativeTime(item.modified_at)}</time>{after}</small>;
}

function CardState<T>({ value, children, empty }: { value: Loaded<T>; children: (value: T) => ReactNode; empty?: string }) {
  if (value.state === 'loading') return <p className="project-home-muted" role="status">{t('불러오는 중…')}</p>;
  if (value.state === 'error') return <p className="project-home-muted" role="alert">{t('확인하지 못했습니다 · {message}', { message: value.message })}</p>;
  return <>{children(value.value) ?? (empty && <p className="project-home-muted">{empty}</p>)}</>;
}

/** Dashboard content of one project (header area, resource cards, changes and external AI). */
export function ProjectHomeContent({ project, data, navigate, headingRef }: { project: Project; data: ProjectHomeData; navigate: (path: string) => void; headingRef: RefObject<HTMLHeadingElement> }) {
  const docsUrl = documentRoute(project.id); const sheetsUrl = sheetUrl(project.id); const mediaUrl = assetRoute(project.id);
  const total = (value: Loaded<{ total: number }>) => value.state === 'ready' ? value.value.total : null;
  const empty = total(data.docs) === 0 && total(data.sheets) === 0 && total(data.assets) === 0;
  const link = (href: string, text: ReactNode, className = '') => <a href={href} className={className} onClick={event => follow(event, href, navigate)}>{text}</a>;
  return <div className="project-home">
    <section className="project-home-hero" aria-labelledby="project-home-heading">
      <span className="project-avatar project-home-avatar" data-tone={projectTone(project.id)} aria-hidden="true">{projectInitial(project.name)}</span>
      <div className="project-home-title">
        <h1 id="project-home-heading" ref={headingRef} tabIndex={-1}>{project.name}</h1>
        {project.description && <p>{project.description}</p>}
        <div className="project-home-badges">
          <span className="project-badge"><ChromeIcon name="monitor" size={13} />{t('내 컴퓨터')}</span>
          <span className="project-badge project-home-meta">{t('만든 날짜 {date}', { date: formatDate(project.created_at) })}</span>
          <span className="project-badge project-home-meta" title={formatDate(project.last_opened_at)}>{t('최근 열기 {time}', { time: relativeTime(project.last_opened_at) })}</span>
          {project.availability === 'unavailable' && <span className="project-badge project-badge-warn">{t('폴더 확인 필요')}</span>}
        </div>
      </div>
      <div className="project-home-actions">
        {link(docsUrl, <><ChromeIcon name="doc" size={16} />{t('문서 열기')}</>, 'project-primary')}
        {link(sheetsUrl, <><ChromeIcon name="sheet" size={16} />{t('시트', undefined, 'plural')}</>, 'project-home-secondary')}
        {link(mediaUrl, <><ChromeIcon name="image" size={16} />{t('미디어')}</>, 'project-home-secondary')}
      </div>
    </section>
    {empty ? <section className="project-home-card project-home-start" aria-labelledby="project-home-start-heading">
      <h2 id="project-home-start-heading">{t('시작하기')}</h2>
      <ol>
        <li className="is-done"><span aria-hidden="true">✓</span><div><strong>{t('프로젝트 만들기')}</strong><small>{t('내 컴퓨터에 원본과 Git 이력을 준비했습니다.')}</small></div></li>
        <li><span aria-hidden="true">2</span><div><strong>{t('첫 문서 만들기')}</strong><small>{t('떠오른 기획을 블록 단위로 적어 보세요.')}</small></div>{link(docsUrl, t('새 문서'), 'project-home-step')}</li>
        <li><span aria-hidden="true">3</span><div><strong>{t('기존 자료 가져오기')}</strong><small>{t('MD 문서나 CSV/TSV 표를 원본 그대로 가져옵니다.')}</small></div><button type="button" className="project-home-step click-outside-ignore" onMouseDown={event => event.preventDefault()} onClick={() => openDocumentImport({ projectId: project.id, projectName: project.name })}>{t('가져오기')}</button></li>
        <li><span aria-hidden="true">4</span><div><strong>{t('외부 AI 연결')}</strong><small>{t('아래에서 로컬 MCP 토큰을 발급해 연결합니다.')}</small></div><button type="button" className="project-home-step" onClick={() => openProjectSettings({ projectId: project.id }, project.name)}>{t('토큰 발급')}</button></li>
      </ol>
    </section> : <div className="project-home-grid">
      <section className="project-home-card project-home-span2" aria-labelledby="project-home-docs">
        <h2 id="project-home-docs"><ChromeIcon name="doc" />{t('최근 문서')}{total(data.docs) !== null && <small>{t('{count}개', { count: total(data.docs) ?? 0 })}</small>}{link(docsUrl, t('문서 작업 공간 →'), 'project-home-more')}</h2>
        <CardState value={data.docs} empty={t('아직 문서가 없습니다.')}>{value => value.items.length ? <ul className="project-home-list">{value.items.map(item => <li key={item.id}>{link(documentRoute(project.id, item.id), <><ChromeIcon name="doc" size={15} /><span className="project-home-item">{item.title}</span><span className={`project-home-status-badge is-${item.status}`}>{statusNames[item.status] ?? item.status}</span><small>{item.module}</small><ChangedAt item={item} /></>)}</li>)}</ul> : null}</CardState>
      </section>
      <section className="project-home-card" aria-labelledby="project-home-data">
        <h2 id="project-home-data"><ChromeIcon name="sheet" />{t('시트·미디어')}</h2>
        <div className="project-home-stats">{link(sheetsUrl, <><strong>{total(data.sheets) ?? '–'}</strong><span>{t('시트', undefined, 'plural')}</span></>)}{link(mediaUrl, <><strong>{total(data.assets) ?? '–'}</strong><span>{t('미디어')}</span></>)}</div>
        <CardState value={data.sheets}>{value => value.items.length ? <ul className="project-home-list">{value.items.map(item => <li key={item.id}>{link(sheetUrl(project.id, item.id), <><ChromeIcon name="sheet" size={15} /><span className="project-home-item">{item.title}</span></>)}</li>)}</ul> : null}</CardState>
        <CardState value={data.assets}>{value => value.items.length ? <ul className="project-home-list">{value.items.map(item => <li key={item.id}>{link(assetRoute(project.id, item.id), <><ChromeIcon name="image" size={15} /><span className="project-home-item">{item.title}</span></>)}</li>)}</ul> : null}</CardState>
      </section>
    </div>}
    <div className="project-home-grid">
      <section className="project-home-card project-home-changes" aria-labelledby="project-home-changes">
        <h2 id="project-home-changes"><ChromeIcon name="history" />{t('변경 사항')}{link(historyUrl(project.id), t('커밋 이력 →'), 'project-home-more')}</h2>
        <p className="project-home-muted">{data.gitError || !data.git ? t('Git 상태를 확인하지 못했습니다.') : data.git.committed ? t('커밋 전 변경이 없습니다. 저장한 내용이 모두 Git 이력에 있습니다.') : t('저장했지만 아직 커밋하지 않은 변경 {count}건이 있습니다. diff를 확인하고 골라서 커밋하세요.', { count: data.git.pending_count })}</p>
        {link(changesUrl(project.id), data.git && !data.git.committed ? t('변경 사항 보기 ({count})', { count: data.git.pending_count }) : t('변경 사항 보기'), 'project-home-step')}
      </section>
      <section id="project-home-ai" className="project-home-card project-home-span2 project-home-ai" aria-labelledby="project-home-ai-heading">
        <h2 id="project-home-ai-heading"><ChromeIcon name="link" />{t('외부 AI 연결·수정자 이름')}</h2>
        <p className="project-home-muted">{t('로컬 MCP 토큰 발급과 변경에 기록할 수정자 이름은 프로젝트 설정에서 관리합니다. 바뀐 내용은 변경 사항에서 확인해 커밋합니다.')}</p>
        <button type="button" className="project-home-step" onClick={() => openProjectSettings({ projectId: project.id }, project.name)}>{t('프로젝트 설정 열기')}</button>
      </section>
    </div>
  </div>;
}
