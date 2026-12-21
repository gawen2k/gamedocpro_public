import { workspaceRefreshEvent, workspaceRefreshMatches } from './projectScope';
import { lazy, Suspense, useCallback, useEffect, useRef, useState, type MouseEvent } from 'react';
import { ApiError, apiMessage } from './apiError';
import { projectRequest, projectRoute, type Project } from './project';
import { workspaceRequest, type GitStatus, type ResourceList } from './workspace';
import { assetRoute, type MediaRoute } from './media';
import { MediaAssetCard, MediaUploadForm } from './MediaBlock';
import { notifyHistoryReadDenied } from './historyReadAccess';
import ResourceDeleteDialog, { type DeleteTarget } from './ResourceDeleteDialog';
import { installSheetImportCreateGuard } from './sheetImport';
import ProjectNavigator from './ProjectNavigator';
import ProjectSidebar, { useSidebarTab } from './ProjectSidebar';
const InlineGitView = lazy(() => import('./GitWorkspace').then(module => ({ default: module.InlineGitView })));
import { sectionLinks } from './projectTree';
import { ChromeIcon, DrawerBackdrop, DrawerToggle, useWorkspaceDrawer, useWorkspaceNotice, WorkspaceNotice } from './WorkspaceChrome';
import { WorkspaceModeSwitch } from './WorkspaceModeSwitch';
import { PanelTabs, useWorkspacePanelHost } from './workspacePanel';
import './document-workspace.css';
import './document-panels.css';
import { t } from './i18n';

