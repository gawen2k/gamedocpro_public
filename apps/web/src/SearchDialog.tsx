import { useEffect, useRef, useState, type FormEvent } from 'react';
import { ApiError, apiMessage } from './apiError';
import { isComposing } from './editor';
import GitMessageSearchResults from './GitMessageSearchResults';
import { appendGitMessagePage, gitMessageSearchInput, readGitMessageSource, runGitMessageSearch, type GitMessageSearchHit, type GitMessageSearchResult, type GitMessageSourceView } from './gitMessageSearch';
import { appendSearchPage, matchedFieldLabel, rebuildSearch, resolveSearch, runSearch, searchBlockedEvent, searchInput, searchKindNames, snippetParts, validatedSearchHref, type ResolveResult, type SearchHit, type SearchKind, type SearchResult, type SearchScope } from './search';
import { t } from './i18n';
import './search-dialog.css';

const states: Record<string, string> = { idea: t('아이디어'), draft: t('초안'), review: t('검토 중'), approved: t('확정'), archived: t('보관됨') };
type Busy = 'search' | 'more' | 'resolve' | 'rebuild' | 'source' | null;
const blockedMessage = t('입력과 요청을 유지했습니다. 검색을 닫고 편집을 저장하거나 취소해 주세요. 저장 결과가 불확실한 요청은 같은 요청으로 다시 확인해 주세요.');

