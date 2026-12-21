import { workspaceRefreshEvent, workspaceRefreshMatches } from './projectScope';
import { useSavedResourceRefresh } from './savedResourceEvents';
import { lazy, Suspense, useCallback, useEffect, useRef, useState, type FormEvent, type MouseEvent } from 'react';
import { apiMessage, ApiError } from './apiError';
import { projectRequest, projectRoute, type Project } from './project';
import { mutationTicket, workspaceRequest, documentRoute, type GitStatus, type MutationTicket, type ResourceList, type SavedChange } from './workspace';
import { assetRoute, type AssetView } from './media';
import { MediaPreview, MediaUploadForm } from './MediaBlock';
import { isComposing } from './editor';
import SheetGrid from './SheetGrid';
import SheetHistoryPanel from './SheetHistoryPanel';
import ReferencesPanel from './ReferencesPanel';
import SheetExportPanel from './SheetExportPanel';
import SheetSchemaReviewPanel from './SheetSchemaReviewPanel';
import { observeCellHistoryRevert } from './cellHistoryRevert';
import { historyReadDeniedEvent, historyReadDenialMatches, notifyHistoryReadDenied } from './historyReadAccess';
import { checkRowProposalWrite, installRowProposalGuard } from './rowProposalGuard';
import { installSheetImportCreateGuard, openSheetImport } from './sheetImport';
import { SheetCreateForm, SheetRowForm, SheetValueInput, newColumn, schemaColumns, type ColumnDraft } from './SheetForms';
import { cellKey, defaultInputs, displayCell, displayScalar, draftPatches, draftValue, filterTree, makeDraft, mergeDrafts, parseTsv, pasteDrafts, planPasteOverflow, rowValues, scalarText, sheetUrl, type CellDrafts, type CellSelection, type Column, type FilterCondition, type FilterNode, type PasteOverflowPlan, type SheetQueryResult, type SheetRoute, type SheetRow, type SheetRowView, type SheetSchemaView } from './sheet';
import { queryViewFilter, sameViewDefinition, storedViewColumns, storedViewFilter, viewDefinition, viewFilterSummary, viewUrl, visibleViewColumns, type SavedView, type ViewList, type ViewQueryResult } from './views';
import ProjectNavigator from './ProjectNavigator';
import ProjectSidebar, { useSidebarTab } from './ProjectSidebar';
const InlineGitView = lazy(() => import('./GitWorkspace').then(module => ({ default: module.InlineGitView })));
import { sectionLinks } from './projectTree';
import { ChromeIcon, DrawerBackdrop, DrawerToggle, MenuButton, useWorkspaceDrawer, useWorkspaceNotice, WorkspaceNotice } from './WorkspaceChrome';
import { WorkspaceModeSwitch } from './WorkspaceModeSwitch';
import { changesUrl } from './gitChanges';
import { PanelTabs, useWorkspacePanelHost } from './workspacePanel';
import './document-workspace.css';
import './sheet-workspace.css';
import './sheet-views.css';
import './document-panels.css';
import { t } from './i18n';

type Scope = Pick<SheetRoute, 'projectId'>;
type QueryOptions = { where: FilterNode | null; order_by: { column_id: string; direction: 'asc' | 'desc' }[]; include_archived: boolean; limit: number };
type MutationKind = 'cells' | 'create' | 'row' | 'duplicate' | 'archive' | 'view';
type PastePlanSnapshot = { plan: PasteOverflowPlan; scope: string; binding: string; source: string; stale: boolean };
const defaultQuery: QueryOptions = { where: null, order_by: [], include_archived: false, limit: 100 };

function pastePreviewText(value: string): string { return value.length > 200 ? `${value.slice(0, 200)}…` : value; }

function PastePlanPreview({ plan, stale, onClose }: { plan: PasteOverflowPlan; stale: boolean; onClose: () => void }) {
  const previewRows = plan.rows.length > 20 ? [...plan.rows.slice(0, 18), ...plan.rows.slice(-2)] : plan.rows;
  const previewColumns = plan.columns.slice(0, 20);
  const missingRows = plan.rows.filter(row => row.missingRequiredColumns.length > 0);
  const missingCount = missingRows.reduce((total, row) => total + row.missingRequiredColumns.length, 0);
  return <section aria-label={t('초과 붙여넣기 계획')}>
    <div className="sheet-actions"><h3>{t('초과 붙여넣기 계획 · 미반영')}</h3><button type="button" className="click-outside-ignore" aria-label={t('초과 붙여넣기 계획 닫기')} onMouseDown={event => event.preventDefault()} onClick={onClose}>{t('계획 닫기')}</button></div>
    {stale && <p role="status" className="doc-warning">{t('이 계획은 더 이상 유효하지 않습니다. 조회 범위나 입력이 바뀌었습니다. 원문을 확인하고 범위 적용으로 새 계획을 확인해 주세요. 대상을 자동으로 바꾸지 않았습니다.')}</p>}
    <p>{t('입력 {rows}행 · {cells}셀 / 기존 대상 {existing}행 · 새 행 제안 {proposed}행', { rows: plan.inputRows, cells: plan.inputCells, existing: plan.existingRowCount, proposed: plan.proposedRowCount })}</p>
    <p>{t('아직 반영하지 않았습니다. 기존 편집 내용은 그대로입니다. 표시 밖 입력을 새 행으로 만드는 안이며, 필터·정렬·페이지 밖의 실제 행 부족 수를 뜻하지 않습니다. 숨겨진 행을 이어 선택하지 않습니다.')}</p>
    <p>{t('입력 형식을 확인한 계획입니다. 참조 자료의 존재와 중복 값은 실제 행을 추가할 때 확인해야 합니다.')}</p>
    <p>{t('미리보기 {shown}/{total}행{note} · {columns}/{totalColumns}열. 셀 원문과 값은 앞 200자까지 표시하며 전체 붙여넣기 원문은 TSV 입력에 보존했습니다.', { shown: previewRows.length, total: plan.inputRows, note: plan.rows.length > 20 ? t(' (앞 18행과 마지막 2행)') : '', columns: previewColumns.length, totalColumns: plan.columns.length })}</p>
    <div className="sheet-current-values"><table aria-label={t('초과 붙여넣기 대상 미리보기')}><thead><tr><th scope="col">{t('입력 행')}</th><th scope="col">{t('고정 대상 / 제안')}</th>{previewColumns.map(column => <th scope="col" key={column.id}>{column.label}</th>)}</tr></thead><tbody>{previewRows.map(row => <tr key={row.inputRow} data-input-row={row.inputRow} data-row-id={row.rowId ?? undefined}><th scope="row">{row.inputRow}</th><td>{row.rowId ? <>{t('기존 행')} <code>{row.rowId}</code></> : t('새 행 제안')}</td>{previewColumns.map(column => {
      const cell = row.cells.find(cell => cell.columnId === column.id);
      return <td key={column.id} data-column-id={column.id}>{cell ? <><div>{t('원문')} <code>{pastePreviewText(JSON.stringify(cell.input))}</code></div><div>{cell.error ? t('오류: {error}', { error: cell.error }) : <>{t('값')} <code>{pastePreviewText(JSON.stringify(cell.value))}</code></>}</div></> : t('입력 없음')}</td>;
    })}</tr>)}</tbody></table></div>
    <p>{t('전체 입력 오류 {errors}건 · 누락 필수 값 {missing}건 (새 행 {rows}개)', { errors: plan.errors.length, missing: missingCount, rows: missingRows.length })}</p>
    {!!plan.errors.length && <><p>{t('입력 오류 {shown}/{total}건 표시', { shown: Math.min(plan.errors.length, 20), total: plan.errors.length })}</p><ul aria-label={t('초과 붙여넣기 입력 오류')}>{plan.errors.slice(0, 20).map((problem, index) => <li key={index}>{t('입력 {row}행', { row: problem.inputRow })}{problem.columnId ? ` · ${problem.columnId}` : ''}: {problem.message}</li>)}</ul></>}
    {!!missingRows.length && <><p>{t('필수 값 확인이 필요한 새 행 {shown}/{total}개 표시. 기본값이 있어도 자동으로 채우지 않았습니다.', { shown: Math.min(missingRows.length, 20), total: missingRows.length })}</p><ul aria-label={t('새 행의 누락 필수 값')}>{missingRows.slice(0, 20).map(row => <li key={row.inputRow}>{t('입력 {row}행: {columns}', { row: row.inputRow, columns: row.missingRequiredColumns.slice(0, 20).map(column => `${column.label}${column.hasDefault ? t(' (기본값 확인 필요)') : t(' (값 필요)')}`).join(', ') + (row.missingRequiredColumns.length > 20 ? t(' 외 {count}개', { count: row.missingRequiredColumns.length - 20 }) : '') })}</li>)}</ul></>}
  </section>;
}

export type SheetWorkspaceProps = { route: SheetRoute; navigate: (url: string) => void; viewId?: string | null; embedded?: boolean; disabled?: boolean; proposalBlocked?: boolean; onStateChange?: (dirty: boolean, busy: boolean) => void; onSaved?: () => Promise<void>; historyCanRead?: () => boolean; historyVerifyRead?: (signal: AbortSignal) => Promise<void> };

