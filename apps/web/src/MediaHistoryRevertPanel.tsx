import { t } from './i18n';
import { useEffect, useRef, useState } from 'react';
import { ApiError, apiMessage } from './apiError';
import { mediaHistoryRevertDecisionTicket, mediaHistoryRevertEligibility, mediaHistoryRevertPrepareTicket, mediaHistoryRevertReason, mediaHistoryRevertTicketOutcome, readMediaHistoryRevert, readMediaHistoryRevertHint, runMediaHistoryRevertTicket, saveMediaHistoryRevertHint, type MediaHistoryRevertResult, type MediaHistoryRevertTicket, type MediaHistoryRevertView } from './mediaHistoryRevert';
import { notifyProposalSaved } from './proposalGuard';
import type { AssetHistoryDetail, AssetHistoryScope } from './assetHistory';
import './media-history-revert.css';
import { historyReadDeniedEvent, historyReadDenialMatches } from './historyReadAccess';

export type MediaHistoryRevertSelection = { history: AssetHistoryDetail; blockId: string };
export type MediaHistoryRevertAccess = { observe: (documentId: string, signal: AbortSignal) => Promise<string>; canWrite: (documentId: string) => boolean; canRead: () => boolean; verifyRead: (documentId: string, signal: AbortSignal) => Promise<void> };
type Props = { scope: AssetHistoryScope; selection: MediaHistoryRevertSelection | null; access: MediaHistoryRevertAccess; onLockChange: (locked: boolean) => void; onClose: () => void; onApplied: (value: MediaHistoryRevertView) => void; onReadDenied?: (problem: ApiError) => void };
const blocked = t('이 미디어와 부모 문서의 편집·한글 조합·저장 상태를 먼저 확인해 주세요. 현재 입력과 검토 내용은 유지됩니다.');
const labels = { ready: t('미적용 · 미디어 교체 취소 검토 가능'), applied: t('검토한 미디어 교체 취소 원본 저장됨'), discarded: t('미디어 취소 변경안 폐기됨 · 원본 미반영'), conflicted: t('원문 변경 · 새 검토 필요') };

