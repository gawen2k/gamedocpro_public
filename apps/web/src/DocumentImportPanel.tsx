import { useEffect, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import { ApiError } from './apiError';
import { sameProjectScope } from './projectScope';
import { projectSearchScope } from './search';
import { notifyDocumentCreated } from './documentCreateGuard';
import { notifyProposalSaved } from './proposalGuard';
import { installImportPeerGuard } from './sheetImport';
import { historyReadDeniedEvent, historyReadDenialMatches, notifyHistoryReadDenied } from './historyReadAccess';
import { checkDocumentImportWrite, DocumentImportFileMismatch, documentImportDecisionTicket, documentImportMaxFileBytes, documentImportMessage, documentImportPrepareTicket, documentImportTicketOutcome, newDocumentImportUpload, readDocumentImport, readDocumentImportHint, readDocumentImportOriginal, readDocumentImportSource, readDocumentImportTargets, runDocumentImportTicket, saveDocumentImportHint, uncertainDocumentImport, uploadDocumentImportSource, type DocumentImportMode, type DocumentImportOpen, type DocumentImportPending, type DocumentImportScope, type DocumentImportSourceView, type DocumentImportStatus, type DocumentImportTargets, type DocumentImportView } from './documentImport';
import './document-import.css';
import { t } from './i18n';
const statusLabels = { invalid: t('오류 있음 · 전체 미반영'), ready: t('검토 준비됨 · 아직 미반영'), no_changes: t('변경 없음 · 원본 미반영'), applied: t('검토한 가져오기 원본 저장됨'), discarded: t('검토 폐기됨 · 원본 미반영'), conflicted: t('원본 변경 · 새 검토 필요') };
const blocked = t('대상 문서와 부모 화면의 편집·한글 조합·선택 파일·저장 결과를 먼저 확인해 주세요. 가져올 파일과 기존 입력은 유지됩니다.');
const issueLabels: Record<string, string> = { invalid_utf8: t('UTF-8 인코딩 오류'), file_limit: t('원문 8MiB 한도 초과'), invalid_metadata: t('metadata 형식 오류'), embedded_id: t('새 문서 원본에 기존 ID가 있음'), unsupported_mode: t('지원하지 않는 가져오기 방식'), target_missing: t('대상 문서 없음'), identity_conflict: t('고정 문서 ID 충돌'), module_mismatch: t('기존 module이 다름'), block_set: t('기존 블록 집합 변경'), duplicate_block: t('중복 블록 ID'), unissued_block: t('발급되지 않은 새 블록 ID'), reference_missing: t('참조 자료 없음'), invalid_original: t('현재 저장 원문을 검증할 수 없음'), operation_size: t('변경 작업 한도 초과'), source_changed: t('원본 변경') };
type Props = { scope: DocumentImportScope; visible: boolean; request: (DocumentImportOpen & { version: number }) | null; onClose: () => void };

export default function DocumentImportPanel({ scope, visible, request: opening, onClose }: Props) {
  const owner = `${scope.projectId}`; const currentOwner = useRef(owner); currentOwner.current = owner;
  const [dataOwner, setDataOwner] = useState(owner); const owned = dataOwner === owner;
  const [initial] = useState(() => { try { return { hint: readDocumentImportHint(scope), error: '' }; } catch (problem) { return { hint: null, error: documentImportMessage(problem) }; } });
  const [file, setFile] = useState<File | null>(null); const fileRef = useRef(file); fileRef.current = file;
  const [source, setSource] = useState<DocumentImportSourceView | null>(null);
  const sourceIdentity = useRef<{ id: string; sha256: string } | null>(initial.hint?.sourceId && initial.hint.sourceSha256 ? { id: initial.hint.sourceId, sha256: initial.hint.sourceSha256 } : null);
  const [mode, setMode] = useState<DocumentImportMode>('new'); const [targetId, setTargetId] = useState(''); const [title, setTitle] = useState(''); const [module, setModule] = useState('imported'); const [status, setStatus] = useState<DocumentImportStatus>('draft');
  const [targets, setTargets] = useState<DocumentImportTargets | null>(null); const [catalogRevision, setCatalogRevision] = useState(0);
  const [view, setView] = useState<DocumentImportView | null>(null);
  const pending = useRef<DocumentImportPending | null>(initial.hint?.pending ?? null); const lastId = useRef<string | null>(initial.hint?.lastId ?? null);
  const [hasPending, setHasPending] = useState(!!pending.current); const [hasHint, setHasHint] = useState(!!initial.hint); const [checked, setChecked] = useState(false);
  const [busy, setBusy] = useState(false); const busyRef = useRef(false); const [error, setError] = useState(initial.error); const [notice, setNotice] = useState('');
  const [revoked, setRevoked] = useState(false); const revokedRef = useRef(revoked); revokedRef.current = revoked;
  const [mappingDirty, setMappingDirty] = useState(false); const navigationDirty = useRef(false); navigationDirty.current = hasPending || busy || mappingDirty || !!file && !sourceIdentity.current;
  const mounted = useRef(false); const epoch = useRef(0); const active = useRef<AbortController | null>(null); const composing = useRef(false);
  const configuredSource = useRef<string | null>(null); const previousRequest = useRef<number | undefined>();
  const panel = useRef<HTMLElement>(null); const input = useRef<HTMLInputElement>(null); const opener = useRef<HTMLElement | null>(null);
  const urls = useRef(new Map<string, ReturnType<typeof setTimeout>>());
  const current = (controller: AbortController, version: number) => mounted.current && currentOwner.current === owner && active.current === controller && epoch.current === version && !controller.signal.aborted;
  useEffect(() => installImportPeerGuard(scope, 'document-import', () => busyRef.current || !!pending.current, () => setNotice(t('문서 가져오기 요청이 진행 중이거나 결과가 미확인입니다. 원래 요청의 저장된 결과를 먼저 확인해 주세요. 시트 가져오기의 파일·설정도 유지됩니다.'))), [owner]);
  function release() { for (const [url, timer] of urls.current) { clearTimeout(timer); URL.revokeObjectURL(url); } urls.current.clear(); }
  function cancelActive() { ++epoch.current; active.current?.abort(); active.current = null; busyRef.current = false; setBusy(false); release(); }
  function close() { cancelActive(); if (panel.current?.contains(document.activeElement) && opener.current?.isConnected) opener.current.focus({ preventScroll: true }); onClose(); }
  function persist(value = pending.current, id = lastId.current) {
    pending.current = value; lastId.current = id; setHasPending(!!value); setHasHint(!!value || !!id || !!sourceIdentity.current);
    if (!saveDocumentImportHint(scope, { sourceId: sourceIdentity.current?.id ?? null, sourceSha256: sourceIdentity.current?.sha256 ?? null, lastId: id, pending: value })) setNotice(t('브라우저의 복구 정보를 보관하지 못했습니다. 원래 요청을 확인한 뒤 이동해 주세요. 파일과 요청은 현재 화면에 유지됩니다.'));
  }
  function deny() { cancelActive(); setRevoked(true); revokedRef.current = true; setSource(null); setView(null); setTargets(null); setError(documentImportMessage(new ApiError('', 403))); setNotice(t('현재 권한에서 원문을 숨겼습니다. 선택 파일과 원래 요청 ID·키는 보존했습니다. 권한을 확인한 뒤 저장된 결과를 먼저 읽어 주세요.')); }
  function failure(problem: unknown) { if (problem instanceof ApiError && [401, 403, 404].includes(problem.status)) { deny(); notifyHistoryReadDenied(scope, problem); } else setError(documentImportMessage(problem)); }
  function begin() { if (!mounted.current || currentOwner.current !== owner || busyRef.current || composing.current) return null; const controller = new AbortController(); active.current = controller; const version = ++epoch.current; busyRef.current = true; setBusy(true); setError(''); setNotice(''); return { controller, version }; }
  function finish(operation: { controller: AbortController; version: number }) { if (current(operation.controller, operation.version)) { active.current = null; busyRef.current = false; setBusy(false); } }
  function acceptSource(value: DocumentImportSourceView) {
    sourceIdentity.current = { id: value.id, sha256: value.sha256 }; setSource(value); setRevoked(false); revokedRef.current = false;
    if (configuredSource.current !== value.id) {
      configuredSource.current = value.id; setMappingDirty(true);
      const frozen = pending.current?.action === 'prepare' ? pending.current.ticket.body : null;
      if (frozen) { setMode(frozen.mode); setTargetId(frozen.target_document_id ?? ''); setTitle(frozen.title ?? ''); setModule(frozen.module ?? 'imported'); setStatus(frozen.status ?? 'draft'); }
      else if (value.preview?.document_id) { setMode('replace'); setTargetId(previous => previous || value.preview!.document_id!); }
      else { setMode('new'); setTargetId(''); }
    }
  }
  function saved(value: DocumentImportView) { if (value.status === 'applied' && value.receipt?.saved && value.document_id) { if (value.mode === 'new') notifyDocumentCreated(scope, value.document_id, value.receipt.operation_id); else notifyProposalSaved(scope, value.document_id, value.receipt.operation_id); } }
  async function execute(ticket: DocumentImportPending) {
    if (ticket.action === 'apply' && !checkDocumentImportWrite(scope, ticket.targetDocumentId)) { setNotice(blocked); return; }
    const wasChecked = checked; const operation = begin(); if (!operation) return; persist(ticket); setChecked(false);
    try {
      if (ticket.action === 'upload') {
        if (!fileRef.current) { setNotice(t('원래 업로드 파일을 다시 선택한 뒤 같은 요청으로 확인해 주세요. 요청 ID·키·원본 해시는 유지됩니다.')); return; }
        const result = await uploadDocumentImportSource(scope, fileRef.current, ticket, operation.controller.signal); if (!current(operation.controller, operation.version)) return;
        acceptSource(result); persist(null, null); setNotice(t('원본 파일 bytes와 SHA를 서버에 보존했습니다. 아래 샘플은 전체 타입 검증과 구분합니다.'));
      } else {
        const result = await runDocumentImportTicket(scope, ticket, operation.controller.signal); if (!current(operation.controller, operation.version)) return;
        if (ticket.action === 'apply' && !checkDocumentImportWrite(scope, ticket.targetDocumentId)) { setNotice(t('응답을 받았지만 현재 편집 상태가 바뀌었습니다. 입력과 원래 티켓을 유지했습니다. 저장된 결과를 먼저 확인해 주세요.')); return; }
        setView(result); setRevoked(false); revokedRef.current = false; setMappingDirty(false);
        const unresolved = !documentImportTicketOutcome(ticket, result); const savedUncommitted = ticket.action === 'apply' && result.status === 'applied' && !!result.receipt?.saved && !result.receipt.committed;
        persist(unresolved ? ticket : null, result.id); setChecked(!unresolved); saved(result);
        if (savedUncommitted) setNotice(t('가져온 내용이 저장됐습니다. 커밋은 변경 사항 화면에서 합니다.'));
      }
    } catch (problem) {
      if (!current(operation.controller, operation.version)) return;
      failure(problem);
      if (problem instanceof DocumentImportFileMismatch) { setChecked(wasChecked); setNotice(t('선택한 파일이 원래 업로드 파일과 다릅니다. 서버에 전송하지 않았으며 원래 요청을 유지했습니다. 원래 파일을 다시 선택해 같은 요청으로 확인해 주세요.')); }
      else if ((ticket.action === 'upload' || ticket.action === 'prepare') && problem instanceof ApiError && [413, 422].includes(problem.status)) { persist(null); setNotice(ticket.action === 'upload' ? t('서버의 원본 보존을 확인하지 못했습니다. 선택한 파일은 유지했습니다. 형식과 보관 한도를 확인해 주세요.') : t('준비를 완료하지 못했습니다. 파일과 설정은 유지했습니다. 오류를 확인한 뒤 다시 검토해 주세요.')); }
      else if (uncertainDocumentImport(problem)) setNotice(t('요청 결과가 미확인입니다. 원래 key·본문을 유지했습니다. 저장된 결과 조회 후 같은 요청을 명시적으로 다시 확인해 주세요.'));
    } finally { finish(operation); }
  }
  async function upload() {
    if (!fileRef.current || pending.current) return;
    const operation = begin(); if (!operation) return; let ticket;
    try { ticket = await newDocumentImportUpload(fileRef.current, operation.controller.signal); if (!current(operation.controller, operation.version)) return; }
    catch (problem) { if (current(operation.controller, operation.version)) failure(problem); }
    finally { finish(operation); }
    if (ticket && mounted.current && currentOwner.current === owner) await execute(ticket);
  }
  async function confirm() {
    const operation = begin(); if (!operation) return; const ticket = pending.current;
    try {
      if (ticket?.action === 'upload') {
        const result = await readDocumentImportSource(scope, { requestId: ticket.requestId }, operation.controller.signal); if (!current(operation.controller, operation.version)) return;
        if (result.sha256 !== ticket.sha256 || result.size_bytes !== ticket.size) throw new ApiError('', 200);
        acceptSource(result); persist(null, null); setChecked(true); setNotice(t('보존된 원본 파일을 조회했습니다. 조회로 새 업로드나 적용을 실행하지 않습니다.')); return;
      }
      const identity = sourceIdentity.current;
      if (identity) { const result = await readDocumentImportSource(scope, { id: identity.id }, operation.controller.signal); if (!current(operation.controller, operation.version)) return; if (result.sha256 !== identity.sha256) throw new ApiError('', 200); acceptSource(result); }
      const selection = ticket?.action === 'prepare' ? { requestId: ticket.ticket.body.request_id } : ticket ? { id: ticket.id } : lastId.current ? { id: lastId.current } : null;
      if (!selection) { setChecked(true); return; }
      const result = await readDocumentImport(scope, selection, operation.controller.signal); if (!current(operation.controller, operation.version)) return;
      if (identity && (result.source_id !== identity.id || result.source_sha256 !== identity.sha256) || ticket && ticket.action !== 'prepare' && (result.id !== ticket.id || result.preview_digest !== ticket.ticket.body.expected_preview_digest)) throw new ApiError('', 200);
      setView(result); setRevoked(false); revokedRef.current = false; setChecked(true); setMappingDirty(false);
      persist(ticket && !documentImportTicketOutcome(ticket, result) ? ticket : null, result.id); saved(result);
      setNotice(result.receipt?.saved && !result.receipt.committed ? t('가져온 내용이 저장됐습니다. 커밋은 변경 사항 화면에서 합니다. 조회는 새 적용이나 커밋을 실행하지 않습니다.') : t('서버에 보존된 실제 상태를 읽었습니다. 조회로 새 적용이나 커밋을 실행하지 않습니다.'));
    } catch (problem) {
      if (!current(operation.controller, operation.version)) return; failure(problem);
      if (problem instanceof ApiError && problem.status === 404 && (ticket?.action === 'upload' || ticket?.action === 'prepare')) setChecked(true);
    } finally { finish(operation); }
  }
  function prepare() {
    if (!source || pending.current || revokedRef.current || composing.current) return;
    try {
      if (mode === 'replace' && !targetId || mode === 'new' && (!title.trim() || !/^[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}$/.test(module))) throw new ApiError('', 422);
      void execute(documentImportPrepareTicket({ source_id: source.id, expected_source_sha256: source.sha256, mode, target_document_id: mode === 'new' ? null : targetId, title: mode === 'new' ? title : '', module: mode === 'new' ? module : 'imported', status: mode === 'new' ? status : 'draft' }));
    } catch (problem) { failure(problem); }
  }
  function chooseFile(next: File | null) {
    if (!next) return;
    if (pending.current?.action === 'upload') { setFile(next); return; }
    if (pending.current || busyRef.current) return;
    setFile(next); setSource(null); setView(null); sourceIdentity.current = null; configuredSource.current = null; setMappingDirty(true); setChecked(false); setError(''); setNotice(t('선택한 파일은 현재 브라우저에만 있습니다. 원본 파일 보존을 눌러 서버 보존 결과를 확인해 주세요.')); persist(null, null);
  }
  async function original() {
    if (!source || revokedRef.current) return; const operation = begin(); if (!operation) return;
    try { const result = await readDocumentImportOriginal(scope, source, operation.controller.signal); if (!current(operation.controller, operation.version) || revokedRef.current) return; const url = URL.createObjectURL(result.blob); const link = document.createElement('a'); link.href = url; link.download = result.filename; try { document.body.append(link); link.click(); } finally { link.remove(); const timer = setTimeout(() => { URL.revokeObjectURL(url); urls.current.delete(url); }, 1000); urls.current.set(url, timer); } setNotice(t('보존한 원본 bytes의 해시를 확인하고 다운로드를 요청했습니다. 현재 저장 문서를 바꾸지 않습니다.')); }
    catch (problem) { if (current(operation.controller, operation.version)) failure(problem); } finally { finish(operation); }
  }
  useEffect(() => {
    mounted.current = true;
    if (dataOwner !== owner) { setDataOwner(owner); setFile(null); if (input.current) input.current.value = ''; setSource(null); setView(null); setTargets(null); sourceIdentity.current = null; pending.current = null; lastId.current = null; configuredSource.current = null; setHasPending(false); setHasHint(false); setTitle(''); setMode('new'); setTargetId(''); setMappingDirty(false); setRevoked(false); setError(''); }
    const denied = (event: Event) => { if (currentOwner.current === owner && historyReadDenialMatches(event, scope)) deny(); };
    window.addEventListener(historyReadDeniedEvent, denied);
    return () => { mounted.current = false; ++epoch.current; active.current?.abort(); active.current = null; release(); window.removeEventListener(historyReadDeniedEvent, denied); };
  }, [owner]);
  useEffect(() => { if (!visible) { cancelActive(); composing.current = false; return; } opener.current = document.activeElement instanceof HTMLElement ? document.activeElement : null; }, [visible]);
  useEffect(() => {
    if (!visible || !opening || previousRequest.current === opening.version) return; previousRequest.current = opening.version;
    if (fileRef.current || sourceIdentity.current || pending.current || lastId.current) return;
    setMode(opening.documentId ? 'replace' : 'new'); setTargetId(opening.documentId ?? '');
  }, [visible, opening?.version]);
  useEffect(() => {
    if (!visible || revoked) return;
    const controller = new AbortController(); const identity = owner;
    void readDocumentImportTargets(scope, controller.signal).then(value => { if (!controller.signal.aborted && currentOwner.current === identity) setTargets(value); }).catch(problem => { if (!controller.signal.aborted && currentOwner.current === identity) failure(problem); });
    return () => controller.abort();
  }, [owner, visible, revoked, catalogRevision]);
  useEffect(() => {
    const stop = (event: Event) => {
      if (!navigationDirty.current) return;
      const value: unknown = (event as CustomEvent).detail; const href = value && typeof value === 'object' && 'href' in value && typeof value.href === 'string' ? value.href : null;
      if (!pending.current && !busyRef.current && href) { const next = new URL(href, window.location.origin); if (sameProjectScope(projectSearchScope(next.pathname, next.search), scope)) return; }
      event.preventDefault(); setNotice(t('가져오기 파일·설정·미확인 요청을 보존했습니다. 현재 프로젝트에서 검토하거나 저장된 결과를 먼저 확인해 주세요.'));
    };
    const unload = (event: BeforeUnloadEvent) => { if (navigationDirty.current) { event.preventDefault(); event.returnValue = ''; } };
    window.addEventListener('gdp:before-navigate', stop); window.addEventListener('beforeunload', unload);
    return () => { window.removeEventListener('gdp:before-navigate', stop); window.removeEventListener('beforeunload', unload); };
  }, [owner]);
  const raw = owned && !revoked; const currentSource = raw ? source : null; const review = raw ? view : null;
  const reviewHeld = review?.status === 'ready'; const locked = busy || hasPending || reviewHeld;
  const target = targets?.targets.find(item => item.document_id === targetId);
  const sourceMetadata = !!currentSource?.preview?.document_id;
  return createPortal(<aside ref={panel} hidden={!visible} className="document-import-panel click-outside-ignore" role="region" aria-label={t('문서 가져오기')} aria-busy={busy} data-document-import={scope.projectId} data-document-import-status={review?.status} onCompositionStart={() => { composing.current = true; }} onCompositionEnd={() => { composing.current = false; }} onKeyDown={event => { if (event.key === 'Escape' && !composing.current && !event.nativeEvent.isComposing && event.nativeEvent.keyCode !== 229) { event.stopPropagation(); close(); } }}>
    <header className="document-import-heading"><div><p>{opening?.projectName ?? t('현재 프로젝트')}</p><h2>{t('문서 가져오기')}</h2></div><button type="button" className="document-import-close" aria-label={t('문서 가져오기 닫기')} onMouseDown={event => event.preventDefault()} onClick={close}>×</button></header>
    <p>{t('MD 원본 파일을 먼저 보존하고, 새 문서 생성 또는 같은 고정 ID 문서의 전체 교체를 검토합니다. 현재 편집 입력·선택 파일·저장 요청과 시트 가져오기 입력은 그대로 유지합니다.')}</p>
    <section className="document-import-card" aria-label={t('가져올 MD 원본')}><h3>{t('1. 원본 파일 보존')}</h3><label>{pending.current?.action === 'upload' ? t('원래 MD 업로드 파일 다시 선택') : t('UTF-8 MD 파일')}<input ref={input} type="file" aria-label={t('가져올 MD 파일')} accept=".md,.markdown,text/markdown,text/plain" disabled={busy || reviewHeld || hasPending && pending.current?.action !== 'upload'} onChange={event => chooseFile(event.target.files?.[0] ?? null)} /></label>
      {file && <p>{t('선택 파일: {name} · {size} bytes', { name: file.name, size: file.size.toLocaleString() })}{!currentSource && t(' · 서버 보존 미확인')}</p>}
      <div className="document-import-actions"><button type="button" disabled={busy || hasPending || !file || !!currentSource} onMouseDown={event => event.preventDefault()} onClick={() => { void upload(); }}>{t('MD 원본 파일 보존')}</button><button type="button" disabled={busy || !hasHint} onMouseDown={event => event.preventDefault()} onClick={() => { void confirm(); }}>{t('저장된 문서 가져오기 결과 확인')}</button>{currentSource && <button type="button" disabled={busy} onMouseDown={event => event.preventDefault()} onClick={() => { void original(); }}>{t('보존한 MD 원본 다운로드')}</button>}</div>
      {currentSource && <><p>{t('원본 보존됨 · {id} · {size} bytes · SHA-256', { id: currentSource.id, size: currentSource.size_bytes.toLocaleString() })} <code>{currentSource.sha256}</code></p>{currentSource.preview && <details><summary>{t('원본 MD 발췌와 진단 요약')}</summary><p>{t('UTF-8 BOM {bom} · 개행 {newline} · 마지막 개행 {ending} · 확인한 블록 {blocks}개 · 지원하지 않는 구문 {unsupported}개', { bom: currentSource.preview.bom ? t('있음') : t('없음', undefined, 'no'), newline: currentSource.preview.newline.toUpperCase(), ending: currentSource.preview.ends_with_newline ? t('있음') : t('없음', undefined, 'no'), blocks: currentSource.preview.block_count.toLocaleString(), unsupported: currentSource.preview.unsupported_count.toLocaleString() })}</p><p>{currentSource.preview.document_id ? t('GameDocPro 고정 문서 ID {id}', { id: currentSource.preview.document_id }) : t('확인한 GameDocPro 문서 ID 없음')}{currentSource.preview.metadata_truncated && t(' · metadata 요약 일부 잘림')}</p><p className="document-import-muted">{t('아래 원문은 최대 4,096자 발췌이며 전체 검토·실행 결과와 구분합니다. HTML·지원하지 않는 Markdown도 텍스트로만 표시합니다.')}</p><pre aria-label={t('가져오기 MD 원본 발췌')} className="document-import-raw">{currentSource.preview.excerpt}</pre>{currentSource.preview.excerpt_truncated && <p>{t('원본 일부만 표시했습니다. 보존한 원본 다운로드로 전체 bytes를 받을 수 있습니다.')}</p>}<p>{t('파일 진단 오류 {count}건', { count: currentSource.preview.error_count.toLocaleString() })}</p>{currentSource.preview.errors.map((issue, index) => <p key={index}>{issueLabels[issue.code] ?? t('원본 진단 오류')}</p>)}</details>}</>}
      <p className="document-import-muted">{t('원본 파일과 적용 후 MD는 각각 최대 {size}MiB입니다. 보관 한도 64개·합계 256MiB이며 자동 만료·삭제하지 않습니다. 형식 오류나 검토 폐기 후에도 보존된 원본은 그대로 남습니다.', { size: documentImportMaxFileBytes / 1048576 })}</p>
    </section>
    {currentSource && <section className="document-import-card" aria-label={t('문서 가져오기 대상 설정')}><h3>{t('2. 대상과 명시 metadata')}</h3>{reviewHeld && <p>{t('검토한 설정은 서버에 고정했습니다. 아래 전후 원문·고정 ID를 확인해 주세요. 설정을 바꾸려면 검토를 먼저 폐기해 주세요.')}</p>}<fieldset hidden={reviewHeld} disabled={locked}><label>{t('문서 가져오기 방식')}<select aria-label={t('문서 가져오기 방식')} value={mode} onChange={event => { setMode(event.target.value as DocumentImportMode); setView(null); setMappingDirty(true); }}><option value="new" disabled={sourceMetadata}>{t('일반 MD로 새 문서 만들기 · 새 doc ID')}</option><option value="replace" disabled={!sourceMetadata}>{t('GameDocPro 원문으로 같은 고정 ID 문서 전체 교체')}</option></select></label>
      {mode === 'new' ? <div className="document-import-fields"><label>{t('가져올 새 문서 제목')}<input aria-label={t('가져올 새 문서 제목')} maxLength={200} value={title} onChange={event => { setTitle(event.target.value); setMappingDirty(true); }} /></label><label>{t('새 문서 module')}<input aria-label={t('새 문서 module')} maxLength={64} value={module} onChange={event => { setModule(event.target.value); setMappingDirty(true); }} /></label><label>{t('새 문서 상태')}<select aria-label={t('새 문서 상태')} value={status} onChange={event => { setStatus(event.target.value as DocumentImportStatus); setMappingDirty(true); }}><option value="idea">{t('아이디어')}</option><option value="draft">{t('초안')}</option><option value="review">{t('검토 중')}</option><option value="approved">{t('확정')}</option><option value="archived">{t('보관')}</option></select></label></div> : <><label>{t('교체할 고정 문서')}<select aria-label={t('교체할 고정 문서')} value={targetId} onChange={event => { setTargetId(event.target.value); setView(null); setMappingDirty(true); }}><option value="">{t('문서 고정 ID를 직접 선택하세요')}</option>{targetId && !targets?.targets.some(item => item.document_id === targetId) && <option value={targetId}>{t('{id} · 현재 목록에서 확인 필요', { id: targetId })}</option>}{targets?.targets.map(item => <option key={item.document_id} value={item.document_id}>{item.title} · {item.document_id} · {item.module}</option>)}</select></label>{target && <p>{t('현재 module')} <code>{target.module}</code> {t('· 상태 {status} · {size} bytes · 블록 {count}개', { status: target.status, size: target.size_bytes.toLocaleString(), count: target.block_count.toLocaleString() })}</p>}</>}
      <p className="document-import-muted">{t('일반 MD는 기존 app ID가 없는 새 문서만 만듭니다. 기존 GameDocPro 원문은 같은 문서 ID·현재 경로/module·기존 블록 ID 집합을 보존해 교체합니다. 이름으로 자동 병합하거나 다른 문서 ID로 복사·재매핑하지 않습니다.')}</p></fieldset>{targets?.truncated && <p className="document-import-muted">{t('대상 목록 또는 metadata 요약은 일부만 표시했습니다. 고정 ID와 전체 검토 결과를 확인해 주세요.')}</p>}<div className="document-import-actions"><button type="button" disabled={locked} onMouseDown={event => event.preventDefault()} onClick={prepare}>{t('문서 가져오기 전체 검토')}</button><button type="button" disabled={busy} onMouseDown={event => event.preventDefault()} onClick={() => setCatalogRevision(value => value + 1)}>{t('대상 문서 목록 다시 확인')}</button></div></section>}
    {review && <section className="document-import-card" aria-label={t('문서 가져오기 검토 결과')} data-document-import-id={review.id}><h3>{t('3. 전체 검토와 명시 적용')}</h3><p role="status">{statusLabels[review.status]}</p><p>{t('대상 {target} ·', { target: review.target_title || review.document_id || t('새 문서') })} <code>{review.document_id ?? t('새 고정 ID 준비 중')}</code></p><p>{t('현재 검증한 원본 {source} bytes → 예상 MD {projected} bytes · 블록 {blocks}개 · 변경 블록 {changed}개 · 지원하지 않는 구문 {unsupported}개 · 오류 {errors}건', { source: review.preview.counts.source_bytes.toLocaleString(), projected: review.preview.counts.projected_bytes.toLocaleString(), blocks: review.preview.counts.block_count.toLocaleString(), changed: review.preview.counts.changed_blocks.toLocaleString(), unsupported: review.preview.counts.unsupported_count.toLocaleString(), errors: review.preview.counts.error_count.toLocaleString() })}</p>
      {!!review.preview.errors.length && <><p>{review.preview.errors_truncated ? t('오류 {count}건 표시 · 전체 오류 중 일부. 오류가 있으면 전체 미반영합니다.', { count: review.preview.errors.length }) : t('오류 {count}건 표시. 오류가 있으면 전체 미반영합니다.', { count: review.preview.errors.length })}</p><ul aria-label={t('문서 가져오기 오류 목록')}>{review.preview.errors.map((issue, index) => <li key={index}>{issueLabels[issue.code] ?? t('문서 가져오기 오류')}</li>)}</ul></>}
      <div className="document-import-raw-pair" aria-label={t('문서 가져오기 전후 원문')}>{(['before', 'after'] as const).map(side => { const raw = review.preview[side]; return <section key={side}><h4>{side === 'before' ? t('현재 저장 원문') : t('적용 후 예상 원문')}</h4>{raw ? <><p>{raw.size_bytes.toLocaleString()} bytes · SHA-256 <code>{raw.sha256}</code></p><pre className="document-import-raw" aria-label={side === 'before' ? t('가져오기 전 MD 원문 발췌') : t('가져오기 후 MD 원문 발췌')}>{raw.excerpt}</pre><p className="document-import-muted">{raw.excerpt_truncated ? t('전체 원문의 일부만 표시했습니다 (최대 8,192자).') : t('제공된 원문 발췌를 모두 표시했습니다.')}</p></> : <p>{side === 'before' && review.mode === 'new' ? t('새 문서 · 기존 파일 없음') : t('검증 가능한 원문 발췌 없음')}</p>}</section>; })}</div>
      <p className="document-import-notice" role="status">{t('참조 검증 범위: 인식 가능한 지원 구문만 검증합니다. 알 수 없는 구문 속 opaque 참조는 미확인입니다. 지원하지 않는 원문·HTML을 실행하거나 임의로 삭제하지 않습니다.')}</p>
      <p role="status">{review.checkpoint_status === 'recorded' ? t('이전 방식의 적용 전 원문 Git 보존 기록 · {oid}', { oid: String(review.checkpoint?.commit_oid) }) : t('적용하면 일반 편집처럼 저장되고 커밋 전 변경으로 남습니다. 적용 전 원문은 변경 사항 화면의 diff로 확인하고, 커밋은 변경 사항 화면에서 합니다.')}</p>
      {review.receipt && <p role="status">{t('문서 원본 저장됨 · {state} · 원격 미동기화', { state: review.receipt.committed ? t('커밋됨 · {oid}', { oid: String(review.receipt.commit_oid) }) : t('커밋 전 변경 · 커밋은 변경 사항 화면에서 합니다') })}</p>}{review.error && <p role="alert" className="document-import-error">{t('문서 원본과 저장된 결과를 확인해 주세요. 이어가기는 원래의 같은 요청으로만 실행합니다.')}</p>}
      <div className="document-import-actions">{review.status === 'ready' && <button type="button" className="document-import-primary" disabled={busy || hasPending || review.preview.counts.error_count > 0} onMouseDown={event => event.preventDefault()} onClick={() => { void execute(documentImportDecisionTicket(review, 'apply')); }}>{t('검토한 문서 가져오기 적용')}</button>}{['ready', 'invalid', 'no_changes', 'conflicted'].includes(review.status) && <button type="button" disabled={busy || hasPending} onMouseDown={event => event.preventDefault()} onClick={() => { void execute(documentImportDecisionTicket(review, 'discard')); }}>{t('문서 가져오기 검토 폐기')}</button>}</div>
    </section>}
    {busy && <p role="status" className="document-import-notice">{t('문서 가져오기 요청 결과를 확인하는 중…')}</p>}{owned && error && <p role="alert" className="document-import-error">{error}</p>}{owned && notice && <p role="status" className="document-import-notice">{notice}</p>}
    {hasPending && <section className="document-import-card" aria-label={t('미확인 문서 가져오기 요청')}><h3>{t('원래 문서 가져오기 요청 보존됨')}</h3><p>{t('저장된 결과를 먼저 조회하고 원래 key·본문으로만 명시적으로 다시 확인합니다. 새 요청으로 미확인 결과를 덮지 않습니다.')}</p><button type="button" disabled={busy || !checked} onMouseDown={event => event.preventDefault()} onClick={() => { if (pending.current) void execute(pending.current); }}>{t('원래의 같은 문서 가져오기 요청 다시 확인')}</button></section>}
    <footer className="document-import-muted">{t('본문 bytes·BOM·개행·마지막 개행·지원하지 않는 Markdown을 보존하며 화면 렌더링 결과로 재직렬화하지 않습니다. 저장하지 않은 편집 입력은 가져오기에 섞지 않습니다. 첨부·시트의 실제 파일, 전체 프로젝트 백업/복원·교차 프로젝트 복사·원격 동기화는 포함하지 않습니다. 성공 후 자동으로 이동하거나 기존 입력을 지우지 않습니다.')}</footer>
  </aside>, document.body);
}
