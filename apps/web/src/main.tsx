import './legacyStorage';
import { installApiLanguage } from './i18n';
import React, { lazy, Suspense, useCallback, useEffect, useMemo, useRef, useState } from 'react';
import ReactDOM from 'react-dom/client';
import ProjectApp from './ProjectApp';
import LandingPage from './LandingPage';
import SettingsApp from './SettingsApp';
import McpGuide from './McpGuide';
import UIVersionNotice from './UIVersionNotice';
import AgentGuidanceNote from './AgentGuidanceNote';
import { t } from './i18n';
import { normalizePath } from './apiError';
import { workspaceRoute } from './workspace';
import { mediaRoute } from './media';
import { sheetRoute } from './sheet';
import { viewRoute } from './views';
import { gitRoute } from './gitChanges';
import { assistantOpenEvent } from './assistant';
import { isComposing } from './editor';
import { projectSearchScope, searchBlockedEvent, searchOpenEvent, validSearchScope, type SearchDomain, type SearchScope } from './search';
import { sameProjectScope, sameWorkspaceTarget, workspaceRefreshEvent } from './projectScope';
import { diagnosticsOpenEvent, validDiagnosticsScope, type DiagnosticsScope } from './projectDiagnostics';
import { sheetImportOpenEvent, validSheetImportOpen, type SheetImportOpen } from './sheetImport';
import { documentImportOpenEvent, validDocumentImportOpen, type DocumentImportOpen } from './documentImport';
import { projectBackupOpenEvent, projectRestoreOpenEvent, validProjectBackupScope, validateProjectRestoreResume, type ProjectRestoreResumeView, type ProjectBackupOpen } from './projectBackup';
import { settingsOpenEvent, validSettingsRequest, type SettingsRequest } from './settingsDialog';
import { rememberProjectRoute } from './WorkspaceModeSwitch';
import ProjectEntry from './ProjectEntry';
import './project-backup.css';
import './styles.css';
import './search-dialog.css';
import './sheet-import.css';
import './document-import.css';

installApiLanguage();

const AssistantDock = lazy(() => import('./AssistantDock'));
const App = lazy(() => import('./App'));
const DocumentWorkspace = React.memo(lazy(() => import('./DocumentWorkspace')));
const MediaWorkspace = lazy(() => import('./MediaWorkspace'));
const SheetWorkspace = lazy(() => import('./SheetWorkspace'));
const ViewWorkspace = lazy(() => import('./ViewWorkspace'));
const GitWorkspace = lazy(() => import('./GitWorkspace'));
const SearchDialog = lazy(() => import('./SearchDialog'));
const ProjectDiagnosticsPanel = lazy(() => import('./ProjectDiagnosticsPanel'));
const SheetImportPanel = lazy(() => import('./SheetImportPanel'));
const DocumentImportPanel = lazy(() => import('./DocumentImportPanel'));
const ProjectBackupPanel = lazy(() => import('./ProjectBackupPanel'));
const ProjectRestorePanel = lazy(() => import('./ProjectRestorePanel'));
const SummaryPanel = lazy(() => import('./SummaryPanel'));
const WorkspaceStatusBar = lazy(() => import('./WorkspaceStatusBar'));
const ProjectSettingsDialog = lazy(() => import('./ProjectSettingsDialog'));

