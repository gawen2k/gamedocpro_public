import { useEffect, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import { ApiError } from './apiError';
import { t } from './i18n';
import { sameProjectScope } from './projectScope';
import { projectSearchScope } from './search';
import { notifyRowProposalSaved } from './rowProposalGuard';
import { historyReadDeniedEvent, historyReadDenialMatches, notifyHistoryReadDenied } from './historyReadAccess';
import { checkSheetImportWrite, importScalarText, newImportColumn, newSheetImportUpload, readSheetImport, readSheetImportHint, readSheetImportOriginal, readSheetImportSource, readSheetImportSourceByRequest, readSheetImportTargets, runSheetImportTicket, saveSheetImportHint, SheetImportFileMismatch, sheetImportColumns, sheetImportDecisionTicket, sheetImportMaxFileBytes, sheetImportMessage, sheetImportPrepareTicket, sheetImportTicketOutcome, uncertainSheetImport, uploadSheetImportSource, type ImportColumnDraft, type ImportColumnKind, type SheetImportKind, type SheetImportMode, type SheetImportOpen, type SheetImportPending, type SheetImportScope, type SheetImportSourceView, type SheetImportTarget, type SheetImportTargets, type SheetImportTicket, type SheetImportView } from './sheetImport';
import './sheet-import.css';
import { installImportPeerGuard } from './sheetImport';

const kinds: [ImportColumnKind, string][] = [['text', t('텍스트')], ['integer', t('정수')], ['decimal', t('소수')], ['boolean', t('참 / 거짓')], ['enum', t('선택 목록')], ['ref', t('자료 참조')], ['asset_ref', t('미디어 참조')]];
type MappingProps = { columns: ImportColumnDraft[]; schema: SheetImportTarget | null; mode: 'new' | 'append' | 'patch'; rowPosition: number | null; locked: boolean; onChange: (value: ImportColumnDraft[]) => void };

export function ImportMappingFields({ columns, schema, mode, rowPosition, locked, onChange }: MappingProps) {
  function update(position: number, value: Partial<ImportColumnDraft>) { onChange(columns.map(column => column.position === position ? { ...column, ...value } : column)); }
  return <fieldset disabled={locked} aria-label={t('가져오기 열 위치 매핑')}>{columns.map(column => {
    const selected = schema?.columns.find(item => item.id === column.columnId);
    const rowId = mode === 'patch' && rowPosition === column.position;
    return <section className="sheet-import-column" key={column.position} data-import-column-position={column.position}>
      <strong>{t('{n}번째 열 · {label}', { n: column.position + 1, label: column.label || t('이름 없는 열') })}</strong>
      {rowId ? <p>{t('이 위치의 원문을 고정 행 ID로 사용합니다. 이름·행 순서로 기존 행을 추측하지 않습니다.')}</p> : <>
        <div className="sheet-import-fields">
          {mode === 'new' ? <><label>{t('새 열 이름')}<input aria-label={t('{n}번째 열 이름', { n: column.position + 1 })} value={column.label} onChange={event => update(column.position, { label: event.target.value })} /></label><label>{t('열 형식')}<select aria-label={t('{n}번째 열 형식', { n: column.position + 1 })} value={column.kind} onChange={event => update(column.position, { kind: event.target.value as ImportColumnKind })}>{kinds.map(([kind, label]) => <option value={kind} key={kind}>{label}</option>)}</select></label></> : <label>{t('대상 고정 열 ID')}<select aria-label={t('{n}번째 열 대상', { n: column.position + 1 })} value={column.columnId} onChange={event => update(column.position, { columnId: event.target.value })}><option value="">{t('대상 열을 직접 선택하세요')}</option>{schema?.columns.filter(item => item.kind !== 'formula' && item.editable).map(item => <option value={item.id} key={item.id}>{item.label} · {item.id} · {item.kind}</option>)}</select></label>}
          {mode === 'new' ? <label className="sheet-import-check"><input type="checkbox" aria-label={t('{n}번째 열 값 없음 허용', { n: column.position + 1 })} checked={column.nullable} onChange={event => update(column.position, { nullable: event.target.checked })} />{t('값 없음 허용')}</label> : selected && <p>{t('타입 {kind} · {nullable}', { kind: selected.kind, nullable: selected.nullable ? t('값 없음 허용') : t('값 필요') })}</p>}
        </div>
        <label>{t('값 없음 해석')}<select aria-label={t('{n}번째 열 null 규칙', { n: column.position + 1 })} value={column.nullMode} onChange={event => update(column.position, { nullMode: event.target.value as ImportColumnDraft['nullMode'] })}><option value="none">{t('변환 안 함 · 빈 필드는 빈 문자열')}</option><option value="token">{t('정확히 지정한 문자열만 null')}</option><option value="empty">{t('빈 필드를 null로 변환 (명시 선택)')}</option></select></label>
        <label>{t('값 없음으로 해석할 정확한 문자열')}<input aria-label={t('{n}번째 열 null 문자열', { n: column.position + 1 })} maxLength={256} disabled={locked || column.nullMode === 'empty'} value={column.nullToken} onChange={event => update(column.position, { nullToken: event.target.value, nullMode: event.target.value ? 'token' : 'none' })} placeholder={t('기본: 없음 · 빈 필드는 빈 문자열')} /></label>
        {mode === 'new' && column.kind === 'decimal' && <label>{t('소수 자릿수')}<input aria-label={t('{n}번째 열 소수 자릿수', { n: column.position + 1 })} inputMode="numeric" value={column.scale} onChange={event => update(column.position, { scale: event.target.value })} /></label>}
        {mode === 'new' && column.kind === 'enum' && <label>{t('허용값 (줄마다 하나)')}<textarea aria-label={t('{n}번째 열 허용값', { n: column.position + 1 })} value={column.enumValues} onChange={event => update(column.position, { enumValues: event.target.value })} /></label>}
        {mode === 'new' && column.kind === 'ref' && <label>{t('참조 종류')}<select aria-label={t('{n}번째 열 참조 종류', { n: column.position + 1 })} value={column.refKind} onChange={event => update(column.position, { refKind: event.target.value as ImportColumnDraft['refKind'] })}><option value="doc">{t('문서')}</option><option value="sheet">{t('시트')}</option><option value="row">{t('행')}</option><option value="asset">{t('미디어')}</option></select></label>}
      </>}
    </section>;
  })}</fieldset>;
}

const statusLabels = { invalid: t('오류 있음 · 전체 미반영'), ready: t('검토 준비됨 · 아직 미반영'), no_changes: t('변경 없음 · 원본 미반영'), applied: t('검토한 가져오기 원본 저장됨'), discarded: t('검토 폐기됨 · 원본 미반영'), conflicted: t('원본 변경 · 새 검토 필요') };
const blocked = t('대상 시트와 부모 화면의 편집·한글 조합·선택 파일·저장 결과를 먼저 확인해 주세요. 가져올 파일과 기존 입력은 유지됩니다.');
const issueLabels: Record<string, string> = { invalid_utf8: t('UTF-8 인코딩 오류'), invalid_csv: t('CSV/TSV 인용·구분자 오류'), zip_invalid: t('올바르지 않은 ZIP'), zip_entries: t('ZIP 파일 구성이 다름'), zip_size: t('ZIP 처리 한도 초과'), zip_manifest: t('매핑 manifest가 올바르지 않음'), zip_hash: t('data와 manifest 해시 불일치'), source_scope: t('다른 프로젝트·원본 시트'), file_limit: t('파일 한도 초과'), row_limit: t('행 한도 초과'), column_limit: t('열 한도 초과'), cell_limit: t('셀 한도 초과'), empty_file: t('빈 파일'), row_width: t('행의 열 개수가 다름'), unmapped_column: t('매핑하지 않은 열'), duplicate_mapping: t('대상 열 중복 매핑'), target_missing: t('대상 시트 없음'), unknown_column: t('알 수 없는 열 ID'), unknown_row: t('알 수 없는 행 ID'), duplicate_row: t('중복 행 ID'), missing_column: t('필수 열 값 누락'), invalid_value: t('타입·값 없음 규칙 오류'), readonly_column: t('읽기 전용 열'), schema_mismatch: t('시트 정의 불일치'), row_status: t('보관 상태 변경 미지원'), unsupported_mode: t('지원하지 않는 가져오기 방식'), source_changed: t('원본 변경'), unique_value: t('고유값 중복'), reference_missing: t('참조 자료 없음'), invalid_original: t('대상 원본을 검증할 수 없음'), operation_size: t('변경 작업 크기 한도 초과') };
type Props = { scope: SheetImportScope; visible: boolean; request: (SheetImportOpen & { version: number }) | null; onClose: () => void };

export default function SheetImportPanel({ scope, visible, request: opening, onClose }: Props) {
  const owner = `${scope.projectId}`; const currentOwner = useRef(owner); currentOwner.current = owner;
  const [dataOwner, setDataOwner] = useState(owner); const owned = dataOwner === owner;
  const [initial] = useState(() => { try { return { hint: readSheetImportHint(scope), error: '' }; } catch (problem) { return { hint: null, error: sheetImportMessage(problem) }; } });
  const [file, setFile] = useState<File | null>(null); const fileRef = useRef(file); fileRef.current = file;
  const [kind, setKind] = useState<SheetImportKind>('csv'); const [source, setSource] = useState<SheetImportSourceView | null>(null);
  const sourceIdentity = useRef<{ id: string; sha256: string } | null>(initial.hint?.sourceId && initial.hint.sourceSha256 ? { id: initial.hint.sourceId, sha256: initial.hint.sourceSha256 } : null);
  const [mode, setMode] = useState<SheetImportMode>('new'); const [targetId, setTargetId] = useState(''); const [title, setTitle] = useState(''); const [hasHeader, setHasHeader] = useState(true);
  const [columns, setColumns] = useState<ImportColumnDraft[]>([]); const [rowPosition, setRowPosition] = useState<number | null>(null);
  const [targets, setTargets] = useState<SheetImportTargets | null>(null); const [catalogRevision, setCatalogRevision] = useState(0);
  const [view, setView] = useState<SheetImportView | null>(null);
  const pending = useRef<SheetImportPending | null>(initial.hint?.pending ?? null); const lastId = useRef<string | null>(initial.hint?.lastId ?? null);
  const [hasPending, setHasPending] = useState(!!pending.current); const [hasHint, setHasHint] = useState(!!initial.hint); const [checked, setChecked] = useState(false);
  const [busy, setBusy] = useState(false); const busyRef = useRef(false); const [error, setError] = useState(initial.error); const [notice, setNotice] = useState('');
  const [revoked, setRevoked] = useState(false); const revokedRef = useRef(revoked); revokedRef.current = revoked;
  const [mappingDirty, setMappingDirty] = useState(false); const navigationDirty = useRef(false); navigationDirty.current = hasPending || busy || mappingDirty || !!file && !sourceIdentity.current;
  const mounted = useRef(false); const epoch = useRef(0); const active = useRef<AbortController | null>(null); const composing = useRef(false);
  const configuredSource = useRef<string | null>(null); const previousRequest = useRef<number | undefined>();
  const panel = useRef<HTMLElement>(null); const input = useRef<HTMLInputElement>(null); const opener = useRef<HTMLElement | null>(null);
  const urls = useRef(new Map<string, ReturnType<typeof setTimeout>>());
  const current = (controller: AbortController, version: number) => mounted.current && currentOwner.current === owner && active.current === controller && epoch.current === version && !controller.signal.aborted;
  useEffect(() => installImportPeerGuard(scope, 'sheet-import', () => busyRef.current || !!pending.current, () => setNotice(t('시트 가져오기 요청이 진행 중이거나 결과가 미확인입니다. 원래 요청의 저장된 결과를 먼저 확인해 주세요. 문서 가져오기와 모든 파일·매핑은 유지됩니다.'))), [owner]);
  function release() { for (const [url, timer] of urls.current) { clearTimeout(timer); URL.revokeObjectURL(url); } urls.current.clear(); }
  function cancelActive() { ++epoch.current; active.current?.abort(); active.current = null; busyRef.current = false; setBusy(false); release(); }
  function close() { cancelActive(); if (panel.current?.contains(document.activeElement) && opener.current?.isConnected) opener.current.focus({ preventScroll: true }); onClose(); }
  function persist(value = pending.current, id = lastId.current) {
    pending.current = value; lastId.current = id; setHasPending(!!value); setHasHint(!!value || !!id || !!sourceIdentity.current);
    if (!saveSheetImportHint(scope, { sourceId: sourceIdentity.current?.id ?? null, sourceSha256: sourceIdentity.current?.sha256 ?? null, lastId: id, pending: value })) setNotice(t('브라우저의 복구 정보를 보관하지 못했습니다. 원래 요청을 확인한 뒤 이동해 주세요. 파일과 요청은 현재 화면에 유지됩니다.'));
  }
  function deny() { cancelActive(); setRevoked(true); revokedRef.current = true; setSource(null); setView(null); setTargets(null); setError(sheetImportMessage(new ApiError('', 403))); setNotice(t('현재 권한에서 원문을 숨겼습니다. 선택 파일과 원래 요청 ID·키는 보존했습니다. 권한을 확인한 뒤 저장된 결과를 먼저 읽어 주세요.')); }
  function failure(problem: unknown) { if (problem instanceof ApiError && [401, 403, 404].includes(problem.status)) { deny(); notifyHistoryReadDenied(scope, problem); } else setError(sheetImportMessage(problem)); }
  function begin() { if (!mounted.current || currentOwner.current !== owner || busyRef.current || composing.current) return null; const controller = new AbortController(); active.current = controller; const version = ++epoch.current; busyRef.current = true; setBusy(true); setError(''); setNotice(''); return { controller, version }; }
  function finish(operation: { controller: AbortController; version: number }) { if (current(operation.controller, operation.version)) { active.current = null; busyRef.current = false; setBusy(false); } }
  function acceptSource(value: SheetImportSourceView) {
    sourceIdentity.current = { id: value.id, sha256: value.sha256 }; setSource(value); setKind(value.kind); setRevoked(false); revokedRef.current = false;
    if (configuredSource.current !== value.id) {
      configuredSource.current = value.id;
      const frozen = pending.current?.action === 'prepare' ? pending.current.ticket.body : null;
      setColumns(Array.from({ length: Math.min(value.preview?.column_count ?? 0, 256) }, (_, position) => {
        const mapped = frozen?.columns?.find(column => column.position === position); const draft = newImportColumn(position, mapped?.label ?? value.preview?.headers[position] ?? t('열 {n}', { n: position + 1 }));
        return mapped ? { ...draft, columnId: mapped.column_id ?? '', kind: mapped.kind ?? 'text', nullable: mapped.nullable ?? false, nullMode: mapped.null_token === null ? 'none' : mapped.null_token === '' ? 'empty' : 'token', nullToken: mapped.null_token ?? '', scale: String(mapped.constraints?.scale ?? 2), enumValues: mapped.constraints?.enum_values?.join('\n') ?? '', refKind: mapped.constraints?.ref_kind ?? 'doc' } : draft;
      }));
      setHasHeader(frozen?.has_header ?? true); setRowPosition(frozen?.row_id_position ?? null); setMappingDirty(true);
      if (frozen) { setMode(frozen.mode); setTargetId(frozen.target_sheet_id ?? ''); setTitle(frozen.title ?? ''); }
      if (value.kind === 'parkd_zip') { setMode('own_zip'); setTargetId(value.preview?.manifest_sheet_id ?? ''); }
    }
  }
  function saved(value: SheetImportView) { if (value.status === 'applied' && value.receipt?.saved && value.sheet_id) notifyRowProposalSaved(scope, value.sheet_id, value.receipt.operation_id); }
  async function execute(ticket: SheetImportPending) {
    if (ticket.action === 'apply' && !checkSheetImportWrite(scope, ticket.targetSheetId)) { setNotice(blocked); return; }
    const wasChecked = checked; const operation = begin(); if (!operation) return; persist(ticket); setChecked(false);
    try {
      if (ticket.action === 'upload') {
        if (!fileRef.current) { setNotice(t('원래 업로드 파일을 다시 선택한 뒤 같은 요청으로 확인해 주세요. 요청 ID·키·원본 해시는 유지됩니다.')); return; }
        const result = await uploadSheetImportSource(scope, fileRef.current, ticket, operation.controller.signal); if (!current(operation.controller, operation.version)) return;
        acceptSource(result); persist(null, null); setNotice(t('원본 파일 bytes와 SHA를 서버에 보존했습니다. 아래 샘플은 전체 타입 검증과 구분합니다.'));
      } else {
        const result = await runSheetImportTicket(scope, ticket, operation.controller.signal); if (!current(operation.controller, operation.version)) return;
        if (ticket.action === 'apply' && !checkSheetImportWrite(scope, ticket.targetSheetId)) { setNotice(t('응답을 받았지만 현재 편집 상태가 바뀌었습니다. 입력과 원래 티켓을 유지했습니다. 저장된 결과를 먼저 확인해 주세요.')); return; }
        setView(result); setRevoked(false); revokedRef.current = false; setMappingDirty(false);
        persist(null, result.id); setChecked(true); saved(result);
        if (ticket.action === 'apply' && result.status === 'applied') setNotice(t('가져온 내용이 저장됐습니다. 커밋 전 변경이며 커밋은 변경 사항 화면에서 합니다.'));
      }
    } catch (problem) {
      if (!current(operation.controller, operation.version)) return;
      failure(problem);
      if (problem instanceof SheetImportFileMismatch) { setChecked(wasChecked); setNotice(t('선택한 파일이 원래 업로드 파일과 다릅니다. 서버에 전송하지 않았으며 원래 요청을 유지했습니다. 원래 파일을 다시 선택해 같은 요청으로 확인해 주세요.')); }
      else if ((ticket.action === 'upload' || ticket.action === 'prepare') && problem instanceof ApiError && [413, 422].includes(problem.status)) { persist(null); setNotice(ticket.action === 'upload' ? t('서버의 원본 보존을 확인하지 못했습니다. 선택한 파일은 유지했습니다. 형식과 보관 한도를 확인해 주세요.') : t('준비를 완료하지 못했습니다. 파일과 매핑은 유지했습니다. 오류를 확인한 뒤 다시 검토해 주세요.')); }
      else if (uncertainSheetImport(problem)) setNotice(t('요청 결과가 미확인입니다. 원래 key·본문을 유지했습니다. 저장된 결과 조회 후 같은 요청을 명시적으로 다시 확인해 주세요.'));
    } finally { finish(operation); }
  }
  async function upload() {
    if (!fileRef.current || pending.current) return;
    const operation = begin(); if (!operation) return; let ticket;
    try { ticket = await newSheetImportUpload(fileRef.current, kind, operation.controller.signal); if (!current(operation.controller, operation.version)) return; }
    catch (problem) { if (current(operation.controller, operation.version)) failure(problem); }
    finally { finish(operation); }
    if (ticket && mounted.current && currentOwner.current === owner) await execute(ticket);
  }
  async function confirm() {
    const operation = begin(); if (!operation) return; const ticket = pending.current;
    try {
      if (ticket?.action === 'upload') {
        const result = await readSheetImportSourceByRequest(scope, ticket.requestId, operation.controller.signal); if (!current(operation.controller, operation.version)) return;
        if (result.sha256 !== ticket.sha256 || result.kind !== ticket.kind || result.size_bytes !== ticket.size) throw new ApiError('', 200);
        acceptSource(result); persist(null, null); setChecked(true); setNotice(t('보존된 원본 파일을 조회했습니다. 조회로 새 업로드나 적용을 실행하지 않습니다.')); return;
      }
      const identity = sourceIdentity.current;
      if (identity) { const result = await readSheetImportSource(scope, identity.id, operation.controller.signal); if (!current(operation.controller, operation.version)) return; if (result.sha256 !== identity.sha256) throw new ApiError('', 200); acceptSource(result); }
      const selection = ticket?.action === 'prepare' ? { requestId: ticket.ticket.body.request_id } : ticket ? { id: ticket.id } : lastId.current ? { id: lastId.current } : null;
      if (!selection) { setChecked(true); return; }
      const result = await readSheetImport(scope, selection, operation.controller.signal); if (!current(operation.controller, operation.version)) return;
      if (identity && (result.source_id !== identity.id || result.source_sha256 !== identity.sha256) || ticket && ticket.action !== 'prepare' && (result.id !== ticket.id || result.preview_digest !== ticket.ticket.body.expected_preview_digest)) throw new ApiError('', 200);
      setView(result); setRevoked(false); revokedRef.current = false; setChecked(true); setMappingDirty(false);
      persist(ticket && !sheetImportTicketOutcome(ticket, result) ? ticket : null, result.id); saved(result);
      setNotice(result.checkpoint_status === 'recorded' && !result.receipt ? t('이전 방식으로 적용 전 원문이 Git에 보존된 요청입니다. 원래의 같은 적용 요청만 명시적으로 계속할 수 있습니다.') : result.receipt?.saved && !result.receipt.committed ? t('가져온 내용이 저장됐습니다. 커밋 전 변경이며 커밋은 변경 사항 화면에서 합니다. 조회는 커밋하지 않습니다.') : t('서버에 보존된 실제 상태를 읽었습니다. 조회로 새 적용이나 Git 기록을 실행하지 않습니다.'));
    } catch (problem) {
      if (!current(operation.controller, operation.version)) return; failure(problem);
      if (problem instanceof ApiError && problem.status === 404 && (ticket?.action === 'upload' || ticket?.action === 'prepare')) setChecked(true);
    } finally { finish(operation); }
  }
  function prepare() {
    if (!source || pending.current || revokedRef.current || composing.current) return;
    try {
      if (mode !== 'new' && !targetId || mode === 'new' && !title.trim() || mode === 'patch' && rowPosition === null) throw new ApiError('', 422);
      const ticket = sheetImportPrepareTicket({ source_id: source.id, expected_source_sha256: source.sha256, mode, target_sheet_id: mode === 'new' ? null : targetId, has_header: hasHeader, columns: sheetImportColumns(columns, mode, rowPosition), row_id_position: mode === 'patch' ? rowPosition : null, title: mode === 'new' ? title : '', module: 'imported' });
      void execute(ticket);
    } catch (problem) { failure(problem); }
  }
  function chooseFile(next: File | null) {
    if (!next) return;
    if (pending.current?.action === 'upload') { setFile(next); return; }
    if (pending.current || busyRef.current) return;
    setFile(next); setSource(null); setView(null); sourceIdentity.current = null; configuredSource.current = null; setColumns([]); setMappingDirty(true); setChecked(false); setError(''); setNotice(t('선택한 파일은 현재 브라우저에만 있습니다. 원본 파일 보존을 눌러 서버 보존 결과를 확인해 주세요.')); persist(null, null);
  }
  async function original() {
    if (!source || revokedRef.current) return; const operation = begin(); if (!operation) return;
    try { const result = await readSheetImportOriginal(scope, source, operation.controller.signal); if (!current(operation.controller, operation.version) || revokedRef.current) return; const url = URL.createObjectURL(result.blob); const link = document.createElement('a'); link.href = url; link.download = result.filename; try { document.body.append(link); link.click(); } finally { link.remove(); const timer = setTimeout(() => { URL.revokeObjectURL(url); urls.current.delete(url); }, 1000); urls.current.set(url, timer); } setNotice(t('보존한 원본 bytes의 해시를 확인하고 다운로드를 요청했습니다. 운영 JSONL을 덮어쓰지 않습니다.')); }
    catch (problem) { if (current(operation.controller, operation.version)) failure(problem); } finally { finish(operation); }
  }
  useEffect(() => {
    mounted.current = true;
    if (dataOwner !== owner) { setDataOwner(owner); setFile(null); if (input.current) input.current.value = ''; setSource(null); setView(null); setTargets(null); sourceIdentity.current = null; pending.current = null; lastId.current = null; configuredSource.current = null; setHasPending(false); setHasHint(false); setColumns([]); setTitle(''); setMode('new'); setTargetId(''); setMappingDirty(false); setRevoked(false); setError(''); }
    const denied = (event: Event) => { if (currentOwner.current === owner && historyReadDenialMatches(event, scope)) deny(); };
    window.addEventListener(historyReadDeniedEvent, denied);
    return () => { mounted.current = false; ++epoch.current; active.current?.abort(); active.current = null; release(); window.removeEventListener(historyReadDeniedEvent, denied); };
  }, [owner]);
  useEffect(() => { if (!visible) { cancelActive(); composing.current = false; return; } opener.current = document.activeElement instanceof HTMLElement ? document.activeElement : null; }, [visible]);
  useEffect(() => {
    if (!visible || !opening || previousRequest.current === opening.version) return; previousRequest.current = opening.version;
    if (fileRef.current || sourceIdentity.current || pending.current || lastId.current) return;
    setMode(opening.sheetId ? 'append' : 'new'); setTargetId(opening.sheetId ?? '');
  }, [visible, opening?.version]);
  useEffect(() => {
    if (!visible || revoked) return;
    const controller = new AbortController(); const identity = owner;
    void readSheetImportTargets(scope, controller.signal).then(value => { if (!controller.signal.aborted && currentOwner.current === identity) setTargets(value); }).catch(problem => { if (!controller.signal.aborted && currentOwner.current === identity) failure(problem); });
    return () => controller.abort();
  }, [owner, visible, revoked, catalogRevision]);
  useEffect(() => {
    const stop = (event: Event) => {
      if (!navigationDirty.current) return;
      const value: unknown = (event as CustomEvent).detail; const href = value && typeof value === 'object' && 'href' in value && typeof value.href === 'string' ? value.href : null;
      if (!pending.current && !busyRef.current && href) { const next = new URL(href, window.location.origin); if (sameProjectScope(projectSearchScope(next.pathname, next.search), scope)) return; }
      event.preventDefault(); setNotice(t('가져오기 파일·매핑·미확인 요청을 보존했습니다. 현재 프로젝트에서 검토하거나 저장된 결과를 먼저 확인해 주세요.'));
    };
    const unload = (event: BeforeUnloadEvent) => { if (navigationDirty.current) { event.preventDefault(); event.returnValue = ''; } };
    window.addEventListener('gdp:before-navigate', stop); window.addEventListener('beforeunload', unload);
    return () => { window.removeEventListener('gdp:before-navigate', stop); window.removeEventListener('beforeunload', unload); };
  }, [owner]);
  const raw = owned && !revoked; const currentSource = raw ? source : null; const review = raw ? view : null;
  const reviewHeld = !!review && review.status === 'ready'; const locked = busy || hasPending || reviewHeld;
  const target = targets?.targets.find(item => item.sheet_id === targetId) ?? null;
  return createPortal(<aside ref={panel} hidden={!visible} className="sheet-import-panel click-outside-ignore" role="region" aria-label={t('시트 가져오기')} aria-busy={busy} data-sheet-import={scope.projectId} data-sheet-import-status={review?.status} onCompositionStart={() => { composing.current = true; }} onCompositionEnd={() => { composing.current = false; }} onKeyDown={event => { if (event.key === 'Escape' && !composing.current && !event.nativeEvent.isComposing && event.nativeEvent.keyCode !== 229) { event.stopPropagation(); close(); } }}>
    <header className="sheet-import-heading"><div><p>{opening?.projectName ?? t('현재 프로젝트')}</p><h2>{t('시트 가져오기')}</h2></div><button type="button" className="sheet-import-close" aria-label={t('시트 가져오기 닫기')} onMouseDown={event => event.preventDefault()} onClick={close}>×</button></header>
    <p>{t('원본 파일을 먼저 보존하고 열 위치·타입·값 없음 규칙을 확인합니다. 전체 오류 검토 뒤 직접 적용하며 현재 셀·문서·선택 파일·저장 요청을 대체하지 않습니다.')}</p>
    <section className="sheet-import-card" aria-label={t('가져올 원본 파일')}><h3>{t('1. 원본 파일 보존')}</h3><div className="sheet-import-fields"><label>{t('파일 형식')}<select aria-label={t('가져올 파일 형식')} value={kind} disabled={locked || !!currentSource} onChange={event => setKind(event.target.value as SheetImportKind)}><option value="csv">{t('일반 CSV · 쉼표')}</option><option value="tsv">{t('일반 TSV · 탭')}</option><option value="parkd_zip">{t('GameDocPro 내보내기 ZIP')}</option></select></label><label>{pending.current?.action === 'upload' ? t('원래 업로드 파일 다시 선택') : t('CSV/TSV/ZIP 파일')}<input ref={input} type="file" aria-label={t('가져올 CSV/TSV/ZIP 파일')} accept=".csv,.tsv,.zip,text/csv,text/tab-separated-values,application/zip" disabled={busy || reviewHeld || hasPending && pending.current?.action !== 'upload'} onChange={event => chooseFile(event.target.files?.[0] ?? null)} /></label></div>
      {file && <p>{t('선택 파일: {name} · {size} bytes', { name: file.name, size: file.size.toLocaleString() })}{!currentSource && t(' · 서버 보존 미확인')}</p>}
      <div className="sheet-import-actions"><button type="button" disabled={busy || hasPending || !file || !!currentSource} onMouseDown={event => event.preventDefault()} onClick={() => { void upload(); }}>{t('원본 파일 보존')}</button><button type="button" disabled={busy || !hasHint} onMouseDown={event => event.preventDefault()} onClick={() => { void confirm(); }}>{t('저장된 가져오기 결과 확인')}</button>{currentSource && <button type="button" disabled={busy} onMouseDown={event => event.preventDefault()} onClick={() => { void original(); }}>{t('보존한 원본 파일 다운로드')}</button>}</div>
      {currentSource && <><p>{t('원본 보존됨 · {id} · SHA-256', { id: currentSource.id })} <code>{currentSource.sha256}</code></p>{currentSource.preview && <details><summary>{t('파일 샘플 · 첫 레코드를 헤더로 가정')}</summary><p>{t('헤더 제외 확인한 {rows}행 · {columns}열 · {note}. 전체 타입·ID 검증 결과는 아래 검토에서 확인합니다.', { rows: currentSource.preview.row_count.toLocaleString(), columns: currentSource.preview.column_count, note: currentSource.preview.samples_truncated ? t('일부 예시만 표시') : t('제공된 예시 표시') })}</p><div className="sheet-import-table-wrap"><table aria-label={t('가져오기 원본 샘플')}><thead><tr>{currentSource.preview.headers.map((header, position) => <th key={position}>{position + 1}. {header || t('(빈 헤더)')}</th>)}</tr></thead><tbody>{currentSource.preview.rows.map((row, rowIndex) => <tr key={rowIndex}>{row.map((value, position) => <td key={position}>{value === '' ? t('빈 문자열 ("")') : value}</td>)}</tr>)}</tbody></table></div><p>{t('파일 해석 오류 {count}건 · 샘플과 최종 검토를 구분합니다.', { count: currentSource.preview.error_count.toLocaleString() })}</p>{currentSource.preview.errors.map((issue, index) => <p key={index}>{issueLabels[issue.code] ?? t('파일 오류')}{issue.row_number !== null ? t(' · {n}행', { n: issue.row_number }) : ''}{issue.column_position !== null ? t(' · {n}번째 열', { n: issue.column_position + 1 }) : ''}</p>)}</details>}</>}
      <p className="sheet-import-muted">{t('최대 파일 {size}MiB. 서버 보관 한도 64개·합계 256MiB이며 자동 만료·삭제하지 않습니다. 오류나 폐기 후에도 보존된 원본을 다시 받을 수 있습니다.', { size: sheetImportMaxFileBytes / 1048576 })}</p>
    </section>
    {currentSource && <section className="sheet-import-card" aria-label={t('가져오기 대상과 매핑')}><h3>{t('2. 대상과 열 위치 매핑')}</h3>{currentSource.kind === 'parkd_zip' ? <><p>{(([before, after]) => <>{before}<strong>{currentSource.preview?.manifest_sheet_id ?? t('확인 필요')}</strong>{after}</>)(t('자체 ZIP은 같은 프로젝트의 원본 시트 {sheet}에 기존 ID를 유지해 재반영합니다.', { sheet: '\u0000' }).split('\u0000'))}</p><p>{t('manifest 전체 매핑·타입·null 규칙·formula 원문은 서버에서 검증합니다. 새 시트 복사·다른 프로젝트·수정 data와 옛 manifest 결합은 지원하지 않습니다.')}</p></> : <><p className="sheet-import-muted" hidden={!reviewHeld}>{t('검토한 매핑은 서버에 고정했습니다. 아래 전체 검토의 고정 열 ID와 셀 전후를 확인하세요. 매핑을 바꾸려면 이 검토를 먼저 폐기해 주세요.')}</p><fieldset hidden={reviewHeld} disabled={locked}><div className="sheet-import-fields"><label>{t('가져오기 대상')}<select aria-label={t('가져오기 대상')} value={mode} onChange={event => { setMode(event.target.value as SheetImportMode); setMappingDirty(true); setView(null); }}><option value="new">{t('새 시트 만들기 · 새 ID')}</option><option value="append">{t('기존 시트에 새 행 추가 · 새 행 ID')}</option><option value="patch">{t('명시 행 ID로 기존 행 수정')}</option></select></label>{mode === 'new' ? <label>{t('가져올 새 시트 제목')}<input aria-label={t('가져올 새 시트 제목')} maxLength={200} value={title} onChange={event => { setTitle(event.target.value); setMappingDirty(true); }} /></label> : <label>{t('가져올 기존 시트')}<select aria-label={t('가져올 기존 시트')} value={targetId} onChange={event => { setTargetId(event.target.value); setColumns(items => items.map(item => ({ ...item, columnId: '' }))); setMappingDirty(true); setView(null); }}><option value="">{t('고정 시트 ID를 직접 선택하세요')}</option>{targetId && !targets?.targets.some(item => item.sheet_id === targetId) && <option value={targetId}>{targetId} · {t('대상 목록에서 확인 필요')}</option>}{targets?.targets.map(item => <option value={item.sheet_id} key={item.sheet_id}>{item.title} · {item.sheet_id}</option>)}</select></label>}</div>
      <label className="sheet-import-check"><input type="checkbox" aria-label={t('첫 레코드를 헤더로 사용')} checked={hasHeader} onChange={event => { setHasHeader(event.target.checked); setMappingDirty(true); }} />{t('첫 레코드를 헤더로 사용 (해제하면 첫 레코드도 데이터)')}</label>
      {mode === 'patch' && <label>{t('고정 행 ID가 있는 열')}<select aria-label={t('고정 행 ID 열 위치')} value={rowPosition ?? ''} onChange={event => { setRowPosition(event.target.value === '' ? null : Number(event.target.value)); setMappingDirty(true); }}><option value="">{t('행 ID 열 위치를 직접 선택하세요')}</option>{columns.map(column => <option key={column.position} value={column.position}>{t('{n}번째 열 · {label}', { n: column.position + 1, label: column.label })}</option>)}</select></label>}
      <p className="sheet-import-muted">{t('중복 열명은 위치로 구분합니다. 모든 파일 열을 명시적으로 매핑해야 하며 이름·행 순서로 병합하지 않습니다. 일반 파일의 apostrophe·\\N·공백·선행 0은 자동 변환하지 않습니다. 숫자 타입·decimal 자릿수·null 문자열은 직접 지정합니다.')}</p>
      <ImportMappingFields columns={columns} schema={target} mode={mode === 'own_zip' ? 'patch' : mode} rowPosition={rowPosition} locked={locked} onChange={value => { setColumns(value); setMappingDirty(true); setView(null); }} />
      </fieldset></>}{targets?.truncated && <p className="sheet-import-muted">{t('대상 목록 또는 열 이름은 일부만 표시했습니다. 표시된 고정 ID와 서버 전체 검토를 확인해 주세요.')}</p>}<div className="sheet-import-actions"><button type="button" disabled={locked} onMouseDown={event => event.preventDefault()} onClick={prepare}>{t('가져오기 전체 검토')}</button><button type="button" disabled={busy} onMouseDown={event => event.preventDefault()} onClick={() => setCatalogRevision(value => value + 1)}>{t('대상 시트 목록 다시 확인')}</button></div></section>}
    {review && <section className="sheet-import-card" aria-label={t('가져오기 검토 결과')} data-sheet-import-id={review.id}><h3>{t('3. 전체 검토와 명시 적용')}</h3><p role="status">{statusLabels[review.status]}</p><p>{t('대상 {target} · {id}', { target: review.target_title || review.sheet_id || t('새 시트'), id: review.sheet_id ?? t('새 고정 ID 준비 중') })}</p><p>{t('현재 검증한 {sourceRows}행·{sourceColumns}열 · 추가 {inserted}행 · 수정 {changedRows}행/{changedCells}셀 · 변경 없음 {unchanged}행 · 오류 {errors}건', { sourceRows: review.preview.counts.source_rows.toLocaleString(), sourceColumns: review.preview.counts.source_columns, inserted: review.preview.counts.inserted_rows.toLocaleString(), changedRows: review.preview.counts.changed_rows.toLocaleString(), changedCells: review.preview.counts.changed_cells.toLocaleString(), unchanged: review.preview.counts.unchanged_rows.toLocaleString(), errors: review.preview.counts.error_count.toLocaleString() })}</p><p>{t('열 ID 매핑: {ids}', { ids: review.preview.mapped_column_ids.join(', ') || t('없음') })}</p>
      {!!review.preview.errors.length && <><p>{t('오류 {count}건 표시{note}. 오류가 있으면 전체 미반영합니다.', { count: review.preview.errors.length, note: review.preview.errors_truncated ? t(' · 전체 오류 중 일부') : '' })}</p><ul aria-label={t('가져오기 오류 목록')}>{review.preview.errors.map((issue, index) => <li key={index}>{issueLabels[issue.code] ?? t('가져오기 오류')}{issue.row_number !== null ? t(' · {n}행', { n: issue.row_number }) : ''}{issue.column_position !== null ? t(' · {n}번째 열', { n: issue.column_position + 1 }) : ''}</li>)}</ul></>}
      {!!review.preview.cells.length && <><p>{t('셀 전후 예시 {count}개{note}. 개별 값의 잘림 여부를 표시합니다.', { count: review.preview.cells.length, note: review.preview.cells_truncated ? t(' · 전체 변경 중 일부') : '' })}</p><div className="sheet-import-table-wrap"><table aria-label={t('가져오기 셀 전후 예시')}><thead><tr><th>{t('파일 행 / 고정 ID')}</th><th>{t('열 ID')}</th><th>{t('현재 저장값')}</th><th>{t('가져올 값')}</th></tr></thead><tbody>{review.preview.cells.map((cell, index) => <tr key={index}><td>{cell.row_number} · {cell.row_id ?? t('새 행')}</td><td>{cell.column_id}</td><td>{cell.before_present ? importScalarText(cell.before) : t('기존 값 없음 · 새 셀')}</td><td>{importScalarText(cell.after)}{cell.truncated && t(' (일부 값만 표시)')}</td></tr>)}</tbody></table></div></>}
      {review.checkpoint_status === 'recorded' ? <p role="status">{t('이전 방식의 적용 전 원문 Git 보존 기록 · {oid}', { oid: review.checkpoint?.commit_oid ?? '' })}</p> : review.checkpoint_status === 'pending' ? <p role="status">{t('이전 방식의 적용 전 원문 Git 보존 결과 확인 필요 · 가져오기 저장과 구분합니다.')}</p> : review.status === 'ready' && <p role="status">{t('적용하면 일반 편집처럼 저장되고 커밋 전 변경으로 남습니다. 적용 전 원문은 변경 사항 화면의 diff로 확인하고, 커밋은 변경 사항 화면에서 합니다.')}</p>}
      {review.receipt && <p role="status">{t('원본 저장됨 · {state} · 원격 미동기화', { state: review.receipt.committed ? t('커밋됨 · {oid}', { oid: String(review.receipt.commit_oid) }) : t('커밋 전 변경 · 커밋은 변경 사항 화면에서 합니다') })}</p>}{review.error && <p role="alert" className="sheet-import-error">{t('가져오기를 완료하지 못했습니다. 저장된 결과와 원래의 같은 요청을 확인해 주세요.')}</p>}
      <div className="sheet-import-actions">{review.status === 'ready' && <button type="button" className="sheet-import-primary" disabled={busy || hasPending || review.preview.counts.error_count > 0} onMouseDown={event => event.preventDefault()} onClick={() => { void execute(sheetImportDecisionTicket(review, 'apply')); }}>{t('검토한 가져오기 적용')}</button>}{['ready', 'invalid', 'no_changes', 'conflicted'].includes(review.status) && <button type="button" disabled={busy || hasPending} onMouseDown={event => event.preventDefault()} onClick={() => { void execute(sheetImportDecisionTicket(review, 'discard')); }}>{t('가져오기 검토 폐기')}</button>}</div>
    </section>}
    {busy && <p role="status" className="sheet-import-notice">{t('현재 요청 결과를 확인하는 중…')}</p>}{owned && error && <p role="alert" className="sheet-import-error">{error}</p>}{owned && notice && <p role="status" className="sheet-import-notice">{notice}</p>}
    {hasPending && <section className="sheet-import-card" aria-label={t('미확인 가져오기 요청')}><h3>{t('원래 요청 보존됨')}</h3><p>{t('새 요청으로 바꾸지 않습니다. 저장된 결과 조회 후 원래의 같은 key·본문으로만 명시적으로 다시 확인합니다.')}</p><button type="button" disabled={busy || !checked} onMouseDown={event => event.preventDefault()} onClick={() => { if (pending.current) void execute(pending.current); }}>{t('원래의 같은 가져오기 요청 다시 확인')}</button></section>}
    <footer className="sheet-import-muted">{t('현재 화면 필터·정렬·페이지나 미저장 입력으로 범위를 추측하지 않습니다. 누락 행·열 삭제, schema·보관 상태 자동 변경, ID 없는 기존 행 자동 병합을 실행하지 않습니다. 원본 파일은 읽기 전용 출처이며 운영 JSONL과 별도의 편집 원본이 아닙니다. MD 가져오기·첨부/프로젝트 전체 백업·원격 동기화는 포함하지 않습니다.')}</footer>
  </aside>, document.body);
}
