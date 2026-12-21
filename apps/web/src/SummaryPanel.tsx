import { useEffect, useRef, useState } from 'react';
import { t } from './i18n';
import { ApiError, apiMessage } from './apiError';
import type { ProjectScope } from './projectScope';
import { historyReadDeniedEvent, historyReadDenialMatches, notifyHistoryReadDenied } from './historyReadAccess';
import { readSummary, type SummaryView } from './summary';
import './summary.css';

const states = { missing: t('아직 요약 없음'), unverified: t('검증 정보 없음'), fresh: t('최신 원문 기준'), stale: t('원문 변경 · 갱신 필요'), partial: t('일부 범위 요약'), empty: t('빈 범위 요약') };
interface Props { scope: ProjectScope; onClose: () => void }

/** Read-only view of the saved project or module summary. */
export default function SummaryPanel({ scope, onClose }: Props) {
  const owner = `${scope.projectId}`; const activeOwner = useRef(owner); activeOwner.current = owner;
  const [module, setModule] = useState<string | null>(null); const [view, setView] = useState<SummaryView | null>(null);
  const [busy, setBusy] = useState(false); const [error, setError] = useState('');
  const epoch = useRef(0); const active = useRef<AbortController | null>(null);

  const current = (version: number, signal: AbortSignal) => activeOwner.current === owner && epoch.current === version && !signal.aborted;
  function fail(problem: unknown) { if (problem instanceof ApiError && [401, 403, 404].includes(problem.status)) { setView(null); notifyHistoryReadDenied(scope, problem); } setError(apiMessage(problem)); }
  function load() {
    active.current?.abort(); const controller = new AbortController(); active.current = controller; const version = ++epoch.current;
    setBusy(true); setError('');
    void readSummary(scope, module, controller.signal).then(next => { if (current(version, controller.signal)) setView(next); })
      .catch(problem => { if (current(version, controller.signal)) fail(problem); })
      .finally(() => { if (current(version, controller.signal)) setBusy(false); });
  }
  useEffect(() => {
    setView(null); setError(''); load();
    const revoke = (event: Event) => { if (historyReadDenialMatches(event, scope)) { ++epoch.current; active.current?.abort(); setView(null); setBusy(false); setError(t('현재 프로젝트의 읽기 권한을 확인할 수 없습니다.')); } };
    window.addEventListener(historyReadDeniedEvent, revoke);
    return () => { ++epoch.current; active.current?.abort(); window.removeEventListener(historyReadDeniedEvent, revoke); };
  }, [owner, module]);
  return <aside className="summary-panel" role="region" aria-label={t('프로젝트와 모듈 요약')} aria-busy={busy}>
    <header><h2>{t('프로젝트·모듈 요약')}</h2><button type="button" aria-label={t('요약 닫기')} onMouseDown={event => event.preventDefault()} onClick={onClose}>×</button></header>
    <p>{t('프로젝트에 저장된 요약을 보여 줍니다. 요약이 원문과 다르면 갱신이 필요하다고 표시합니다.')}</p>
    <label>{t('요약 범위')}<select value={module ?? ''} disabled={busy} onChange={event => setModule(event.target.value || null)}><option value="">{t('프로젝트 전체')}</option>{view?.modules.map(value => <option key={value} value={value}>{value}</option>)}</select></label>
    <div className="summary-actions"><button disabled={busy} onClick={load}>{t('최신 범위 확인')}</button></div>
    {error && <p role="alert">{error}</p>}
    {view && <section><h3>{t('저장된 요약 · {state}', { state: states[view.state] })}</h3><p>{t('{scope} · 읽은 원문 {read}개 · 제외 {omitted}개 · {coverage}', { scope: view.scope === 'project' ? t('프로젝트') : view.module ?? '', read: view.source_count, omitted: view.omitted_count, coverage: view.coverage === 'partial' ? t('부분 범위') : view.coverage === 'empty' ? t('빈 범위') : t('범위 전체') })}</p><pre>{view.markdown || t('저장된 요약이 없습니다.')}</pre></section>}
  </aside>;
}
