import { useEffect, useRef, useState } from 'react';
import { apiMessage } from './apiError';
import { isComposing } from './editor';
import { historyReadDeniedEvent, historyReadDenialMatches, notifyHistoryReadDenied } from './historyReadAccess';
import {
  appendReferencePage, groupReferenceItems, referenceDefaultLimit, referenceFailureKind, referenceHeading, referenceInput, referenceKindNames, referenceOpenTarget, referenceSelectionLabel, referenceStateNames, referenceTarget, referenceTargetKindNames, runReferenceQuery,
  type ReferenceDirection, type ReferenceItem, type ReferenceQueryResult, type ReferenceScope, type ReferenceTarget,
} from './references';
import { resolveSearch, searchBlockedEvent, validatedSearchHref, type ResolveResult, type SearchReference } from './search';
import './references-panel.css';
import { t } from './i18n';

export type ReferenceSelection = { blockId?: string | null; rowId?: string | null; columnId?: string | null };
type Busy = 'list' | 'more' | 'resolve' | null;
type Failure = { kind: 'denied' | 'changed' | 'source' | 'other'; message: string } | null;
const blockedMessage = t('편집 중인 입력과 요청을 유지했습니다. 편집을 저장하거나 취소한 뒤 다시 열어 주세요.');
const emptyText: Record<ReferenceDirection, string> = { incoming: t('이 자료를 참조하는 곳이 없습니다.'), outgoing: t('이 자료가 참조하는 곳이 없습니다.') };

