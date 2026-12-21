import { snippetParts } from './search';
import { t } from './i18n';
import type { GitMessageSearchHit, GitMessageSearchResult, GitMessageSourceView } from './gitMessageSearch';

export default function GitMessageSearchResults({ page, hit, source, busy, outdated, hasError, onOpen, onMore, onBack }: {
  page: GitMessageSearchResult | null; hit: GitMessageSearchHit | null; source: GitMessageSourceView | null;
  busy: boolean; outdated: boolean; hasError: boolean; onOpen: (hit: GitMessageSearchHit) => void; onMore: () => void; onBack: () => void;
}) {
  if (hit) return <section className="search-result-card" aria-label={t('Git 커밋 메시지 보기')} aria-busy={busy}>
    <button type="button" autoFocus onClick={onBack}>{t('검색 결과로')}</button><h2>{t('Git 커밋 메시지')}</h2>
    <p className="search-snippet">{t('커밋')} <code>{hit.commit_oid}</code></p>
    {source && <><p className="search-result-meta">{source.commit.author_name} · {new Date(source.commit.authored_at).toLocaleString()} · {t('Git에 기록됨')}</p>
      <p className="search-scope">{t('현재 프로젝트의 Git 기록을 읽기 전용으로 표시합니다.')}</p>
      <pre className="search-snippet" aria-label={t('Git 커밋 메시지 전체')} tabIndex={0}>{source.commit.message}</pre>
      <details><summary>{t('커밋 기준과 부모')}</summary><p className="search-snippet">{t('검색 기준 HEAD')} <code>{source.head_oid}</code></p>
        {source.commit.parent_oids.length ? <ul>{source.commit.parent_oids.map(parent => <li className="search-snippet" key={parent}><code>{parent}</code></li>)}</ul> : <p>{t('부모가 없는 최초 커밋입니다.')}</p>}</details>
      {source.shallow && <p className="search-warning">{t('로컬에 내려받은 일부 Git 이력에서 찾은 메시지입니다. 더 오래된 이력은 포함하지 않습니다.')}</p>}</>}
  </section>;
  return <div className="search-results" aria-label={t('Git 커밋 메시지 검색 결과')} aria-busy={busy}>{page ? <>
    <div className="search-counts" role="status"><strong>{t('전체 {total}개 중 {shown}개 표시', { total: page.total_count, shown: page.items.length })}</strong><span>{t('로컬 도달 커밋 {count}개 확인', { count: page.scanned_commits })}</span></div>
    {page.shallow && <p className="search-warning">{t('로컬에 내려받은 일부 Git 이력에서 검색했습니다. 더 오래된 이력은 포함하지 않습니다.')}</p>}
    {page.total_count === 0 && <div className="search-empty"><strong>{t('일치하는 Git 커밋 메시지가 없습니다.')}</strong><p>{t('다른 표현으로 다시 찾아보세요.')}</p></div>}
    {!!page.items.length && <section className="search-group" aria-label={t('Git에 기록된 커밋')}><ul>{page.items.map(item => <li className="search-result-card" key={item.commit_oid} data-search-kind="git_commit" data-commit-oid={item.commit_oid}>
      <div className="search-result-meta"><span>{t('Git 커밋')}</span><span>{item.author_name}</span><span>{new Date(item.authored_at).toLocaleString()}</span><span>{t('검색용 발췌')}</span></div>
      <button type="button" className="search-result-open" aria-label={t('Git 커밋 메시지 열기: {oid}', { oid: item.commit_oid })} disabled={busy} onClick={() => onOpen(item)}><strong>{item.title}</strong><span aria-hidden="true">→</span></button>
      <p className="search-snippet">{snippetParts(item.snippet, page.query).map((part, index) => part.matched ? <mark key={index}>{part.text}</mark> : <span key={index}>{part.text}</span>)}</p>
      <code className="search-snippet">{item.commit_oid}</code>
    </li>)}</ul></section>}
    {page.has_more && <button className="search-more" disabled={busy || outdated || !page.next_cursor} onClick={onMore}>{t('검색 결과 더 보기')}</button>}
  </> : !busy && !hasError && <div className="search-empty"><strong>{t('기획을 바꾼 이유를 찾아보세요.')}</strong><p>{t('Git에 기록된 커밋 제목·설명·요청 정보를 검색하고 전체 메시지를 확인할 수 있습니다.')}</p></div>}</div>;
}