export default function MediaHistoryRevertPanel({ scope, selection, access, onLockChange, onClose, onApplied, onReadDenied }: Props) {
  const identity = `${scope.projectId}:${scope.assetId}`; const currentIdentity = useRef(identity); currentIdentity.current = identity;
  const [result, setResult] = useState<MediaHistoryRevertResult | null>(null); const resultRef = useRef(result); resultRef.current = result;
  const [busy, setBusy] = useState(false); const busyRef = useRef(false); const [hasPending, setHasPending] = useState(false); const [hasHint, setHasHint] = useState(false); const [checked, setChecked] = useState(false);
  const [error, setError] = useState(''); const [notice, setNotice] = useState('');
  const [dismissed, setDismissed] = useState(false);
  const pending = useRef<MediaHistoryRevertTicket | null>(null); const lastId = useRef<string | null>(null); const lastDocumentId = useRef<string | null>(null); const locked = useRef(false); const mounted = useRef(false); const epoch = useRef(0); const active = useRef<AbortController | null>(null); const composing = useRef(false);
  const callbacks = useRef({ access, onLockChange, onClose, onApplied, selection, onReadDenied }); callbacks.current = { access, onLockChange, onClose, onApplied, selection, onReadDenied };
  const current = (version: number, signal: AbortSignal) => mounted.current && currentIdentity.current === identity && epoch.current === version && !signal.aborted;
  function lock(value: boolean) { locked.current = value; callbacks.current.onLockChange(value); }
  function store(ticket: MediaHistoryRevertTicket | null, identifier = lastId.current) { pending.current = ticket; lastId.current = identifier; setHasPending(!!ticket); setHasHint(!!ticket || !!identifier); if (!saveMediaHistoryRevertHint(scope, identifier, ticket, ticket?.documentId ?? lastDocumentId.current)) setNotice(t('브라우저의 복구 정보를 저장하지 못했습니다. 원래의 같은 요청을 확인한 뒤 이동해 주세요.')); lock(!!ticket); }
  function failure(problem: unknown, ticket?: MediaHistoryRevertTicket) {
    if (problem instanceof ApiError && [401, 403, 404].includes(problem.status)) { setResult(null); resultRef.current = null; setChecked(ticket?.action === 'prepare' && problem.status === 404); lock(false); setNotice(t('현재 읽기 권한이나 결과 위치를 확인하지 못해 원문 표시를 지웠습니다. 원래 요청의 ID와 키는 보존했습니다. 권한을 확인한 뒤 저장된 결과를 먼저 읽어 주세요.')); callbacks.current.onReadDenied?.(problem); }
    setError(apiMessage(problem));
  }
  function begin() { if (!mounted.current || busyRef.current || composing.current || !callbacks.current.access.canRead()) return null; active.current?.abort(); const controller = new AbortController(); active.current = controller; const version = ++epoch.current; busyRef.current = true; setBusy(true); setDismissed(false); setError(''); setNotice(''); return { controller, version }; }
  function finish(version: number, signal: AbortSignal) { if (current(version, signal)) { busyRef.current = false; setBusy(false); active.current = null; } }
  function applied(value: MediaHistoryRevertView) { if (value.status === 'applied' && value.receipt?.saved && callbacks.current.access.canRead()) { notifyProposalSaved(scope, value.document_id, value.receipt.operation_id); callbacks.current.onApplied(value); } }
  async function confirm() {
    const operation = begin(); if (!operation) return; const ticket = pending.current; const identifier = lastId.current;
    try {
      if (!ticket && !identifier) return;
      await callbacks.current.access.verifyRead(ticket?.documentId ?? lastDocumentId.current!, operation.controller.signal);
      const value = await readMediaHistoryRevert(scope, ticket?.action === 'prepare' ? { requestId: ticket.ticket.body.request_id, documentId: ticket.documentId, blockId: ticket.blockId } : { id: ticket ? ticket.id : identifier!, documentId: ticket?.documentId ?? lastDocumentId.current!, ...(ticket ? { documentId: ticket.documentId, blockId: ticket.blockId } : {}) }, operation.controller.signal);
      await callbacks.current.access.verifyRead(ticket?.documentId ?? lastDocumentId.current!, operation.controller.signal);
      if (!current(operation.version, operation.controller.signal) || !callbacks.current.access.canRead()) return;
      if (ticket && (value.document_id !== ticket.documentId || value.block_id !== ticket.blockId || (ticket.action === 'prepare' ? !mediaHistoryRevertTicketOutcome(ticket, value) : value.preview_digest !== ticket.ticket.body.expected_preview_digest))) throw new ApiError(t('원래 요청의 검토 버전과 결과가 다릅니다. 같은 요청 정보를 유지했습니다.'), 200);
      setResult(value); resultRef.current = value; setChecked(true); lastId.current = value.id; lastDocumentId.current = value.document_id;
      if (ticket && mediaHistoryRevertTicketOutcome(ticket, value)) { store(null, value.id); setNotice(t('서버에 저장된 실제 결과를 확인했습니다. 조회로 새 취소를 실행하지 않습니다.')); applied(value); }
      else { store(ticket, value.id); setNotice(value.receipt?.saved && !value.receipt.committed ? t('되돌린 내용이 저장됐습니다. 아직 커밋 전이며, 커밋은 변경 사항 화면에서 합니다.') : value.status === 'ready' && value.freshness === 'historical' && !value.receipt ? t('적용 요청은 기록됐지만 실제 미디어 취소 저장은 아직 확인되지 않았습니다. 원래의 같은 적용 요청만 명시적으로 계속할 수 있습니다.') : ticket ? t('원래 요청의 현재 검토 상태를 읽었습니다. 같은 요청을 명시적으로 다시 확인할 수 있습니다.') : t('저장된 취소 변경안을 읽었습니다. 적용·폐기는 직접 선택할 때만 실행합니다.')); applied(value); }
    } catch (problem) { if (current(operation.version, operation.controller.signal)) failure(problem, ticket ?? undefined); }
    finally { finish(operation.version, operation.controller.signal); }
  }
  async function mutation(ticket: MediaHistoryRevertTicket) {
    if ((ticket.action === 'prepare' || ticket.action === 'apply') && !callbacks.current.access.canWrite(ticket.documentId)) { setNotice(blocked); return; }
    const operation = begin(); if (!operation) return; store(ticket); setChecked(false);
    try {
      await callbacks.current.access.verifyRead(ticket.documentId, operation.controller.signal);
      if (!current(operation.version, operation.controller.signal) || !callbacks.current.access.canRead() || ticket.action !== 'discard' && !callbacks.current.access.canWrite(ticket.documentId)) return;
      const value = await runMediaHistoryRevertTicket(scope, ticket, operation.controller.signal);
      await callbacks.current.access.verifyRead(ticket.documentId, operation.controller.signal);
      if (!current(operation.version, operation.controller.signal) || !callbacks.current.access.canRead()) return;
      if (ticket.action !== 'discard' && !callbacks.current.access.canWrite(ticket.documentId)) { setNotice(t('서버 응답을 받았습니다. 현재 입력·저장 상태를 먼저 확인한 뒤 저장된 결과를 읽어 주세요. 원래 요청의 ID와 키는 유지됩니다.')); return; }
      setResult(value); resultRef.current = value; if (value.available) lastDocumentId.current = value.document_id;
      // ADR 0111: the undo is saved like any edit and never commits on its own.
      const saved = ticket.action === 'apply' && value.available && value.status === 'applied' && value.receipt?.saved && !value.receipt.committed;
      setChecked(true); store(null, value.available ? value.id : null);
      if (saved) setNotice(t('되돌린 내용이 저장됐습니다. 아직 커밋 전이며, 커밋은 변경 사항 화면에서 합니다.'));
      if (value.available) applied(value);
    } catch (problem) {
      if (!current(operation.version, operation.controller.signal)) return; failure(problem, ticket);
      if (ticket.action === 'prepare' && problem instanceof ApiError && [409, 412, 413, 422].includes(problem.status)) { store(null); setNotice(t('현재 저장 원문이나 Git 기준을 다시 확인하고 새 검토 요청을 시작해 주세요. 원본은 변경하지 않았습니다.')); }
      else if (!(problem instanceof ApiError) || ![401, 403, 404].includes(problem.status)) setNotice(t('요청 결과를 아직 확인하지 못했습니다. 저장된 결과를 먼저 조회한 뒤 최초의 같은 요청을 명시적으로 다시 확인해 주세요.'));
    } finally { finish(operation.version, operation.controller.signal); }
  }
  async function prepareObserved(selected: MediaHistoryRevertSelection) {
    const operation = begin(); if (!operation) return;
    let observation: string | null = null; const documentId = selected.history.reference_changes.find(item => item.block_id === selected.blockId)?.after?.document_id; if (!documentId) { finish(operation.version, operation.controller.signal); return; }
    try { await callbacks.current.access.verifyRead(documentId, operation.controller.signal); observation = await callbacks.current.access.observe(documentId, operation.controller.signal); if (!current(operation.version, operation.controller.signal) || !callbacks.current.access.canRead() || !callbacks.current.access.canWrite(documentId)) { observation = null; setNotice(blocked); } }
    catch (problem) { if (current(operation.version, operation.controller.signal)) failure(problem); }
    finally { finish(operation.version, operation.controller.signal); }
    if (observation && mounted.current && callbacks.current.selection === selected) { try { await mutation(mediaHistoryRevertPrepareTicket(scope, selected.history, selected.blockId, observation)); } catch (problem) { failure(problem); } }
  }
  function prepare() { const selected = callbacks.current.selection; if (!selected || pending.current || busyRef.current || !callbacks.current.access.canWrite(selected?.history.reference_changes.find(item => item.block_id === selected.blockId)?.after?.document_id ?? '')) { setNotice(blocked); return; } void prepareObserved(selected); }
  function decide(action: 'apply' | 'discard') { const value = resultRef.current; if (!value?.available || pending.current || busyRef.current) return; try { void mutation(mediaHistoryRevertDecisionTicket(value, action)); } catch (problem) { failure(problem); } }
  useEffect(() => {
    mounted.current = true; ++epoch.current; busyRef.current = false; composing.current = false; setResult(null); resultRef.current = null; setChecked(false); setBusy(false); setError(''); setNotice('');
    try { const hint = readMediaHistoryRevertHint(scope); pending.current = hint?.pending ?? null; lastId.current = hint?.lastId ?? null; lastDocumentId.current = hint?.documentId ?? hint?.pending?.documentId ?? null; setHasPending(!!pending.current); setHasHint(!!hint); lock(!!pending.current); if (hint) void confirm(); } catch (problem) { failure(problem); }
    return () => { mounted.current = false; ++epoch.current; active.current?.abort(); busyRef.current = false; callbacks.current.onLockChange(false); };
  }, [identity]);
  const selectionIdentity = selection ? `${selection.history.head_oid}:${selection.history.commit.commit_oid}:${selection.blockId}` : '';
  const previousSelection = useRef(selectionIdentity);
  useEffect(() => {
    if (previousSelection.current === selectionIdentity) return;
    previousSelection.current = selectionIdentity;
    if (!selection || pending.current) return;
    ++epoch.current; active.current?.abort(); active.current = null; busyRef.current = false; setBusy(false);
    setResult(null); resultRef.current = null; store(null, null); setChecked(false); setError(''); setNotice(''); setDismissed(false);
  }, [selectionIdentity]);
  useEffect(() => { const denied = (event: Event) => { if (historyReadDenialMatches(event, scope)) { ++epoch.current; active.current?.abort(); active.current = null; busyRef.current = false; setBusy(false); setResult(null); resultRef.current = null; lock(false); } }; window.addEventListener(historyReadDeniedEvent, denied); return () => window.removeEventListener(historyReadDeniedEvent, denied); }, [identity]);
  useEffect(() => { const stop = (event: Event) => { if (locked.current) { event.preventDefault(); setNotice(t('확인되지 않은 취소 요청이 있습니다. 저장된 결과를 먼저 확인해 주세요. 입력과 원래 요청은 유지됩니다.')); } }; const unload = (event: BeforeUnloadEvent) => { if (locked.current) { event.preventDefault(); event.returnValue = ''; } }; window.addEventListener('gdp:before-navigate', stop); window.addEventListener('beforeunload', unload); return () => { window.removeEventListener('gdp:before-navigate', stop); window.removeEventListener('beforeunload', unload); }; }, []);
  const eligibility = selection ? mediaHistoryRevertEligibility(selection.history, selection.blockId) : null; const view = result?.available ? result : null;
  if (dismissed || (!selection && !hasHint && !result && !error)) return null;
  return <section className="media-history-revert" role="region" aria-label={t('선택 위치 미디어 교체 취소')} aria-busy={busy} data-media-history-revert-id={view?.id} data-media-history-revert-status={view?.status} onCompositionStart={() => { composing.current = true; }} onCompositionEnd={() => { composing.current = false; }} onKeyDownCapture={event => { if (composing.current || event.nativeEvent.isComposing || event.nativeEvent.keyCode === 229) { if (event.key === 'Enter' || event.key === 'Escape') event.preventDefault(); event.stopPropagation(); } }}>
    <header><div><p className="history-eyebrow">{t('선택한 위치의 교체 취소')}</p><h3>{t('미디어 교체 취소')}</h3></div><button type="button" disabled={busy || locked.current} onClick={() => { setDismissed(true); setResult(null); resultRef.current = null; callbacks.current.onClose(); }}>{t('검토 닫기')}</button></header><p>{t('선택한 고정 미디어 블록 한 곳의 A→B 교체를 취소합니다. 다른 사용 위치·최신 설명·문서 내용은 보존합니다. 되돌린 내용은 저장되며 커밋은 변경 사항 화면에서 합니다.')}</p>{selection && <p className="history-revert-fixed">{t('{block} · 취소 대상 커밋 {oid}', { block: selection.blockId, oid: selection.history.commit.commit_oid })}</p>}
    <div className="history-revert-actions">{selection && <button type="button" disabled={busy || hasPending || !!eligibility} onClick={prepare}>{t('현재 저장 원문으로 미디어 취소 변경안 준비')}</button>}<button type="button" disabled={busy || (!hasHint && !view)} onClick={() => { void confirm(); }}>{t('저장된 미디어 취소 결과 확인')}</button>{hasPending && <button type="button" disabled={busy || !checked} onClick={() => { if (pending.current && checked) void mutation(pending.current); }}>{t('원래의 같은 미디어 취소 요청 다시 확인')}</button>}</div>
    {eligibility && <p className="history-revert-warning">{mediaHistoryRevertReason(eligibility)}</p>}{error && <p role="alert" className="history-error">{error}</p>}{notice && <p role="status" className="history-notice">{notice}</p>}{result && !result.available && <p className="history-revert-warning">{mediaHistoryRevertReason(result.reason)}{result.current_location && <span> {t('현재 소유 문서: {title} · {document} · {block} · {path}', { title: result.current_location.title || result.current_location.document_id, document: result.current_location.document_id, block: result.current_location.block_id, path: result.current_location.path })}</span>}</p>}
    {view && <><p role="status" className="history-revert-status">{t('{status} · AI 미실행', { status: labels[view.status] })}</p><p className="history-revert-fixed">{t('고정 문서 {document} · 고정 블록 {block} · 준비 요청 {request}', { document: view.document_id, block: view.block_id, request: view.request_id })}</p><p>{t('준비 시점의 과거·현재 metadata와 실제 Git/LFS 파일 무결성을 확인했습니다. 아래 검토 원문은 현재 편집 입력을 대체하지 않습니다.')}</p><div className="history-revert-bodies">
      <section><h4>{t('해당 변경 전 참조')}</h4><code>{view.preview.target_asset_id}</code><strong>{view.preview.historical_before_asset.asset.title}</strong><pre aria-label={t('취소 대상 변경 전 미디어 설명')}>{view.preview.historical_before_asset.asset.description || t('설명 없음')}</pre><code>{view.preview.historical_before_asset.asset.blob.sha256}</code></section>
      <section><h4>{t('해당 변경 후 참조')}</h4><code>{view.preview.source_asset_id}</code><strong>{view.preview.historical_after_asset.asset.title}</strong><pre aria-label={t('취소 대상 변경 후 미디어 설명')}>{view.preview.historical_after_asset.asset.description || t('설명 없음')}</pre><code>{view.preview.historical_after_asset.asset.blob.sha256}</code></section>
      <section><h4>{t('검토 시점 현재 저장 참조')}</h4><code>{view.preview.source_asset.id}</code><strong>{view.preview.source_asset.title}</strong><pre aria-label={t('미디어 취소 검토 현재 저장 참조')}>{view.preview.before}</pre><pre>{view.preview.source_asset.description || t('설명 없음')}</pre></section>
      <section><h4>{t('취소 후 예상 참조')}</h4><code>{view.preview.target_asset.id}</code><strong>{view.preview.target_asset.title}</strong><pre aria-label={t('미디어 취소 후 예상 참조')}>{view.preview.after}</pre><pre>{view.preview.target_asset.description || t('설명 없음')}</pre></section></div>
      <div className="history-pair"><details className="history-version history-version-before"><summary>{t('현재 저장 문서 전체 원문')}</summary><pre aria-label={t('미디어 취소 검토 현재 문서 전체 원문')}>{view.preview.current_source}</pre></details><details className="history-version history-version-after"><summary>{t('취소 후 예상 문서 전체 원문')}</summary><pre aria-label={t('미디어 취소 후 예상 문서 전체 원문')}>{view.preview.projected_source}</pre></details></div><details><summary>{t('당시 A·B 미디어 metadata 원문')}</summary><pre>{view.preview.historical_before_asset.source}</pre><pre>{view.preview.historical_after_asset.source}</pre></details><details className="history-revert-diff" open><summary>{t('현재 원문에서 취소 후 예상 원문으로의 차이')}</summary><pre aria-label={t('미디어 취소 변경안 실제 원문 차이')}>{view.preview.diff}</pre></details><p className="history-revert-checkpoint" role="status">{view.checkpoint_status === 'recorded' ? t('이전 방식으로 취소 전 원문을 Git에 보존함 · {oid}', { oid: view.checkpoint!.commit_oid }) : t('적용하면 되돌린 내용이 저장됩니다. 커밋은 변경 사항 화면에서 합니다.')}</p>{view.receipt && <p className="history-revert-receipt" role="status">{t('원본 저장됨 · {commit} · 원격 미동기화', { commit: view.receipt.committed ? t('커밋됨 · {oid}', { oid: String(view.receipt.commit_oid) }) : t('커밋 전 · 변경 사항 화면에서 커밋') })}</p>}{view.error && <p role="alert" className="history-error">{view.error.message}</p>}<div className="history-revert-actions">{view.status === 'ready' && view.freshness === 'current' && view.checkpoint_status === 'not_started' && <><button type="button" className="doc-primary" disabled={busy || hasPending} onClick={() => decide('apply')}>{t('검토한 미디어 교체 취소 적용')}</button><button type="button" disabled={busy || hasPending} onClick={() => decide('discard')}>{t('미디어 취소 변경안 폐기')}</button></>}</div></>}
  </section>;
}
