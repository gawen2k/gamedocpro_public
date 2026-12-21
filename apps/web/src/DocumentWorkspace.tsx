import { readMediaHistoryRevertObservation } from './mediaHistoryRevert';
import { resolveSearch, validatedSearchHref } from './search';
import { workspaceRefreshEvent, workspaceRefreshMatches } from './projectScope';
import { lazy, memo, Suspense, useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState, type FormEvent, type MouseEvent, type ReactNode } from 'react';
import { ApiError, apiMessage } from './apiError';
import { projectRequest, projectRoute, type Project } from './project';
import { DocumentBlockView, type DocumentLinkContext } from './DocumentBlock';
import DocumentEditor, { type DocumentEditorHandle } from './DocumentEditor';
import { conflictingBlocks, type DocumentEdit } from './documentEdit';
import { MediaAttach, MediaBlock } from './MediaBlock';
import { DocumentThumbnailCache } from './MediaViewer';
import { DocumentThumbnails } from './media';
import { documentLayoutClasses, documentMediaWidthStyle } from './mediaLayout';
import { SheetEmbed } from './SheetEmbed';
import { SheetAttach } from './SheetAttach';
import DocumentHistoryPanel from './DocumentHistoryPanel';
import ReferencesPanel from './ReferencesPanel';
import DocumentExportPanel from './DocumentExportPanel';
import FileNamesDialog from './FileNamesDialog';
import ResourceDeleteDialog, { type DeleteTarget } from './ResourceDeleteDialog';
import { historyReadDeniedEvent, historyReadDenialMatches, notifyHistoryReadDenied } from './historyReadAccess';
import { checkProposalWrite, installProposalGuard } from './proposalGuard';
import { installDocumentCreateGuard } from './documentCreateGuard';
import { installRowProposalGuard } from './rowProposalGuard';
import { installSheetImportCreateGuard } from './sheetImport';
import { openDocumentImport } from './documentImport';
import { blockTitle, documentRoute, mutationTicket, workspaceRequest, type CreateDocumentInput, type EditDocumentBodyInput, type EditDocumentMetadataInput, type GitStatus, type MutationTicket, type ResourceList, type SavedChange, type WorkspaceDocument, type WorkspaceRoute } from './workspace';
import ProjectNavigator from './ProjectNavigator';
import type { StructureResource } from './projectStructure';
import ProjectSidebar, { useSidebarTab } from './ProjectSidebar';
import { sectionLinks } from './projectTree';
import { ChromeIcon, DrawerBackdrop, DrawerToggle, MenuButton, useWorkspaceDrawer, useWorkspaceNotice, WorkspaceNotice } from './WorkspaceChrome';
import { WorkspaceModeSwitch } from './WorkspaceModeSwitch';
import { announceWorkspaceStatusSlot } from './WorkspaceStatusBar';
import { useSavedResourceRefresh } from './savedResourceEvents';
import type { Block } from './types';
import { t } from './i18n';
import './document-workspace.css';
import './document-panels.css';

const InlineGitView = lazy(() => import('./GitWorkspace').then(module => ({ default: module.InlineGitView })));

type Navigate = (path: string) => void;
const statusNames: Record<string, string> = { idea: t('아이디어'), draft: t('초안'), review: t('검토 중'), approved: t('확정'), archived: t('보관됨') };

/** A repeated status poll returns an equal value; keep the previous object so the screen does not re-render. */
export function keepEqualGitStatus(previous: GitStatus | null, next: GitStatus): GitStatus {
  return previous !== null && JSON.stringify(previous) === JSON.stringify(next) ? previous : next;
}


type BodySaveAttempt = { fingerprint: string; idsKey: string; ids?: string[]; ticket?: MutationTicket<EditDocumentBodyInput>; uncertain: boolean };
function bodyTicket(digest: string, edits: DocumentEdit[], ids: string[]): MutationTicket<EditDocumentBodyInput> {
  let next = 0;
  return mutationTicket({ expected_digest: digest, operations: edits.map(edit => edit.op === 'insert_blocks'
    ? { op: edit.op, after_block_id: edit.after_block_id, blocks: edit.bodies.map(body => ({ id: ids[next++], body })) } : edit) });
}
/** Names the line the original cannot hold instead of the general rule list. */
function bodySaveMessage(problem: unknown): string {
  const issues = problem instanceof ApiError && problem.code === 'invalid_block_body' ? (problem.details as { issues?: { snippet?: unknown }[] } | null)?.issues : undefined;
  const snippet = issues?.[0]?.snippet;
  return typeof snippet === 'string' ? t('문서 원본이 지원하지 않는 표기가 있어 저장하지 않았습니다: “{snippet}”{more}. 해당 줄을 고치거나 인라인 코드(`)로 감싸 주세요. 입력은 유지됩니다.', { snippet: snippet.trim(), more: issues!.length > 1 ? t(' 외 {count}곳', { count: issues!.length - 1 }) : '' }) : apiMessage(problem);
}

type DocumentTextBlockProps = {
  block: Block; index: number; projectId: string; documentId: string | null | undefined;
  highlighted: boolean; disabled: boolean; layoutClass?: string;
  linkContext: DocumentLinkContext;
  onEdit?: (id: string) => void; onGoToBlock: (event: MouseEvent<HTMLAnchorElement>, id: string) => void;
};

/**
 * A read-only text/raw block. Memoized with stable callbacks so status polls, input state and other
 * workspace updates re-render only blocks whose own props changed.
 */
const DocumentTextBlock = memo(function DocumentTextBlock({ block, index, projectId, documentId, highlighted, disabled, layoutClass, linkContext, onEdit, onGoToBlock }: DocumentTextBlockProps) {
  const title = blockTitle(block, index);
  return <section className={`doc-block doc-block-${block.kind === 'gd-media' ? 'media' : block.kind === 'gd-sheet' ? 'sheet' : block.id && block.editable ? 'text' : 'raw'}${highlighted ? ' doc-block-highlighted' : ''}${layoutClass ? ` ${layoutClass}` : ''}`} id={block.id ? `document-block-${block.id}` : undefined} aria-label={title}>
    <div className="doc-block-heading"><span>{title}</span>{block.id && <a href={documentRoute(projectId, documentId, block.id)} aria-label={t('블록 바로가기')} onClick={event => onGoToBlock(event, block.id!)}>↗</a>}</div>
    <DocumentBlockView block={block} linkContext={linkContext} onEdit={onEdit && block.id ? () => onEdit(block.id!) : undefined} disabled={disabled} />
  </section>;
});

export default function DocumentWorkspace({ route, navigate }: { route: WorkspaceRoute; navigate: Navigate }) {
  return <DocumentWorkspaceContent key={route.projectId} route={route} navigate={navigate} />;
}

