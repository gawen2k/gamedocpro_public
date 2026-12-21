import { useEffect, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import { ApiError } from './apiError';
import { historyReadDenial, historyReadDenialMatches, historyReadDeniedEvent, notifyHistoryReadDenied } from './historyReadAccess';
import { documentExportFilename, documentExportMessage, readDocumentExport, type DocumentExportScope, type DocumentExportStorageState } from './documentExport';
import { t } from './i18n';
import './document-export.css';

const storageLabels: Record<DocumentExportStorageState, string> = { uninitialized: t('아직 초기화되지 않아 상태 미확인'), saved: t('저장된 대기 작업 없음'), saved_pending: t('저장된 대기 작업 있음') };
export default function DocumentExportPanel({ scope, title, onClose, canRead = () => true }: { scope: DocumentExportScope; title?: string; onClose: () => void; canRead?: () => boolean }) {
  const owner = `${scope.projectId}:${scope.documentId}`;
  const currentOwner = useRef(owner); currentOwner.current = owner; const access = useRef(canRead); access.current = canRead;
  const active = useRef<AbortController | null>(null); const epoch = useRef(0); const urls = useRef(new Map<string, ReturnType<typeof setTimeout>>());
  const panel = useRef<HTMLElement>(null); const opener = useRef<HTMLElement | null>(null);
  const [busy, setBusy] = useState(false); const [error, setError] = useState(''); const [revoked, setRevoked] = useState(false);
  const [completed, setCompleted] = useState<{ owner: string; size: number; storageState: DocumentExportStorageState } | null>(null);
  function release() { for (const [url, timer] of urls.current) { clearTimeout(timer); URL.revokeObjectURL(url); } urls.current.clear(); }
  function close() { if (panel.current?.contains(document.activeElement) && opener.current?.isConnected) opener.current.focus({ preventScroll: true }); onClose(); }
  function deny() { ++epoch.current; active.current?.abort(); active.current = null; setBusy(false); setCompleted(null); setRevoked(true); setError(documentExportMessage(new ApiError('', 403))); release(); }
  function current(controller: AbortController, version: number, identity: string) { return !controller.signal.aborted && active.current === controller && epoch.current === version && currentOwner.current === identity; }
  async function download() {
    if (active.current) return;
    if (!access.current()) { deny(); return; }
    const identity = owner; const version = ++epoch.current; const controller = new AbortController(); active.current = controller;
    setBusy(true); setError(''); setCompleted(null); setRevoked(false);
    try {
      const result = await readDocumentExport(scope, controller.signal);
      if (!current(controller, version, identity)) return;
      if (!access.current()) { deny(); return; }
      const url = URL.createObjectURL(result.blob); const link = document.createElement('a'); link.href = url; link.download = documentExportFilename;
      try { document.body.append(link); link.click(); }
      finally { link.remove(); const timer = setTimeout(() => { URL.revokeObjectURL(url); urls.current.delete(url); }, 1000); urls.current.set(url, timer); }
      setCompleted({ owner: identity, size: result.size, storageState: result.storageState });
    } catch (problem) {
      if (!current(controller, version, identity)) return;
      if (!access.current() || historyReadDenial(problem)) { deny(); notifyHistoryReadDenied(scope, problem); }
      else setError(documentExportMessage(problem));
    } finally { if (current(controller, version, identity)) { active.current = null; setBusy(false); } }
  }
  useEffect(() => {
    opener.current = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    setBusy(false); setError(''); setCompleted(null); setRevoked(false);
    const denied = (event: Event) => { if (historyReadDenialMatches(event, scope)) deny(); };
    window.addEventListener(historyReadDeniedEvent, denied);
    return () => { ++epoch.current; active.current?.abort(); active.current = null; release(); window.removeEventListener(historyReadDeniedEvent, denied); };
  }, [owner]);
  const receipt = completed?.owner === owner ? completed : null;
  return createPortal(<aside ref={panel} id="document-export-panel" className="document-export-panel click-outside-ignore" role="region" aria-label={t('저장된 문서 내보내기')} aria-busy={busy} data-document-export={scope.documentId} onKeyDown={event => { if (event.key === 'Escape' && !event.nativeEvent.isComposing && event.nativeEvent.keyCode !== 229) { event.stopPropagation(); close(); } }}>
    <header className="document-export-heading"><div><p>{!revoked && title ? title : t('선택 문서')}</p><h2>{t('저장된 문서 내보내기')}</h2></div><button type="button" className="document-export-close" aria-label={t('문서 내보내기 닫기')} onMouseDown={event => event.preventDefault()} onClick={close}>×</button></header>
    <p className="document-export-intro">{t('현재 선택한 문서의 저장된 MD 원문 한 파일을 내려받습니다. 편집 중인 입력과 저장 요청은 그대로 유지합니다.')}</p>
    <section className="document-export-card"><h3>{t('저장된 문서 원문 그대로')}</h3><p>{t('선택한 블록만이 아닌 문서 전체를 포함합니다. 원래 개행·Markdown·고정 ID와 미디어·시트 참조를 유지합니다.')}</p><p>{t('화면에 표시된 결과나 편집기 내용을 새로 변환하지 않습니다. 저장하지 않은 본문·제목·내장 시트 입력은 포함하지 않습니다.')}</p></section>
    <section className="document-export-card"><h3>{t('참조 대상 파일은 별도입니다')}</h3><p>{t('첨부 미디어·시트의 실제 파일, Git 이력과 프로젝트 전체 백업은 포함하지 않습니다. 내려받은 문서를 다시 가져오거나 적용하는 기능은 별도입니다.')}</p></section>
    <div className="document-export-actions"><button type="button" disabled={busy} onMouseDown={event => event.preventDefault()} onClick={() => { void download(); }}>{t('MD 원문 다운로드')}</button><span>{t('Markdown · 최대 8MiB')}</span></div>
    {busy && <p role="status" className="document-export-notice">{t('저장된 MD 원문과 무결성을 확인하는 중…')}</p>}
    {error && <p role="alert" className="document-export-error">{error}</p>}
    {receipt && <div role="status" className="document-export-notice"><p>{t('MD 원문 {size} bytes의 무결성을 확인하고 다운로드를 요청했습니다.', { size: receipt.size.toLocaleString() })}</p><p>{t('프로젝트 저장 저널 관측: {state}', { state: storageLabels[receipt.storageState] })}</p><p className="document-export-muted">{t('프로젝트 저널의 관측이며 현재 입력의 저장·이 문서 전체의 Git 기록·원격 동기화 완료를 뜻하지 않습니다.')}</p></div>}
    <footer className="document-export-muted">{t('원본·Git·저장 대기 작업을 변경하지 않습니다. 원본이나 권한이 바뀌거나 한도를 넘으면 일부 내용만 담은 다운로드로 처리하지 않습니다.')}</footer>
  </aside>, document.body);
}
