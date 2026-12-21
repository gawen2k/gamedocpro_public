import { useEffect, useRef, useState } from 'react';
import { mediaLayoutLabel } from './mediaLayout';
import { ApiError, apiMessage } from './apiError';
import { appendDocumentHistory, documentHistoryWindow, historyWindowMaxItems, readDocumentHistory, readDocumentHistoryDetail, type DocumentHistoryBlock, type DocumentHistoryCommit, type DocumentHistoryDetail, type DocumentHistoryWindow, type HistoryScope } from './documentHistory';
import './document-history.css';
import { notifyHistoryReadDenied } from './historyReadAccess';
import AssetHistoryPanel from './AssetHistoryPanel';
import type { AssetHistoryInitial } from './assetHistory';
import { readMediaHistoryRevertObservation } from './mediaHistoryRevert';
import BlockHistoryRevertPanel, { type BlockHistoryRevertAccess, type BlockHistoryRevertSelection } from './BlockHistoryRevertPanel';
import { blockHistoryRevertEligibility, blockHistoryRevertReason } from './blockHistoryRevert';
import { t } from './i18n';

const names: Record<string, string> = { added: t('추가'), removed: t('삭제'), body: t('본문 변경'), kind: t('종류 변경'), attrs: t('참조·속성 변경'), source: t('원문 변경'), reordered: t('순서 변경'), relocated: t('소유 문서·경로 이동') };
const metadataNames: Record<string, string> = { title: t('제목'), summary: t('요약'), module: t('분류'), status: t('기획 상태'), tags: t('태그'), aliases: t('별칭'), related_ids: t('관련 자료'), source_capture_id: t('출처 기록') };
function date(value: string) { return new Intl.DateTimeFormat(undefined, { dateStyle: 'medium', timeStyle: 'short' }).format(new Date(value)); }
function json(value: unknown) { return typeof value === 'string' ? value : JSON.stringify(value, null, 2); }
function VersionBlock({ block, side }: { block: DocumentHistoryBlock | null; side: 'before' | 'after' }) {
  return <div className={`history-version history-version-${side}`}><h4>{side === 'before' ? t('변경 전') : t('변경 후')}</h4>{block ? <><p className="history-owner">{block.document_id} · {block.path} · {t('{n}번째', { n: block.position + 1 })}</p><p className="history-kind">{block.kind}{Object.keys(block.attrs).length > 0 ? ' · ' + json(block.attrs) : ''}</p>{block.kind === 'gd-media' && <p className="history-media-layout">{t('배치: {layout}', { layout: mediaLayoutLabel(block.attrs) })}</p>}<pre aria-label={side === 'before' ? t('변경 전 블록 본문') : t('변경 후 블록 본문')}>{block.body}</pre><details><summary>{t('이 블록의 전체 원문')}</summary><pre>{block.source}</pre></details></> : <p className="history-absence">{t('이 버전에는 블록이 없습니다.')}</p>}</div>;
}