export default function MediaWorkspace({ route, navigate }: { route: MediaRoute; navigate: (path: string) => void }) {
  const [project, setProject] = useState<Project | null>(null);
  const [catalog, setCatalog] = useState<ResourceList | null>(null);
  const [git, setGit] = useState<GitStatus | null>(null);
  const [error, setError] = useState('');
  const [statusError, setStatusError] = useState('');
  const { notice, noticeId, setNotice, dismissNotice } = useWorkspaceNotice();
  const [loading, setLoading] = useState(true);
  const [creating, setCreating] = useState(false);
  const [sidebarOpen, setSidebarOpen] = useState(() => window.innerWidth > 760);
  const drawer = useWorkspaceDrawer(`${route.projectId}:${route.assetId ?? ''}`);
  const sidebarTab = useSidebarTab({ projectId: route.projectId }, git, () => { void readStatus(); });
  const [dirty, setDirty] = useState(false);
  const [busy, setBusy] = useState(false);
  const [revision, setRevision] = useState(0);
  const [deleting, setDeleting] = useState<DeleteTarget | null>(null);
  const guard = useRef(false);
  const refreshRef = useRef<() => Promise<void>>(async () => {});
  guard.current = dirty || busy;
  const importBlocked = useRef(false); importBlocked.current = dirty || busy || creating || loading || !!git?.recovery_required || !!git?.reconciliation_required;
  const importComposing = useRef(false);
  useEffect(() => {
    const start = () => { importComposing.current = true; }; const end = () => { importComposing.current = false; };
    window.addEventListener('compositionstart', start, true); window.addEventListener('compositionend', end, true);
    const stop = installSheetImportCreateGuard(route, () => importBlocked.current || importComposing.current, () => setNotice(t('가져오기를 적용하기 전에 선택한 파일·입력·저장 상태를 확인해 주세요. 현재 파일과 입력은 유지됩니다.')));
    return () => { stop(); window.removeEventListener('compositionstart', start, true); window.removeEventListener('compositionend', end, true); };
  }, [route.projectId]);
  const activity = useRef({ asset: { dirty: false, busy: false }, upload: { dirty: false, busy: false } });
  const report = useCallback((source: 'asset' | 'upload', nextDirty: boolean, nextBusy: boolean) => {
    activity.current[source] = { dirty: nextDirty, busy: nextBusy };
    const combinedDirty = activity.current.asset.dirty || activity.current.upload.dirty;
    const combinedBusy = activity.current.asset.busy || activity.current.upload.busy;
    setDirty(combinedDirty); setBusy(combinedBusy); guard.current = combinedDirty || combinedBusy;
  }, []);
  const reportAsset = useCallback((nextDirty: boolean, nextBusy: boolean) => report('asset', nextDirty, nextBusy), [report]);
  const reportUpload = useCallback((nextDirty: boolean, nextBusy: boolean) => report('upload', nextDirty, nextBusy), [report]);
  async function readStatus(signal?: AbortSignal) {
    try { const value = await workspaceRequest<GitStatus>(route, '/git/status', { signal }); if (!signal?.aborted) { setGit(value); setStatusError(''); } }
    catch (problem) { if (!signal?.aborted) { setStatusError(apiMessage(problem)); if (problem instanceof ApiError && [401, 403, 404].includes(problem.status)) notifyHistoryReadDenied(route, problem); } }
  }
  async function readCatalog(offset = 0, signal?: AbortSignal) {
    const params = new URLSearchParams({ kind: 'asset', limit: '100', offset: String(offset) });
    if (offset && catalog) params.set('expected_digest', catalog.digest);
    const value = await workspaceRequest<ResourceList>(route, `/resources?${params}`, { signal });
    if (!signal?.aborted) setCatalog(value);
  }
  useEffect(() => {
    const beforeNavigate = (event: Event) => { if (guard.current) { event.preventDefault(); setNotice(t('선택한 파일과 편집 내용을 먼저 저장하거나 작성을 취소해 주세요.')); } };
    const beforeUnload = (event: BeforeUnloadEvent) => { if (guard.current) { event.preventDefault(); event.returnValue = ''; } };
    window.addEventListener('gdp:before-navigate', beforeNavigate); window.addEventListener('beforeunload', beforeUnload);
    return () => { window.removeEventListener('gdp:before-navigate', beforeNavigate); window.removeEventListener('beforeunload', beforeUnload); };
  }, []);
  useEffect(() => {
    const refreshCurrent = (event: Event) => { if (!guard.current && workspaceRefreshMatches(event, assetRoute(route.projectId, route.assetId))) void refreshRef.current(); };
    window.addEventListener(workspaceRefreshEvent, refreshCurrent);
    return () => window.removeEventListener(workspaceRefreshEvent, refreshCurrent);
  }, [route.projectId, route.assetId]);
  useEffect(() => {
    const controller = new AbortController();
    setLoading(true); setError(''); setCreating(false); activity.current = { asset: { dirty: false, busy: false }, upload: { dirty: false, busy: false } }; reportAsset(false, false);
    void Promise.all([
      projectRequest<Project>(`/projects/${encodeURIComponent(route.projectId)}`, { signal: controller.signal }).then(value => { if (!controller.signal.aborted) setProject(value); }),
      readCatalog(0, controller.signal), readStatus(controller.signal),
    ]).catch(problem => { if (!controller.signal.aborted) setError(apiMessage(problem)); }).finally(() => { if (!controller.signal.aborted) setLoading(false); });
    return () => controller.abort();
  }, [route.projectId, route.assetId]);
  useEffect(() => {
    const controller = new AbortController();
    let running = false;
    const timer = window.setInterval(() => { if (running || guard.current) return; running = true; void readStatus(controller.signal).finally(() => { running = false; }); }, 3000);
    return () => { window.clearInterval(timer); controller.abort(); };
  }, [route.projectId]);
  /** Whole-asset delete (ADR 0120): checked first, refused while a document or sheet uses it. */
  async function startDelete(assetId: string) {
    try {
      const view = await workspaceRequest<{ digest: string; asset: { title: string } }>(route, `/assets/${encodeURIComponent(assetId)}`);
      setDeleting({ kind: 'media', id: assetId, title: view.asset.title, digest: view.digest });
    } catch (problem) { setError(apiMessage(problem)); }
  }
  async function mediaDeleted() {
    const title = deleting?.title ?? '';
    setDeleting(null);
    setNotice(t('‘{title}’ 미디어를 지웠습니다. 커밋하기 전에는 변경 사항 화면에서 되살릴 수 있습니다.', { title }));
    navigate(assetRoute(route.projectId, null));
    try { await readCatalog(); await readStatus(); } catch { /* the list refreshes on the next status event */ }
  }
  function go(event: MouseEvent<HTMLAnchorElement>, url: string) { if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return; event.preventDefault(); navigate(url); }
  async function refresh() {
    if (guard.current) { setNotice(t('편집 내용을 먼저 저장하거나 취소해 주세요.')); return; }
    setBusy(true); setError('');
    try { await readCatalog(); await readStatus(); setRevision(value => value + 1); }
    catch (problem) { setError(apiMessage(problem)); }
    finally { setBusy(false); }
  }
  refreshRef.current = refresh;
  async function saved(assetId?: string) {
    await readCatalog(); await readStatus();
    setNotice(t('미디어 원본을 저장했습니다.'));
    if (assetId) { reportUpload(false, false); setCreating(false); navigate(assetRoute(route.projectId, assetId)); }
    else reportAsset(false, false);
  }
  const blocked = git?.recovery_required || git?.reconciliation_required;
  useWorkspacePanelHost();
  const shownPanel = 'info';
  const assets = catalog?.items.filter(item => item.kind === 'asset') ?? [];
  return <div className={`doc-workspace media-workspace doc-v2 media-v2${sidebarOpen ? '' : ' doc-sidebar-closed'}${drawer.open ? ' doc-drawer-open' : ''}${sidebarTab.resize.resizing ? ' doc-sidebar-resizing' : ''}`}><header className="doc-topbar"><DrawerToggle open={drawer.open} onToggle={drawer.toggle} /><WorkspaceModeSwitch navigate={navigate} /><div className="doc-project-heading"><strong>{project?.name ?? t('프로젝트')}</strong></div><div className="doc-status-slot" data-workspace-status-slot="" /></header>
    <DrawerBackdrop open={drawer.open} onClose={drawer.close} /><div className="doc-layout" style={sidebarTab.resize.layoutStyle}><ProjectSidebar label={t('미디어')} pendingCount={git?.pending_count ?? 0} expanded={sidebarOpen} drawerOpen={drawer.open} onToggle={() => setSidebarOpen(value => !value)} onCloseDrawer={drawer.close} tab={sidebarTab.tab} onTabChange={sidebarTab.setTab} gitState={sidebarTab.gitState} resize={sidebarTab.resize}><button className="doc-primary doc-new" disabled={busy || dirty || !!blocked} onClick={() => { setCreating(true); setNotice(''); setError(''); }}>{t('＋ 미디어 추가')}</button><ProjectNavigator scope={route} currentId={route.assetId} onOpen={(event, url) => { go(event, url); if (event.defaultPrevented) drawer.close(); }} links={sectionLinks(route)} refreshKey={catalog?.digest ?? null} /><button className="doc-refresh" disabled={busy || dirty} onClick={() => { void refresh(); }}>{t('목록과 상태 새로고침')}</button>{!!catalog?.diagnostics.length && <p className="doc-warning" role="alert">{t('일부 원본을 읽지 못했습니다. 파일을 보존하고 정상 자료를 표시합니다.')}</p>}<div className="doc-sidebar-note">{t('미디어의 의미를 자동 분석하지 않습니다. 사용자 설명과 파일 원본을 보존합니다.')}</div>
      </ProjectSidebar>
      {sidebarTab.gitShown && <main className="doc-main doc-main-git" aria-label={sidebarTab.tab === 'history' ? t('커밋 이력') : t('변경 사항')}><Suspense fallback={<p className="doc-loading" role="status">{sidebarTab.tab === 'history' ? t('커밋 이력을 불러오는 중…') : t('변경 사항을 불러오는 중…')}</p>}><InlineGitView scope={{ projectId: route.projectId }} tab={sidebarTab.tab === 'history' ? 'history' : 'changes'} gitState={sidebarTab.gitState} /></Suspense></main>}
      <main className="doc-main" hidden={sidebarTab.gitShown}><div className="doc-main-content"><WorkspaceNotice message={notice} noticeId={noticeId} onDismiss={dismissNotice} />{error && <p className="doc-error" role="alert">{error}</p>}{statusError && <p className="doc-warning" role="alert">{statusError}</p>}{blocked && <p className="doc-warning" role="alert">{t('원본 또는 Git에 외부 변경이 있습니다. 저장된 자료와 입력을 유지했습니다. 프로젝트 상태를 확인해 주세요.')}</p>}{creating ? <MediaUploadForm route={route} disabled={!!blocked} onStateChange={reportUpload} onSaved={saved} onCancel={() => { reportUpload(false, false); setCreating(false); }} /> : null}{loading ? <p role="status">{t('자료실을 불러오는 중…')}</p> : route.assetId ? <article className="doc-article"><div className="media-detail-head"><div><p className="doc-eyebrow">{t('미디어 원본')}</p><h1>{t('미디어 상세')}</h1></div><button type="button" className="media-delete-trigger" disabled={busy || dirty || creating || !!blocked} onClick={() => void startDelete(route.assetId!)}>{t('미디어 삭제')}</button></div><MediaAssetCard key={`${route.projectId}-${route.assetId}-${revision}`} route={route} assetId={route.assetId} navigate={navigate} historyCanWrite={() => !guard.current && !creating && !blocked} writable={!blocked && !creating} disabled={!!blocked || creating} onStateChange={reportAsset} onSaved={() => saved()} /></article> : !creating && assets.length ? <section className="media-gallery" aria-label={t('미디어 목록')}><div className="media-gallery-head"><div><p className="doc-eyebrow">{t('미디어 자료실')}</p><h1>{t('미디어 {count}개', { count: catalog?.total ?? assets.length })}</h1></div><button className="doc-primary" disabled={busy || !!blocked} onClick={() => setCreating(true)}>{t('미디어 추가')}</button></div><ul>{assets.map(item => { const href = assetRoute(route.projectId, item.id); return <li key={item.id}><a href={href} onClick={event => go(event, href)}><span className="media-gallery-icon" aria-hidden="true"><ChromeIcon name="image" size={22} /></span><strong>{item.title}</strong><small>{item.module}{item.summary ? ` · ${item.summary}` : ''}</small></a></li>; })}</ul></section> : !creating && <section className="doc-empty"><span className="doc-empty-icon">▧</span><p className="doc-eyebrow">{t('미디어 자료실')}</p><h1>{t('기획의 분위기를 함께 보존하세요.')}</h1><p>{t('이미지와 소리, 영상과 파일을 프로젝트 원본에 담습니다.')}<br />{t('설명은 나중에 더해도 됩니다.')}</p><button className="doc-primary" disabled={busy || !!blocked} onClick={() => setCreating(true)}>{t('미디어 추가')}</button></section>}</div>{deleting && <ResourceDeleteDialog route={route} target={deleting} onClose={() => setDeleting(null)} onDeleted={() => void mediaDeleted()} />}</main>
      <aside className="doc-panel media-panel" aria-label={t('미디어 패널')} data-panel={shownPanel} hidden={sidebarTab.gitShown}>
        <PanelTabs idPrefix="media-panel" label={t('미디어 패널 보기')} tabs={[['info', t('자료', undefined, 'info'), 'image']] as const} shown={shownPanel} onChoose={() => {}} />
        <div className="doc-panel-body">
          <div id="media-panel-info" role="tabpanel" aria-labelledby="media-panel-tab-info" hidden={shownPanel !== 'info'}><section className="media-panel-note" aria-label={t('미디어 작업 상태')}><h3>{t('원본과 설명')}</h3><p>{t('파일은 내용 해시로 보존하고 설명은 기획 자료로 저장합니다. 브라우저에서 지원하지 않는 파일도 내려받을 수 있습니다.')}</p><p>{dirty ? t('현재 선택한 파일 또는 설명은 아직 저장되지 않았습니다.') : t('저장한 파일은 자료 패널의 변경 사항에서 확인할 수 있습니다.')}</p></section></div>
        </div>
      </aside>
    </div></div>;
}