export default function ReferencesPanel({ scope, base, title, selection = null, editing = false, navigate, canRead, onClose }: {
  scope: ReferenceScope; base: ReferenceTarget; title: string; selection?: ReferenceSelection | null; editing?: boolean;
  navigate: (url: string) => boolean | void; canRead?: () => boolean; onClose: () => void;
}) {
  const [direction, setDirection] = useState<ReferenceDirection>('incoming');
  const [selectionOnly, setSelectionOnly] = useState(false);
  const [page, setPage] = useState<ReferenceQueryResult | null>(null); const pageRef = useRef(page); pageRef.current = page;
  const [busy, setBusy] = useState<Busy>(null); const [failure, setFailure] = useState<Failure>(null); const [notice, setNotice] = useState('');
  const [resolution, setResolution] = useState<{ result: ResolveResult; href: string } | null>(null);
  const [reload, setReload] = useState(0);
  const selectionLabel = referenceSelectionLabel(base, selection);
  const target = referenceTarget(base, selection, selectionOnly && !!selectionLabel);
  const identity = `${scope.projectId}:${JSON.stringify(target)}:${direction}`;
  const owner = useRef(identity); owner.current = identity;
  const active = useRef<AbortController | null>(null); const live = useRef(false);
  const closeRef = useRef(onClose); closeRef.current = onClose; const readRef = useRef(canRead); readRef.current = canRead;
  const composing = useRef(false);

  function begin(kind: Busy) { active.current?.abort(); const controller = new AbortController(); active.current = controller; setBusy(kind); setFailure(null); setNotice(''); setResolution(null); return controller; }
  const current = (controller: AbortController, id: string) => live.current && active.current === controller && !controller.signal.aborted && owner.current === id;
  function fail(problem: unknown, controller: AbortController, id: string) {
    if (!current(controller, id)) return;
    const kind = referenceFailureKind(problem);
    if (kind === 'denied') {
      // Revoke the displayed list; this is not permission proof and leaves editors and drafts alone.
      active.current = null; setBusy(null); setPage(null); notifyHistoryReadDenied(scope, problem); closeRef.current(); return;
    }
    setBusy(null);
    if (kind === 'source') setFailure({ kind, message: t('참조 목록을 만들 수 없는 원문이 있습니다. ') + apiMessage(problem) });
    else if (kind === 'changed') setFailure({ kind, message: t('읽는 동안 원본이 변경됐습니다. 이전 목록은 이전 기준으로 유지됩니다. 다시 읽어 주세요.') });
    else setFailure({ kind, message: apiMessage(problem) });
  }

  useEffect(() => {
    live.current = true;
    const denied = (event: Event) => { if (historyReadDenialMatches(event, scope)) closeRef.current(); };
    window.addEventListener(historyReadDeniedEvent, denied);
    return () => { live.current = false; active.current?.abort(); window.removeEventListener(historyReadDeniedEvent, denied); };
  }, [scope.projectId]);

  useEffect(() => {
    // A new target or direction replaces the old list; a late answer for the old one is dropped by `current`.
    const id = identity; setPage(null); pageRef.current = null;
    if (readRef.current && !readRef.current()) { closeRef.current(); return; }
    const controller = begin('list');
    let input; try { input = referenceInput(target, direction); } catch (problem) { fail(problem, controller, id); return; }
    runReferenceQuery(scope, input, controller.signal).then(value => { if (current(controller, id)) { setPage(value); setBusy(null); } }).catch(problem => fail(problem, controller, id));
    return () => { controller.abort(); };
  }, [identity, reload]);

  async function more() {
    const previous = pageRef.current; if (!previous?.has_more || !previous.next_cursor || busy) return;
    const id = identity; const controller = begin('more');
    try {
      const next = await runReferenceQuery(scope, referenceInput(target, direction, referenceDefaultLimit, previous.next_cursor), controller.signal);
      if (current(controller, id)) { setPage(appendReferencePage(previous, next)); setBusy(null); }
    } catch (problem) { fail(problem, controller, id); }
  }
  function move(href: string) {
    let blocked = false; const mark = () => { blocked = true; };
    window.addEventListener(searchBlockedEvent, mark);
    let result: boolean | void;
    try { result = navigate(href); } finally { window.removeEventListener(searchBlockedEvent, mark); }
    if (blocked || result === false) { setNotice(blockedMessage); return false; }
    return true;
  }
  async function open(item: ReferenceItem) {
    if (busy) return;
    const reference: SearchReference | null = referenceOpenTarget(direction, item); if (!reference) return;
    const id = identity; const controller = begin('resolve'); const archived = direction === 'incoming' ? item.source_group === 'archived' : item.target_state === 'archived';
    try {
      const result = await resolveSearch(scope, reference, controller.signal);
      if (!current(controller, id)) return;
      const href = validatedSearchHref(scope, result, reference);
      setBusy(null);
      if (result.stale || result.moved || result.status !== 'current' || result.archived !== archived) setResolution({ result, href });
      else move(href);
    } catch (problem) { fail(problem, controller, id); }
  }
  function key(event: React.KeyboardEvent) {
    if (event.key !== 'Escape') return;
    if (composing.current || isComposing(event.nativeEvent)) { event.stopPropagation(); return; }
    event.preventDefault(); event.stopPropagation(); closeRef.current();
  }
  const groups = page ? groupReferenceItems(page.items) : [];
  const directionName = direction === 'incoming' ? t('이 자료를 참조하는 곳') : t('이 자료가 참조하는 곳');
  return <section className="document-history references-panel" aria-label={t('참조')} aria-busy={!!busy} data-reference-panel data-direction={direction} onKeyDown={key}
    onCompositionStart={() => { composing.current = true; }} onCompositionEnd={() => { composing.current = false; }}>
    <header className="history-heading"><div><p className="history-eyebrow">{t('읽기 전용 · 저장된 원본에서 계산')}</p><h2>{t('참조')}</h2><p>{title}</p></div><button type="button" onClick={() => closeRef.current()}>{t('닫기')}</button></header>
    <div className="history-scope references-scope"><p>{t('링크·삽입·셀 참조·연결 자료를 고정 ID로 찾습니다. 목록은 원문을 대신하지 않으며 이 화면은 편집 입력과 저장 상태를 바꾸지 않습니다.')}</p>{editing && <p>{t('편집 중에는 항목을 열어도 이동이 막힐 수 있습니다.')}</p>}</div>
    <div className="references-controls">
      <div role="group" aria-label={t('참조 방향')} className="references-direction">
        <button type="button" aria-pressed={direction === 'incoming'} disabled={busy === 'resolve'} onClick={() => { if (direction !== 'incoming') setDirection('incoming'); }}>{t('이 자료를 참조하는 곳')}</button>
        <button type="button" aria-pressed={direction === 'outgoing'} disabled={busy === 'resolve'} onClick={() => { if (direction !== 'outgoing') setDirection('outgoing'); }}>{t('이 자료가 참조하는 곳')}</button>
      </div>
      {selectionLabel && <label className="references-selection"><input type="checkbox" checked={selectionOnly} disabled={busy === 'resolve'} onChange={event => setSelectionOnly(event.target.checked)} />{t('선택 위치만 ({label})', { label: selectionLabel })}</label>}
    </div>
    <div className="references-messages" aria-live="polite">
      {busy === 'list' && <p role="status">{t('참조를 불러오는 중…')}</p>}{busy === 'more' && <p role="status">{t('다음 참조를 불러오는 중…')}</p>}{busy === 'resolve' && <p role="status">{t('항목의 현재 위치를 확인하는 중…')}</p>}
      {notice && <p role="status" className="references-notice">{notice}</p>}
      {failure && <div role="alert" className={`references-failure references-failure-${failure.kind}`}><p>{failure.message}</p><button type="button" onClick={() => setReload(value => value + 1)} disabled={!!busy}>{t('다시 읽기')}</button></div>}
    </div>
    {resolution && <section className="references-resolution" aria-label={t('참조 이후 변경된 위치')}><h3>{resolution.result.moved ? t('자료의 위치가 이동했습니다.') : resolution.result.archived ? t('자료가 보관 상태입니다.') : t('참조 이후 원본이 변경됐습니다.')}</h3><p>{t('목록의 발췌는 읽은 시점의 것입니다. 최신 위치를 열어 확인해 주세요.')}</p><strong>{resolution.result.label}</strong><button type="button" disabled={!!busy} onClick={() => { if (move(resolution.href)) setResolution(null); }}>{t('최신 위치 열기')}</button></section>}
    {page && <div className="references-results" aria-label={directionName}>
      <div className="references-counts" role="status"><strong>{t('전체 {total}개 중 {shown}개 표시', { total: page.total_count, shown: page.returned_count })}</strong><span>{t('현재 {current}개 · 보관 {archived}개', { current: page.current_count, archived: page.archived_count })}</span></div>
      {page.total_count === 0 && !failure && <p className="references-empty">{emptyText[direction]}</p>}
      {groups.map(group => <section className="references-group" key={group.kind} aria-label={referenceKindNames[group.kind]} data-reference-kind={group.kind}>
        <h3>{referenceKindNames[group.kind]} <span>{group.items.length}/{page.counts_by_kind[group.kind] ?? group.items.length}</span></h3>
        <ul>{group.items.map(item => {
          const openable = referenceOpenTarget(direction, item) !== null; const heading = referenceHeading(direction, item);
          const state = direction === 'incoming' ? (item.source_group === 'archived' ? t('보관됨') : '') : item.target_state === 'current' ? '' : referenceStateNames[item.target_state];
          return <li className="references-item" key={`${item.kind}/${item.source.resource_id}/${item.source.block_id ?? ''}/${item.source.row_id ?? ''}/${item.source.column_id ?? ''}/${item.target_id}`} data-reference-state={item.target_state} data-source-id={item.source.resource_id}>
            <div className="references-item-meta"><span>{referenceTargetKindNames[(direction === 'incoming' ? item.source : item.target ?? item.source).target_kind]}</span>{state && <span className="references-state">{state}</span>}{item.count >= 2 && <span>{t('{count}회 사용', { count: item.count })}</span>}</div>
            {openable ? <button type="button" className="references-open" disabled={!!busy} aria-label={t('참조 열기: {heading}', { heading })} onClick={() => { void open(item); }}><strong>{heading}</strong><span aria-hidden="true">↗</span></button> : <div className="references-missing"><strong>{t('대상을 찾을 수 없음')}</strong><code>{item.target_id}</code></div>}
            {direction === 'outgoing' && <p className="references-origin">{t('출처: {title}', { title: item.source_title })}</p>}
            {item.excerpt && <p className="references-excerpt">{item.excerpt}</p>}
          </li>;
        })}</ul>
      </section>)}
      {page.has_more && <button type="button" className="history-more" disabled={!!busy} onClick={() => { void more(); }}>{t('더 보기')}</button>}
    </div>}
  </section>;
}