function Site() {
  const [route, setRoute] = useState(() => ({ path: normalizePath(window.location.pathname), search: window.location.search }));
  const [openedLocal, setOpenedLocal] = useState(() => normalizePath(window.location.pathname) === '/lab');
  const { path, search } = route;
  const [searchScope, setSearchScope] = useState<(SearchScope & { projectName?: string; domain?: SearchDomain }) | null>(null);
  const currentScope = useRef<SearchScope | null>(null); currentScope.current = projectSearchScope(path, search);
  const assistantScope = useRef<SearchScope | null>(null); assistantScope.current = currentScope.current ?? gitRoute(path);
  const assistantProjectId = assistantScope.current?.projectId;
  const [assistantRequest, setAssistantRequest] = useState({ projectId: '', sequence: 0 });
  useEffect(() => {
    setAssistantRequest(previous => previous.projectId && previous.projectId !== assistantProjectId
      ? { projectId: '', sequence: previous.sequence }
      : previous);
  }, [assistantProjectId]);
  useEffect(() => {
    const open = (event: Event) => {
      const value: unknown = (event as CustomEvent).detail;
      if (!validSearchScope(value) || !sameProjectScope(value, assistantScope.current)) return;
      setAssistantRequest(previous => ({ projectId: value.projectId, sequence: previous.sequence + 1 }));
    };
    window.addEventListener(assistantOpenEvent, open);
    return () => window.removeEventListener(assistantOpenEvent, open);
  }, []);
  const [summaryScope, setSummaryScope] = useState<SearchScope | null>(null);
  const displayedSummary = summaryScope;
  const [diagnostics, setDiagnostics] = useState<(DiagnosticsScope & { projectName?: string; location: string }) | null>(null);
  const [importer, setImporter] = useState<(SheetImportOpen & { version: number }) | null>(null);
  const [importVisible, setImportVisible] = useState(false);
  const [documentImporter, setDocumentImporter] = useState<(DocumentImportOpen & { version: number }) | null>(null);
  const [documentImportVisible, setDocumentImportVisible] = useState(false);
  const [backup, setBackup] = useState<ProjectBackupOpen | null>(null);
  const [backupVisible, setBackupVisible] = useState(false);
  const [restoreVisible, setRestoreVisible] = useState(false);
  const [restoreResume, setRestoreResume] = useState<{ value: ProjectRestoreResumeView; version: number } | null>(null);
  const restoreResumeVersion = useRef(0);
  const diagnosticsLocation = useRef(path + search); diagnosticsLocation.current = path + search;
  const composing = useRef(false);
  const [settings, setSettings] = useState<SettingsRequest | null>(null);
  useEffect(() => {
    const open = (event: Event) => { const value: unknown = (event as CustomEvent).detail; if (validSettingsRequest(value)) setSettings(value); };
    window.addEventListener(settingsOpenEvent, open);
    return () => window.removeEventListener(settingsOpenEvent, open);
  }, []);
  useEffect(() => { setSettings(null); }, [path]);
  useEffect(() => {
    if (path.startsWith('/p/')) rememberProjectRoute(path + search);
  }, [path, search]);
  useEffect(() => {
    const open = (event: Event) => {
      const value: unknown = (event as CustomEvent).detail;
      if (!validDiagnosticsScope(value) || !sameProjectScope(value, currentScope.current)) return;
      const projectName = 'projectName' in value && typeof value.projectName === 'string' ? value.projectName.slice(0, 200) : undefined;
      setDiagnostics({ projectId: value.projectId, projectName, location: diagnosticsLocation.current });
    };
    window.addEventListener(diagnosticsOpenEvent, open);
    return () => window.removeEventListener(diagnosticsOpenEvent, open);
  }, []);
  useEffect(() => { setDiagnostics(null); }, [path, search]);
  useEffect(() => {
    const openBackup = (event: Event) => { const value: unknown = (event as CustomEvent).detail; if (!validProjectBackupScope(value) || !sameProjectScope(value, currentScope.current)) return; setBackup({ projectId: value.projectId, ...('projectName' in value && typeof value.projectName === 'string' ? { projectName: value.projectName.slice(0, 200) } : {}) }); setBackupVisible(true); setRestoreVisible(false); setImportVisible(false); setDocumentImportVisible(false); };
    const openRestore = (event: Event) => { const value: unknown = (event as CustomEvent).detail; if (value !== undefined && value !== null) { try { setRestoreResume({ value: validateProjectRestoreResume(value), version: ++restoreResumeVersion.current }); } catch { return; } } setRestoreVisible(true); setBackupVisible(false); setImportVisible(false); setDocumentImportVisible(false); };
    window.addEventListener(projectBackupOpenEvent, openBackup); window.addEventListener(projectRestoreOpenEvent, openRestore);
    return () => { window.removeEventListener(projectBackupOpenEvent, openBackup); window.removeEventListener(projectRestoreOpenEvent, openRestore); };
  }, []);

  useEffect(() => {
    const open = (event: Event) => {
      const value: unknown = (event as CustomEvent).detail;
      if (!validSheetImportOpen(value) || !sameProjectScope(value, currentScope.current)) return;
      setImporter({ projectId: value.projectId, ...(value.sheetId ? { sheetId: value.sheetId } : {}), ...(typeof value.projectName === 'string' ? { projectName: value.projectName.slice(0, 200) } : {}), version: Date.now() });
      setImportVisible(true);
      setDocumentImportVisible(false); setBackupVisible(false); setRestoreVisible(false);
    };
    window.addEventListener(sheetImportOpenEvent, open);
    return () => window.removeEventListener(sheetImportOpenEvent, open);
  }, []);
  useEffect(() => {
    const open = (event: Event) => {
      const value: unknown = (event as CustomEvent).detail;
      if (!validDocumentImportOpen(value) || !sameProjectScope(value, currentScope.current)) return;
      setDocumentImporter({ projectId: value.projectId, ...(value.documentId ? { documentId: value.documentId } : {}), ...(typeof value.projectName === 'string' ? { projectName: value.projectName.slice(0, 200) } : {}), version: Date.now() });
      setDocumentImportVisible(true); setImportVisible(false); setBackupVisible(false); setRestoreVisible(false);
    };
    window.addEventListener(documentImportOpenEvent, open);
    return () => window.removeEventListener(documentImportOpenEvent, open);
  }, []);
  useEffect(() => {
    const open = (event: Event) => {
      const value: unknown = (event as CustomEvent).detail; const current = currentScope.current;
      if (!validSearchScope(value) || !current || value.projectId !== current.projectId) return;
      const projectName = 'projectName' in value && typeof value.projectName === 'string' ? value.projectName.slice(0, 200) : undefined;
      const domain = 'domain' in value && (value.domain === 'git' || value.domain === 'current') ? value.domain : undefined;
      setSearchScope({ ...current, projectName, domain });
    };
    const shortcut = (event: KeyboardEvent) => {
      if (!event.defaultPrevented && !composing.current && !isComposing(event) && (event.ctrlKey || event.metaKey) && !event.altKey && !event.shiftKey && event.key.toLowerCase() === 'k' && currentScope.current) { event.preventDefault(); setSearchScope(currentScope.current); }
    };
    const start = () => { composing.current = true; }; const end = () => { composing.current = false; };
    window.addEventListener(searchOpenEvent, open); window.addEventListener('keydown', shortcut);
    window.addEventListener('compositionstart', start, true); window.addEventListener('compositionend', end, true);
    return () => { window.removeEventListener(searchOpenEvent, open); window.removeEventListener('keydown', shortcut); window.removeEventListener('compositionstart', start, true); window.removeEventListener('compositionend', end, true); };
  }, []);
  useEffect(() => { const current = currentScope.current; if (searchScope && (!current || current.projectId !== searchScope.projectId)) { composing.current = false; setSearchScope(null); } }, [path, search, searchScope]);
  const lastLocation = useRef(path + search);
  useEffect(() => {
    const changed = () => {
      if (!window.dispatchEvent(new CustomEvent('gdp:before-navigate', { cancelable: true, detail: { href: window.location.pathname + window.location.search } }))) {
        window.dispatchEvent(new Event(searchBlockedEvent));
        window.history.pushState(null, '', lastLocation.current);
        return;
      }
      const next = normalizePath(window.location.pathname);
      if (next === '/lab') setOpenedLocal(true);
      setRoute({ path: next, search: window.location.search });
      lastLocation.current = next + window.location.search;
    };
    window.addEventListener('popstate', changed);
    return () => window.removeEventListener('popstate', changed);
  }, []);
  const navigate = useCallback((next: string, replace = false) => {
    if (!window.dispatchEvent(new CustomEvent('gdp:before-navigate', { cancelable: true, detail: { href: next } }))) { window.dispatchEvent(new Event(searchBlockedEvent)); return false; }
    const sameTarget = sameWorkspaceTarget(normalizePath(window.location.pathname) + window.location.search, next);
    const currentDocument = workspaceRoute(window.location.pathname, window.location.search);
    const destination = new URL(next, window.location.href);
    const nextDocument = workspaceRoute(destination.pathname, destination.search);
    const sameDocument = currentDocument?.documentId && nextDocument?.documentId === currentDocument.documentId &&
      nextDocument.projectId === currentDocument.projectId;
    if (next !== normalizePath(window.location.pathname) + window.location.search) window.history[replace ? 'replaceState' : 'pushState'](null, '', next);
    if (next === '/lab') setOpenedLocal(true);
    setRoute({ path: normalizePath(window.location.pathname), search: window.location.search });
    lastLocation.current = normalizePath(window.location.pathname) + window.location.search;
    if (sameTarget) window.dispatchEvent(new CustomEvent(workspaceRefreshEvent, { detail: { href: lastLocation.current } }));
    if (!sameDocument) window.scrollTo(0, 0);
    return true;
  }, []);
  const isProject = path === '/main' || path === '/projects/new' || path.startsWith('/p/');
  const documentWorkspace = useMemo(() => workspaceRoute(path, search), [path, search]);
  const mediaWorkspace = mediaRoute(path);
  const sheetWorkspace = sheetRoute(path, search);
  const savedViewWorkspace = viewRoute(path);
  const gitWorkspace = gitRoute(path);
  const invalidWorkspace = /^\/p\/[^/]+\/docs(?:\/|$)/.test(path) && !documentWorkspace;
  const invalidMedia = /^\/p\/[^/]+\/assets(?:\/|$)/.test(path) && !mediaWorkspace;
  const invalidSheet = /^\/p\/[^/]+\/sheets(?:\/|$)/.test(path) && !sheetWorkspace;
  const invalidView = /^\/p\/[^/]+\/views(?:\/|$)/.test(path) && !savedViewWorkspace;
  const invalidGit = /^\/p\/[^/]+\/(?:changes|history)(?:\/|$)/.test(path) && !gitWorkspace;
  return <>
    <UIVersionNotice onLocationCleaned={() => { lastLocation.current = window.location.pathname + window.location.search; setRoute({ path: normalizePath(window.location.pathname), search: window.location.search }); }} />
    {currentScope.current && <Suspense fallback={null}><WorkspaceStatusBar key={currentScope.current.projectId} scope={currentScope.current} onSummary={() => setSummaryScope(currentScope.current)} /></Suspense>}
    {displayedSummary && sameProjectScope(displayedSummary, currentScope.current) && <Suspense fallback=<p role="status">{t('요약을 불러오는 중…')}</p>><SummaryPanel key={displayedSummary.projectId} scope={displayedSummary} onClose={() => setSummaryScope(null)} /></Suspense>}
    <Suspense fallback={backupVisible ? <p role="status">{t('전체 백업을 불러오는 중…')}</p> : null}><ProjectBackupPanel scope={backup} projectName={backup?.projectName} visible={backupVisible && sameProjectScope(backup, currentScope.current)} onClose={() => setBackupVisible(false)} /></Suspense>
    <Suspense fallback={restoreVisible ? <p role="status">{t('전체 복원을 불러오는 중…')}</p> : null}><ProjectRestorePanel resume={restoreResume} visible={restoreVisible} onClose={() => setRestoreVisible(false)} onOpenProject={navigate} /></Suspense>
    {currentScope.current && <Suspense fallback={documentImportVisible ? <p role="status">{t('문서 가져오기를 불러오는 중…')}</p> : null}><DocumentImportPanel key={currentScope.current.projectId} scope={currentScope.current} visible={documentImportVisible && sameProjectScope(documentImporter, currentScope.current)} request={sameProjectScope(documentImporter, currentScope.current) ? documentImporter : null} onClose={() => setDocumentImportVisible(false)} /></Suspense>}
    {currentScope.current && <Suspense fallback={importVisible ? <p role="status">{t('시트 가져오기를 불러오는 중…')}</p> : null}><SheetImportPanel key={currentScope.current.projectId} scope={currentScope.current} visible={importVisible && sameProjectScope(importer, currentScope.current)} request={sameProjectScope(importer, currentScope.current) ? importer : null} onClose={() => setImportVisible(false)} /></Suspense>}
    {diagnostics && diagnostics.location === path + search && sameProjectScope(diagnostics, currentScope.current) && <Suspense fallback=<p role="status">{t('프로젝트 진단을 불러오는 중…')}</p>><ProjectDiagnosticsPanel key={`${diagnostics.projectId}:${diagnostics.location}`} scope={diagnostics} projectName={diagnostics.projectName} onClose={() => setDiagnostics(null)} /></Suspense>}
    {searchScope && <Suspense fallback=<p role="status">{t('검색을 불러오는 중…')}</p>><SearchDialog key={searchScope.projectId} scope={searchScope} projectName={searchScope.projectName} initialDomain={searchScope.domain} onClose={() => { composing.current = false; setSearchScope(null); }} navigate={url => { const moved = navigate(url); if (moved) setSearchScope(null); return moved; }} /></Suspense>}
    {openedLocal && <div hidden={path !== '/lab'}><Suspense fallback=<p role="status">{t('편집 미리보기를 불러오는 중…')}</p>><App /></Suspense></div>}
    {documentWorkspace ? <Suspense fallback=<p role="status">{t('문서 작업 공간을 불러오는 중…')}</p>><DocumentWorkspace key={documentWorkspace.projectId} route={documentWorkspace} navigate={navigate} /></Suspense>
      : mediaWorkspace ? <Suspense fallback=<p role="status">{t('미디어 자료실을 불러오는 중…')}</p>><MediaWorkspace key={mediaWorkspace.projectId} route={mediaWorkspace} navigate={navigate} /></Suspense>
      : sheetWorkspace ? <Suspense fallback=<p role="status">{t('시트 작업 공간을 불러오는 중…')}</p>><SheetWorkspace key={sheetWorkspace.projectId} route={sheetWorkspace} navigate={navigate} /></Suspense>
      : savedViewWorkspace ? <Suspense fallback=<p role="status">{t('저장된 보기를 불러오는 중…')}</p>><ViewWorkspace key={`${savedViewWorkspace.projectId}-${savedViewWorkspace.viewId}`} route={savedViewWorkspace} navigate={navigate} /></Suspense>
      : gitWorkspace ? <Suspense fallback=<p role="status">{t('변경 사항을 불러오는 중…')}</p>><GitWorkspace key={gitWorkspace.projectId} route={gitWorkspace} navigate={navigate} /></Suspense>
      : invalidWorkspace || invalidMedia || invalidSheet || invalidView || invalidGit ? <main><p role="alert">{t('자료 주소를 확인해 주세요.')}</p><a href="/main">{t('현재 프로젝트로')}</a></main>
      : path === '/main' ? <ProjectEntry navigate={navigate} />
      : isProject && <ProjectApp path={path} navigate={navigate} />}
    {path === '/' && <LandingPage navigate={navigate} />}
    {path === '/settings' && <SettingsApp navigate={navigate} />}
    {path === '/mcp-guide' && <McpGuide navigate={navigate} />}
    {!isProject && !['/', '/lab', '/settings', '/mcp-guide'].includes(path) && <main><p role="alert">{t('없는 주소입니다.')}</p><a href="/main">{t('현재 프로젝트로')}</a></main>}
    {settings?.kind === 'system' && path !== '/settings' && <SettingsApp projectScope={currentScope.current} navigate={next => { if (navigate(next)) setSettings(null); }} onClose={() => setSettings(null)} />}
    {settings?.kind === 'project' && <Suspense fallback={null}><ProjectSettingsDialog key={settings.projectId} scope={settings} projectName={settings.projectName} navigate={next => { if (navigate(next)) setSettings(null); }} onClose={() => setSettings(null)} /></Suspense>}
    {assistantScope.current && <Suspense fallback={null}><AssistantDock key={assistantScope.current.projectId} projectId={assistantScope.current.projectId}
      openRequest={assistantRequest.projectId === assistantScope.current.projectId ? assistantRequest.sequence : 0} navigate={navigate} /></Suspense>}
    <AgentGuidanceNote />
  </>;
}

ReactDOM.createRoot(document.getElementById('root')!).render(<React.StrictMode><Site /></React.StrictMode>);