export default function SearchDialog({ scope, projectName, initialDomain, onClose, navigate }: { scope: SearchScope; projectName?: string; initialDomain?: 'current' | 'git'; onClose: () => void; navigate: (url: string) => boolean }) {
  const [query, setQuery] = useState(''); const [kind, setKind] = useState<SearchKind | ''>(''); const [archived, setArchived] = useState(true); const [limit, setLimit] = useState(20);
  const [page, setPage] = useState<SearchResult | null>(null); const [error, setError] = useState(''); const [notice, setNotice] = useState(''); const [busy, setBusy] = useState<Busy>(null); const [outdated, setOutdated] = useState(false);
  const [domain, setDomain] = useState<'current' | 'git'>(initialDomain ?? 'current');
  const [gitPage, setGitPage] = useState<GitMessageSearchResult | null>(null); const [gitHit, setGitHit] = useState<GitMessageSearchHit | null>(null); const [gitSource, setGitSource] = useState<GitMessageSourceView | null>(null);
  const [resolution, setResolution] = useState<{ result: ResolveResult; href: string; hit: SearchHit; groupChanged: boolean } | null>(null);
  const dialog = useRef<HTMLDialogElement>(null); const input = useRef<HTMLInputElement>(null); const composing = useRef(false); const active = useRef<AbortController | null>(null); const pending = useRef(false);
  const closeRef = useRef(onClose); closeRef.current = onClose;
  const scopeIdentity = `${scope.projectId}`; const currentScope = useRef(scopeIdentity); currentScope.current = scopeIdentity;
  useEffect(() => {
    const blocked = () => setNotice(blockedMessage);
    window.addEventListener(searchBlockedEvent, blocked);
    return () => window.removeEventListener(searchBlockedEvent, blocked);
  }, []);
  useEffect(() => {
    const previous = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    if (dialog.current?.showModal) dialog.current.showModal(); else dialog.current?.setAttribute('open', '');
    input.current?.focus();
    return () => { active.current?.abort(); dialog.current?.close?.(); if (previous?.isConnected) previous.focus(); };
  }, []);
  useEffect(() => {
    setGitPage(null); setGitHit(null); setGitSource(null);
    active.current?.abort(); pending.current = false; composing.current = false; setQuery(''); setKind(''); setArchived(true); setLimit(20); setPage(null); setDomain('current'); setResolution(null); setBusy(null); setError(''); setNotice(''); setOutdated(false);
  }, [scope.projectId]);
  function invalidate() { active.current?.abort(); active.current = null; pending.current = false; setBusy(null); setPage(null); setGitPage(null); setGitHit(null); setGitSource(null); setResolution(null); setError(''); setNotice(''); setOutdated(false); }
  function begin(next: Busy) { active.current?.abort(); const controller = new AbortController(); active.current = controller; pending.current = true; setBusy(next); setError(''); setNotice(''); setResolution(null); return controller; }
  function finish(controller: AbortController) { if (!controller.signal.aborted && active.current === controller) { pending.current = false; setBusy(null); } }
  function current(controller: AbortController) { return !controller.signal.aborted && active.current === controller && currentScope.current === scopeIdentity; }
  function gitFailure(problem: unknown) {
    setGitHit(null); setGitSource(null);
    if (problem instanceof ApiError && [401, 403, 404].includes(problem.status)) setGitPage(null);
    if (problem instanceof ApiError && [409, 412].includes(problem.status)) setOutdated(true);
    setError(apiMessage(problem));
  }
  async function search(more = false) {
    if (composing.current || pending.current) return;
    const prior = domain === 'git' ? gitPage : page;
    let body;
    const cursor = more ? prior?.next_cursor ?? undefined : undefined;
    try { body = domain === 'git' ? gitMessageSearchInput(query, limit, cursor) : searchInput(query, kind, archived, limit, cursor); } catch (problem) { setError(apiMessage(problem)); return; }
    if (more && (!prior?.has_more || !prior.next_cursor || outdated)) return;
    const previous = page; const previousGit = gitPage; const controller = begin(more ? 'more' : 'search');
    setGitHit(null); setGitSource(null);
    if (!more) { setPage(null); setGitPage(null); setOutdated(false); }
    try {
      if (domain === 'git') { const next = await runGitMessageSearch(scope, body, controller.signal); if (current(controller)) setGitPage(more && previousGit ? appendGitMessagePage(previousGit, next) : next); }
      else { const next = await runSearch(scope, body, controller.signal); if (current(controller)) setPage(more && previous ? appendSearchPage(previous, next) : next); }
    }
    catch (problem) { if (current(controller)) { if (domain === 'git') gitFailure(problem); else { if (problem instanceof ApiError && problem.status === 412) setOutdated(true); setError(apiMessage(problem)); } } }
    finally { finish(controller); }
  }
  async function rebuild() {
    if (pending.current || composing.current || domain !== 'current') return;
    const controller = begin('rebuild');
    try {
      const rebuilt = await rebuildSearch(scope, controller.signal);
      if (!current(controller)) return;
      setNotice(rebuilt.cache.reason ?? t('검색 목록을 다시 만들었습니다.'));
      if (query.trim()) { const fresh = await runSearch(scope, searchInput(query, kind, archived, limit), controller.signal); if (current(controller)) { setPage(fresh); setOutdated(false); } }
      else { setPage(null); setOutdated(false); }
    } catch (problem) { if (current(controller)) setError(apiMessage(problem)); }
    finally { finish(controller); }
  }
  function move(href: string) {
    if (!navigate(href)) { setNotice(blockedMessage); return false; }
    return true;
  }
  async function open(hit: SearchHit) {
    if (pending.current || composing.current) return;
    const controller = begin('resolve');
    try {
      const result = await resolveSearch(scope, hit.reference, controller.signal);
      if (!current(controller)) return;
      const href = validatedSearchHref(scope, result, hit.reference);
      const groupChanged = result.archived !== (hit.group === 'archived');
      if (result.stale || result.moved || result.status !== 'current' || groupChanged) setResolution({ result, href, hit, groupChanged });
      else move(href);
    } catch (problem) { if (current(controller)) setError(apiMessage(problem)); }
    finally { finish(controller); }
  }
  async function openGitSource(hit: GitMessageSearchHit) {
    if (pending.current || composing.current) return;
    const controller = begin('source'); setGitHit(hit); setGitSource(null);
    try { const value = await readGitMessageSource(scope, hit.reference, controller.signal); if (current(controller)) setGitSource(value); }
    catch (problem) { if (current(controller)) gitFailure(problem); }
    finally { finish(controller); }
  }
  function backToResults() {
    if (composing.current) return;
    active.current?.abort(); active.current = null; pending.current = false; setBusy(null); setGitHit(null); setGitSource(null); setError('');
  }
  function submit(event: FormEvent) { event.preventDefault(); void search(); }
  const locked = busy === 'resolve' || busy === 'rebuild' || busy === 'source';
  const groups = [{ name: t('현재 자료'), key: 'current' as const }, { name: t('보관 자료'), key: 'archived' as const }];
  return <dialog ref={dialog} className="project-search-dialog" role="dialog" aria-modal="true" aria-labelledby="project-search-title" aria-describedby="project-search-scope" onCancel={event => { event.preventDefault(); if (!composing.current) closeRef.current(); }}
    onCompositionStart={() => { composing.current = true; }} onCompositionEnd={() => { composing.current = false; }} onKeyDownCapture={event => {
      if ((composing.current || isComposing(event.nativeEvent)) && (['Enter', 'Escape'].includes(event.key) || event.ctrlKey || event.metaKey)) { event.stopPropagation(); if (event.key === 'Enter' || event.key === 'Escape') event.preventDefault(); return; }
      if (event.key === 'Escape') { event.preventDefault(); event.stopPropagation(); closeRef.current(); }
    }}>
    <header className="search-heading"><div><p className="search-eyebrow">{projectName || t('현재 프로젝트')}</p><h1 id="project-search-title">{t('프로젝트 검색')}</h1></div><button type="button" className="search-close" aria-label={t('검색 닫기')} onClick={() => { if (!composing.current) closeRef.current(); }}>×</button></header>
    <p id="project-search-scope" className="search-scope">{domain === 'git' ? t('현재 프로젝트의 로컬 Git 커밋 메시지에서 찾습니다. 합쳐진 브랜치의 기록을 포함하며 저장 전 입력과 Git에 기록되지 않은 변경은 포함하지 않습니다.') : t('저장된 현재 자료에서 찾습니다. 저장하지 않은 입력과 Git 과거 이력은 검색에 포함하지 않습니다.')}</p>
    <form className="search-form" onSubmit={submit}><label className="search-query-label"><span className="search-sr-only">{t('검색어')}</span><input ref={input} aria-label={t('검색어')} type="search" value={query} maxLength={512} disabled={locked} placeholder={t('강화, 몬스터 이름, 미디어 설명…')} autoComplete="off" onChange={event => { invalidate(); setQuery(event.target.value); }} /></label><button className="search-primary" disabled={!!busy || !query.trim()}>{t('검색')}</button></form>
    <div className="search-filters"><label>{t('검색 범위')}<select aria-label={t('검색 범위')} value={domain} disabled={locked} onChange={event => { if (composing.current) return; invalidate(); setDomain(event.target.value === 'git' ? 'git' : 'current'); }}><option value="current">{t('현재 자료')}</option><option value="git">{t('Git 커밋 메시지')}</option></select></label>{domain === 'current' && <label>{t('검색 종류')}<select aria-label={t('검색 종류')} value={kind} disabled={locked} onChange={event => { invalidate(); setKind(event.target.value as SearchKind | ''); }}><option value="">{t('모든 자료')}</option>{Object.entries(searchKindNames).map(([value, label]) => <option value={value} key={value}>{label}</option>)}</select></label>}<label>{t('한 번에 표시할 결과')}<select aria-label={t('검색 페이지 크기')} value={limit} disabled={locked} onChange={event => { invalidate(); setLimit(Number(event.target.value)); }}><option value={20}>{t('{count}개', { count: 20 })}</option><option value={50}>{t('{count}개', { count: 50 })}</option><option value={100}>{t('{count}개', { count: 100 })}</option></select></label>{domain === 'current' && <label className="search-check"><input type="checkbox" checked={archived} disabled={locked} onChange={event => { invalidate(); setArchived(event.target.checked); }} />{t('보관 자료 포함')}</label>}</div>
    <div className="search-messages" aria-live="polite">{busy && <p role="status">{busy === 'source' ? t('검색 당시의 Git 커밋 메시지를 확인하는 중…') : busy === 'resolve' ? t('결과의 현재 위치를 확인하는 중…') : busy === 'rebuild' ? t('검색 목록을 다시 만드는 중…') : domain === 'git' ? t('Git 커밋 메시지를 찾는 중…') : t('저장된 자료를 찾는 중…')}</p>}{notice && <p role="status" className="search-notice">{notice}</p>}{error && <p role="alert" className="search-error">{error}</p>}{outdated && <p className="search-warning">{t('검색 이후 대상이 변경됐습니다. 이전 결과를 보존했습니다. 다시 검색해 주세요.')}</p>}</div>
    {resolution && <section className="search-resolution" aria-label={t('검색 이후 변경된 결과')}><h2>{resolution.result.moved ? t('자료의 위치가 이동했습니다.') : resolution.groupChanged && !resolution.result.stale ? t('자료의 보관 상태가 변경됐습니다.') : t('검색 이후 원본이 변경됐습니다.')}</h2><p>{t('검색 당시 발췌는 그대로 유지합니다. 최신 위치의 자료를 열어 확인해 주세요.')}</p><strong>{resolution.result.label}</strong>{resolution.result.stale && <p>{t('내용도 변경됐습니다.')}</p>}{resolution.groupChanged && <p>{t('검색 당시: {before} · 최신 자료: {after}', { before: resolution.hit.group === 'archived' ? t('보관 자료') : t('현재 자료'), after: resolution.result.archived ? t('보관 자료') : t('현재 자료') })}</p>}<button className="search-primary" disabled={!!busy} onClick={() => { move(resolution.href); }}>{t('최신 위치 열기')}</button></section>}
    {domain === 'current' && <div className="search-results" aria-label={t('프로젝트 검색 결과')} aria-busy={!!busy}>{page ? <><div className="search-counts" role="status"><strong>{t('전체 {total}개 중 {shown}개 표시', { total: page.total_count, shown: page.items.length })}</strong><span>{t('현재 {current}개 · 보관 {archived}개', { current: page.current_count, archived: page.archived_count })}</span></div>{page.cache.state === 'limited' && <p className="search-warning">{page.cache.reason || t('검색 기능의 일부가 제한되어 있습니다.')}</p>}{page.total_count === 0 && <div className="search-empty"><strong>{t('일치하는 저장 자료가 없습니다.')}</strong><p>{t('다른 표현이나 종류로 다시 찾아보세요.')}</p></div>}{groups.map(group => { const items = page.items.filter(item => item.group === group.key); return !!items.length && <section className={`search-group search-group-${group.key}`} key={group.key} aria-label={group.name}><h2>{group.name}</h2><ul>{items.map(hit => <li className="search-result-card" key={`${hit.kind}/${hit.resource_id}/${hit.reference.block_id ?? ''}/${hit.reference.row_id ?? ''}/${hit.reference.column_id ?? ''}`} data-search-kind={hit.kind} data-resource-id={hit.resource_id} data-block-id={hit.reference.block_id ?? undefined} data-row-id={hit.reference.row_id ?? undefined} data-column-id={hit.reference.column_id ?? undefined}><div className="search-result-meta"><span>{searchKindNames[hit.kind]}</span><span>{states[hit.status] ?? hit.status}</span><span>{matchedFieldLabel(hit.matched_field)}</span></div><button type="button" className="search-result-open" aria-label={t('{kind} 결과 열기: {title}', { kind: searchKindNames[hit.kind], title: hit.title })} disabled={!!busy} onClick={() => { void open(hit); }}><strong>{hit.title}</strong><span aria-hidden="true">↗</span></button><p className="search-snippet">{snippetParts(hit.snippet, page.query).map((part, index) => part.matched ? <mark key={index}>{part.text}</mark> : <span key={index}>{part.text}</span>)}</p></li>)}</ul></section>; })}{page.has_more && <button className="search-more" disabled={!!busy || outdated || !page.next_cursor} onClick={() => { void search(true); }}>{t('검색 결과 더 보기')}</button>}</> : !busy && !error && <div className="search-empty"><span aria-hidden="true">⌕</span><strong>{t('기획의 연결을 찾아보세요.')}</strong><p>{t('문서·시트 값·미디어 설명과 저장된 보기를 함께 찾습니다.')}</p></div>}</div>}
    {domain === 'git' && <GitMessageSearchResults page={gitPage} hit={gitHit} source={gitSource} busy={!!busy} outdated={outdated} hasError={!!error} onOpen={hit => { void openGitSource(hit); }} onMore={() => { void search(true); }} onBack={backToResults} />}
    <footer className="search-footer"><span>{t('검색은 원본과 Git을 변경하지 않습니다.')}</span>{domain === 'current' && <button disabled={!!busy} onClick={() => { void rebuild(); }}>{t('검색 인덱스 다시 만들기')}</button>}</footer>
  </dialog>;
}