function DocumentWorkspaceContent({ route, navigate }: { route: WorkspaceRoute; navigate: Navigate }) {
  const [thumbnailCache] = useState(() => new DocumentThumbnails());
  const [project, setProject] = useState<Project | null>(null);
  const [catalog, setCatalog] = useState<ResourceList | null>(null);
  const [opened, setOpened] = useState<WorkspaceDocument | null>(null);
  const [tabs, setTabs] = useState<{ id: string; title: string }[]>([]);
  const [git, setGit] = useState<GitStatus | null>(null);
  const [statusError, setStatusError] = useState('');
  const [error, setError] = useState('');
  const { notice, noticeId, setNotice, dismissNotice } = useWorkspaceNotice();
  const [loading, setLoading] = useState(true);
  // The whole document is edited at once; `start` is only where the cursor begins.
  const [editing, setEditing] = useState<{ start: string | null } | null>(null);
  const [dirty, setDirty] = useState(false);
  const [busy, setBusy] = useState(false);
  const [creating, setCreating] = useState(false);
  const [createUncertain, setCreateUncertain] = useState(false);
  const [title, setTitle] = useState('');
  const [body, setBody] = useState('');
  const [titleEditing, setTitleEditing] = useState(false);
  const [newTitle, setNewTitle] = useState('');
  const [conflict, setConflict] = useState<string[]>([]);
  const [latest, setLatest] = useState<WorkspaceDocument | null>(null);
  const [needsRefresh, setNeedsRefresh] = useState(false);
  // Another save (an external MCP client, another tab) changed the open document while input was in progress.
  const [externalSaved, setExternalSaved] = useState(false);
  const [sidebarOpen, setSidebarOpen] = useState(() => window.innerWidth > 760);
  const drawer = useWorkspaceDrawer(`${route.projectId}:${route.documentId ?? ''}`);
  const [attachingMedia, setAttachingMedia] = useState(false);
  const [attachingSheet, setAttachingSheet] = useState(false);
  const [historyOpen, setHistoryOpen] = useState(false);
  const [referencesOpen, setReferencesOpen] = useState(false);
  const [exportOpen, setExportOpen] = useState<string | null>(null);
  const [deleting, setDeleting] = useState<DeleteTarget | null>(null);
  const [aligning, setAligning] = useState<{ documentId: string | null } | null>(null);
  // One right panel shown only while Git history or references is toggled open.
  const [panelTab, setPanelTab] = useState<'history' | 'references'>('history');
  const sidebarTab = useSidebarTab({ projectId: route.projectId }, git, () => { void readStatus(); });
  useEffect(() => {
    document.documentElement.classList.add('doc-panel-host'); announceWorkspaceStatusSlot();
    return () => { document.documentElement.classList.remove('doc-panel-host'); window.setTimeout(announceWorkspaceStatusSlot); };
  }, []);
  const historyRevertLocked = useRef(false); const historyReadDenied = useRef(false);
  const [mediaStates, setMediaStates] = useState<Record<string, { dirty: boolean; busy: boolean }>>({});
  const mediaStatesRef = useRef(mediaStates);
  const mediaCallbacks = useRef(new Map<string, (dirty: boolean, busy: boolean) => void>());
  const dirtyRef = useRef(false);
  const busyRef = useRef(false);
  const refreshRef = useRef<() => Promise<void>>(async () => {});
  const guard = useRef(false);
  const openedRef = useRef(opened);
  const loadedDocumentIdentity = useRef<string | null>(null);
  const editorHandle = useRef<DocumentEditorHandle | null>(null);
  const heldPosition = useRef<{ id: string; top: number } | null>(null);
  const saveAttempt = useRef<BodySaveAttempt | null>(null);
  const createAttempt = useRef<{ fingerprint: string; idsKey: string; key: string; requestId: string; ids?: string[]; ticket?: MutationTicket<CreateDocumentInput> } | null>(null);
  const titleAttempt = useRef<{ fingerprint: string; ticket: MutationTicket<EditDocumentMetadataInput> } | null>(null);
  const proposalComposing = useRef(false); const proposalWriteBlocked = useRef(false);
  const createWriteBlocked = useRef(false);
  const rowParentComposing = useRef(false); const rowParentBlocked = useRef(false);
  const documentIdentity = `${route.projectId}:${route.documentId ?? ''}`; const currentDocumentIdentity = useRef(documentIdentity); currentDocumentIdentity.current = documentIdentity;
  const exportIdentity = `${documentIdentity}:${route.blockId ?? ''}`; const currentExportIdentity = useRef(exportIdentity); currentExportIdentity.current = exportIdentity;
  useEffect(() => { setExportOpen(null); }, [exportIdentity]);
  const createScopeIdentity = `${route.projectId}`; const currentCreateScope = useRef(createScopeIdentity); currentCreateScope.current = createScopeIdentity;
  // Media layout (ADR 0117): per-block float, width and clear classes derived from the saved blocks.
  const layoutClasses = useMemo(() => documentLayoutClasses(opened?.blocks ?? []), [opened?.blocks]);
  const blockedWrites = git?.recovery_required || git?.reconciliation_required;
  const documentWriteLocked = !!blockedWrites || needsRefresh;
  const formDirty = (creating && !!(title || body)) || (titleEditing && newTitle !== String(opened?.metadata.title ?? ''));
  const mediaPending = Object.values(mediaStates).some(item => item.dirty || item.busy);
  const newDocumentDisabled = documentWriteLocked || busy || dirty || titleEditing || mediaPending;
  guard.current = dirty || busy || formDirty || createUncertain || mediaPending || attachingSheet;
  proposalWriteBlocked.current = guard.current || loading || !opened || String(opened.metadata.id) !== route.documentId || titleEditing || creating || attachingMedia || attachingSheet || !!saveAttempt.current || !!titleAttempt.current || !!createAttempt.current?.ticket || needsRefresh || !!git?.recovery_required || !!git?.reconciliation_required;
  createWriteBlocked.current = busy || loading || creating || createUncertain || !!saveAttempt.current || !!titleAttempt.current || !!createAttempt.current || Object.values(mediaStates).some(item => item.busy) || needsRefresh || !!git?.recovery_required || !!git?.reconciliation_required;
  rowParentBlocked.current = dirty || busy || formDirty || createUncertain || loading || !opened || String(opened.metadata.id) !== route.documentId || titleEditing || creating || attachingMedia || attachingSheet || !!saveAttempt.current || !!titleAttempt.current || !!createAttempt.current?.ticket || needsRefresh || !!git?.recovery_required || !!git?.reconciliation_required;
  useEffect(() => installSheetImportCreateGuard(route, () => rowParentBlocked.current || rowParentComposing.current || proposalComposing.current || historyReadDenied.current, () => setNotice(t('가져오기를 적용하기 전에 문서 입력·한글 조합·저장 상태를 확인해 주세요. 파일과 입력은 유지됩니다.'))), [route.projectId]);
  openedRef.current = opened;

  const markDirty = useCallback((value: boolean) => { dirtyRef.current = value; setDirty(value); }, []);
  const markBusy = (value: boolean) => { busyRef.current = value; setBusy(value); };
  function mediaStateCallback(id: string) {
    if (!mediaCallbacks.current.has(id)) mediaCallbacks.current.set(id, (mediaDirty, mediaBusy) => {
      const previous = mediaStatesRef.current[id];
      if ((previous?.dirty ?? false) === mediaDirty && (previous?.busy ?? false) === mediaBusy) return;
      const next = { ...mediaStatesRef.current };
      if (mediaDirty || mediaBusy) next[id] = { dirty: mediaDirty, busy: mediaBusy };
      else delete next[id];
      mediaStatesRef.current = next; setMediaStates(next);
    });
    return mediaCallbacks.current.get(id)!;
  }
  function otherMediaPending(id: string) {
    return Object.entries(mediaStates).some(([key, value]) => key !== id && (value.dirty || value.busy));
  }
  function closeHistoryOnReadDenial(problem: unknown, signal?: AbortSignal) {
    if (!signal?.aborted && currentDocumentIdentity.current === documentIdentity && problem instanceof ApiError && [401, 403, 404].includes(problem.status)) { historyReadDenied.current = true; setHistoryOpen(false); notifyHistoryReadDenied(route, problem); }
  }
  useEffect(() => { const denied = (event: Event) => { if (historyReadDenialMatches(event, route)) { historyReadDenied.current = true; setHistoryOpen(false); setReferencesOpen(false); setExportOpen(null); setNotice(t('현재 읽기 권한이나 자료 위치를 확인하지 못해 문서 내보내기와 Git 이력을 닫았습니다. 현재 입력과 저장 요청은 유지됩니다.')); } }; window.addEventListener(historyReadDeniedEvent, denied); return () => window.removeEventListener(historyReadDeniedEvent, denied); }, [route.projectId]);
  const readDocument = (id: string, signal?: AbortSignal) => workspaceRequest<WorkspaceDocument>(route, `/documents/${encodeURIComponent(id)}`, { signal }).catch(problem => { closeHistoryOnReadDenial(problem, signal); throw problem; });
  const readStatus = async (signal?: AbortSignal) => {
    try { const value = await workspaceRequest<GitStatus>(route, '/git/status', { signal }); if (!signal?.aborted && currentDocumentIdentity.current === documentIdentity) { historyReadDenied.current = false; setGit(previous => keepEqualGitStatus(previous, value)); setStatusError(''); } }
    catch (problem) { closeHistoryOnReadDenial(problem, signal); if (!signal?.aborted) setStatusError(apiMessage(problem)); }
  };
  const readCatalog = async (offset = 0, signal?: AbortSignal) => {
    const query = new URLSearchParams({ kind: 'doc', limit: '100', offset: String(offset) });
    if (offset && catalog) query.set('expected_digest', catalog.digest);
    const value = await workspaceRequest<ResourceList>(route, `/resources?${query}`, { signal }).catch(problem => { closeHistoryOnReadDenial(problem, signal); throw problem; });
    if (!signal?.aborted) setCatalog(value);
  };
  const acceptDocument = (value: WorkspaceDocument) => {
    setOpened(value); openedRef.current = value; loadedDocumentIdentity.current = documentIdentity; setExternalSaved(false);
    const id = String(value.metadata.id);
    setTabs(items => [...items.filter(item => item.id !== id), { id, title: String(value.metadata.title) }].slice(-12));
  };

  useEffect(() => {
    const beforeNavigate = (event: Event) => { if (guard.current) { event.preventDefault(); setNotice(t('편집 중인 내용을 먼저 저장하거나 편집을 취소해 주세요.')); } };
    const beforeUnload = (event: BeforeUnloadEvent) => { if (guard.current) { event.preventDefault(); event.returnValue = ''; } };
    window.addEventListener('gdp:before-navigate', beforeNavigate);
    window.addEventListener('beforeunload', beforeUnload);
    return () => { window.removeEventListener('gdp:before-navigate', beforeNavigate); window.removeEventListener('beforeunload', beforeUnload); };
  }, []);
  useEffect(() => {
    const refreshCurrent = (event: Event) => { if (!guard.current && !busyRef.current && workspaceRefreshMatches(event, documentRoute(route.projectId, route.documentId, route.blockId))) void refreshRef.current(); };
    window.addEventListener(workspaceRefreshEvent, refreshCurrent);
    return () => window.removeEventListener(workspaceRefreshEvent, refreshCurrent);
  }, [route.projectId, route.documentId, route.blockId]);

  useEffect(() => {
    let live = true; let active: AbortController | null = null;
    const refreshCreated = async () => {
      active?.abort(); const controller = new AbortController(); active = controller;
      const current = () => live && !controller.signal.aborted && currentCreateScope.current === createScopeIdentity;
      if (!current()) return;
      if (createWriteBlocked.current || proposalComposing.current) { setNotice(t('새 문서는 저장됐습니다. 현재 입력과 저장 상태를 먼저 확인한 뒤 문서 목록을 새로 확인해 주세요.')); return; }
      try {
        const [resources, status] = await Promise.all([
          workspaceRequest<ResourceList>(route, '/resources?kind=doc&limit=100&offset=0', { signal: controller.signal }),
          workspaceRequest<GitStatus>(route, '/git/status', { signal: controller.signal }),
        ]);
        if (!current()) return;
        if (createWriteBlocked.current || proposalComposing.current) { setNotice(t('새 문서는 저장됐습니다. 현재 입력은 유지하며 문서 목록과 저장 상태는 따로 확인해 주세요.')); return; }
        setCatalog(resources); setGit(status); setStatusError('');
        setNotice(t('새 문서의 저장과 목록을 확인했습니다. 열린 문서의 입력은 유지됩니다.'));
      } catch { if (current()) setNotice(t('새 문서는 저장됐지만 문서 목록 또는 Git 상태를 확인하지 못했습니다. 현재 입력은 유지됩니다.')); }
    };
    const stop = installDocumentCreateGuard(route, () => currentCreateScope.current === createScopeIdentity && (createWriteBlocked.current || proposalComposing.current), () => setNotice(t('문서 생성·한글 조합·저장 상태를 먼저 확인해 주세요. 변경안과 현재 입력은 유지됩니다.')), () => { void refreshCreated(); });
    return () => { live = false; active?.abort(); stop(); };
  }, [route.projectId]);

  useEffect(() => {
    if (!route.documentId) return;
    const id = route.documentId; let live = true; let active: AbortController | null = null;
    const preserved = t('변경안이 원본에 저장됐습니다. 편집 중인 입력은 유지하며 최신 원문은 따로 확인해 주세요.');
    const refreshSaved = async () => {
      active?.abort(); active = null;
      if (currentDocumentIdentity.current !== documentIdentity) return;
      if (proposalWriteBlocked.current || proposalComposing.current) { setNeedsRefresh(true); setNotice(preserved); return; }
      const controller = new AbortController(); active = controller;
      const current = () => live && !controller.signal.aborted && currentDocumentIdentity.current === documentIdentity;
      try {
        const fresh = await readDocument(id, controller.signal); if (!current()) return;
        if (proposalWriteBlocked.current || proposalComposing.current) { setLatest(fresh); setNeedsRefresh(true); setNotice(preserved); return; }
        acceptDocument(fresh); await readCatalog(0, controller.signal); if (!current()) return;
        if (proposalWriteBlocked.current || proposalComposing.current) { setNeedsRefresh(true); setNotice(preserved); return; }
        await readStatus(controller.signal); if (!current()) return;
        if (proposalWriteBlocked.current || proposalComposing.current) { setNeedsRefresh(true); setNotice(preserved); return; }
        setNotice(t('검토한 변경안의 저장 원문과 Git 상태를 확인했습니다.'));
      } catch (problem) { if (current()) { setNeedsRefresh(true); setError(t('변경안은 저장됐지만 최신 문서 화면을 확인하지 못했습니다. 상태를 다시 확인해 주세요.')); setStatusError(apiMessage(problem)); } }
    };
    const stop = installProposalGuard(route, id, () => currentDocumentIdentity.current === documentIdentity && (proposalWriteBlocked.current || proposalComposing.current), () => setNotice(t('이 문서의 편집·한글 조합·저장 상태를 먼저 확인해 주세요. 변경안과 입력은 유지됩니다.')), () => { void refreshSaved(); });
    return () => { live = false; active?.abort(); stop(); proposalComposing.current = false; };
  }, [route.projectId, route.documentId]);

  const embeddedSheetIds = [...new Set(opened?.blocks.flatMap(block => block.kind === 'gd-sheet' && /^sheet_[A-Za-z0-9][A-Za-z0-9_-]*$/.test(block.attrs.sheet ?? '') ? [block.attrs.sheet] : []) ?? [])];
  const embeddedSheetIdentity = JSON.stringify(embeddedSheetIds);
  useEffect(() => {
    const stops = embeddedSheetIds.map(id => installRowProposalGuard(route, id, () => currentDocumentIdentity.current === documentIdentity && (rowParentBlocked.current || rowParentComposing.current), () => setNotice(t('문서의 편집·한글 조합·저장 상태를 먼저 확인해 주세요. 행 변경안과 입력은 유지됩니다.')), () => {}));
    return () => { stops.forEach(stop => stop()); rowParentComposing.current = false; };
  }, [documentIdentity, embeddedSheetIdentity]);

  useEffect(() => {
    const current = openedRef.current;
    // The block query selects a position within the loaded document.
    if (loadedDocumentIdentity.current === documentIdentity && current &&
        (route.blockId ? current.blocks.some(block => block.id === route.blockId) : current.metadata.status !== 'archived')) return;
    const controller = new AbortController();
    loadedDocumentIdentity.current = null;
    historyRevertLocked.current = false; historyReadDenied.current = false;
    setLoading(true); setError(''); setOpened(null); setEditing(null); setCreating(false); setTitleEditing(false); setAttachingMedia(false); setAttachingSheet(false); setHistoryOpen(false); setReferencesOpen(false); markDirty(false);
    mediaStatesRef.current = {}; setMediaStates({});
    setConflict([]); setLatest(null); setNeedsRefresh(false); setExternalSaved(false); setCreateUncertain(false); saveAttempt.current = null; titleAttempt.current = null; createAttempt.current = null;
    const open = async () => {
      const [value] = await Promise.all([
        projectRequest<Project>(`/projects/${encodeURIComponent(route.projectId)}`, { signal: controller.signal }),
        readCatalog(0, controller.signal), readStatus(controller.signal),
      ]);
      if (controller.signal.aborted) return;
      setProject(value);
      if (!route.documentId) return;
      let current: WorkspaceDocument;
      try { current = await readDocument(route.documentId, controller.signal); }
      catch (problem) {
        if (!route.blockId || !(problem instanceof ApiError) || problem.status !== 404) throw problem;
        const owner = await workspaceRequest<{ kind: string; resource_id?: string }>(route, `/resources/${encodeURIComponent(route.blockId)}`, { signal: controller.signal });
        if (owner.kind !== 'block' || !owner.resource_id) throw problem;
        if (!controller.signal.aborted) navigate(documentRoute(route.projectId, owner.resource_id, route.blockId));
        return;
      }
      if (controller.signal.aborted) return;
      if (!route.blockId && current.metadata.status === 'archived') {
        const reference = { target_kind: 'doc' as const, resource_id: route.documentId, observed_digest: current.digest, digest_scope: 'resource' as const };
        const resolved = await resolveSearch(route, reference, controller.signal);
        if (controller.signal.aborted || currentDocumentIdentity.current !== documentIdentity) return;
        const href = validatedSearchHref(route, resolved, reference);
        if (resolved.target.resource_id !== route.documentId) {
          if (guard.current || proposalComposing.current) { setNotice(t('문서 통합으로 연결 위치가 바뀌었습니다. 편집·한글 조합·저장 상태를 먼저 확인해 주세요. 입력은 유지됩니다.')); return; }
          const event = new Event('gdp:before-navigate', { cancelable: true });
          if (!window.dispatchEvent(event) || guard.current || proposalComposing.current || controller.signal.aborted || currentDocumentIdentity.current !== documentIdentity) return;
          navigate(href); return;
        }
      }
      if (route.blockId && !current.blocks.some(block => block.id === route.blockId)) {
        const owner = await workspaceRequest<{ kind: string; resource_id?: string }>(route, `/resources/${encodeURIComponent(route.blockId)}`, { signal: controller.signal });
        if (owner.kind === 'block' && owner.resource_id && owner.resource_id !== route.documentId) {
          if (!controller.signal.aborted) navigate(documentRoute(route.projectId, owner.resource_id, route.blockId));
          return;
        }
        throw new ApiError(t('지정한 블록을 찾을 수 없습니다.'), 404);
      }
      acceptDocument(current);
    };
    void open().catch(problem => { if (!controller.signal.aborted) setError(apiMessage(problem)); })
      .finally(() => { if (!controller.signal.aborted) setLoading(false); });
    return () => controller.abort();
  }, [route.projectId, route.documentId, route.blockId]);

  function scrollToBlock(id: string) {
    window.document.getElementById(`document-block-${id}`)?.scrollIntoView({ block: 'center', behavior: 'smooth' });
  }
  useEffect(() => {
    if (route.blockId && opened?.metadata.id === route.documentId) scrollToBlock(route.blockId);
  }, [route.blockId, route.documentId, opened?.metadata.id]);

  useEffect(() => {
    const controller = new AbortController();
    let running = false;
    const poll = async () => {
      if (running || busyRef.current || Object.values(mediaStatesRef.current).some(item => item.busy)) return;
      running = true;
      try {
        await readStatus(controller.signal);
        await checkSavedRef.current(controller.signal);
      } catch (problem) { if (!controller.signal.aborted) setStatusError(apiMessage(problem)); }
      finally { running = false; }
    };
    const timer = window.setInterval(() => { void poll(); }, 3000);
    return () => { window.clearInterval(timer); controller.abort(); };
  }, [route.projectId, route.documentId]);

  /**
   * Compares the open document with its latest saved original. Without input in progress the
   * screen takes the latest original; with input it keeps the input and offers the latest one.
   * Resolves `true` while this screen's own save is in flight so the caller checks again later.
   */
  async function checkSaved(signal?: AbortSignal): Promise<boolean> {
    const id = route.documentId; const identity = documentIdentity;
    const saving = () => busyRef.current || Object.values(mediaStatesRef.current).some(item => item.busy);
    if (!id || !openedRef.current || loadedDocumentIdentity.current !== identity) return false;
    if (saving()) return true;
    const fresh = await readDocument(id, signal);
    const current = openedRef.current;
    if (signal?.aborted || currentDocumentIdentity.current !== identity || loadedDocumentIdentity.current !== identity || !current) return false;
    if (saving()) return true;
    if (fresh.digest === current.digest) return false;
    if (dirtyRef.current || guard.current || proposalComposing.current) {
      // Only blocks this input changes can conflict; a save elsewhere in the document is kept alongside.
      if (dirtyRef.current) setConflict(conflictingBlocks(editorHandle.current?.edits() ?? [], current.blocks, fresh.blocks));
      setLatest(fresh); setExternalSaved(true); return false;
    }
    acceptDocument(fresh); return false;
  }
  const checkSavedRef = useRef(checkSaved); checkSavedRef.current = checkSaved;
  const scheduleSavedCheck = useSavedResourceRefresh(route, async () => {
    // The document list (titles, new documents) follows every save; it holds no input.
    await readCatalog().catch(() => undefined);
    return checkSavedRef.current();
  });
  const inputInProgress = guard.current || proposalComposing.current;
  // Once the input is saved or cancelled, take the latest original that arrived meanwhile.
  useEffect(() => { if (externalSaved && !inputInProgress) scheduleSavedCheck(); }, [externalSaved, inputInProgress, scheduleSavedCheck]);
  function reloadExternal() { if (!busyRef.current && !guard.current) void refresh(); }

  function go(event: MouseEvent<HTMLAnchorElement>, url: string) {
    if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
    event.preventDefault(); navigate(url);
  }
  function goToBlock(event: MouseEvent<HTMLAnchorElement>, id: string) {
    if (event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
    event.preventDefault();
    if (id === route.blockId) scrollToBlock(id);
    else navigate(documentRoute(route.projectId, route.documentId, id));
  }
  async function refresh() {
    markBusy(true);
    try { await readCatalog(); if (route.documentId) { const fresh = await readDocument(route.documentId); if (dirtyRef.current) setLatest(fresh); else acceptDocument(fresh); } await readStatus(); setNeedsRefresh(false); }
    catch (problem) { setError(apiMessage(problem)); }
    finally { markBusy(false); }
  }
  refreshRef.current = refresh;
  /**
   * Saves every changed block of the open document as one save. A save elsewhere that left those blocks
   * alone is kept: the same edits are sent again on top of the latest original.
   */
  async function saveBody(edits: DocumentEdit[]) {
    const base = openedRef.current;
    if (!base || !route.documentId || documentWriteLocked || busyRef.current) throw new Error(t('먼저 최신 저장 상태를 확인해 주세요.'));
    const path = `/documents/${encodeURIComponent(route.documentId)}/body`; const fingerprint = JSON.stringify([route.documentId, base.digest, edits]);
    if (saveAttempt.current?.fingerprint !== fingerprint) saveAttempt.current = { fingerprint, idsKey: crypto.randomUUID(), uncertain: false };
    const attempt = saveAttempt.current;
    markBusy(true); setError('');
    try {
      const count = edits.reduce((total, edit) => total + (edit.op === 'insert_blocks' ? edit.bodies.length : 0), 0);
      if (count && !attempt.ids) attempt.ids = (await workspaceRequest<{ ids: string[] }>(route, '/ids', { ticket: { key: attempt.idsKey, body: { kinds: Array(count).fill('blk') } } })).ids;
      let target = latest ?? base;
      for (let tries = 0; ; tries += 1) {
        // A request whose result is unknown is repeated exactly, so it cannot be saved twice.
        if (!attempt.ticket || !attempt.uncertain) {
          const conflicts = conflictingBlocks(edits, base.blocks, target.blocks);
          if (conflicts.length) { setLatest(target); setConflict(conflicts); throw new ApiError(t('편집한 블록이 다른 곳에서 먼저 저장됐습니다. 최신 원문과 비교해 주세요.'), 412); }
          if (attempt.ticket?.body.expected_digest !== target.digest) attempt.ticket = bodyTicket(target.digest, edits, attempt.ids ?? []);
        }
        try {
          const saved = await workspaceRequest<SavedChange>(route, path, { ticket: attempt.ticket, method: 'PATCH' });
          if (!saved.saved) throw new ApiError(t('원본 저장 결과를 확인하지 못했습니다. 같은 요청을 다시 시도해 주세요.'), 0);
          break;
        } catch (problem) {
          attempt.uncertain = !(problem instanceof ApiError) || problem.status === 0 || problem.status >= 500;
          if (!(problem instanceof ApiError) || problem.status !== 412 || tries >= 2) throw problem;
          target = await readDocument(route.documentId);
        }
      }
      saveAttempt.current = null; setConflict([]); setLatest(null); setNotice(t('원본을 저장했습니다.'));
      try { acceptDocument(await readDocument(route.documentId)); await readCatalog(); }
      catch { setNeedsRefresh(true); setError(t('원본은 저장됐지만 최신 화면을 불러오지 못했습니다. 상태를 다시 확인해 주세요.')); }
      await readStatus();
    } catch (problem) {
      setError(bodySaveMessage(problem)); throw problem;
    } finally { markBusy(false); }
  }
  function showCreateForm() {
    sidebarTab.setTab('tree');
    drawer.close();
    setCreating(true); setNotice(''); setError('');
  }
  async function createDocument(event: FormEvent) {
    event.preventDefault(); if (busyRef.current || !title.trim() || documentWriteLocked) return;
    const fingerprint = JSON.stringify([title, body]);
    if (createAttempt.current?.fingerprint !== fingerprint) createAttempt.current = { fingerprint, idsKey: crypto.randomUUID(), key: crypto.randomUUID(), requestId: `req_${crypto.randomUUID()}` };
    const attempt = createAttempt.current;
    markBusy(true); setError('');
    try {
      if (!attempt.ids) attempt.ids = (await workspaceRequest<{ ids: string[] }>(route, '/ids', { ticket: { key: attempt.idsKey, body: { kinds: ['doc', 'blk'] } } })).ids;
      if (!attempt.ticket) attempt.ticket = { key: attempt.key, body: { request_id: attempt.requestId, metadata: { format_version: 1, id: attempt.ids[0], title: title.trim(), module: 'general', status: 'draft', summary: '', tags: [], aliases: [], related_ids: [] }, blocks: [{ id: attempt.ids[1], kind: 'gd-block', body, attrs: {} }] } };
      const saved = await workspaceRequest<SavedChange>(route, '/documents', { ticket: attempt.ticket });
      if (!saved.saved) throw new ApiError(t('원본 저장 결과를 확인하지 못했습니다.'), 0);
      setTitle(''); setBody(''); setCreating(false); setCreateUncertain(false); createAttempt.current = null;
      guard.current = false; markBusy(false);
      setNotice(t('문서를 만들고 원본을 저장했습니다.'));
      navigate(documentRoute(route.projectId, attempt.ids[0]));
    } catch (problem) {
      if (attempt.ticket && (!(problem instanceof ApiError) || problem.status === 0 || problem.status >= 500 || (problem.status >= 200 && problem.status < 300))) {
        setCreateUncertain(true);
        setError(t('문서 생성 결과를 아직 확인하지 못했습니다. 입력을 보존했습니다. 같은 요청을 다시 보내 저장 결과를 확인해 주세요.'));
      } else setError(apiMessage(problem));
    }
    finally { markBusy(false); }
  }
  async function saveTitle(event: FormEvent) {
    event.preventDefault(); if (!opened || !route.documentId || busyRef.current || documentWriteLocked || !newTitle.trim()) return;
    const fingerprint = JSON.stringify([opened.digest, newTitle]);
    if (titleAttempt.current?.fingerprint !== fingerprint) titleAttempt.current = { fingerprint, ticket: mutationTicket({ expected_digest: opened.digest, patch: { title: newTitle.trim() } }) };
    markBusy(true); setError('');
    try {
      const saved = await workspaceRequest<SavedChange>(route, `/documents/${encodeURIComponent(route.documentId)}/metadata`, { ticket: titleAttempt.current.ticket, method: 'PATCH' });
      if (!saved.saved) throw new ApiError(t('제목 저장 결과를 확인하지 못했습니다. 같은 요청으로 다시 확인해 주세요.'), 0);
      setTitleEditing(false); titleAttempt.current = null; setNotice(t('제목을 저장했습니다.'));
      try { acceptDocument(await readDocument(route.documentId)); await readCatalog(); } catch { setNeedsRefresh(true); setError(t('제목은 저장됐지만 최신 화면을 불러오지 못했습니다. 상태를 다시 확인해 주세요.')); }
      await readStatus();
    } catch (problem) {  setError(apiMessage(problem)); }
    finally { markBusy(false); }
  }
  /**
   * Tree drag onto another module folder (ADR 0108 amendment): moves the document's module and
   * file path as one ordinary save. Not a commit; the move shows in 변경 사항 like other edits.
   */
  async function moveDocumentModule(resource: StructureResource, module: string): Promise<boolean> {
    if (busyRef.current || dirty || titleEditing || creating || mediaPending || documentWriteLocked) {
      setNotice(t('편집 중인 내용을 먼저 저장하거나 취소한 뒤 문서를 옮겨 주세요.'));
      return false;
    }
    markBusy(true); setError('');
    try {
      const current = await readDocument(resource.id);
      const ticket = mutationTicket({ expected_digest: current.digest, module });
      const saved = await workspaceRequest<SavedChange>(route, `/documents/${encodeURIComponent(resource.id)}/module`, { ticket, method: 'PATCH' });
      if (!saved.saved) throw new ApiError(t('문서 이동 결과를 확인하지 못했습니다. 목록을 새로 확인해 주세요.'), 0);
      setNotice(t('‘{title}’ 문서를 {module} 모듈로 옮겼습니다. 커밋은 변경 사항 화면에서 합니다.', { title: resource.title, module }));
      try { if (route.documentId === resource.id) acceptDocument(await readDocument(resource.id)); await readCatalog(); } catch { setNeedsRefresh(true); }
      await readStatus();
      return true;
    } catch (problem) {  setError(apiMessage(problem)); return false; }
    finally { markBusy(false); }
  }
  /** A whole-document delete (ADR 0120) is an uncommitted save; the list opens and 변경 사항 shows it. */
  async function documentDeleted(media: number) {
    const title = deleting?.title ?? '';
    setDeleting(null); markDirty(false); setEditing(null);
    setNotice(media ? t('‘{title}’ 문서와 미디어 {media}개를 지웠습니다. 커밋하기 전에는 변경 사항 화면에서 되살릴 수 있습니다.', { title, media }) : t('‘{title}’ 문서를 지웠습니다. 커밋하기 전에는 변경 사항 화면에서 되살릴 수 있습니다.', { title }));
    navigate(documentRoute(route.projectId, null, null));
    try { await readCatalog(); await readStatus(); } catch { setNeedsRefresh(true); }
  }
  /** File names follow titles only when asked (ADR 0126); the tree ⋯ menu opens this for the project. */
  function alignFileNames(documentId: string | null) {
    if (busyRef.current || dirty || titleEditing || creating || mediaPending || documentWriteLocked) {
      setNotice(t('편집 중인 내용을 먼저 저장하거나 취소한 뒤 파일명을 맞춰 주세요.'));
      return;
    }
    setAligning({ documentId });
  }
  async function fileNamesAligned(count: number, remaining: number) {
    setAligning(null);
    setNotice(`${t('문서 {count}개의 파일명을 제목에 맞췄습니다. 커밋은 변경 사항 화면에서 합니다.', { count })}${remaining ? ` ${t('남은 {remaining}개는 커밋한 뒤 다시 실행해 주세요.', { remaining })}` : ''}`);
    try { if (route.documentId) acceptDocument(await readDocument(route.documentId)); await readCatalog(); await readStatus(); } catch { setNeedsRefresh(true); }
  }
  async function checkLatest() {
    if (!route.documentId) return;
    try { setLatest(await readDocument(route.documentId)); }
    catch (problem) { setError(apiMessage(problem)); }
  }
  async function mediaSaved() {
    try {
      if (route.documentId) acceptDocument(await readDocument(route.documentId));
      await readCatalog(); await readStatus();
      setAttachingMedia(false); setNotice(t('미디어와 원본을 저장했습니다.'));
    } catch {
      setNeedsRefresh(true);
      setError(t('미디어는 저장됐지만 최신 화면을 불러오지 못했습니다. 상태를 다시 확인해 주세요.'));
    }
  }
  async function sheetSaved() {
    try {
      if (route.documentId) acceptDocument(await readDocument(route.documentId));
      await readCatalog(); await readStatus(); setAttachingSheet(false); setNotice(t('시트 원본을 저장했습니다.'));
    } catch (problem) { setNeedsRefresh(true); setError(t('원본은 저장됐지만 최신 화면을 불러오지 못했습니다. 상태를 다시 확인해 주세요.')); throw problem; }
  }
  function restartLatest() {
    if (!latest || busy) return;
    acceptDocument(latest); setLatest(null); setConflict([]); setEditing(null); markDirty(false); saveAttempt.current = null; setError(''); setNotice(t('입력 중이던 편집을 취소하고 최신 원문을 열었습니다.'));
  }
  // Reading and editing show the same document; the block being worked on stays where it was on screen.
  const blockTop = (id: string) => window.document.getElementById(`document-block-${id}`)?.getBoundingClientRect().top;
  function holdPosition(id: string | null) {
    const top = id ? blockTop(id) : undefined; heldPosition.current = id && top !== undefined ? { id, top } : null;
  }
  const restorePosition = useCallback(() => {
    const held = heldPosition.current; if (!held) return;
    const element = window.document.getElementById(`document-block-${held.id}`); if (!element) return;
    let scroller = element.parentElement;
    while (scroller && !(scroller.scrollHeight > scroller.clientHeight && ['auto', 'scroll'].includes(getComputedStyle(scroller).overflowY))) scroller = scroller.parentElement;
    const move = element.getBoundingClientRect().top - held.top;
    if (Math.abs(move) > 1) (scroller ?? window.document.scrollingElement)?.scrollBy?.({ top: move, behavior: 'instant' });
  }, []);
  useLayoutEffect(() => {
    if (!heldPosition.current) return;
    restorePosition();
    // Media, sheets and skipped off-screen blocks get their height later. Keep the place until the user moves.
    const content = window.document.querySelector('.doc-article'); const inputs = ['keydown', 'pointerdown', 'wheel', 'touchstart'] as const;
    const observer = typeof ResizeObserver === 'undefined' ? null : new ResizeObserver(restorePosition); if (content) observer?.observe(content);
    const release = () => { heldPosition.current = null; observer?.disconnect(); window.clearTimeout(timer); inputs.forEach(name => window.removeEventListener(name, release, true)); };
    const timer = window.setTimeout(release, 3000);
    inputs.forEach(name => window.addEventListener(name, release, { capture: true, passive: true }));
    return release;
  }, [editing, restorePosition]);
  function closeEditor() {
    holdPosition(editorHandle.current?.currentBlock() ?? null);
    setEditing(null); markDirty(false); setConflict([]); setLatest(null); saveAttempt.current = null;
  }
  function editDocument(start: string | null) {
    if (guard.current) { setNotice(t('편집 중인 내용을 먼저 저장하거나 취소해 주세요.')); return; }
    holdPosition(start); setEditing({ start }); setCreating(false); setTitleEditing(false); setError('');
  }
  // Stable identities for memoized blocks; each call still runs the latest closure.
  const editDocumentRef = useRef(editDocument); editDocumentRef.current = editDocument;
  const goToBlockRef = useRef(goToBlock); goToBlockRef.current = goToBlock;
  const goRef = useRef(go); goRef.current = go;
  const stableEditDocument = useCallback((id: string) => editDocumentRef.current(id), []);
  const stableGoToBlock = useCallback((event: MouseEvent<HTMLAnchorElement>, id: string) => goToBlockRef.current(event, id), []);
  const stableGo = useCallback((event: MouseEvent<HTMLAnchorElement>, url: string) => goRef.current(event, url), []);
  const linkContext = useMemo<DocumentLinkContext>(() => ({ projectId: route.projectId, onNavigate: stableGo }), [route.projectId, stableGo]);
  /** A media or sheet block's live view. While the document text is edited it stays in place, locked. */
  function referenceBlock(block: Block, locked: boolean): ReactNode {
    if (!block.id || !route.documentId) return null;
    const documentId = route.documentId;
    if (block.kind === 'gd-media') return <MediaBlock route={route} documentId={documentId} navigate={navigate} historyCanInteract={() => !proposalComposing.current} historyCanRead={() => currentDocumentIdentity.current === documentIdentity && !historyReadDenied.current && openedRef.current?.metadata.id === documentId} historyVerifyRead={async signal => { if (currentDocumentIdentity.current !== documentIdentity || signal.aborted) throw new ApiError(t('부모 문서의 현재 읽기 위치를 확인해 주세요.'), 404); await readMediaHistoryRevertObservation(route, documentId, signal); if (currentDocumentIdentity.current !== documentIdentity || signal.aborted) throw new ApiError(t('부모 문서의 현재 읽기 위치를 확인해 주세요.'), 404); }} block={block} writable disabled={locked || busy || dirty || titleEditing || creating || documentWriteLocked || otherMediaPending(block.id)} onStateChange={mediaStateCallback(block.id)} onSaved={mediaSaved} />;
    if (block.kind === 'gd-sheet') return <SheetEmbed route={route} historyCanRead={() => currentDocumentIdentity.current === documentIdentity && !historyReadDenied.current && openedRef.current?.metadata.id === documentId} historyVerifyRead={async signal => { if (currentDocumentIdentity.current !== documentIdentity || signal.aborted) throw new ApiError(t('부모 문서의 현재 읽기 위치를 확인해 주세요.'), 404); const parent = await readDocument(documentId, signal); if (currentDocumentIdentity.current !== documentIdentity || signal.aborted || parent.metadata.id !== documentId) throw new ApiError(t('부모 문서의 현재 읽기 위치를 확인해 주세요.'), 404); }} proposalBlocked={false} block={block} navigate={navigate} writable disabled={locked || busy || dirty || titleEditing || creating || attachingMedia || attachingSheet || needsRefresh || otherMediaPending(block.id) || !!blockedWrites} onStateChange={mediaStateCallback(block.id)} onSaved={sheetSaved} />;
    return null;
  }
  const heading = String(opened?.metadata.title ?? t('기획 문서'));
  const documentReady = !!route.documentId && opened?.metadata.id === route.documentId && !loading;
  const shownPanel = !documentReady ? null : panelTab === 'history' && historyOpen ? 'history' : panelTab === 'references' && referencesOpen ? 'references' : historyOpen ? 'history' : referencesOpen ? 'references' : null;
  function closeHistory() {
    if (proposalComposing.current) return false;
    if (historyRevertLocked.current) { setNotice(t('확인되지 않은 블록 취소 요청의 저장된 결과를 먼저 확인해 주세요.')); return false; }
    setHistoryOpen(false); setPanelTab('references'); return true;
  }
  function closeReferences() {
    if (proposalComposing.current) return false;
    setReferencesOpen(false); setPanelTab('history'); return true;
  }
  function closePanel() { if (closeHistory()) closeReferences(); }
  function showPanel(tab: 'history' | 'references') {
    if (proposalComposing.current) return;
    if (tab === 'history') setHistoryOpen(true);
    if (tab === 'references') setReferencesOpen(true);
    setPanelTab(tab);
    if (sidebarTab.gitShown) sidebarTab.setTab('tree');
  }
  /** Closes an open-document tab; closing the shown one moves to its neighbour (or the document start). */
  function closeTab(id: string) {
    if (id !== route.documentId) { setTabs(items => items.filter(item => item.id !== id)); return; }
    if (guard.current) { setNotice(t('편집 중인 내용을 먼저 저장하거나 편집을 취소해 주세요.')); return; }
    const index = tabs.findIndex(item => item.id === id); const rest = tabs.filter(item => item.id !== id);
    const next = rest[Math.min(index, rest.length - 1)];
    setTabs(rest);
    navigate(documentRoute(route.projectId, next?.id ?? null));
  }
  const panelTabs = [['history', t('이력'), 'history'], ['references', t('참조'), 'link']] as const;
  const editingAny = dirty || formDirty || mediaPending || !!editing || titleEditing || attachingMedia || attachingSheet || createUncertain;
  return <DocumentThumbnailCache.Provider value={thumbnailCache}><div className={`doc-workspace doc-v2${sidebarOpen ? '' : ' doc-sidebar-closed'}${drawer.open ? ' doc-drawer-open' : ''}${sidebarTab.resize.resizing ? ' doc-sidebar-resizing' : ''}`} onCompositionStartCapture={event => { proposalComposing.current = true; if (!(event.target instanceof Element && event.target.closest('.sheet-embedded'))) rowParentComposing.current = true; }} onCompositionEndCapture={() => { proposalComposing.current = false; rowParentComposing.current = false; }}>
    {deleting && <ResourceDeleteDialog route={route} target={deleting} onClose={() => setDeleting(null)} onDeleted={result => { void documentDeleted(result.deleted_asset_ids.length); }} />}
    {aligning && <FileNamesDialog route={route} documentId={aligning.documentId} onClose={() => setAligning(null)} onRenamed={(result, remaining) => { void fileNamesAligned(result.document_ids.length, remaining); }} />}
    {exportOpen === exportIdentity && route.documentId && opened?.metadata.id === route.documentId && !creating && <DocumentExportPanel key={exportIdentity} scope={{ projectId: route.projectId, documentId: route.documentId }} title={String(opened.metadata.title)} canRead={() => currentExportIdentity.current === exportIdentity && currentDocumentIdentity.current === documentIdentity && !historyReadDenied.current && openedRef.current?.metadata.id === route.documentId} onClose={() => setExportOpen(null)} />}
    <header className="doc-topbar"><DrawerToggle open={drawer.open} onToggle={drawer.toggle} />
      <WorkspaceModeSwitch navigate={navigate} />
      <div className="doc-project-heading"><strong>{project?.name ?? t('프로젝트')}</strong></div>
      <div className="doc-status-slot" data-workspace-status-slot="" />
      {documentReady && <div className="doc-topbar-tools">
        <button type="button" className="doc-tool doc-tool-icon" title={t('Git 이력')} aria-expanded={shownPanel === 'history' && !sidebarTab.gitShown} onClick={() => { if (shownPanel === 'history' && !sidebarTab.gitShown) closeHistory(); else showPanel('history'); }}><ChromeIcon name="history" /><span>{t('Git 이력')}</span></button>
        <button type="button" className="doc-tool doc-tool-icon" title={t('참조')} aria-expanded={shownPanel === 'references' && !sidebarTab.gitShown} onClick={() => { if (shownPanel === 'references' && !sidebarTab.gitShown) closeReferences(); else showPanel('references'); }}><ChromeIcon name="link" /><span>{t('참조')}</span></button>
      </div>}
    </header>
    <DrawerBackdrop open={drawer.open} onClose={drawer.close} /><div className="doc-layout" style={sidebarTab.resize.layoutStyle}>
      <ProjectSidebar label={t('문서', undefined, 'plural')} pendingCount={git?.pending_count ?? 0} expanded={sidebarOpen} drawerOpen={drawer.open} onToggle={() => setSidebarOpen(value => !value)} onCloseDrawer={drawer.close} tab={sidebarTab.tab} onTabChange={sidebarTab.setTab} gitState={sidebarTab.gitState} resize={sidebarTab.resize} treeRefresh={{ run: refresh, disabled: busy || mediaPending }} actions={
          <button type="button" className="doc-sidebar-action doc-sidebar-action-primary" aria-label={t('새 문서')} title={t('새 문서')} disabled={newDocumentDisabled} onClick={showCreateForm}><ChromeIcon name="plus" size={17} /></button>
        }>
          <ProjectNavigator scope={route} currentId={route.documentId} onOpen={(event, url) => { go(event, url); if (event.defaultPrevented) drawer.close(); }} links={sectionLinks(route)} refreshKey={catalog?.digest ?? null} onMoveDocument={moveDocumentModule} onAlignFileNames={() => alignFileNames(null)} />
          {!!catalog?.diagnostics.length && <p role="alert" className="doc-warning">{t('일부 원본을 읽지 못했습니다. 파일을 보존하고 정상 문서를 표시합니다.')}</p>}
          <div className="doc-sidebar-note">{t('AI 연결 없이 문서를 읽고 직접 편집할 수 있습니다.')}</div>
      </ProjectSidebar>
      {sidebarTab.gitShown && <main className="doc-main doc-main-git" aria-label={sidebarTab.tab === 'history' ? t('커밋 이력') : t('변경 사항')}><Suspense fallback={<p className="doc-loading" role="status">{sidebarTab.tab === 'history' ? t('커밋 이력을 불러오는 중…') : t('변경 사항을 불러오는 중…')}</p>}><InlineGitView scope={{ projectId: route.projectId }} tab={sidebarTab.tab === 'history' ? 'history' : 'changes'} gitState={sidebarTab.gitState} /></Suspense></main>}
      <main className="doc-main" hidden={sidebarTab.gitShown}>
        {!!tabs.length && <nav className="doc-tabs" aria-label={t('열린 문서')}>{tabs.map(tab => { const url = documentRoute(route.projectId, tab.id); return <div key={tab.id} className="doc-tab" aria-current={tab.id === route.documentId ? 'page' : undefined}><a href={url} aria-current={tab.id === route.documentId ? 'page' : undefined} title={tab.title} onClick={event => go(event, url)}>{tab.title}</a><button type="button" className="doc-tab-close" aria-label={t('{title} 탭 닫기', { title: tab.title })} title={t('탭 닫기')} onClick={() => closeTab(tab.id)}><ChromeIcon name="close" size={13} /></button></div>; })}</nav>}
        <div className="doc-main-content">
          <WorkspaceNotice message={notice} noticeId={noticeId} onDismiss={dismissNotice} />
          {error && <p className="doc-error" role="alert">{error}</p>}
          {statusError && <p className="doc-warning" role="alert">{statusError}</p>}
          {blockedWrites && <p className="doc-warning" role="alert">{t('원본 또는 Git에 외부 변경이 있습니다. 저장된 자료와 편집 내용을 유지했습니다. 프로젝트 상태를 확인한 뒤 계속해 주세요.')}</p>}
          {externalSaved && <div className="doc-warning" role="status">{t('다른 곳(AI 연결·다른 창)에서 이 문서가 저장됐습니다. 편집 중인 입력은 그대로 두었습니다. 저장하거나 취소하면 최신 원문을 불러옵니다.')}{!inputInProgress && <> <button disabled={busy} onClick={reloadExternal}>{t('다시 불러오기')}</button></>}</div>}
          {needsRefresh && <div className="doc-warning">{t('원본 저장 후 화면 상태를 다시 확인해야 합니다.')} <button disabled={busy} onClick={() => { void refresh(); }}>{t('상태 다시 확인')}</button></div>}
          {creating ? <form className="doc-create doc-card" onSubmit={event => { void createDocument(event); }} onKeyDown={event => { if (event.key === 'Enter' && event.nativeEvent.isComposing) event.preventDefault(); }}><p className="doc-eyebrow">{t('새 기획 문서')}</p><h1>{t('첫 생각을 문서에 담아 보세요.')}</h1><fieldset disabled={busy || createUncertain}><label>{t('문서 제목')}<input autoFocus required maxLength={200} value={title} onChange={event => setTitle(event.target.value)} placeholder={t('어떤 기획을 기록할까요?')} /></label><label>{t('첫 블록 내용')}<textarea aria-label={t('첫 블록 내용')} value={body} onChange={event => setBody(event.target.value)} placeholder={t('생각나는 내용을 적어 주세요. Markdown을 사용할 수 있습니다.')} rows={8} /></label></fieldset><div className="doc-form-actions"><button type="button" disabled={busy || createUncertain} onClick={() => { setCreating(false); setTitle(''); setBody(''); createAttempt.current = null; }}>{t('작성 취소')}</button><button className="doc-primary" disabled={!title.trim() || busy || documentWriteLocked}>{busy ? t('저장 중…') : t('문서 만들기')}</button></div></form>
          : loading ? <p className="doc-loading" role="status">{t('문서를 불러오는 중…')}</p>
          : opened ? <article className="doc-article">
            <div className="doc-document-heading"><div><div className="doc-eyebrow">{String(opened.metadata.module ?? 'general')}{opened.metadata.status === 'archived' ? ` · ${statusNames.archived}` : ''}</div><h1>{heading}</h1>{!!opened.metadata.summary && <p className="doc-summary">{String(opened.metadata.summary)}</p>}</div><div className="doc-document-actions">{documentReady && !editing && <button type="button" className="doc-edit-action" title={t('문서 처음부터 편집')} disabled={documentWriteLocked || busy || titleEditing || mediaPending} onClick={() => editDocument(null)}>{t('문서 편집')}</button>}<button type="button" className="doc-icon-action" aria-label={t('제목 수정')} title={t('제목 수정')} disabled={documentWriteLocked || busy || dirty || mediaPending} onClick={() => { setTitleEditing(value => !value); setNewTitle(heading); setCreating(false); setAttachingMedia(false); setAttachingSheet(false); }}><ChromeIcon name="pen" /></button><button type="button" className="doc-icon-action" aria-label={t('미디어 추가')} title={t('미디어 추가')} disabled={busy || dirty || titleEditing || mediaPending || needsRefresh || !!blockedWrites} onClick={() => { setAttachingMedia(true); setAttachingSheet(false); setCreating(false); }}><ChromeIcon name="image" /></button><button type="button" className="doc-icon-action" aria-label={t('시트 추가')} title={t('시트 추가')} disabled={busy || dirty || titleEditing || mediaPending || attachingMedia || attachingSheet || needsRefresh || !!blockedWrites} onClick={() => { setAttachingSheet(true); setAttachingMedia(false); setCreating(false); }}><ChromeIcon name="sheet" /></button>{opened.metadata.id === route.documentId && <MenuButton label={t('문서 메뉴')} className="doc-document-menu"><button type="button" className="document-import-trigger click-outside-ignore" onMouseDown={event => event.preventDefault()} onClick={() => openDocumentImport({ projectId: route.projectId, documentId: route.documentId!, projectName: project?.name })}>{t('이 문서로 MD 가져오기')}</button><button type="button" className="document-export-trigger click-outside-ignore" aria-expanded={exportOpen === exportIdentity} aria-controls={exportOpen === exportIdentity ? 'document-export-panel' : undefined} onMouseDown={event => event.preventDefault()} onClick={() => setExportOpen(exportIdentity)}>{t('문서 내보내기')}</button><button type="button" className="document-file-name-trigger click-outside-ignore" disabled={documentWriteLocked || busy || dirty || titleEditing || mediaPending || needsRefresh || !!blockedWrites} onMouseDown={event => event.preventDefault()} onClick={() => alignFileNames(String(opened.metadata.id))}>{t('파일명 맞추기')}</button><button type="button" className="document-delete-trigger click-outside-ignore" disabled={documentWriteLocked || busy || dirty || titleEditing || mediaPending || needsRefresh || !!blockedWrites} onMouseDown={event => event.preventDefault()} onClick={() => setDeleting({ kind: 'document', id: String(opened.metadata.id), title: heading, digest: opened.digest })}>{t('문서 삭제')}</button></MenuButton>}</div></div>
            {attachingSheet && route.documentId && <SheetAttach route={route} documentId={route.documentId} expectedDigest={opened.digest} afterBlockId={opened.blocks.filter(item => item.id).at(-1)?.id ?? null} disabled={busy || dirty || titleEditing || needsRefresh || otherMediaPending('__sheet_attach') || !!blockedWrites} onStateChange={mediaStateCallback('__sheet_attach')} onSaved={sheetSaved} onCancel={() => setAttachingSheet(false)} />}
            {attachingMedia && route.documentId && <MediaAttach route={route} documentId={route.documentId} expectedDigest={opened.digest} module={String(opened.metadata.module ?? 'general')} afterBlockId={opened.blocks.filter(item => item.id).at(-1)?.id ?? null} disabled={busy || dirty || titleEditing || needsRefresh || otherMediaPending('__attach') || !!blockedWrites} onStateChange={mediaStateCallback('__attach')} onSaved={mediaSaved} onCancel={() => setAttachingMedia(false)} />}{titleEditing && <form className="doc-title-form" onSubmit={event => { void saveTitle(event); }}><label>{t('새 문서 제목')}<input autoFocus required value={newTitle} maxLength={200} disabled={busy} onChange={event => setNewTitle(event.target.value)} /></label><button className="doc-primary" disabled={busy || !newTitle.trim() || documentWriteLocked}>{t('제목 저장')}</button><button type="button" disabled={busy} onClick={() => { setTitleEditing(false); titleAttempt.current = null; }}>{t('제목 수정 취소')}</button></form>}
            {!!opened.diagnostics.length && <p className="doc-warning">{t('일부 구문은 원문으로 보존했습니다.')}</p>}
            {conflict.length > 0 && <section className="doc-conflict" aria-label={t('원문 충돌')}><h2>{t('편집한 블록의 원문이 변경됐습니다.')}</h2><p>{t('입력 중인 내용은 그대로 남아 있습니다. 최신 원문과 비교해 주세요.')}</p><button disabled={busy} onClick={() => { void checkLatest(); }}>{t('최신본 확인')}</button>{latest && <>{conflict.map(id => <pre key={id} aria-label={t('최신 블록 원문')}>{latest.blocks.find(block => block.id === id)?.body ?? t('해당 블록이 다른 위치로 이동했거나 없어졌습니다.')}</pre>)}<button disabled={busy} onClick={restartLatest}>{t('최신본으로 다시 시작')}</button></>}</section>}
            {editing ? <section className="doc-block doc-block-text doc-block-editing" aria-label={t('문서 본문 편집')}><DocumentEditor key={String(opened.metadata.id)} document={opened} startBlockId={editing.start} handle={editorHandle} onSave={saveBody} onDirtyChange={markDirty} onCancel={closeEditor} disabled={busy || documentWriteLocked}
              renderReference={(block, index) => <>{block.kind !== 'gd-media' && <div className="doc-block-heading"><span>{blockTitle(block, index)}</span></div>}{referenceBlock(block, true) ?? <DocumentBlockView block={block} linkContext={linkContext} />}</>} /></section>
            : <div className="doc-blocks">{opened.blocks.map((block, index) => {
              if (!block.id && !block.body.trim()) return null;
              const reference = referenceBlock(block, false);
              if (!reference) return <DocumentTextBlock key={block.id ?? `raw-${index}`} block={block} index={index} projectId={route.projectId} documentId={route.documentId} highlighted={!!block.id && block.id === route.blockId} layoutClass={layoutClasses[index] || undefined} linkContext={linkContext} disabled={busy || dirty || titleEditing || mediaPending || documentWriteLocked} onEdit={block.id && block.editable ? stableEditDocument : undefined} onGoToBlock={stableGoToBlock} />;
              return <section className={`doc-block doc-block-${block.kind === 'gd-media' ? 'media' : 'sheet'}${block.id === route.blockId ? ' doc-block-highlighted' : ''}${layoutClasses[index] ? ` ${layoutClasses[index]}` : ''}`} style={documentMediaWidthStyle(block)} id={`document-block-${block.id}`} key={block.id} aria-label={blockTitle(block, index)}><div className="doc-block-heading"><span>{blockTitle(block, index)}</span><a href={documentRoute(route.projectId, route.documentId, block.id!)} aria-label={t('블록 바로가기')} onClick={event => goToBlock(event, block.id!)}>↗</a></div>{reference}</section>;
            })}</div>}
            {!opened.blocks.length && !editing && <p className="doc-muted">{t('아직 본문 블록이 없는 문서입니다.')}</p>}
            <details className="doc-source"><summary>{t('Markdown 원문 보기')}</summary><pre>{opened.source}</pre></details>
          </article> : !error && <section className="doc-empty"><span className="doc-empty-icon">▤</span><p className="doc-eyebrow">{t('나의 기획 공간')}</p><h1>{t('작은 생각부터 기록하세요.')}</h1><p>{t('왼쪽에서 문서를 열거나 새 문서를 만들어 보세요.')}<br />{t('저장한 내용은 변경 사항에서 확인하고 커밋할 수 있습니다.')}</p></section>}
        </div>
      </main>
      {(historyOpen || referencesOpen) && documentReady && shownPanel && <aside className="doc-panel" aria-label={t('문서 패널')} data-panel={shownPanel} hidden={sidebarTab.gitShown}>
        <div className="doc-panel-tabs"><div className="doc-panel-tablist" role="tablist" aria-label={t('문서 패널 보기')}>{panelTabs.map(([key, label, icon]) => <button key={key} type="button" role="tab" id={`doc-panel-tab-${key}`} aria-selected={shownPanel === key} aria-controls={`doc-panel-${key}`} onClick={() => showPanel(key)}><ChromeIcon name={icon} size={15} />{label}</button>)}</div><button type="button" className="doc-panel-close" aria-label={t('문서 패널 닫기')} title={t('닫기')} onClick={closePanel}><ChromeIcon name="close" size={16} /></button></div>
        <div className="doc-panel-body">
          {historyOpen && documentReady && route.documentId && opened && <div id="doc-panel-history" role="tabpanel" aria-labelledby="doc-panel-tab-history" hidden={shownPanel !== 'history'}><DocumentHistoryPanel key={documentIdentity} scope={{ projectId: route.projectId, documentId: route.documentId }} title={String(opened.metadata.title)} pendingCount={git?.pending_count ?? null} editing={editingAny} onClose={() => { if (!proposalComposing.current && !historyRevertLocked.current) { setHistoryOpen(false); setPanelTab('references'); } }} revertAccess={{ currentDigest: () => currentDocumentIdentity.current === documentIdentity && !historyReadDenied.current && openedRef.current?.metadata.id === route.documentId ? openedRef.current.digest : null, canRead: () => currentDocumentIdentity.current === documentIdentity && !historyReadDenied.current, canWrite: () => currentDocumentIdentity.current === documentIdentity && !historyReadDenied.current && !!route.documentId && checkProposalWrite(route, route.documentId) }} onRevertLockChange={value => { if (currentDocumentIdentity.current === documentIdentity) historyRevertLocked.current = value; }} /></div>}
          {referencesOpen && documentReady && route.documentId && opened && <div id="doc-panel-references" role="tabpanel" aria-labelledby="doc-panel-tab-references" hidden={shownPanel !== 'references'}><ReferencesPanel key={`references:${documentIdentity}`} scope={{ projectId: route.projectId }} base={{ target_kind: 'doc', resource_id: route.documentId }} selection={{ blockId: route.blockId }} title={String(opened.metadata.title)} editing={editingAny} navigate={navigate} canRead={() => currentDocumentIdentity.current === documentIdentity && !historyReadDenied.current} onClose={() => { closeReferences(); }} /></div>}
        </div>
      </aside>}
    </div>
  </div></DocumentThumbnailCache.Provider>;
}