export default function SheetWorkspace({ route, navigate, viewId = null, embedded = false, disabled = false, proposalBlocked, onStateChange, onSaved, historyCanRead, historyVerifyRead }: SheetWorkspaceProps) {
  const [savedView, setSavedView] = useState<SavedView | null>(null); const [savedViews, setSavedViews] = useState<SavedView[]>([]); const [viewTitle, setViewTitle] = useState(''); const [viewForm, setViewForm] = useState(false); const [latestView, setLatestView] = useState<SavedView | null>(null);
  const savedViewRef = useRef(savedView); savedViewRef.current = savedView; const previewView = useRef(false); const viewSaveAsNew = useRef(false); const duplicateSource = useRef<SheetRowView[] | null>(null);
  const reportRef = useRef(onStateChange); reportRef.current = onStateChange;
  const [project, setProject] = useState<Project | null>(null); const [catalog, setCatalog] = useState<ResourceList | null>(null); const [resources, setResources] = useState<ResourceList['items']>([]);
  const [view, setView] = useState<SheetSchemaView | null>(null); const [query, setQuery] = useState<SheetQueryResult | null>(null); const [linkedRow, setLinkedRow] = useState<SheetRow | null>(null);
  const [historyOpen, setHistoryOpen] = useState(false);
  const [referencesOpen, setReferencesOpen] = useState(false);
  const [sidebarOpen, setSidebarOpen] = useState(() => window.innerWidth > 760);
  const drawer = useWorkspaceDrawer(`${route.projectId}:${route.sheetId ?? ''}`);
  const [exportOpen, setExportOpen] = useState<string | null>(null);
  // Standalone sheets share the document layout: one right panel with cell, history and references tabs.
  const [panelTab, setPanelTab] = useState<'cell' | 'history' | 'references'>('cell');
  useWorkspacePanelHost(!embedded);
  const [authoringOpen, setAuthoringOpen] = useState(false);
  const [authoringState, setAuthoringState] = useState({ dirty: false, busy: false });
  const authoringChanged = useCallback((dirty: boolean, busy: boolean) => setAuthoringState(value => value.dirty === dirty && value.busy === busy ? value : { dirty, busy }), []);
  const [git, setGit] = useState<GitStatus | null>(null); const [statusError, setStatusError] = useState(''); const [error, setError] = useState(''); const { notice, noticeId, setNotice, dismissNotice } = useWorkspaceNotice(); const [loading, setLoading] = useState(true);
  const sidebarTab = useSidebarTab({ projectId: route.projectId }, git, () => { void readStatus(); });
  const [busy, setBusy] = useState(false); const [overlay, setOverlay] = useState(false); const [uncertain, setUncertain] = useState<MutationKind | null>(null); const [refreshNeeded, setRefreshNeeded] = useState(false);
  // Another save (an external MCP client, another tab) changed this sheet while input was in progress.
  const [externalSaved, setExternalSaved] = useState(false);
  const [drafts, setDrafts] = useState<CellDrafts>({}); const [undo, setUndo] = useState<CellDrafts[]>([]); const [redo, setRedo] = useState<CellDrafts[]>([]);
  const [selected, setSelected] = useState<CellSelection | null>(null); const [selectedRows, setSelectedRows] = useState<string[]>([]); const [selectedCount, setSelectedCount] = useState(0); const [cellInput, setCellInput] = useState<string | null>('');
  const [tsv, setTsv] = useState(''); const [pasteError, setPasteError] = useState(''); const [latestRow, setLatestRow] = useState<SheetRowView | null>(null);
  const [pastePlan, setPastePlan] = useState<PastePlanSnapshot | null>(null);
  const [creating, setCreating] = useState(false); const [title, setTitle] = useState(''); const [description, setDescription] = useState(''); const [columnDrafts, setColumnDrafts] = useState<ColumnDraft[]>(() => [newColumn(t('코드')), newColumn(t('이름')), newColumn(t('체력'), 'integer')]);
  const [rowCreating, setRowCreating] = useState(false); const [rowInputs, setRowInputs] = useState<Record<string, string | null>>({});
  const [filters, setFilters] = useState<FilterCondition[]>([]); const [filterMode, setFilterMode] = useState<'all' | 'any'>('all'); const [options, setOptions] = useState<QueryOptions>(defaultQuery); const [cursor, setCursor] = useState<string | null>(null); const [previous, setPrevious] = useState<(string | null)[]>([]);
  const [columnOrder, setColumnOrder] = useState<string[]>([]); const [hidden, setHidden] = useState<string[]>([]); const [widths, setWidths] = useState<Record<string, number>>({}); const [frozen, setFrozen] = useState(0); const [compare, setCompare] = useState(false);
  const [media, setMedia] = useState<AssetView | null>(null); const [replacingMedia, setReplacingMedia] = useState(false); const [mediaState, setMediaState] = useState({ dirty: false, busy: false });
  const [reference, setReference] = useState<{ id: string; kind: string; resource_id?: string } | null>(null);
  const guard = useRef(false); const busyRef = useRef(false); const draftsRef = useRef(drafts); draftsRef.current = drafts;
  const mutation = useRef<{ kind: MutationKind; fingerprint: string; ticket: MutationTicket<unknown> } | null>(null);
  const selectedVersions = useRef(new Map<string, SheetRow>());
  const issued = useRef<{ fingerprint: string; key: string; ids?: string[] } | null>(null); const refreshRef = useRef<() => Promise<void>>(async () => {});
  const historyRevertLocked = useRef(false); const historyReadDenied = useRef(false);
  const rowWriteBlocked = useRef(false); const rowComposing = useRef(false);
  const sheetIdentity = `${route.projectId}:${route.sheetId ?? ''}:${route.rowId ?? ''}:${route.columnId ?? ''}:${viewId ?? ''}`; const currentSheetIdentity = useRef(sheetIdentity); currentSheetIdentity.current = sheetIdentity;
  useEffect(() => { rowComposing.current = false; historyRevertLocked.current = false; historyReadDenied.current = false; setExportOpen(null); setAuthoringOpen(false); setAuthoringState({ dirty: false, busy: false }); return () => { rowComposing.current = false; }; }, [sheetIdentity]);
  const schema = view?.schema; const rows = linkedRow ? [linkedRow] : query?.rows ?? [];
  const columns = schema ? columnOrder.flatMap(id => { const column = schema.columns.find(column => column.id === id); return column && !hidden.includes(id) ? [column] : []; }) : [];
  const selectedRow = rows.find(row => row.row_id === selected?.rowId); const selectedColumn = schema?.columns.find(column => column.id === selected?.columnId);
  const selectedDraft = selected ? drafts[cellKey(selected.rowId, selected.columnId)] : undefined;
  const acceptedInput = selectedDraft ? selectedDraft.input : selectedRow && selectedColumn ? selectedRow.values[selectedColumn.id] === null ? null : scalarText(selectedRow.values[selectedColumn.id]) : '';
  // Follow the selection before committing: one render with the previous cell's input would report an unsaved edit.
  const inputSource = JSON.stringify([selected?.rowId, selected?.columnId, acceptedInput]); const [shownSource, setShownSource] = useState(inputSource);
  if (shownSource !== inputSource) { setShownSource(inputSource); setCellInput(acceptedInput); }
  const inspectorDirty = !!selectedRow && !!selectedColumn && cellInput !== acceptedInput;
  const blocked = !!(git?.recovery_required || git?.reconciliation_required); const locked = busy || !!uncertain || refreshNeeded || blocked || disabled;
  const editing = Object.keys(drafts).length > 0 || inspectorDirty || overlay || creating || rowCreating || mediaState.dirty || replacingMedia;
  const viewConfig = savedView && schema && columns.length ? viewDefinition(savedView.view.id, schema.id, viewTitle.trim() || savedView.view.title, options.where, options.order_by, columns.map(column => column.id)) : null;
  const viewDirty = !!savedView && !!viewConfig && (options.include_archived || viewTitle.trim() !== savedView.view.title || !sameViewDefinition({ ...savedView.view, visible_columns: visibleViewColumns(savedView.view, schema!) }, viewConfig));
  const dirty = editing || !!tsv || viewDirty || viewForm;
  const pastePlanBinding = JSON.stringify([sheetIdentity, view?.digest, savedView?.digest,
    query && [query.schema_digest, query.query_digest, query.manifest_digest, query.generation, query.offset, query.limit, query.next_cursor],
    options, cursor, rows.map(row => [row.row_id, row.digest, row.status]), columns.map(column => column.id)]);
  const pastePlanStale = !!pastePlan && (pastePlan.stale || pastePlan.binding !== pastePlanBinding || pastePlan.source !== tsv);
  useEffect(() => {
    if (!tsv) { setPastePlan(current => current ? null : current); return; }
    if (pastePlan && !pastePlan.stale && (pastePlan.binding !== pastePlanBinding || pastePlan.source !== tsv)) setPastePlan({ ...pastePlan, stale: true });
  }, [tsv, pastePlan, pastePlanBinding]);
  guard.current = dirty || busy || !!uncertain || mediaState.busy;
  rowWriteBlocked.current = guard.current || loading || !schema || schema.id !== route.sheetId || !!mutation.current || refreshNeeded || blocked || (proposalBlocked ?? disabled);
  guard.current = guard.current || authoringState.dirty || authoringState.busy;
  useEffect(() => installSheetImportCreateGuard(route, () => guard.current || rowComposing.current || historyReadDenied.current || busyRef.current || disabled || refreshNeeded || blocked, () => setNotice(t('가져오기를 적용하기 전에 현재 입력·한글 조합·저장 상태를 확인해 주세요. 파일과 입력은 유지됩니다.'))), [route.projectId, disabled, refreshNeeded, blocked]);
  useEffect(() => { reportRef.current?.(dirty || !!uncertain || refreshNeeded || authoringState.dirty, busy || mediaState.busy || authoringState.busy); }, [dirty, uncertain, refreshNeeded, busy, mediaState.busy, authoringState.dirty, authoringState.busy]);
  useEffect(() => () => { reportRef.current?.(false, false); }, []);
  const markBusy = (value: boolean) => { busyRef.current = value; setBusy(value); };
  const reportMedia = useCallback((nextDirty: boolean, nextBusy: boolean) => setMediaState({ dirty: nextDirty, busy: nextBusy }), []);

  useEffect(() => { const denied = (event: Event) => { if (historyReadDenialMatches(event, route)) { historyReadDenied.current = true; setHistoryOpen(false); setReferencesOpen(false); setExportOpen(null); setPastePlan(null); setNotice(t('현재 읽기 권한이나 자료 위치를 확인하지 못해 Git 이력과 시트 내보내기를 닫았습니다. 현재 입력과 저장 요청은 유지됩니다.')); } }; window.addEventListener(historyReadDeniedEvent, denied); return () => window.removeEventListener(historyReadDeniedEvent, denied); }, [route.projectId]);
  function readSheet<T>(suffix: string, options: Parameters<typeof workspaceRequest<T>>[2] = {}) {
    return workspaceRequest<T>(route, suffix, options).catch(problem => { if (!options.signal?.aborted && currentSheetIdentity.current === sheetIdentity) notifyHistoryReadDenied(route, problem); throw problem; });
  }
  const readStatus = async (signal?: AbortSignal) => {
    try { const value = await readSheet<GitStatus>( '/git/status', { signal }); if (!signal?.aborted && currentSheetIdentity.current === sheetIdentity) { historyReadDenied.current = false; setGit(value); setStatusError(''); } }
    catch (problem) { if (!signal?.aborted) setStatusError(apiMessage(problem)); }
  };
  async function readCatalog(signal?: AbortSignal) {
    if (embedded) return;
    const value = await readSheet<ResourceList>( '/resources?kind=sheet&limit=1000', { signal }); if (!signal?.aborted) setCatalog(value);
  }
  async function readQuery(currentView: SheetSchemaView, nextOptions = options, nextCursor: string | null = cursor, signal?: AbortSignal) {
    if (!route.sheetId) return;
    const value = await fetchQuery(currentView, nextOptions, nextCursor, signal);
    if (!signal?.aborted) setQuery(value); return value;
  }
  async function fetchQuery(currentView: SheetSchemaView, nextOptions: QueryOptions, nextCursor: string | null, signal?: AbortSignal): Promise<SheetQueryResult> {
    const body = { expected_schema_digest: currentView.digest, ...nextOptions, ...(nextCursor ? { cursor: nextCursor } : {}) };
    let value: SheetQueryResult;
    const activeView = savedViewRef.current;
    if (viewId && activeView && !previewView.current) {
      const result = await readSheet<ViewQueryResult>( `/views/${viewId}/query`, { ticket: { key: crypto.randomUUID(), body: { expected_schema_digest: currentView.digest, expected_view_digest: activeView.digest, limit: nextOptions.limit, ...(nextCursor ? { cursor: nextCursor } : {}) } }, signal });
      value = result.query;
    } else value = await readSheet<SheetQueryResult>( `/sheets/${route.sheetId}/query`, { ticket: { key: crypto.randomUUID(), body }, signal });
    return value;
  }
  function acceptSavedView(saved: SavedView, current: SheetSchemaView) {
    if (saved.view.sheet_id !== route.sheetId) throw new ApiError(t('이 보기는 다른 시트의 자료입니다. 원본 참조를 확인해 주세요.'), 422);
    savedViewRef.current = saved; setSavedView(saved); setViewTitle(saved.view.title);
    const visible = visibleViewColumns(saved.view, current.schema);
    setColumnOrder([...visible, ...current.schema.columns.map(column => column.id).filter(id => !visible.includes(id))]);
    setHidden(current.schema.columns.map(column => column.id).filter(id => !visible.includes(id)));
    const next = { ...defaultQuery, limit: options.limit, where: queryViewFilter(saved.view.filter), order_by: saved.view.sort };
    setOptions(next); setFilters([]); previewView.current = false; setLatestView(null); return next;
  }
  async function readSavedViews(signal?: AbortSignal) {
    if (!route.sheetId || embedded) return;
    const list = await readSheet<ViewList>( `/views?sheet_id=${route.sheetId}&limit=1000`, { signal });
    if (!signal?.aborted) setSavedViews(list.items);
  }
  async function reload() {
    markBusy(true);
    try {
      await readCatalog();
      if (route.sheetId) {
        const fresh = await readSheet<SheetSchemaView>( `/sheets/${route.sheetId}/schema`); setView(fresh);
        let nextOptions = options;
        if (viewId && !viewDirty) nextOptions = acceptSavedView(await readSheet<SavedView>( `/views/${viewId}`), fresh);
        await readQuery(fresh, nextOptions, null); setCursor(null); setPrevious([]); await readSavedViews();
        if (route.rowId) { const row = await readSheet<SheetRowView>( `/sheets/${route.sheetId}/rows/${route.rowId}`); setLinkedRow(row.display); }
      }
      await readStatus(); setRefreshNeeded(false); setExternalSaved(false);
    } finally { markBusy(false); }
  }
  refreshRef.current = reload;
  /**
   * Compares the open sheet (schema, saved view, row manifest of the current query) with its latest
   * saved original. Without input in progress the screen re-reads the first page; with input it keeps
   * the input and drafts and offers the latest original. Resolves `true` while this screen saves.
   */
  async function checkSaved(): Promise<boolean> {
    const identity = sheetIdentity; const id = route.sheetId; const shown = view; const shownQuery = query; const shownView = savedViewRef.current;
    if (!id || !shown || !shownQuery || loading) return false;
    if (busyRef.current) return true;
    const stale = () => currentSheetIdentity.current !== identity;
    const fresh = await readSheet<SheetSchemaView>( `/sheets/${id}/schema`);
    if (stale()) return false; if (busyRef.current) return true;
    let changed = fresh.digest !== shown.digest;
    if (!changed && viewId && shownView) {
      const latestView = await readSheet<SavedView>( `/views/${viewId}`);
      if (stale()) return false; if (busyRef.current) return true;
      changed = latestView.digest !== shownView.digest;
    }
    if (!changed) {
      const latestQuery = await fetchQuery(fresh, options, null);
      if (stale()) return false; if (busyRef.current) return true;
      changed = latestQuery.manifest_digest !== shownQuery.manifest_digest;
    }
    if (!changed) return false;
    if (guard.current || rowComposing.current) { setExternalSaved(true); return false; }
    const paged = cursor !== null;
    await reload();
    if (paged && !stale()) setNotice(t('다른 곳에서 저장한 최신 원본으로 첫 페이지를 다시 표시합니다.'));
    return false;
  }
  const scheduleSavedCheck = useSavedResourceRefresh(route, checkSaved);
  const inputInProgress = guard.current || rowComposing.current;
  // Once the input is saved or cancelled, take the latest original that arrived meanwhile.
  useEffect(() => { if (externalSaved && !inputInProgress) scheduleSavedCheck(); }, [externalSaved, inputInProgress, scheduleSavedCheck]);
  useEffect(() => {
    if (!route.sheetId) return;
    const id = route.sheetId; let live = true; let active: AbortController | null = null;
    const preserved = t('행 변경안이 원본에 저장됐습니다. 편집 중인 입력은 유지하며 최신 시트는 따로 확인해 주세요.');
    const refreshSaved = async () => {
      active?.abort(); active = null;
      if (currentSheetIdentity.current !== sheetIdentity) return;
      if (rowWriteBlocked.current || rowComposing.current) { setRefreshNeeded(true); setNotice(preserved); return; }
      const controller = new AbortController(); active = controller;
      const current = () => live && !controller.signal.aborted && currentSheetIdentity.current === sheetIdentity;
      try {
        const fresh = await readSheet<SheetSchemaView>( `/sheets/${id}/schema`, { signal: controller.signal }); if (!current()) return;
        const activeView = viewId ? await readSheet<SavedView>( `/views/${viewId}`, { signal: controller.signal }) : null; if (!current()) return;
        if (activeView && activeView.view.sheet_id !== id) throw new ApiError(t('이 보기의 원본 시트를 확인할 수 없습니다.'), 422);
        const result = activeView && !previewView.current
          ? (await readSheet<ViewQueryResult>( `/views/${viewId}/query`, { ticket: { key: crypto.randomUUID(), body: { expected_schema_digest: fresh.digest, expected_view_digest: activeView.digest, limit: options.limit } }, signal: controller.signal })).query
          : await readSheet<SheetQueryResult>( `/sheets/${id}/query`, { ticket: { key: crypto.randomUUID(), body: { expected_schema_digest: fresh.digest, ...options } }, signal: controller.signal });
        if (!current()) return;
        const fixedRow = route.rowId ? await readSheet<SheetRowView>( `/sheets/${id}/rows/${route.rowId}`, { signal: controller.signal }) : null;
        const state = await readSheet<GitStatus>( '/git/status', { signal: controller.signal }); if (!current()) return;
        if (rowWriteBlocked.current || rowComposing.current) { setRefreshNeeded(true); setNotice(preserved); return; }
        setView(fresh); setQuery(result); setLinkedRow(fixedRow?.display ?? null); setCursor(null); setPrevious([]); selectedVersions.current.clear();
        if (activeView) { savedViewRef.current = activeView; setSavedView(activeView); setViewTitle(activeView.view.title); }
        setGit(state); setStatusError(''); setRefreshNeeded(false); setNotice(t('검토한 행 변경안의 저장 원문과 Git 상태를 확인했습니다.'));
      } catch (problem) { if (current()) { setRefreshNeeded(true); setNotice(t('행 변경안은 저장됐지만 최신 시트 화면을 확인하지 못했습니다. 상태를 다시 확인해 주세요.')); setStatusError(apiMessage(problem)); } }
    };
    const stop = installRowProposalGuard(route, id, () => currentSheetIdentity.current === sheetIdentity && (rowWriteBlocked.current || rowComposing.current), () => setNotice(t('이 시트의 편집·한글 조합·저장 상태를 먼저 확인해 주세요. 변경안과 입력은 유지됩니다.')), () => { void refreshSaved(); });
    return () => { live = false; active?.abort(); stop(); };
  }, [sheetIdentity, options]);
  useEffect(() => {
    if (embedded) return;
    const refreshCurrent = (event: Event) => { if (!guard.current && !busyRef.current && workspaceRefreshMatches(event, viewId ? viewUrl(route.projectId, viewId) : sheetUrl(route.projectId, route.sheetId, route.rowId, route.columnId))) void refreshRef.current().catch(problem => setError(apiMessage(problem))); };
    window.addEventListener(workspaceRefreshEvent, refreshCurrent);
    return () => window.removeEventListener(workspaceRefreshEvent, refreshCurrent);
  }, [embedded, route.projectId, route.sheetId, route.rowId, route.columnId, viewId]);
  useEffect(() => {
    if (embedded) return;
    const beforeNavigate = (event: Event) => { if (guard.current) { event.preventDefault(); setNotice(t('편집 중인 셀과 붙여넣기 내용을 먼저 저장하거나 취소해 주세요.')); } };
    const beforeUnload = (event: BeforeUnloadEvent) => { if (guard.current) { event.preventDefault(); event.returnValue = ''; } };
    window.addEventListener('gdp:before-navigate', beforeNavigate); window.addEventListener('beforeunload', beforeUnload);
    return () => { window.removeEventListener('gdp:before-navigate', beforeNavigate); window.removeEventListener('beforeunload', beforeUnload); };
  }, [embedded]);
  useEffect(() => {
    const controller = new AbortController(); setHistoryOpen(false); setReferencesOpen(false); setPastePlan(null); setSavedView(null); savedViewRef.current = null; setViewTitle(''); setViewForm(false); setLatestView(null); previewView.current = false; duplicateSource.current = null;
    setLoading(true); setError(''); setView(null); setQuery(null); setLinkedRow(null); setDrafts({}); setUndo([]); setRedo([]); setSelected(null); setSelectedRows([]); setCellInput(''); setCreating(false); setRowCreating(false); setTsv(''); setCursor(null); setPrevious([]); setOptions(defaultQuery); setFilters([]); setUncertain(null); setRefreshNeeded(false); setExternalSaved(false); mutation.current = null; issued.current = null;
    async function load() {
      const [project, all] = await Promise.all([
        projectRequest<Project>(`/projects/${route.projectId}`, { signal: controller.signal }),
        readSheet<ResourceList>( '/resources?limit=1000', { signal: controller.signal }), readCatalog(controller.signal), readStatus(controller.signal),
      ]);
      if (controller.signal.aborted) return; setProject(project); setResources(all.items);
      if (!route.sheetId) return;
      const current = await readSheet<SheetSchemaView>( `/sheets/${route.sheetId}/schema`, { signal: controller.signal });
      if (controller.signal.aborted) return; setView(current); setColumnOrder(current.schema.columns.map(column => column.id)); setHidden([]); setWidths({}); setFrozen(0);
      let nextOptions = defaultQuery;
      if (viewId) nextOptions = acceptSavedView(await readSheet<SavedView>( `/views/${viewId}`, { signal: controller.signal }), current);
      await readSavedViews(controller.signal);
      const result = await readQuery(current, nextOptions, null, controller.signal);
      if (controller.signal.aborted) return;
      if (route.rowId) {
        const row = await readSheet<SheetRowView>( `/sheets/${route.sheetId}/rows/${route.rowId}`, { signal: controller.signal });
        if (controller.signal.aborted) return; setLinkedRow(row.display);
        if (route.columnId && !current.schema.columns.some(column => column.id === route.columnId)) throw new ApiError(t('해당 열을 찾을 수 없습니다.'), 404);
        setSelected({ rowId: route.rowId, columnId: route.columnId ?? current.schema.columns[0].id });
      } else if (result?.rows[0]) setSelected({ rowId: result.rows[0].row_id, columnId: result.columns[0] ?? current.schema.columns[0].id });
    }
    void load().catch(problem => { if (!controller.signal.aborted) setError(apiMessage(problem)); }).finally(() => { if (!controller.signal.aborted) setLoading(false); });
    return () => controller.abort();
  }, [route.projectId, route.sheetId, route.rowId, route.columnId, viewId]);
  useEffect(() => { setMedia(null); setReference(null); }, [selected?.rowId, selected?.columnId, acceptedInput]);
  useEffect(() => {
    const controller = new AbortController(); const value = selectedRow && selectedColumn ? selectedRow.values[selectedColumn.id] : null;
    if (typeof value !== 'string' || !selectedColumn || !['asset_ref', 'ref'].includes(selectedColumn.kind)) return;
    if (selectedColumn.kind === 'asset_ref') void readSheet<AssetView>( `/assets/${value}`, { signal: controller.signal }).then(value => { if (!controller.signal.aborted) setMedia(value); }).catch(problem => { if (!controller.signal.aborted) setError(apiMessage(problem)); });
    else void readSheet<{ id: string; kind: string; resource_id?: string }>( `/resources/${value}`, { signal: controller.signal }).then(value => { if (!controller.signal.aborted) setReference(value); }).catch(problem => { if (!controller.signal.aborted) setError(apiMessage(problem)); });
    return () => controller.abort();
  }, [route.projectId, selectedRow?.row_id, selectedColumn?.id, selectedRow?.values[selectedColumn?.id ?? '']]);
  useEffect(() => {
    const controller = new AbortController(); let running = false;
    const timer = window.setInterval(() => { if (running || busyRef.current) return; running = true; void readStatus(controller.signal).finally(() => { running = false; }); }, 3000);
    return () => { clearInterval(timer); controller.abort(); };
  }, [sheetIdentity]);

  function go(event: MouseEvent<HTMLAnchorElement>, url: string) { if (event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return; event.preventDefault(); navigate(url); }
  function pushDrafts(next: CellDrafts) { setUndo(items => [...items, draftsRef.current].slice(-50)); setRedo([]); draftsRef.current = next; setDrafts(next); mutation.current = null; setLatestRow(null); }
  function edit(row: SheetRow, column: Column, input: string | null) {
    if (busyRef.current || locked || row.status === 'archived') return;
    pushDrafts(mergeDrafts(draftsRef.current, [makeDraft(column, row, input)], rows));
  }
  function paste(start: readonly [number, number], values: readonly (readonly string[])[], source = values.map(row => row.join('\t')).join('\n')) {
    if (busyRef.current || locked || !schema || !view || loading || schema.id !== route.sheetId || rowComposing.current || historyReadDenied.current || overlay || rowCreating || replacingMedia) return;
    try {
      const plan = planPasteOverflow(schema, rows, columns, start, values);
      if (plan) {
        setPastePlan({ plan, scope: sheetIdentity, binding: pastePlanBinding, source, stale: false });
        setTsv(source); setPasteError(''); return;
      }
      const changes = pasteDrafts([...rows], [...columns], start, values);
      pushDrafts(mergeDrafts(draftsRef.current, changes, rows)); setPastePlan(null); setPasteError(''); setNotice(t('{count}셀을 편집에 적용했습니다. 변경 저장으로 원본에 반영해 주세요.', { count: changes.length }));
    }
    catch (problem) { setPastePlan(null); setPasteError(problem instanceof Error ? problem.message : t('붙여넣기를 확인해 주세요.')); setTsv(source); }
  }
  async function execute(kind: MutationKind, suffix: string, body: object, method: 'POST' | 'PATCH' = 'POST'): Promise<SavedChange> {
    const fingerprint = JSON.stringify([suffix, body]);
    if (mutation.current?.kind !== kind || mutation.current.fingerprint !== fingerprint) mutation.current = { kind, fingerprint, ticket: mutationTicket(body) };
    markBusy(true); setError('');
    try {
      const saved = await workspaceRequest<SavedChange>(route, suffix, { ticket: mutation.current.ticket, method });
      if (!saved.saved) throw new ApiError(t('원본 저장 결과를 확인하지 못했습니다. 같은 요청으로 다시 확인해 주세요.'), 0);
      setUncertain(null); mutation.current = null; return saved;
    } catch (problem) {
      if (!(problem instanceof ApiError) || problem.status === 0 || problem.status >= 500 || (problem.status >= 200 && problem.status < 300)) setUncertain(kind);
      setError(apiMessage(problem)); throw problem;
    } finally { markBusy(false); }
  }
  async function completeRefresh() {
    try { await refreshRef.current(); await onSaved?.(); setNotice(t('원본을 저장했습니다. 최신 조회의 첫 페이지를 표시합니다.')); }
    catch { setRefreshNeeded(true); setError(t('원본은 저장됐지만 최신 화면을 확인하지 못했습니다. 상태를 다시 확인해 주세요.')); }
  }
  async function saveCells() {
    if (!view || !route.sheetId || busyRef.current || disabled || !Object.keys(drafts).length || inspectorDirty || overlay) return;
    try { await execute('cells', viewId ? `/views/${viewId}/cells` : `/sheets/${route.sheetId}/cells`, { expected_schema_digest: view.digest, ...(viewId && savedView ? { expected_view_digest: savedView.digest } : {}), cells: draftPatches(drafts) }, 'PATCH'); setDrafts({}); draftsRef.current = {}; setUndo([]); setRedo([]); setLatestRow(null); setTsv(''); setPasteError(''); await completeRefresh(); }
    catch { /* Buffer and ticket remain available for a retry. */ }
  }
  async function ids(fingerprint: string, kinds: string[]) {
    if (issued.current?.fingerprint !== fingerprint) issued.current = { fingerprint, key: crypto.randomUUID() };
    if (!issued.current.ids) issued.current.ids = (await workspaceRequest<{ ids: string[] }>(route, '/ids', { ticket: { key: issued.current.key, body: { kinds } } })).ids;
    return issued.current.ids;
  }
  async function create(event: FormEvent) {
    event.preventDefault(); if (busyRef.current || !title.trim()) return;
    try {
      const fingerprint = JSON.stringify([title, description, columnDrafts]); markBusy(true);
      const issuedIds = await ids(fingerprint, ['sheet', ...columnDrafts.map(() => 'col')]);
      const createdSchema = { format_version: 1, id: issuedIds[0], title: title.trim(), module: 'general', status: 'draft', description, tags: [], aliases: [], related_ids: [], columns: schemaColumns(columnDrafts, issuedIds.slice(1)) };
      await execute('create', '/sheets', { schema: createdSchema }); setCreating(false); setTitle(''); setDescription(''); issued.current = null; guard.current = false;
      navigate(sheetUrl(route.projectId, issuedIds[0]));
    } catch (problem) { setError(apiMessage(problem)); }
    finally { markBusy(false); }
  }
  async function addRow(event: FormEvent) {
    event.preventDefault(); if (!schema || !view || !route.sheetId || busyRef.current) return;
    try {
      const values = rowValues(schema, rowInputs); markBusy(true); const issuedIds = await ids(JSON.stringify(['row', schema.id, values]), ['row']);
      await execute('row', `/sheets/${schema.id}/rows`, { expected_schema_digest: view.digest, rows: [{ row_id: issuedIds[0], status: 'draft', values }] });
      setRowCreating(false); issued.current = null; await completeRefresh();
    } catch (problem) { setError(apiMessage(problem)); }
    finally { markBusy(false); }
  }
  async function duplicateRows() {
    if (!schema || !view || busyRef.current || !selectedRows.length) return;
    try {
      markBusy(true);
      if (!duplicateSource.current) duplicateSource.current = await Promise.all(selectedRows.map(id => readSheet<SheetRowView>( `/sheets/${schema.id}/rows/${id}`)));
      const sources = duplicateSource.current;
      for (const source of sources) { const displayed = rows.find(row => row.row_id === source.row.row_id) ?? selectedVersions.current.get(source.row.row_id); if (displayed?.digest !== source.digest) { duplicateSource.current = null; throw new ApiError(t('복제할 원본 행이 변경됐습니다. 최신값을 확인해 주세요.'), 412); } }
      const selectedValues = sources.map(value => ({ ...value.row, digest: value.digest })); const issuedIds = await ids(JSON.stringify(['duplicate', schema.id, selectedValues.map(row => [row.row_id, row.digest])]), selectedValues.map(() => 'row'));
      const newRows = selectedValues.map((row, index) => ({ row_id: issuedIds[index], status: 'draft', values: Object.fromEntries(schema.columns.filter(column => column.kind !== 'formula').map(column => [column.id, row.values[column.id]])) }));
      await execute('duplicate', `/sheets/${schema.id}/rows`, { expected_schema_digest: view.digest, rows: newRows, source_rows: selectedValues.map(row => ({ row_id: row.row_id, expected_row_digest: row.digest })) }); issued.current = null; duplicateSource.current = null; setSelectedRows([]); await completeRefresh();
    } catch (problem) { setError(apiMessage(problem)); }
    finally { markBusy(false); }
  }
  async function archiveRows() {
    if (!schema || !view || busyRef.current || !selectedRows.length) return;
    try { await execute('archive', `/sheets/${schema.id}/rows/archive`, { expected_schema_digest: view.digest, rows: selectedRows.map(id => ({ row_id: id, expected_row_digest: (rows.find(row => row.row_id === id) ?? selectedVersions.current.get(id))?.digest })) }); setSelectedRows([]); await completeRefresh(); }
    catch { /* Keep selection and original rows. */ }
  }
  async function changeQuery(next: QueryOptions, nextCursor: string | null = null, history: (string | null)[] = []) {
    if (!view || busyRef.current || !canChangeView) { setNotice(t('편집 중인 내용을 먼저 저장하거나 취소해 주세요.')); return; }
    markBusy(true); setError(''); const previousPreview = previewView.current;
    try { if (viewId && (JSON.stringify(next.where) !== JSON.stringify(options.where) || JSON.stringify(next.order_by) !== JSON.stringify(options.order_by) || next.include_archived !== options.include_archived)) previewView.current = true; await readQuery(view, next, nextCursor); setOptions(next); setCursor(nextCursor); setPrevious(history); }
    catch (problem) { previewView.current = previousPreview; setError(apiMessage(problem)); }
    finally { markBusy(false); }
  }
  function sort(columnId: string) { if (embedded && viewId) return; const previous = options.order_by.find(item => item.column_id === columnId); void changeQuery({ ...options, order_by: [{ column_id: columnId, direction: previous?.direction === 'asc' ? 'desc' : 'asc' }] }); }
  function cancelDrafts() {
    if (busy || uncertain) return; setDrafts({}); draftsRef.current = {}; setUndo([]); setRedo([]); setCellInput(acceptedInput); setTsv(''); setPasteError(''); mutation.current = null; setLatestRow(null);
    void reload().catch(problem => setError(apiMessage(problem)));
  }
  async function latest() {
    const rowId = selected?.rowId ?? Object.values(drafts)[0]?.rowId; if (!rowId || !route.sheetId) return;
    try { setLatestRow(await readSheet<SheetRowView>( `/sheets/${route.sheetId}/rows/${rowId}`)); } catch (problem) { setError(apiMessage(problem)); }
  }
  const choices = selectedColumn ? resources.filter(item => item.kind === (selectedColumn.kind === 'asset_ref' ? 'asset' : selectedColumn.constraints?.ref_kind)) : [];
  const hasDrafts = Object.keys(drafts).length > 0; const canChangeView = !editing && !busy && !uncertain && !mediaState.busy && !disabled; const writeDisabled = locked || dirty;
  const selectedItems = selectedRows.flatMap(id => { const row = rows.find(row => row.row_id === id) ?? selectedVersions.current.get(id); return row ? [row] : []; });
  function chooseRows(ids: string[]) {
    if (busyRef.current || uncertain || replacingMedia || overlay || disabled) return;
    duplicateSource.current = null;
    for (const id of ids) { const row = rows.find(row => row.row_id === id); if (row) selectedVersions.current.set(id, row); }
    setSelectedRows(ids);
  }

  async function saveView(asNew = false) {
    if (!view || !schema || busyRef.current || editing || tsv || disabled || options.include_archived) return;
    if (uncertain === 'view') asNew = viewSaveAsNew.current;
    else viewSaveAsNew.current = asNew;
    let confirmed = false;
    try {
      markBusy(true);
      const id = !asNew && savedView ? savedView.view.id : (await ids(JSON.stringify(['view', schema.id, viewTitle, options.where, options.order_by, columns.map(column => column.id)]), ['view']))[0];
      const updating = !asNew && !!savedView;
      const definition = viewDefinition(id, schema.id, viewTitle, options.where, options.order_by, columns.map(column => column.id));
      definition.visible_columns = storedViewColumns(updating ? savedView!.view : null, schema, definition.visible_columns);
      await execute('view', updating ? `/views/${id}` : '/views', { expected_schema_digest: view.digest, ...(updating ? { expected_digest: savedView!.digest } : {}), view: definition }, updating ? 'PATCH' : 'POST');
      confirmed = true; setViewForm(false); issued.current = null; guard.current = false;
      if (viewId === id) { markBusy(true); const fresh = await readSheet<SavedView>( `/views/${id}`); const next = acceptSavedView(fresh, view); await readQuery(view, next, null); setCursor(null); setPrevious([]); await readSavedViews(); await readStatus(); }
      else navigate(viewUrl(route.projectId, id));
    } catch (problem) { if (confirmed) setRefreshNeeded(true); setError(apiMessage(problem)); }
    finally { markBusy(false); }
  }
  async function cancelView() {
    if (busyRef.current || uncertain || !view) return;
    setViewForm(false); issued.current = null; mutation.current = null;
    if (savedView) { markBusy(true); try { const fresh = await readSheet<SavedView>( `/views/${savedView.view.id}`); const next = acceptSavedView(fresh, view); await readQuery(view, next, null); setCursor(null); setPrevious([]); } catch (problem) { setError(apiMessage(problem)); } finally { markBusy(false); } }
    else setViewTitle('');
  }
  function moveVisibleColumn(id: string, direction: -1 | 1) {
    if (!canChangeView || (embedded && viewId)) return;
    const index = columns.findIndex(column => column.id === id); const target = columns[index + direction];
    if (!target) return;
    setColumnOrder(items => { const next = items.filter(item => item !== id); next.splice(next.indexOf(target.id) + (direction === 1 ? 1 : 0), 0, id); return next; });
  }
  function changeVisible(id: string, checked: boolean) {
    if (!canChangeView || (embedded && viewId)) return;
    const apply = () => {
      if (!checked && selected?.columnId === id) { const next = columns.find(column => column.id !== id); if (next) setSelected(current => current ? { ...current, columnId: next.id } : null); }
      setHidden(items => checked ? items.filter(item => item !== id) : [...items, id]);
    };
    if (!viewId) { apply(); return; }
    const previousPreview = previewView.current; previewView.current = true; markBusy(true);
    void readQuery(view!, options, null).then(() => { apply(); setCursor(null); setPrevious([]); }).catch(problem => { previewView.current = previousPreview; setError(apiMessage(problem)); }).finally(() => markBusy(false));
  }

  const sheetReady = !embedded && !!route.sheetId && !loading;
  const shownPanel = panelTab === 'history' && historyOpen && sheetReady ? 'history' : panelTab === 'references' && referencesOpen && sheetReady ? 'references' : 'cell';
  function closeSheetHistory() {
    if (rowComposing.current || overlay) return;
    if (historyRevertLocked.current) { setNotice(t('확인되지 않은 셀 취소 요청의 저장된 결과를 먼저 확인해 주세요.')); return; }
    setHistoryOpen(false); setPanelTab(tab => tab === 'history' ? 'cell' : tab);
  }
  function showSheetPanel(tab: 'cell' | 'history' | 'references') {
    if (rowComposing.current || ((tab === 'history' || tab === 'references') && overlay)) return;
    if (tab === 'history') setHistoryOpen(true);
    if (tab === 'references') setReferencesOpen(true);
    setPanelTab(tab);
    if (sidebarTab.gitShown) sidebarTab.setTab('tree');
  }
  return <div className={`doc-workspace sheet-workspace${embedded ? ' sheet-embedded' : ' doc-v2 sheet-v2'}${embedded ? '' : sidebarOpen ? '' : ' doc-sidebar-closed'}${!embedded && drawer.open ? ' doc-drawer-open' : ''}${!embedded && sidebarTab.resize.resizing ? ' doc-sidebar-resizing' : ''}`} data-view-id={viewId ?? undefined} onCompositionStartCapture={() => { rowComposing.current = true; }} onCompositionEndCapture={() => { rowComposing.current = false; }}>{exportOpen === sheetIdentity && route.sheetId && <SheetExportPanel key={sheetIdentity} scope={{ projectId: route.projectId, sheetId: route.sheetId }} title={schema?.title} canRead={() => currentSheetIdentity.current === sheetIdentity && !historyReadDenied.current && (historyCanRead?.() ?? true)} onClose={() => setExportOpen(null)} />}<header className="doc-topbar"><DrawerToggle open={drawer.open} onToggle={drawer.toggle} />{!embedded && <WorkspaceModeSwitch navigate={navigate} />}<div className="doc-project-heading"><strong>{project?.name ?? t('프로젝트')}</strong></div>{embedded ? <a className="doc-project-link" href={project ? projectRoute(project) : '/main'} onClick={event => go(event, project ? projectRoute(project) : '/main')}>{t('프로젝트 정보')}</a> : <><div className="doc-status-slot" data-workspace-status-slot="" />{sheetReady && <div className="doc-topbar-tools"><button type="button" className="doc-tool doc-tool-icon" title={t('시트 Git 이력')} disabled={overlay} aria-expanded={shownPanel === 'history' && !sidebarTab.gitShown} onClick={() => { if (shownPanel === 'history' && !sidebarTab.gitShown) closeSheetHistory(); else showSheetPanel('history'); }}><ChromeIcon name="history" /><span>{t('시트 Git 이력')}</span></button><button type="button" className="doc-tool doc-tool-icon" title={t('참조')} disabled={overlay} aria-expanded={shownPanel === 'references' && !sidebarTab.gitShown} onClick={() => { if (shownPanel === 'references' && !sidebarTab.gitShown) { if (!rowComposing.current) { setReferencesOpen(false); setPanelTab(tab => tab === 'references' ? 'cell' : tab); } } else showSheetPanel('references'); }}><ChromeIcon name="link" /><span>{t('참조')}</span></button></div>}</>}</header>
    <DrawerBackdrop open={drawer.open} onClose={drawer.close} /><div className="doc-layout sheet-layout" style={embedded ? undefined : sidebarTab.resize.layoutStyle}>{!embedded && <ProjectSidebar label={t('시트', undefined, 'plural')} pendingCount={git?.pending_count ?? 0} expanded={sidebarOpen} drawerOpen={drawer.open} onToggle={() => setSidebarOpen(value => !value)} onCloseDrawer={drawer.close} tab={sidebarTab.tab} onTabChange={sidebarTab.setTab} gitState={sidebarTab.gitState} resize={sidebarTab.resize}><button className="doc-primary doc-new" disabled={writeDisabled} onClick={() => setCreating(true)}>{t('새 시트')}</button><button type="button" className="sheet-import-trigger click-outside-ignore" onMouseDown={event => event.preventDefault()} onClick={() => openSheetImport({ projectId: route.projectId, projectName: project?.name })}>{t('CSV/TSV 가져오기')}</button><ProjectNavigator scope={route} currentId={route.sheetId} onOpen={(event, url) => { go(event, url); if (event.defaultPrevented) drawer.close(); }} links={sectionLinks(route)} refreshKey={catalog?.digest ?? null} />
      </ProjectSidebar>}
      {sidebarTab.gitShown && <main className="doc-main doc-main-git" aria-label={sidebarTab.tab === 'history' ? t('커밋 이력') : t('변경 사항')}><Suspense fallback={<p className="doc-loading" role="status">{sidebarTab.tab === 'history' ? t('커밋 이력을 불러오는 중…') : t('변경 사항을 불러오는 중…')}</p>}><InlineGitView scope={{ projectId: route.projectId }} tab={sidebarTab.tab === 'history' ? 'history' : 'changes'} gitState={sidebarTab.gitState} /></Suspense></main>}
      <main className="doc-main" hidden={sidebarTab.gitShown}><div className="doc-main-content sheet-main-content">
        {embedded && historyOpen && route.sheetId && !loading && <SheetHistoryPanel key={`${route.projectId}:${route.sheetId}`} scope={{ projectId: route.projectId, sheetId: route.sheetId }} title={schema?.title ?? route.sheetId} pendingCount={git?.pending_count ?? null} editing={dirty || !!uncertain || refreshNeeded} onClose={() => { if (!rowComposing.current && !historyRevertLocked.current) setHistoryOpen(false); }} revertAccess={{ observe: (rowId, signal) => observeCellHistoryRevert({ projectId: route.projectId, sheetId: route.sheetId! }, rowId, signal), verifyRead: historyVerifyRead, canRead: () => currentSheetIdentity.current === sheetIdentity && !historyReadDenied.current && (historyCanRead?.() ?? true), canWrite: () => currentSheetIdentity.current === sheetIdentity && !historyReadDenied.current && (historyCanRead?.() ?? true) && !rowWriteBlocked.current && !rowComposing.current && !!route.sheetId && checkRowProposalWrite(route, route.sheetId) }} onRevertLockChange={value => { if (currentSheetIdentity.current === sheetIdentity) historyRevertLocked.current = value; }} />}
        <WorkspaceNotice message={notice} noticeId={noticeId} onDismiss={dismissNotice} />{error && <p role="alert" className="doc-error">{error}</p>}{statusError && <p role="alert" className="doc-warning">{statusError}</p>}
        {blocked && <p role="alert" className="doc-warning">{t('원본 또는 Git에 외부 변경이 있습니다. 저장된 원본과 편집 내용을 보존했습니다.')}</p>}
        {uncertain && <p className="doc-warning">{t('저장 결과를 확인할 때까지 입력과 선택을 유지합니다. 같은 요청을 다시 보내 결과를 확인해 주세요.')}</p>}
        {externalSaved && <div className="doc-warning" role="status">{t('다른 곳(AI 연결·다른 창)에서 이 시트가 저장됐습니다. 편집 중인 입력은 그대로 두었습니다. 저장하거나 취소하면 최신 원본을 불러옵니다.')}{!inputInProgress && <button disabled={busy} onClick={() => { void reload().catch(problem => setError(apiMessage(problem))); }}>{t('다시 불러오기')}</button>}</div>}
        {refreshNeeded && <div className="doc-warning">{t('원본 저장 후 화면을 다시 확인해야 합니다.')}<button onClick={() => { void reload().catch(problem => setError(apiMessage(problem))); }}>{t('상태 다시 확인')}</button></div>}
        {creating ? <SheetCreateForm scope={route} title={title} description={description} columns={columnDrafts} locked={busy || uncertain === 'create'} pending={busy} onTitle={setTitle} onDescription={setDescription} onColumns={setColumnDrafts} onCancel={() => { setCreating(false); setTitle(''); setDescription(''); issued.current = null; mutation.current = null; }} onCreate={event => { void create(event); }} />
          : loading ? <p role="status">{t('시트를 불러오는 중…')}</p> : schema ? <>
            {!embedded && view && schema.id === route.sheetId && <SheetSchemaReviewPanel key={`${route.projectId}:${schema.id}`} scope={route} current={view} visible={authoringOpen} disabled={disabled || busy || !!uncertain || historyReadDenied.current} canRead={() => !historyReadDenied.current && !rowComposing.current && !busyRef.current} canWrite={() => !rowWriteBlocked.current && !rowComposing.current} onClose={() => setAuthoringOpen(false)} onStateChange={authoringChanged} />}
            <div className="doc-document-heading"><div><p className="doc-eyebrow">{t('{module} · 데이터 시트', { module: schema.module })}</p><h1>{savedView?.view.title ?? schema.title}</h1><p>{savedView ? t('원본 시트 · {title}', { title: schema.title }) : schema.description}</p></div>{embedded ? schema.id === route.sheetId && <><button type="button" className="sheet-import-trigger click-outside-ignore" onMouseDown={event => event.preventDefault()} onClick={() => openSheetImport({ projectId: route.projectId, sheetId: schema.id, projectName: project?.name })}>{t('이 시트로 가져오기')}</button><button type="button" className="sheet-export-trigger click-outside-ignore" onMouseDown={event => event.preventDefault()} onClick={() => setExportOpen(sheetIdentity)}>{t('시트 내보내기')}</button></> : schema.id === route.sheetId && <div className="doc-document-actions sheet-heading-actions"><button type="button" className="click-outside-ignore sheet-authoring-trigger" disabled={rowWriteBlocked.current || rowComposing.current} onMouseDown={event => event.preventDefault()} onClick={() => { if (!rowWriteBlocked.current && !rowComposing.current) setAuthoringOpen(true); }}>{t('열 정의·계산식')}</button><MenuButton label={t('시트 메뉴')}><button type="button" className="sheet-import-trigger click-outside-ignore" onMouseDown={event => event.preventDefault()} onClick={() => openSheetImport({ projectId: route.projectId, sheetId: schema.id, projectName: project?.name })}>{t('이 시트로 가져오기')}</button><button type="button" className="sheet-export-trigger click-outside-ignore" onMouseDown={event => event.preventDefault()} onClick={() => setExportOpen(sheetIdentity)}>{t('시트 내보내기')}</button></MenuButton></div>}<a href={sheetUrl(route.projectId, schema.id)} onClick={event => go(event, sheetUrl(route.projectId, schema.id))}>{embedded ? t('전체 시트 열기') : t('시트 바로가기')}</a>{embedded && <button type="button" disabled={overlay} aria-expanded={historyOpen} onClick={() => { if (!rowComposing.current && !overlay && !historyRevertLocked.current) setHistoryOpen(value => !value); else if (historyRevertLocked.current) setNotice(t('확인되지 않은 셀 취소 요청의 저장된 결과를 먼저 확인해 주세요.')); }}>{t('시트 Git 이력')}</button>}</div>
            {!embedded && <section className="sheet-saved-views" aria-label={t('저장된 보기')}><div className="sheet-actions">{savedView && <a href={viewUrl(route.projectId, savedView.view.id)} onClick={event => go(event, viewUrl(route.projectId, savedView.view.id))}>{t('보기 바로가기')}</a>}</div>{<div className="sheet-view-save"><label>{t('보기 제목')}<input aria-label={t('보기 제목')} maxLength={200} disabled={locked || editing} value={viewTitle} onChange={event => { setViewTitle(event.target.value); if (!savedView) setViewForm(!!event.target.value); }} /></label><p className="doc-muted">{t('공유 보기에는 제목·필터·정렬·표시 열과 순서를 저장합니다. 보관 행은 제외하며, 열 너비와 고정은 이 화면에만 적용합니다.')}</p><div className="sheet-actions"><button className="doc-primary" disabled={busy || disabled || editing || !!tsv || !viewTitle.trim() || !columns.length || options.include_archived || blocked || refreshNeeded || (!!uncertain && uncertain !== 'view')} onClick={() => { void saveView(); }}>{uncertain === 'view' ? t('같은 보기 다시 저장') : savedView ? t('보기 변경 저장') : t('현재 설정으로 보기 저장')}</button>{savedView && <button disabled={locked || editing || !!tsv || !viewTitle.trim() || options.include_archived} onClick={() => { void saveView(true); }}>{t('새 보기로 저장')}</button>}<button disabled={busy || !!uncertain || editing} onClick={() => { void cancelView(); }}>{t('보기 편집 취소')}</button>{error && savedView && <button disabled={busy} onClick={() => { void readSheet<SavedView>( `/views/${savedView.view.id}`).then(setLatestView).catch(problem => setError(apiMessage(problem))); }}>{t('최신 보기 확인')}</button>}</div>{latestView && <p className="doc-notice">{t('최신 보기: {title} · 현재 입력은 유지됩니다.', { title: latestView.view.title })}</p>}{viewDirty && <p role="status">{t('저장하지 않은 보기 설정')}</p>}</div>}<nav aria-label={t('저장된 보기 목록')}>{savedViews.map(item => <a key={item.view.id} href={viewUrl(route.projectId, item.view.id)} onClick={event => go(event, viewUrl(route.projectId, item.view.id))}>{item.view.title}</a>)}</nav></section>}
            <div className="sheet-summary" aria-label={t('시트 행 수')}><span>{t('선택 {count}행', { count: selectedRows.length })}</span><span>{t('필터 결과 {count}행', { count: query?.matched_count ?? 0 })}</span><span>{t('전체 {count}행', { count: query?.total_count ?? 0 })}</span><span>{t('보관 {count}행', { count: query?.archived_count ?? 0 })}</span><span>{linkedRow ? t('고정 행 보기') : t('현재 보기')}</span></div>
            {linkedRow && <div className="doc-notice">{t('고정 링크의 한 행을 표시합니다.')}<a href={sheetUrl(route.projectId, schema.id)} onClick={event => go(event, sheetUrl(route.projectId, schema.id))}>{t('전체 보기')}</a></div>}
            {!linkedRow && <label className="sheet-page-size">{t('페이지 행 수')}<select aria-label={t('페이지 행 수')} disabled={!canChangeView || busy} value={options.limit} onChange={event => { void changeQuery({ ...options, limit: Number(event.target.value) }); }}><option value={100}>{t('100행')}</option><option value={250}>{t('250행')}</option><option value={1000}>{t('1,000행')}</option></select></label>}
            <details className="sheet-view-options"><summary>{t('정렬·필터·열 설정')}</summary><p aria-label={t('현재 보기 필터')}>{viewFilterSummary(storedViewFilter(options.where), schema)}</p><fieldset disabled={!canChangeView || busy || (embedded && !!viewId)}><div className="sheet-form-row"><label>{t('정렬 열')}<select aria-label={t('정렬 열')} value={options.order_by[0]?.column_id ?? ''} onChange={event => { void changeQuery({ ...options, order_by: event.target.value ? [{ column_id: event.target.value, direction: 'asc' }] : [] }); }}><option value="">{t('기본 순서')}</option>{schema.columns.map(column => <option key={column.id} value={column.id}>{column.label}</option>)}</select></label><label>{t('정렬 방향')}<select aria-label={t('정렬 방향')} value={options.order_by[0]?.direction ?? 'asc'} onChange={event => { if (options.order_by[0]) void changeQuery({ ...options, order_by: [{ ...options.order_by[0], direction: event.target.value as 'asc' | 'desc' }] }); }}><option value="asc">{t('오름차순')}</option><option value="desc">{t('내림차순')}</option></select></label><label className="sheet-check"><input type="checkbox" checked={options.include_archived} onChange={event => { void changeQuery({ ...options, include_archived: event.target.checked }); }} />{t('보관 행 표시')}</label></div>
              <label>{t('조건 결합')}<select aria-label={t('필터 조건 결합')} value={filterMode} onChange={event => setFilterMode(event.target.value as 'all' | 'any')}><option value="all">{t('모든 조건')}</option><option value="any">{t('하나 이상')}</option></select></label>{filters.map((filter, index) => <div className="sheet-filter-row" key={filter.id}><select aria-label={t('필터 {number} 열', { number: index + 1 })} value={filter.columnId} onChange={event => setFilters(items => items.map(item => item.id === filter.id ? { ...item, columnId: event.target.value } : item))}>{schema.columns.filter(column => column.kind !== 'formula').map(column => <option key={column.id} value={column.id}>{column.label}</option>)}</select><select aria-label={t('필터 {number} 조건', { number: index + 1 })} value={filter.op} onChange={event => setFilters(items => items.map(item => item.id === filter.id ? { ...item, op: event.target.value as FilterCondition['op'] } : item))}><option value="eq">{t('같음')}</option><option value="ne">{t('다름')}</option><option value="lt">{t('보다 작음')}</option><option value="lte">{t('이하')}</option><option value="gt">{t('보다 큼')}</option><option value="gte">{t('이상')}</option><option value="contains">{t('포함')}</option><option value="is_null">{t('값 없음')}</option></select><input aria-label={t('필터 {number} 값', { number: index + 1 })} disabled={filter.op === 'is_null'} value={filter.text} onChange={event => setFilters(items => items.map(item => item.id === filter.id ? { ...item, text: event.target.value } : item))} /><button onClick={() => setFilters(items => items.filter(item => item.id !== filter.id))}>{t('조건 삭제')}</button></div>)}<div className="sheet-actions"><button onClick={() => setFilters(items => [...items, { id: crypto.randomUUID(), columnId: schema.columns.find(column => column.kind !== 'formula')?.id ?? schema.columns[0].id, op: 'eq', text: '' }])}>{t('필터 추가')}</button><button onClick={() => { try { void changeQuery({ ...options, where: filterTree(schema, filters, filterMode) }); } catch (problem) { setError(problem instanceof Error ? problem.message : t('필터를 확인해 주세요.')); } }}>{t('필터 적용')}</button><button onClick={() => { setFilters([]); void changeQuery({ ...options, where: null }); }}>{t('필터 해제')}</button></div>
              <div className="sheet-column-visibility">{columnOrder.map(id => { const column = schema.columns.find(column => column.id === id)!; return <div className="sheet-column-setting" key={id}><label className="sheet-check"><input type="checkbox" checked={!hidden.includes(id)} disabled={!hidden.includes(id) && columns.length < 2} onChange={event => changeVisible(id, event.target.checked)} />{column.label}</label>{!hidden.includes(id) && <><button aria-label={t('{label} 열 앞으로', { label: column.label })} disabled={columns[0]?.id === id} onClick={() => moveVisibleColumn(id, -1)}>←</button><button aria-label={t('{label} 열 뒤로', { label: column.label })} disabled={columns.at(-1)?.id === id} onClick={() => moveVisibleColumn(id, 1)}>→</button></>}</div>; })}<label>{t('고정 열 수')}<input aria-label={t('고정 열 수')} type="number" min={0} max={columns.length} value={frozen} onChange={event => setFrozen(Number(event.target.value))} /></label></div>
            </fieldset></details>
            <div className="sheet-actions">{!embedded && <><button disabled={locked || editing} onClick={() => { setRowInputs(defaultInputs(schema)); setRowCreating(true); issued.current = null; }}>{t('행 추가')}</button><span className="sheet-selection-actions" data-empty={!selectedRows.length || undefined}><span className="sheet-selection-count">{t('{count}행 선택', { count: selectedRows.length })}</span><button disabled={writeDisabled || !selectedRows.length} onClick={() => { void duplicateRows(); }}>{t('선택 행 복제')}</button><button disabled={writeDisabled || !selectedRows.length} onClick={() => { void archiveRows(); }}>{t('선택 행 보관')}</button><button disabled={overlay || !selectedRows.length} onClick={() => setCompare(value => !value)}>{t('선택 행 비교')}</button></span></>}<button disabled={locked || !undo.length || overlay} onClick={() => { const prior = undo.at(-1)!; setRedo(items => [...items, drafts]); setUndo(items => items.slice(0, -1)); setDrafts(prior); draftsRef.current = prior; }}>{t('실행 취소')}</button><button disabled={locked || !redo.length || overlay} onClick={() => { const next = redo.at(-1)!; setUndo(items => [...items, drafts]); setRedo(items => items.slice(0, -1)); setDrafts(next); draftsRef.current = next; }}>{t('다시 실행')}</button><button disabled={busy || !!uncertain || overlay || (!hasDrafts && !inspectorDirty && !tsv)} onClick={cancelDrafts}>{t('편집 취소')}</button><button className="doc-primary" disabled={busy || disabled || !hasDrafts || inspectorDirty || overlay || !!blocked || refreshNeeded || Object.values(drafts).some(draft => draft.error)} onClick={() => { void saveCells(); }}>{busy ? t('저장 중…') : uncertain === 'cells' ? t('같은 변경 다시 저장') : t('변경 저장')}</button></div>
            {rowCreating && <SheetRowForm schema={schema} inputs={rowInputs} choices={resources} pending={busy} uncertain={uncertain === 'row'} onInputs={setRowInputs} onCancel={() => { setRowCreating(false); issued.current = null; mutation.current = null; }} onSubmit={event => { void addRow(event); }} />}
            {!!uncertain && ['duplicate', 'archive'].includes(uncertain) && <button className="doc-primary" disabled={busy} onClick={() => { void (uncertain === 'duplicate' ? duplicateRows() : archiveRows()); }}>{t('같은 요청 다시 시도')}</button>}
            <SheetGrid height={embedded ? 280 : 520} route={route} rows={rows} columns={columns} drafts={drafts} selected={selected} selectedRows={selectedRows} disabled={locked || rowCreating || replacingMedia} widths={widths} frozen={frozen}
              onSelection={(cell, ids, count) => { if (busyRef.current || uncertain || disabled || replacingMedia || inspectorDirty) return; setSelected(cell); chooseRows(ids); setSelectedCount(count); }} onEdit={edit} onPaste={paste} onOverlay={setOverlay} onResize={(id, width) => setWidths(current => ({ ...current, [id]: width }))} onMove={(from, to) => { if (editing || busy || uncertain || disabled || (embedded && viewId)) return; const moving = columns[from]; const target = columns[to]; if (!moving || !target) return; setColumnOrder(items => { const next = items.filter(id => id !== moving.id); next.splice(next.indexOf(target.id) + (from < to ? 1 : 0), 0, moving.id); return next; }); }} onSort={sort} />
            {!linkedRow && <div className="sheet-pagination"><button disabled={!canChangeView || busy || !previous.length} onClick={() => { void changeQuery(options, previous.at(-1) ?? null, previous.slice(0, -1)); }}>{t('이전 페이지')}</button><span>{t('현재 {rows}행 · {page}페이지', { rows: rows.length, page: previous.length + 1 })}</span><button disabled={!canChangeView || busy || !query?.next_cursor} onClick={() => { void changeQuery(options, query?.next_cursor ?? null, [...previous, cursor]); }}>{t('다음 페이지')}</button></div>}
            <section className="sheet-paste doc-card">
              <h2>{t('범위 붙여넣기')}</h2><p>{t('선택한 셀부터 현재 표시된 행과 열에 적용합니다. 빈 텍스트 셀은 빈 문자열로 보존합니다. 값 없음은 셀 편집에서 따로 선택하세요.')}</p>
              <textarea aria-label={t('TSV 붙여넣기')} rows={4} value={tsv} disabled={locked || overlay} onChange={event => { setTsv(event.target.value); if (!event.target.value) setPastePlan(null); }} />
              <button disabled={locked || overlay || !selected || !tsv} onClick={() => { if (selected) paste([columns.findIndex(column => column.id === selected.columnId), rows.findIndex(row => row.row_id === selected.rowId)], parseTsv(tsv), tsv); }}>{t('범위 적용')}</button>
              {pasteError && <p role="alert" className="doc-error">{pasteError}</p>}
              {pastePlan?.scope === sheetIdentity && <PastePlanPreview plan={pastePlan.plan} stale={pastePlanStale} onClose={() => { if (!rowComposing.current) setPastePlan(null); }} />}
            </section>
            <details className="sheet-current-values"><summary>{t('현재 표시 행 확인')}</summary><table aria-label={t('현재 시트 데이터')}><thead><tr><th>{t('선택')}</th>{columns.map(column => <th key={column.id}>{column.label}</th>)}<th>{t('행 바로가기')}</th></tr></thead><tbody>{rows.map(row => <tr key={row.row_id} data-row-id={row.row_id}><td><input type="checkbox" aria-label={t('행 선택 {id}', { id: row.row_id })} checked={selectedRows.includes(row.row_id)} disabled={busy || disabled || !!uncertain || overlay || replacingMedia} onChange={event => chooseRows(event.target.checked ? [...selectedRows, row.row_id] : selectedRows.filter(id => id !== row.row_id))} /></td>{columns.map(column => <td key={column.id} data-column-id={column.id}>{displayCell(row, column.id, drafts)}</td>)}<td><a href={sheetUrl(route.projectId, schema.id, row.row_id)} onClick={event => go(event, sheetUrl(route.projectId, schema.id, row.row_id))}>{t('행 바로가기')}</a></td></tr>)}</tbody></table></details>
            {compare && <section className="sheet-comparison"><h2>{t('선택 행 비교 · {count}행', { count: selectedRows.length })}</h2><p className="doc-muted">{t('보기 밖의 선택 행 {count}행', { count: selectedItems.filter(row => !rows.some(current => current.row_id === row.row_id)).length })}</p><table aria-label={t('선택 행 비교')}><thead><tr><th>{t('항목')}</th>{selectedItems.map(row => <th key={row.row_id}>{displayCell(row, schema.columns[0].id, drafts)}</th>)}</tr></thead><tbody>{columns.map(column => <tr key={column.id}><th>{column.label}</th>{selectedItems.map(row => <td key={row.row_id}>{displayCell(row, column.id, drafts)}</td>)}</tr>)}</tbody></table></section>}
          </> : !error && <section className="doc-empty"><h1>{t('기획을 나란히 비교하세요.')}</h1><p>{t('새 시트를 만들거나 왼쪽 목록에서 기존 시트를 여세요.')}</p></section>}
        {embedded && <button disabled={guard.current || disabled || loading} onClick={() => { void reload().catch(problem => setError(apiMessage(problem))); }}>{t('시트 내용 새로고침')}</button>}
      </div></main>
      {embedded ? <aside className="doc-context sheet-context" aria-label={t('선택 셀 편집')}><h2>{t('선택한 기획')}</h2><p>{t('선택 {rows}행 · {cells}셀', { rows: selectedRows.length, cells: selectedCount })}</p>{selectedRow && selectedColumn && <div className="sheet-cell-inspector" data-row-id={selectedRow.row_id} data-column-id={selectedColumn.id}><h3>{selectedColumn.label}</h3><p className="doc-muted">{selectedColumn.kind === 'formula' ? t('계산 결과 · 읽기 전용') : selectedRow.status === 'archived' ? t('보관된 행 · 읽기 전용') : selectedColumn.description}</p>{selectedColumn.kind === 'formula' || !selectedColumn.editable || selectedRow.status === 'archived' ? <p>{selectedRow.errors[selectedColumn.id]?.message ?? displayScalar(selectedRow.values[selectedColumn.id])}</p> : <><SheetValueInput column={selectedColumn} value={cellInput} label={t('셀 값')} disabled={locked || overlay || rowCreating || replacingMedia} onChange={setCellInput} choices={selectedColumn.constraints?.ref_kind === 'row' ? rows.map(row => ({ id: row.row_id, title: displayScalar(row.values[schema?.columns[0]?.id ?? '']) })) : choices} /><button disabled={locked || overlay || !inspectorDirty} onClick={() => edit(selectedRow, selectedColumn, cellInput)}>{t('셀 변경 적용')}</button></>}{selectedDraft?.error && <p role="alert" className="doc-error">{selectedDraft.error}</p>}<a href={sheetUrl(route.projectId, route.sheetId, selectedRow.row_id, selectedColumn.id)} onClick={event => go(event, sheetUrl(route.projectId, route.sheetId, selectedRow.row_id, selectedColumn.id))}>{t('셀 바로가기')}</a>
          {error && <><button disabled={busy} onClick={() => { void latest(); }}>{t('최신값 확인')}</button>{embedded && savedView && <button disabled={busy} onClick={() => { void readSheet<SavedView>( `/views/${savedView.view.id}`).then(setLatestView).catch(problem => setError(apiMessage(problem))); }}>{t('최신 보기 확인')}</button>}</>}{embedded && latestView && <p>{t('최신 보기: {title} · 입력 유지됨', { title: latestView.view.title })}</p>}{latestRow && <div className="sheet-latest"><strong>{t('최신 값')}</strong><pre>{displayScalar(latestRow.display.values[selectedColumn.id])}</pre><button disabled={busy || !!uncertain} onClick={cancelDrafts}>{t('최신값으로 다시 시작')}</button></div>}
          {reference && <a href={reference.kind === 'doc' ? documentRoute(route.projectId, String(selectedRow.values[selectedColumn.id])) : reference.kind === 'sheet' ? sheetUrl(route.projectId, String(selectedRow.values[selectedColumn.id])) : reference.kind === 'row' ? sheetUrl(route.projectId, reference.resource_id, String(selectedRow.values[selectedColumn.id])) : assetRoute(route.projectId, String(selectedRow.values[selectedColumn.id]))} onClick={event => go(event, event.currentTarget.getAttribute('href') ?? '/')}>{t('참조 자료 열기 · {title}', { title: resources.find(item => item.id === reference.id)?.title ?? reference.id })}</a>}
          {media && <div className="sheet-media-cell"><MediaPreview route={route} view={media} /><a href={assetRoute(route.projectId, media.asset.id)} onClick={event => go(event, assetRoute(route.projectId, media.asset.id))}>{t('미디어 상세')}</a><button disabled={writeDisabled || overlay} onClick={() => setReplacingMedia(true)}>{t('이 셀의 미디어 교체')}</button>{replacingMedia && <MediaUploadForm route={route} module={schema?.module} inherit={media} replaceTarget={{ resource_id: route.sheetId!, kind: 'row', row_id: selectedRow.row_id, column_id: selectedColumn.id, digest: selectedRow.digest }} disabled={busy} onStateChange={reportMedia} onSaved={async () => { setReplacingMedia(false); await completeRefresh(); }} onCancel={() => setReplacingMedia(false)} />}</div>}
        </div>}<div className="doc-context-card"><h3>{t('저장과 기록')}</h3><p>{t('셀 편집은 변경 저장 후 원본에 반영됩니다. Git 이력에는 변경 사항에서 골라 커밋할 때 남습니다.')}</p><a className="doc-project-link" href={changesUrl(route.projectId)} onClick={event => go(event, changesUrl(route.projectId))}>{git?.pending_count ? t('변경 사항 보기 ({count})', { count: git.pending_count }) : t('변경 사항 보기')}</a><button disabled={guard.current || busy} onClick={() => { void reload().catch(problem => setError(apiMessage(problem))); }}>{t('목록과 상태 새로고침')}</button></div></aside> : <aside className="doc-panel sheet-panel" aria-label={t('시트 패널')} data-panel={shownPanel} hidden={sidebarTab.gitShown}>
        <PanelTabs idPrefix="sheet-panel" label={t('시트 패널 보기')} tabs={[['cell', t('셀'), 'sheet'], ['history', t('이력'), 'history'], ['references', t('참조'), 'link']] as const} shown={shownPanel} disabled={key => (key === 'history' || key === 'references') && (!sheetReady || overlay)} onChoose={showSheetPanel} />
        <div className="doc-panel-body">
          <div id="sheet-panel-cell" role="tabpanel" aria-labelledby="sheet-panel-tab-cell" hidden={shownPanel !== 'cell'}><section className="sheet-context" aria-label={t('선택 셀 편집')}><h2>{t('선택한 기획')}</h2><p>{t('선택 {rows}행 · {cells}셀', { rows: selectedRows.length, cells: selectedCount })}</p>{selectedRow && selectedColumn && <div className="sheet-cell-inspector" data-row-id={selectedRow.row_id} data-column-id={selectedColumn.id}><h3>{selectedColumn.label}</h3><p className="doc-muted">{selectedColumn.kind === 'formula' ? t('계산 결과 · 읽기 전용') : selectedRow.status === 'archived' ? t('보관된 행 · 읽기 전용') : selectedColumn.description}</p>{selectedColumn.kind === 'formula' || !selectedColumn.editable || selectedRow.status === 'archived' ? <p>{selectedRow.errors[selectedColumn.id]?.message ?? displayScalar(selectedRow.values[selectedColumn.id])}</p> : <><SheetValueInput column={selectedColumn} value={cellInput} label={t('셀 값')} disabled={locked || overlay || rowCreating || replacingMedia} onChange={setCellInput} choices={selectedColumn.constraints?.ref_kind === 'row' ? rows.map(row => ({ id: row.row_id, title: displayScalar(row.values[schema?.columns[0]?.id ?? '']) })) : choices} /><button disabled={locked || overlay || !inspectorDirty} onClick={() => edit(selectedRow, selectedColumn, cellInput)}>{t('셀 변경 적용')}</button></>}{selectedDraft?.error && <p role="alert" className="doc-error">{selectedDraft.error}</p>}<a href={sheetUrl(route.projectId, route.sheetId, selectedRow.row_id, selectedColumn.id)} onClick={event => go(event, sheetUrl(route.projectId, route.sheetId, selectedRow.row_id, selectedColumn.id))}>{t('셀 바로가기')}</a>
          {error && <><button disabled={busy} onClick={() => { void latest(); }}>{t('최신값 확인')}</button>{embedded && savedView && <button disabled={busy} onClick={() => { void readSheet<SavedView>( `/views/${savedView.view.id}`).then(setLatestView).catch(problem => setError(apiMessage(problem))); }}>{t('최신 보기 확인')}</button>}</>}{embedded && latestView && <p>{t('최신 보기: {title} · 입력 유지됨', { title: latestView.view.title })}</p>}{latestRow && <div className="sheet-latest"><strong>{t('최신 값')}</strong><pre>{displayScalar(latestRow.display.values[selectedColumn.id])}</pre><button disabled={busy || !!uncertain} onClick={cancelDrafts}>{t('최신값으로 다시 시작')}</button></div>}
          {reference && <a href={reference.kind === 'doc' ? documentRoute(route.projectId, String(selectedRow.values[selectedColumn.id])) : reference.kind === 'sheet' ? sheetUrl(route.projectId, String(selectedRow.values[selectedColumn.id])) : reference.kind === 'row' ? sheetUrl(route.projectId, reference.resource_id, String(selectedRow.values[selectedColumn.id])) : assetRoute(route.projectId, String(selectedRow.values[selectedColumn.id]))} onClick={event => go(event, event.currentTarget.getAttribute('href') ?? '/')}>{t('참조 자료 열기 · {title}', { title: resources.find(item => item.id === reference.id)?.title ?? reference.id })}</a>}
          {media && <div className="sheet-media-cell"><MediaPreview route={route} view={media} /><a href={assetRoute(route.projectId, media.asset.id)} onClick={event => go(event, assetRoute(route.projectId, media.asset.id))}>{t('미디어 상세')}</a><button disabled={writeDisabled || overlay} onClick={() => setReplacingMedia(true)}>{t('이 셀의 미디어 교체')}</button>{replacingMedia && <MediaUploadForm route={route} module={schema?.module} inherit={media} replaceTarget={{ resource_id: route.sheetId!, kind: 'row', row_id: selectedRow.row_id, column_id: selectedColumn.id, digest: selectedRow.digest }} disabled={busy} onStateChange={reportMedia} onSaved={async () => { setReplacingMedia(false); await completeRefresh(); }} onCancel={() => setReplacingMedia(false)} />}</div>}
        </div>}<div className="sheet-panel-refresh"><button disabled={guard.current || busy} onClick={() => { void reload().catch(problem => setError(apiMessage(problem))); }}>{t('목록과 상태 새로고침')}</button></div></section></div>
          {historyOpen && sheetReady && route.sheetId && <div id="sheet-panel-history" role="tabpanel" aria-labelledby="sheet-panel-tab-history" hidden={shownPanel !== 'history'}><SheetHistoryPanel key={`${route.projectId}:${route.sheetId}`} scope={{ projectId: route.projectId, sheetId: route.sheetId }} title={schema?.title ?? route.sheetId} pendingCount={git?.pending_count ?? null} editing={dirty || !!uncertain || refreshNeeded} onClose={() => { if (!rowComposing.current && !historyRevertLocked.current) { setHistoryOpen(false); setPanelTab(tab => tab === 'history' ? 'cell' : tab); } }} revertAccess={{ observe: (rowId, signal) => observeCellHistoryRevert({ projectId: route.projectId, sheetId: route.sheetId! }, rowId, signal), verifyRead: historyVerifyRead, canRead: () => currentSheetIdentity.current === sheetIdentity && !historyReadDenied.current && (historyCanRead?.() ?? true), canWrite: () => currentSheetIdentity.current === sheetIdentity && !historyReadDenied.current && (historyCanRead?.() ?? true) && !rowWriteBlocked.current && !rowComposing.current && !!route.sheetId && checkRowProposalWrite(route, route.sheetId) }} onRevertLockChange={value => { if (currentSheetIdentity.current === sheetIdentity) historyRevertLocked.current = value; }} /></div>}
          {referencesOpen && sheetReady && route.sheetId && <div id="sheet-panel-references" role="tabpanel" aria-labelledby="sheet-panel-tab-references" hidden={shownPanel !== 'references'}><ReferencesPanel key={`references:${route.projectId}:${viewId ?? route.sheetId}`} scope={{ projectId: route.projectId }} base={viewId ? { target_kind: 'view', resource_id: viewId } : { target_kind: 'sheet', resource_id: route.sheetId }} selection={viewId ? null : { rowId: route.rowId, columnId: route.columnId }} title={savedView?.view.title ?? schema?.title ?? route.sheetId} editing={dirty || !!uncertain || refreshNeeded} navigate={navigate} canRead={() => currentSheetIdentity.current === sheetIdentity && !historyReadDenied.current && (historyCanRead?.() ?? true)} onClose={() => { if (!rowComposing.current) { setReferencesOpen(false); setPanelTab(tab => tab === 'references' ? 'cell' : tab); } }} /></div>}
        </div>
      </aside>}
    </div>
  </div>;
}

export type { Scope };
