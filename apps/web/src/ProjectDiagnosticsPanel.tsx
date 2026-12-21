import { useEffect, useRef, useState, type ReactNode } from 'react';
import { historyReadDenial, historyReadDenialMatches, historyReadDeniedEvent, notifyHistoryReadDenied } from './historyReadAccess';
import { diagnosticCodeLabels, diagnosticsExportJson, diagnosticsMessage, readProjectDiagnostics, readProjectDiagnosticsExport, type DiagnosticSection, type DiagnosticsScope, type ProjectDiagnosticsView } from './projectDiagnostics';
import './project-diagnostics.css';
import { t } from './i18n';

const known = (value: number | null) => value === null ? t('미확인') : value.toLocaleString();
const flag = (value: boolean | null, yes: string, no: string) => value === null ? t('미확인') : value ? yes : no;
const cacheStates = { missing: t('캐시 없음'), current: t('관측 세대 일치'), stale: t('갱신 필요'), unknown: t('최신 여부 미확인'), invalid: t('읽기 실패'), sidecars: t('진행 중 쓰기 파일 있음'), changed: t('조회 중 변경됨') };
const sectionStates = { ready: t('확인됨'), limited: t('일부 확인'), unavailable: t('확인 불가') };
function Section({ title, value, children, description }: { title: string; value: DiagnosticSection; children: ReactNode; description: string }) {
  return <section className="diagnostics-section" aria-label={title}><div className="diagnostics-section-heading"><h3>{title}</h3><span className={`diagnostics-badge ${value.status}`}>{sectionStates[value.status]}</span></div><p className="diagnostics-description">{description}</p>{children}<p className="diagnostics-coverage">{value.coverage.complete ? t('표시한 범위 확인 완료') : t('표시한 범위도 일부만 확인')}</p>{value.coverage.codes.length > 0 && <ul className="diagnostics-codes">{value.coverage.codes.map(code => <li key={code}>{diagnosticCodeLabels[code]}</li>)}</ul>}</section>;
}
function Row({ name, children }: { name: string; children: ReactNode }) { return <div><dt>{name}</dt><dd>{children}</dd></div>; }
function observedDate(value: string) { return new Intl.DateTimeFormat(undefined, { year: 'numeric', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', second: '2-digit', timeZoneName: 'short' }).format(new Date(value)); }

export default function ProjectDiagnosticsPanel({ scope, projectName, onClose, embedded = false }: { scope: DiagnosticsScope; projectName?: string; onClose: () => void; embedded?: boolean }) {
  const owner = `${scope.projectId}`;
  const currentOwner = useRef(owner); currentOwner.current = owner;
  const [observed, setObserved] = useState<{ owner: string; value: ProjectDiagnosticsView } | null>(null);
  const [busy, setBusy] = useState<'read' | 'export' | null>(null);
  const [error, setError] = useState(''); const [notice, setNotice] = useState('');
  const active = useRef<AbortController | null>(null); const epoch = useRef(0);
  const downloads = useRef(new Map<string, ReturnType<typeof setTimeout>>());
  const panel = useRef<HTMLElement>(null);
  const composing = useRef(false);
  const value = observed?.owner === owner ? observed.value : null;
  function begin(kind: 'read' | 'export') { active.current?.abort(); const controller = new AbortController(); active.current = controller; const version = ++epoch.current; setBusy(kind); setError(''); setNotice(''); return { controller, version }; }
  function current(controller: AbortController, version: number, identity: string) { return !controller.signal.aborted && active.current === controller && epoch.current === version && currentOwner.current === identity; }
  function finish(controller: AbortController, version: number, identity: string) { if (current(controller, version, identity)) { active.current = null; setBusy(null); } }
  function releaseDownloads() { for (const [url, timer] of downloads.current) { clearTimeout(timer); URL.revokeObjectURL(url); } downloads.current.clear(); }
  function denied() { ++epoch.current; active.current?.abort(); active.current = null; setObserved(null); setBusy(null); setNotice(''); setError(t('현재 프로젝트의 읽기 권한이나 위치를 확인하지 못해 진단 내용을 지웠습니다.')); releaseDownloads(); }
  function problem(error: unknown) { if (historyReadDenial(error)) { denied(); notifyHistoryReadDenied(scope, error); } else setError(diagnosticsMessage(error)); }
  async function refresh() {
    const identity = owner; const { controller, version } = begin('read'); setObserved(null);
    try { const next = await readProjectDiagnostics(scope, controller.signal); if (current(controller, version, identity)) setObserved({ owner: identity, value: next }); }
    catch (error) { if (current(controller, version, identity)) problem(error); }
    finally { finish(controller, version, identity); }
  }
  async function exportJson() {
    if (active.current) return;
    const identity = owner; const { controller, version } = begin('export');
    try {
      const exported = await readProjectDiagnosticsExport(scope, controller.signal);
      if (!current(controller, version, identity)) return;
      const json = diagnosticsExportJson(scope, exported);
      if (!current(controller, version, identity)) return;
      const url = URL.createObjectURL(new Blob([json], { type: 'application/json' }));
      const link = document.createElement('a'); link.href = url; link.download = 'parkd-diagnostics.json';
      try { document.body.append(link); link.click(); }
      finally { link.remove(); const timer = setTimeout(() => { URL.revokeObjectURL(url); downloads.current.delete(url); }, 1000); downloads.current.set(url, timer); }
      setNotice(t('민감 정보를 제외한 진단 JSON 다운로드를 요청했습니다.'));
    } catch (error) { if (current(controller, version, identity)) problem(error); }
    finally { finish(controller, version, identity); }
  }
  useEffect(() => {
    const previous = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    return () => { if (previous?.isConnected && panel.current?.contains(document.activeElement)) previous.focus({ preventScroll: true }); };
  }, []);
  useEffect(() => {
    setObserved(null); setError(''); setNotice(''); composing.current = false; void refresh();
    const revoke = (event: Event) => { if (historyReadDenialMatches(event, scope)) denied(); };
    window.addEventListener(historyReadDeniedEvent, revoke);
    return () => { ++epoch.current; active.current?.abort(); active.current = null; releaseDownloads(); window.removeEventListener(historyReadDeniedEvent, revoke); };
  }, [owner]);
  return <aside ref={panel} className={`project-diagnostics-panel${embedded ? ' project-diagnostics-embedded' : ''}`} role="region" aria-label={t('현재 프로젝트 진단')} aria-busy={!!busy} onCompositionStartCapture={() => { composing.current = true; }} onCompositionEndCapture={() => { composing.current = false; }} onKeyDown={event => { if (!embedded && event.key === 'Escape' && !composing.current && !event.nativeEvent.isComposing) { event.stopPropagation(); onClose(); } }}>
    {!embedded && <header className="diagnostics-heading"><div><p>{projectName || t('현재 프로젝트')}</p><h2>{t('프로젝트 진단')}</h2></div><button type="button" aria-label={t('진단 닫기')} className="diagnostics-close" onMouseDown={event => event.preventDefault()} onClick={onClose}>×</button></header>}
    <p className="diagnostics-intro">{t('저장된 프로젝트의 현재 상태를 읽습니다. 편집 중인 입력은 포함하지 않습니다.')}</p>
    <div className="diagnostics-actions"><button type="button" disabled={!!busy} onMouseDown={event => event.preventDefault()} onClick={() => { void refresh(); }}>{t('진단 새로고침')}</button><button type="button" disabled={!!busy} onMouseDown={event => event.preventDefault()} onClick={() => { void exportJson(); }}>{t('진단 JSON 내보내기')}</button></div>
    {busy && <p className="diagnostics-notice" role="status">{busy === 'read' ? t('현재 프로젝트 상태를 확인하는 중…') : t('공유할 진단 항목을 확인하는 중…')}</p>}
    {error && <p className="diagnostics-error" role="alert">{error}</p>}{notice && <p className="diagnostics-notice" role="status">{notice}</p>}
    {value && <div className="diagnostics-body" data-project-diagnostics={value.project_id}>
      <p className="diagnostics-observed">{t('관측 시각')} <time dateTime={value.observed_at}>{observedDate(value.observed_at)}</time> {t('· 자동 갱신 안 함')}</p>
      <Section title={t('저장과 Git 기록')} value={value.storage} description={t('원본 저장 저널과 저장 대기 경로의 관측입니다. 현재 편집기 입력의 저장 완료를 뜻하지 않습니다.')}>
        <div className="diagnostics-save-states"><span>{value.storage.saved === null ? t('원본 저장 미확인') : flag(value.storage.saved, t('원본 저장됨'), t('원본 저장 확인 필요'))}</span><span>{value.storage.committed === null ? t('Git 기록 미확인') : flag(value.storage.committed, t('Git 기록됨'), t('Git 기록 대기'))}</span><span>{t('원격 동기화 미확인')}</span></div>
        <dl><Row name={t('저장 저널')}>{value.storage.journal === 'initialized' ? t('초기화됨') : value.storage.journal === 'uninitialized' ? t('아직 초기화되지 않음') : t('읽기 실패')}</Row><Row name={t('저장 세대')}>{known(value.storage.generation)}</Row><Row name={t('저장 대기')}>{known(value.storage.pending_count)}</Row><Row name={t('복구 필요')}>{flag(value.storage.recovery_required, t('필요'), t('관측 범위에서 없음'))}</Row><Row name={t('외부 변경 재조정')}>{flag(value.storage.reconciliation_required, t('필요'), t('관측 범위에서 없음'))}</Row><Row name={t('대기 경로 충돌')}>{known(value.storage.pending_conflict_count)}</Row></dl>
      </Section>
      <Section title={t('로컬 Git과 외부 변경')} value={value.git} description={t('로컬 Git의 추적 파일과 index를 확인합니다. 추적하지 않는 파일·원격 서버의 상태는 포함하지 않습니다.')}>
        <dl>{value.project_path !== null && <Row name={t('승인된 원본 폴더')}>{value.project_path}</Row>}<Row name={t('현재 브랜치')}>{value.git.branch ?? (value.git.detached ? t('분리된 HEAD') : t('미확인'))}</Row><Row name="HEAD">{value.git.head_oid ?? t('Git 기록 없음 또는 미확인')}</Row><Row name={t('추적 파일 변경')}>{known(value.git.tracked_changed_count)}</Row><Row name={t('사용자 index 변경')}>{known(value.git.staged_count)}</Row><Row name={t('작업 파일 변경')}>{known(value.git.unstaged_count)}</Row><Row name={t('원격 설정')}>{flag(value.git.remote_configured, t('설정 있음 · 연결 미확인'), t('설정 없음'))}</Row><Row name={t('원격 동기화')}>{t('미확인 · 원격에 연결하지 않음')}</Row></dl>
      </Section>
      <Section title={t('원본 부분 진단')} value={value.source} description={t('문서·시트·미디어 메타데이터의 제한된 형식 진단입니다. 전체 참조나 미디어 bytes의 완전성을 검증하지 않습니다.')}>
        <dl><Row name={t('확인한 파일')}>{known(value.source.validated_files)}</Row><Row name={t('문서 / 시트 / 미디어')}>{known(value.source.document_count)} / {known(value.source.sheet_count)} / {known(value.source.asset_count)}</Row><Row name={t('진단 항목')}>{known(value.source.diagnostic_count)}</Row><Row name={t('읽은 원본 크기')}>{known(value.source.bytes_read)} bytes</Row></dl>
        {value.source.issues.length > 0 && <ul className="diagnostics-issues">{value.source.issues.map((issue, index) => <li key={`${issue.path}:${issue.code}:${index}`}><code>{issue.path}</code><span>{diagnosticCodeLabels[issue.code]}</span></li>)}</ul>}{value.source.issues_truncated && <p className="diagnostics-coverage">{t('최대 100개까지 표시하며 남은 항목은 생략했습니다.')}</p>}
      </Section>
      <Section title={t('검색 캐시')} value={value.cache} description={t('저장된 캐시의 메타데이터만 확인합니다. 캐시가 없거나 오래돼도 원본이 없는 것으로 표시하지 않습니다.')}>
        <dl><Row name={t('캐시 상태')}>{cacheStates[value.cache.state]}</Row><Row name={t('인덱스 세대')}>{known(value.cache.generation)}</Row><Row name={t('비교한 원본 세대')}>{known(value.cache.source_generation)}</Row><Row name={t('인덱스 항목')}>{known(value.cache.indexed_count)}</Row></dl>
      </Section>
      <Section title={t('환경과 등록된 AI 공급자')} value={value.runtime} description={t('실행 환경과 공급자 등록 정보를 표시합니다. 등록은 실제 AI 실행·이용 한도 확인과 다릅니다.')}>
        <dl><Row name={t('GameDocPro / 원본 형식')}>{value.runtime.app_version} / {value.runtime.format_version}</Row><Row name="Python / SQLite">{value.runtime.python_version} / {value.runtime.sqlite_version}</Row><Row name="SQLite FTS5">{value.runtime.sqlite_fts5 ? t('지원됨') : t('지원되지 않음')}</Row><Row name="Git">{value.runtime.git_version ?? t('확인하지 못함')}</Row><Row name="Git LFS">{value.runtime.lfs_version ?? t('확인하지 못함')}</Row><Row name={t('등록된 공급자')}>{value.runtime.registered_providers.join(', ') || t('없음')}</Row><Row name={t('AI 실행 / 인증 / CLI 버전')}>{t('미확인 / 미확인 / 미확인')}</Row><Row name={t('인증·이용 한도 오류')}>{t('확인하지 않음')}</Row></dl><p className="diagnostics-coverage">{t('LFS 버전 확인은 프로젝트 전체 LFS 원본의 보존·원격 동기화 검증이 아닙니다.')}</p>
      </Section>
    </div>}
    <footer className="diagnostics-footer"><p>{t('JSON에는 프로젝트 ID·HEAD와 제한된 상태만 포함합니다. 원문·원본 경로·브랜치·원격 주소·인증 정보는 제외합니다.')}</p><p>{t('진단 조회는 복구·검색 재구축·동기화·AI 실행을 시작하지 않습니다. 실제 프로젝트 진단이며 편집 미리보기의 환경 진단과 구분합니다.')}</p></footer>
  </aside>;
}
