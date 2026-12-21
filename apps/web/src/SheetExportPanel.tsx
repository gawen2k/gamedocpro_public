import { useEffect, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import { ApiError } from './apiError';
import { historyReadDenial, historyReadDenialMatches, historyReadDeniedEvent, notifyHistoryReadDenied } from './historyReadAccess';
import { readSheetExport, sheetExportFilename, sheetExportMessage, sheetExportProfile, type SheetExportFormat, type SheetExportScope } from './sheetExport';
import './sheet-export.css';
import { t } from './i18n';

export default function SheetExportPanel({ scope, title, onClose, canRead = () => true }: { scope: SheetExportScope; title?: string; onClose: () => void; canRead?: () => boolean }) {
  const owner = `${scope.projectId}:${scope.sheetId}`;
  const currentOwner = useRef(owner); currentOwner.current = owner;
  const access = useRef(canRead); access.current = canRead;
  const active = useRef<AbortController | null>(null); const epoch = useRef(0);
  const urls = useRef(new Map<string, ReturnType<typeof setTimeout>>());
  const panel = useRef<HTMLElement>(null); const opener = useRef<HTMLElement | null>(null);
  const [busy, setBusy] = useState<SheetExportFormat | null>(null); const [error, setError] = useState('');
  const [completed, setCompleted] = useState<{ owner: string; format: SheetExportFormat; size: number } | null>(null);
  const [revoked, setRevoked] = useState(false);
  function release() { for (const [url, timer] of urls.current) { clearTimeout(timer); URL.revokeObjectURL(url); } urls.current.clear(); }
  function close() { if (panel.current?.contains(document.activeElement) && opener.current?.isConnected) opener.current.focus({ preventScroll: true }); onClose(); }
  function deny() { ++epoch.current; active.current?.abort(); active.current = null; setBusy(null); setCompleted(null); setRevoked(true); setError(sheetExportMessage(new ApiError('', 403))); release(); }
  function current(controller: AbortController, version: number, identity: string) { return !controller.signal.aborted && active.current === controller && epoch.current === version && currentOwner.current === identity; }
  async function download(format: SheetExportFormat) {
    if (active.current) return;
    if (!access.current()) { deny(); return; }
    const identity = owner; const version = ++epoch.current; const controller = new AbortController(); active.current = controller;
    setBusy(format); setError(''); setCompleted(null); setRevoked(false);
    try {
      const result = await readSheetExport(scope, format, controller.signal);
      if (!current(controller, version, identity)) return;
      if (!access.current()) { deny(); return; }
      const url = URL.createObjectURL(result.blob); const link = document.createElement('a'); link.href = url; link.download = sheetExportFilename;
      try { document.body.append(link); link.click(); }
      finally { link.remove(); const timer = setTimeout(() => { URL.revokeObjectURL(url); urls.current.delete(url); }, 1000); urls.current.set(url, timer); }
      setCompleted({ owner: identity, format, size: result.size });
    } catch (problem) {
      if (!current(controller, version, identity)) return;
      if (!access.current() || historyReadDenial(problem)) { deny(); notifyHistoryReadDenied(scope, problem); }
      else setError(sheetExportMessage(problem));
    } finally { if (current(controller, version, identity)) { active.current = null; setBusy(null); } }
  }
  useEffect(() => {
    opener.current = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    setBusy(null); setError(''); setCompleted(null); setRevoked(false);
    const denied = (event: Event) => { if (historyReadDenialMatches(event, scope)) deny(); };
    window.addEventListener(historyReadDeniedEvent, denied);
    return () => { ++epoch.current; active.current?.abort(); active.current = null; release(); window.removeEventListener(historyReadDeniedEvent, denied); };
  }, [owner]);
  const receipt = completed?.owner === owner ? completed : null;
  return createPortal(<aside ref={panel} className="sheet-export-panel click-outside-ignore" role="region" aria-label={t('저장된 시트 내보내기')} aria-busy={!!busy} data-sheet-export={scope.sheetId} onKeyDown={event => { if (event.key === 'Escape' && !event.nativeEvent.isComposing && event.nativeEvent.keyCode !== 229) { event.stopPropagation(); close(); } }}>
    <header className="sheet-export-heading"><div><p>{!revoked && title ? title : t('선택 시트')}</p><h2>{t('저장된 시트 내보내기')}</h2></div><button type="button" className="sheet-export-close" aria-label={t('시트 내보내기 닫기')} onMouseDown={event => event.preventDefault()} onClick={close}>×</button></header>
    <p className="sheet-export-intro">{t('선택한 시트의 저장된 전체 원본을 ZIP으로 내려받습니다. 현재 편집 중인 입력과 저장 요청은 그대로 유지합니다.')}</p>
    <section className="sheet-export-card" aria-label={t('내보내는 범위')}><h3>{t('저장된 전체 시트')}</h3><ul><li>{t('보관 행을 포함하며 고정 행 ID순·원본 열 순서로 내보냅니다.')}</li><li>{t('현재 화면의 필터·정렬·페이지·표시 열·선택 범위와 관계없이 전체 시트를 포함합니다.')}</li><li>{t('저장하지 않은 셀·TSV·보기 설정과 입력은 포함하지 않습니다.')}</li><li>{t('계산 열은 원래 정의만 manifest에 보존합니다. 계산값·Excel 수식은 만들지 않습니다.')}</li></ul></section>
    <section className="sheet-export-card" aria-label={t('ZIP 구성과 값 보존')}><h3>{t('데이터 + 타입·ID 매핑')}</h3><p><code>data.csv</code>{t(' 또는 ')}<code>data.tsv</code>{t('와 ')}<code>manifest.json</code>{t(' 두 파일을 포함합니다.')}</p><p>{t('manifest는 고정 행·열 ID의 매핑, 타입, 원래 시트 정의와 파일 해시를 보존합니다. 빈 문자열·값 없음·선행 0·정수·소수의 정밀도를 구분합니다.')}</p><p className="sheet-export-muted">{t('전송 프로필')} <code>{sheetExportProfile}</code>{t(' · UTF-8 BOM · CRLF. 문자열·헤더·소수와 16자리 정수에는 텍스트 접두어를 사용합니다. 외부 스프레드시트에서 재저장한 파일의 동작은 별도로 확인해야 합니다.')}</p></section>
    <div className="sheet-export-actions"><button type="button" disabled={!!busy} onMouseDown={event => event.preventDefault()} onClick={() => { void download('csv'); }}>{t('CSV ZIP 다운로드')}</button><button type="button" disabled={!!busy} onMouseDown={event => event.preventDefault()} onClick={() => { void download('tsv'); }}>{t('TSV ZIP 다운로드')}</button></div>
    {busy && <p role="status" className="sheet-export-notice">{t('{format}와 매핑 manifest를 확인하는 중…', { format: busy.toUpperCase() })}</p>}
    {error && <p role="alert" className="sheet-export-error">{error}</p>}
    {receipt && <p role="status" className="sheet-export-notice">{t('{format} ZIP {size} bytes의 무결성을 확인하고 다운로드를 요청했습니다. 현재 입력의 저장·Git 기록·원격 동기화 완료와 구분합니다.', { format: receipt.format.toUpperCase(), size: receipt.size.toLocaleString() })}</p>}
    <footer className="sheet-export-muted"><p>{t('원본·Git·저장 대기 작업을 변경하지 않습니다. 가져오기와 적용, 프로젝트 전체 백업·복원은 이 내보내기에 포함되지 않습니다.')}</p><p>{t('최대 10,000행·256열·100,000개 저장 셀·원본 32MiB·ZIP 64MiB·20초. 손상이나 한도 초과는 일부만 포함한 다운로드로 처리하지 않습니다.')}</p></footer>
  </aside>, document.body);
}