export default function DocumentHistoryPanel({ scope, title, pendingCount, editing, onClose, revertAccess, onRevertLockChange }: { scope: HistoryScope; title: string; pendingCount: number | null; editing: boolean; onClose: () => void; revertAccess?: BlockHistoryRevertAccess; onRevertLockChange?: (locked: boolean) => void }) {
  const [page, setPage] = useState<DocumentHistoryWindow | null>(null);
  const [detail, setDetail] = useState<DocumentHistoryDetail | null>(null);
  const [selectedCommit, setSelectedCommit] = useState<DocumentHistoryCommit | null>(null);
  const [selectedParent, setSelectedParent] = useState('');
  const [busy, setBusy] = useState<'list' | 'more' | 'detail' | null>(null);
  const [error, setError] = useState('');
  const [notice, setNotice] = useState('');
  const [outdated, setOutdated] = useState(false);
  const [assetHistory, setAssetHistory] = useState<{ assetId: string; initial: AssetHistoryInitial } | null>(null);
  const [revertSelection, setRevertSelection] = useState<BlockHistoryRevertSelection | null>(null);
  const [revertLocked, setRevertLocked] = useState(false); const revertLock = useRef(false); const revertLocks = useRef({ block: false, media: false });
  const [readDenied, setReadDenied] = useState(false);
  const changeRevertLock = (source: 'block' | 'media', locked: boolean) => { revertLocks.current[source] = locked; const combined = revertLocks.current.block || revertLocks.current.media; revertLock.current = combined; setRevertLocked(combined); onRevertLockChange?.(combined); };
  const identity = `${scope.projectId}:${scope.documentId}`;
  const owner = useRef(identity); owner.current = identity;
  const active = useRef<AbortController | null>(null);
  const live = useRef(true);
  const pageRef = useRef(page); pageRef.current = page;
  const detailRef = useRef(detail); detailRef.current = detail;
  const busyRef = useRef(busy); busyRef.current = busy;
  const closeRef = useRef(onClose); closeRef.current = onClose;

  function start(kind: 'list' | 'more' | 'detail') { active.current?.abort(); const controller = new AbortController(); active.current = controller; busyRef.current = kind; setBusy(kind); setError(''); setNotice(''); return controller; }
  const current = (controller: AbortController) => live.current && !controller.signal.aborted && active.current === controller && owner.current === identity;
  function denyOriginals(problem: ApiError) { notifyHistoryReadDenied(scope, problem); active.current?.abort(); active.current = null; busyRef.current = null; setBusy(null); setReadDenied(true); setAssetHistory(null); setRevertSelection(null); setPage(null); pageRef.current = null; setDetail(null); detailRef.current = null; setSelectedCommit(null); setSelectedParent(''); setError(apiMessage(problem)); setNotice(t('현재 읽기 권한이나 자료 위치를 확인하지 못해 이력 표시를 닫았습니다. 원래 요청의 복구 ID와 키는 보존합니다. 다시 조회해 주세요.')); }
  function failed(problem: unknown, controller: AbortController) {
    if (!current(controller)) return;
    if (problem instanceof ApiError && problem.status === 409) { setOutdated(true); setNotice(t('Git 기록이나 조회 조건이 바뀌었습니다. 기준 HEAD를 다시 조회해 주세요. 이전 목록은 유지됩니다.')); }
    if (problem instanceof ApiError && [401, 403, 404].includes(problem.status)) denyOriginals(problem);
    setError(apiMessage(problem));
  }
  function finish(controller: AbortController) { if (current(controller)) { active.current = null; busyRef.current = null; setBusy(null); } }
  async function load(more = false, older = false, initial = false) {
    const previous = pageRef.current;
    if ((!initial && revertLock.current) || busyRef.current || ((more || older) && (outdated || !previous?.has_more || !previous.head_oid || previous.next_offset === null || (more ? previous.window_exhausted : !previous.window_exhausted)))) return;
    const controller = start(more || older ? 'more' : 'list');
    if (!more && !older) { setDetail(null); detailRef.current = null; setSelectedCommit(null); setSelectedParent(''); setOutdated(false); setPage(null); pageRef.current = null; }
    try {
      const result = await readDocumentHistory(scope, { ...((more || older) && previous?.head_oid ? { head: previous.head_oid, offset: previous.next_offset!, limit: more ? Math.min(20, historyWindowMaxItems - previous.items.length) : 20 } : {}), signal: controller.signal });
      if (!current(controller)) return;
      const combined = more && previous ? appendDocumentHistory(previous, result) : documentHistoryWindow(result);
      if (older) { setDetail(null); detailRef.current = null; setSelectedCommit(null); setSelectedParent(''); }
      setReadDenied(false); setAssetHistory(null); setRevertSelection(null); setPage(combined); pageRef.current = combined;
      if (!combined.items.length) setNotice(combined.has_more ? t('이번에 확인한 커밋에는 이 문서의 변경이 없습니다. 다음 범위를 확인할 수 있습니다.') : t('조회한 Git 범위에는 이 문서의 변경 기록이 없습니다.'));
    } catch (problem) { failed(problem, controller); }
    finally { finish(controller); }
  }
  async function open(commitId: string, parent?: string) {
    const head = pageRef.current?.head_oid;
    if (revertLock.current || busyRef.current || outdated || !head) return;
    const controller = start('detail'); setAssetHistory(null); setDetail(null); detailRef.current = null;
    try { const result = await readDocumentHistoryDetail(scope, head, commitId, parent, controller.signal); if (current(controller)) { setDetail(result); detailRef.current = result; } }
    catch (problem) { failed(problem, controller); }
    finally { finish(controller); }
  }
  function select(value: DocumentHistoryCommit) {
    if (revertLock.current || busyRef.current || outdated) return;
    setAssetHistory(null); setRevertSelection(null);
    setSelectedCommit(value); setDetail(null); detailRef.current = null; setSelectedParent(''); setError('');
    if (value.parent_oids.length > 1) { setNotice(t('병합 커밋입니다. 비교할 직접 부모를 선택해 주세요.')); return; }
    setSelectedParent(value.parent_oids[0] ?? ''); void open(value.commit_oid, value.parent_oids[0]);
  }
  useEffect(() => { live.current = true; void load(false, false, true); return () => { live.current = false; active.current?.abort(); active.current = null; busyRef.current = null; }; }, [identity]);

  return <section className="document-history" role="region" aria-label={t('문서 Git 이력')} aria-busy={!!busy} data-history-document={scope.documentId} onKeyDownCapture={event => { if (event.nativeEvent.isComposing || event.nativeEvent.keyCode === 229) { if (event.key === 'Enter' || event.key === 'Escape') event.preventDefault(); event.stopPropagation(); } }}>
    <header className="history-heading"><div><p className="history-eyebrow">{t('문서의 기록')}</p><h2>{t('Git 이력')}</h2><p>{title}</p></div><button type="button" aria-label={t('Git 이력 닫기')} disabled={revertLocked} onClick={() => { if (!revertLock.current) closeRef.current(); }}>{t('닫기')}</button></header>
    <div className="history-scope"><strong>{t('Git에 기록된 버전')}</strong><p>{t('현재 저장 원문·저장하지 않은 입력과 구분합니다. 이력을 열어도 편집 내용은 바뀌지 않습니다.')}</p>{pendingCount !== null && pendingCount > 0 && <p className="history-warning">{t('원본 저장 후 Git 기록 대기 {count}건 · 아래 이력에 아직 포함되지 않습니다.', { count: pendingCount })}</p>}{editing && <p>{t('현재 편집 중인 입력은 그대로 유지됩니다.')}</p>}{page?.head_oid && <p className="history-head">{t('조회 기준 HEAD')} <code>{page.head_oid}</code></p>}</div>
    <div className="history-toolbar"><button type="button" disabled={!!busy || revertLocked} onClick={() => { void load(); }}>{t('최신 Git 이력 다시 조회')}</button><span>{t('첫 번째 부모 경로의 문서 변경만 조회합니다.')}</span></div>
    <div aria-live="polite">{busy && <p role="status" className="history-loading">{busy === 'detail' ? t('선택한 커밋의 원문을 확인하는 중…') : t('Git 기록을 확인하는 중…')}</p>}{error && <p role="alert" className="history-error">{error}</p>}{notice && <p role="status" className="history-notice">{notice}</p>}</div>
    {page && <><div className="history-coverage"><span>{t('커밋 {commits}개 확인 · 문서 변경 {changes}개 표시', { commits: page.window_scanned_commits, changes: page.items.length })}</span><span>{t('확인 범위: 첫 부모 커밋 {from}–{to}', { from: page.window_offset + (page.window_scanned_commits ? 1 : 0), to: page.window_offset + page.window_scanned_commits })}</span>{page.shallow && <strong>{t('얕은 저장소: 내려받은 범위의 이력만 확인했습니다.')}</strong>}</div><ol className="history-commits" aria-label={t('문서 변경 커밋 목록')}>{page.items.map(entry => <li key={entry.commit.commit_oid} data-history-commit={entry.commit.commit_oid}><button type="button" className="history-commit" disabled={!!busy || outdated || revertLocked} aria-pressed={selectedCommit?.commit_oid === entry.commit.commit_oid} onClick={() => select(entry.commit)}><span className="history-commit-top"><strong>{entry.commit.subject || t('제목 없는 커밋')}</strong><code>{entry.commit.commit_oid.slice(0, 12)}</code></span><span>{date(entry.commit.committed_at)} · {entry.commit.author_name || t('작성자 없음')}{entry.commit.parent_oids.length > 1 ? t(' · 병합 커밋') : !entry.commit.parent_oids.length ? t(' · 최초 커밋') : ''}</span>{entry.path_changed && <span className="history-path">{entry.before_path ?? t('문서 없음')} → {entry.after_path ?? t('문서 없음')}</span>}</button></li>)}</ol>{page.has_more && (page.window_exhausted ? <div className="history-window-limit"><p>{t('이 화면의 표시 범위에 도달했습니다. 같은 HEAD에서 더 오래된 범위로 이동할 수 있습니다. 현재 커밋 목록과 상세는 새 범위로 바뀝니다.')}</p><button type="button" className="history-more" disabled={!!busy || outdated || revertLocked} onClick={() => { void load(false, true); }}>{t('더 오래된 커밋 범위로 이동')}</button></div> : <button type="button" className="history-more" disabled={!!busy || outdated || revertLocked} onClick={() => { void load(true); }}>{t('이전 커밋 범위 더 확인')}</button>)}{!page.has_more && <p className="history-end">{page.shallow ? t('내려받은 이력 범위의 끝입니다.') : t('선택한 첫 부모 경로의 끝까지 확인했습니다.')}</p>}</>}
    {selectedCommit && selectedCommit.parent_oids.length > 0 && <label className="history-parent">{t('비교할 직접 부모')}<select aria-label={t('비교할 직접 부모')} value={selectedParent} disabled={!!busy || outdated || revertLocked} onChange={event => { const parent = event.target.value; if (revertLock.current || outdated || !selectedCommit.parent_oids.includes(parent)) return; setSelectedParent(parent); void open(selectedCommit.commit_oid, parent); }}><option value="" disabled>{t('비교할 부모를 선택해 주세요')}</option>{selectedCommit.parent_oids.map((parent, index) => <option value={parent} key={parent}>{t('{n}번째 부모 · {parent}', { n: index + 1, parent })}</option>)}</select></label>}
    {detail && <section className="history-detail" role="region" aria-label={t('선택 커밋의 문서 변경')} data-history-detail={detail.commit.commit_oid}><header><p className="history-eyebrow">{t('선택한 기록')}</p><h3>{detail.commit.subject || t('제목 없는 커밋')}</h3><p>{date(detail.commit.committed_at)} · {detail.commit.author_name}</p><code className="history-oid">{detail.commit.commit_oid}</code></header><details className="history-message" open><summary>{t('변경 이유와 전체 커밋 메시지')}</summary><pre>{detail.commit.message}</pre></details>{!detail.commit.parent_oids.length && <p className="history-root">{t('최초 커밋입니다. 문서가 없던 상태와 비교합니다.')}</p>}{detail.path_changed && <p className="history-path-change">{t('문서 경로: {before} → {after}', { before: detail.before?.path ?? t('문서 없음'), after: detail.after?.path ?? t('문서 없음') })}</p>}
      {!!detail.metadata_changes.length && <section className="history-metadata" aria-label={t('문서 정보 변경')}><h3>{t('문서 정보')}</h3>{detail.metadata_changes.map(change => <div className="history-field" key={change.field}><h4>{metadataNames[change.field] ?? change.field}</h4><div className="history-pair"><div className="history-version history-version-before"><h5>{t('변경 전')}</h5><pre>{json(change.before)}</pre></div><div className="history-version history-version-after"><h5>{t('변경 후')}</h5><pre>{json(change.after)}</pre></div></div></div>)}</section>}
      <section className="history-block-changes" aria-label={t('고정 블록 ID별 변경')}><h3>{t('블록 변경')}</h3>{detail.block_changes.length ? detail.block_changes.map(change => <article className="history-block-change" key={change.block_id} data-history-block={change.block_id}><header><code>{change.block_id}</code><div className="history-change-kinds">{change.changes.map(kind => <span key={kind}>{names[kind]}</span>)}</div></header><div className="history-pair"><VersionBlock block={change.before} side="before" /><VersionBlock block={change.after} side="after" /></div>{(['before', 'after'] as const).map(side => { const block = change[side]; const commit = side === 'before' ? detail.parent_oid : detail.commit.commit_oid; return block?.kind === 'gd-media' && /^asset_[A-Za-z0-9][A-Za-z0-9_-]*$/.test(block.attrs.asset ?? '') && commit ? <button type="button" key={side} data-asset-history-id={block.attrs.asset} data-asset-history-version={side} disabled={revertLocked || !!busy || outdated} onClick={() => setAssetHistory({ assetId: block.attrs.asset, initial: { head: detail.head_oid, commit } })}>{side === 'before' ? t('변경 전 이 버전 미디어 Git 이력') : t('변경 후 이 버전 미디어 Git 이력')}</button> : null; })}{revertAccess && <div className="history-revert-entry"><button type="button" disabled={revertLocked || !!busy || outdated} onClick={() => { if (!revertLock.current) setRevertSelection({ history: detail, blockId: change.block_id }); }}>{t('이 블록의 본문 변경 취소 검토')}</button>{blockHistoryRevertEligibility(detail, change.block_id) && <p>{blockHistoryRevertReason(blockHistoryRevertEligibility(detail, change.block_id))}</p>}</div>}</article>) : <p>{t('고정 블록의 변경은 없습니다. 전체 원문과 Git diff에서 기타 구문 변경을 확인할 수 있습니다.')}</p>}</section>
      <details className="history-full-source"><summary>{t('과거 전체 Markdown 원문')}</summary><div className="history-pair"><div className="history-version history-version-before"><h4>{t('변경 전 전체 원문')}</h4>{detail.before ? <><p>{detail.before.path}</p><pre aria-label={t('변경 전 전체 Markdown 원문')}>{detail.before.source}</pre></> : <p>{t('문서가 없었습니다.')}</p>}</div><div className="history-version history-version-after"><h4>{t('변경 후 전체 원문')}</h4>{detail.after ? <><p>{detail.after.path}</p><pre aria-label={t('변경 후 전체 Markdown 원문')}>{detail.after.source}</pre></> : <p>{t('문서가 없습니다.')}</p>}</div></div></details><details className="history-raw-diff"><summary>{t('원시 Git diff')}</summary><pre aria-label={t('원시 Git diff')}>{detail.raw_diff || t('원문 차이가 없습니다.')}</pre></details>
    </section>}
    {revertAccess && !readDenied && <BlockHistoryRevertPanel scope={scope} selection={revertSelection} access={{ ...revertAccess, canWrite: () => !revertLocks.current.media && revertAccess.canWrite() }} onLockChange={locked => changeRevertLock('block', locked)} onReadDenied={denyOriginals} onClose={() => setRevertSelection(null)} onApplied={() => { setOutdated(true); setNotice(t('블록 본문 취소가 원본에 저장됐습니다. 아래 이력은 적용 전 기준입니다. 최신 Git 기록은 직접 다시 조회해 주세요.')); }} />}
    {assetHistory && <AssetHistoryPanel key={`${identity}:${assetHistory.assetId}:${assetHistory.initial.commit}`} scope={{ projectId: scope.projectId, assetId: assetHistory.assetId }} initial={assetHistory.initial} editing={editing} canWrite={() => !revertLocks.current.block && (revertAccess?.canWrite() ?? !editing)} onRevertLockChange={locked => changeRevertLock('media', locked)} canRead={() => !readDenied && (revertAccess?.canRead() ?? true)} verifyRead={async signal => { await readMediaHistoryRevertObservation(scope, scope.documentId, signal); }} onClose={() => setAssetHistory(null)} />}
    <footer className="history-exclusions">{page && <p>{t('표시 한도: 문서 변경 100개 · 확인 커밋 2000개. 조회 한도: 한 번에 커밋 최대 {commits}개 · 문서 {docKib}KiB · Git 객체 총 {objectMib}MiB · {seconds}초', { commits: page.limits.max_page_commits, docKib: page.limits.max_document_bytes / 1024, objectMib: page.limits.max_request_object_bytes / 1048576, seconds: page.limits.request_timeout_seconds })}</p>}<p>{t('블록 ID 없는 구문은 전체 원문과 원시 diff로 확인합니다.')}</p><p>{t('시트 셀·미디어 파일의 과거 버전과 복원은 이 화면의 조회 범위에 포함하지 않습니다. 변경 취소는 지원하는 기존 텍스트 블록 한 개의 본문만 별도로 검토합니다.')}</p></footer>
  </section>;
}
