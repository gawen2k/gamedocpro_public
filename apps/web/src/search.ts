import { ApiError } from './apiError';
import { t } from './i18n';
import { documentRoute, workspaceRoute, workspaceRequest } from './workspace';
import { sheetRoute, sheetUrl } from './sheet';
import { assetRoute, mediaRoute } from './media';
import { viewRoute, viewUrl } from './views';
import type { ResolveInput, ResolveResult, SearchInput, SearchReference, SearchResult, SearchRebuildInput, SearchRebuildResult } from '../../../packages/contracts/http-types';
export type { ResolveResult, SearchHit, SearchInput, SearchReference, SearchResult, SearchRebuildResult } from '../../../packages/contracts/http-types';

export type SearchScope = { projectId: string };
export const searchKindNames = { doc: t('문서'), block: t('문서 블록'), sheet: t('시트'), row: t('행'), cell: t('셀'), asset: t('미디어'), view: t('저장된 보기', undefined, 'kind') };
export type SearchKind = keyof typeof searchKindNames;
export function matchedFieldLabel(field: string): string {
  const fields: Record<string, string> = { title: t('제목'), body: t('본문·사용 맥락'), summary: t('요약'), aliases: t('별칭'), tags: t('태그'), description: t('설명'), context: t('사용 맥락'), value: t('셀 값'), values: t('행의 셀 값'), label: t('열 이름'), column_label: t('열 이름'), columns: t('열 설명'), column_description: t('열 설명') };
  if (field.startsWith('cell:')) return t('행의 셀 값');
  if (/^column:[^:]+:label$/.test(field)) return t('열 이름');
  if (/^column:[^:]+:description$/.test(field)) return t('열 설명');
  return fields[field] ?? t('일치한 부분');
}
export const searchOpenEvent = 'gdp:open-search';
export const searchBlockedEvent = 'gdp:search-navigation-blocked';
export function validSearchScope(value: unknown): value is SearchScope {
  if (!value || typeof value !== 'object') return false;
  const scope = value as Partial<SearchScope>;
  return typeof scope.projectId === 'string' && /^[a-z]+_[A-Za-z0-9][A-Za-z0-9_-]*$/.test(scope.projectId);
}
export function projectSearchScope(path: string, search: string): SearchScope | null {
  const existing = workspaceRoute(path, search) ?? sheetRoute(path, search) ?? mediaRoute(path) ?? viewRoute(path);
  if (existing) return { projectId: existing.projectId };
  const match = /^\/p\/([^/]+)$/.exec(path);
  if (!match) return null;
  try { const scope = { projectId: decodeURIComponent(match[1]) }; return validSearchScope(scope) ? scope : null; }
  catch { return null; }
}
export type SearchDomain = 'current' | 'git';
/** Opens project search; `domain` preselects the search range (e.g. Git commit messages). */
export function openProjectSearch(scope: SearchScope, projectName?: string, domain?: SearchDomain) {
  window.dispatchEvent(new CustomEvent(searchOpenEvent, { detail: { projectId: scope.projectId, projectName, ...(domain ? { domain } : {}) } }));
}
export function searchInput(query: string, kind: SearchKind | '', includeArchived: boolean, limit: number, cursor?: string): SearchInput {
  const text = query.trim();
  if (!text) throw new Error(t('검색어를 입력해 주세요.'));
  if ([...text].length > 256) throw new Error(t('검색어는 256자까지 입력해 주세요.'));
  if (!Number.isInteger(limit) || limit < 1 || limit > 100) throw new Error(t('한 번에 표시할 결과 수를 확인해 주세요.'));
  return { query: text, ...(kind ? { kinds: [kind] } : {}), archive: includeArchived ? 'current_first' : 'current_only', limit, ...(cursor ? { cursor } : {}) };
}
export function runSearch(scope: SearchScope, input: SearchInput, signal?: AbortSignal): Promise<SearchResult> {
  return workspaceRequest<SearchResult>(scope, '/search', { ticket: { key: crypto.randomUUID(), body: input }, signal });
}
export function resolveSearch(scope: SearchScope, reference: SearchReference, signal?: AbortSignal): Promise<ResolveResult> {
  const input: ResolveInput = { reference };
  return workspaceRequest<ResolveResult>(scope, '/resolve', { ticket: { key: crypto.randomUUID(), body: input }, signal });
}
export function rebuildSearch(scope: SearchScope, signal?: AbortSignal): Promise<SearchRebuildResult> {
  const input: SearchRebuildInput = {};
  return workspaceRequest<SearchRebuildResult>(scope, '/search/rebuild', { ticket: { key: crypto.randomUUID(), body: input }, signal });
}
export function validatedSearchHref(scope: SearchScope, resolved: ResolveResult, requested: SearchReference): string {
  const target = resolved.target; const href = resolved.href;
  const redirects = resolved.document_redirects === undefined ? [] : resolved.document_redirects;
  const changedDocument = target.target_kind === 'doc' && requested.target_kind === 'doc' && target.resource_id !== requested.resource_id;
  if (!Array.isArray(redirects) || redirects.length > 32 || (changedDocument ? !redirects.length : !!redirects.length)) throw new ApiError(t('이전 문서의 연결 근거를 확인할 수 없습니다.'), 422);
  if (changedDocument) {
    const ids = new Set<string>(); let previous = requested.resource_id;
    if (!resolved.moved || resolved.status !== 'moved' || resolved.archived || resolved.digest_scope !== 'resource' || requested.digest_scope !== 'resource' || resolved.observed_digest !== requested.observed_digest || target.observed_digest !== resolved.current_digest || !/^[a-f0-9]{64}$/.test(resolved.current_digest)) throw new ApiError(t('이전 문서의 현재 연결 상태를 확인할 수 없습니다.'), 422);
    for (const hop of redirects) {
      if (!hop || Object.keys(hop).sort().join(',') !== 'redirect_digest,source_digest,source_id,source_status,target_id' || !/^doc_[A-Za-z0-9][A-Za-z0-9_-]*$/.test(hop.source_id) || !/^doc_[A-Za-z0-9][A-Za-z0-9_-]*$/.test(hop.target_id) || hop.source_id !== previous || ids.has(hop.source_id) || hop.source_id === hop.target_id || hop.source_status !== 'archived' || !/^[a-f0-9]{64}$/.test(hop.source_digest) || !/^[a-f0-9]{64}$/.test(hop.redirect_digest)) throw new ApiError(t('이전 문서의 연결 경로를 확인할 수 없습니다.'), 422);
      ids.add(hop.source_id); previous = hop.target_id;
    }
    if (ids.has(previous) || previous !== target.resource_id) throw new ApiError(t('이전 문서의 최종 목적지를 확인할 수 없습니다.'), 422);
  }
  if (target.target_kind !== requested.target_kind || (target.block_id ?? null) !== (requested.block_id ?? null) || (target.row_id ?? null) !== (requested.row_id ?? null) || (target.column_id ?? null) !== (requested.column_id ?? null) || (target.target_kind !== 'block' && !changedDocument && target.resource_id !== requested.resource_id)) throw new ApiError(t('검색 결과의 고정 위치가 바뀌었습니다. 다시 검색해 주세요.'), 422);
  if (typeof href !== 'string' || !href.startsWith('/p/') || href.includes('\\') || /[\u0000-\u0020\u007f]/.test(href)) throw new ApiError(t('검색 결과 주소를 확인할 수 없습니다.'), 422);
  const url = new URL(href, 'https://parkd.invalid');
  if (url.origin !== 'https://parkd.invalid' || url.hash || href.split('?')[0] !== url.pathname) throw new ApiError(t('프로젝트 밖의 검색 주소는 열 수 없습니다.'), 422);
  let expected: string;
  if (target.target_kind === 'doc' || target.target_kind === 'block') {
    const route = workspaceRoute(url.pathname, url.search);
    if (!route || route.documentId !== target.resource_id || route.blockId !== (target.block_id ?? null)) throw new ApiError(t('문서 검색 위치를 확인할 수 없습니다.'), 422);
    expected = documentRoute(scope.projectId, target.resource_id, target.block_id);
  } else if (['sheet', 'row', 'cell'].includes(target.target_kind)) {
    const route = sheetRoute(url.pathname, url.search);
    if (!route || route.sheetId !== target.resource_id || route.rowId !== (target.row_id ?? null) || route.columnId !== (target.column_id ?? null)) throw new ApiError(t('시트 검색 위치를 확인할 수 없습니다.'), 422);
    expected = sheetUrl(scope.projectId, target.resource_id, target.row_id, target.column_id);
  } else if (target.target_kind === 'asset') {
    const route = mediaRoute(url.pathname); if (!route || route.assetId !== target.resource_id) throw new ApiError(t('미디어 검색 위치를 확인할 수 없습니다.'), 422);
    expected = assetRoute(scope.projectId, target.resource_id);
  } else if (target.target_kind === 'view') {
    const route = viewRoute(url.pathname); if (!route || route.viewId !== target.resource_id) throw new ApiError(t('보기 검색 위치를 확인할 수 없습니다.'), 422);
    expected = viewUrl(scope.projectId, target.resource_id);
  } else throw new ApiError(t('지원하지 않는 검색 위치입니다.'), 422);
  const canonical = new URL(expected, 'https://parkd.invalid');
  const actualParams = [...url.searchParams].sort(([a], [b]) => a.localeCompare(b)); const expectedParams = [...canonical.searchParams].sort(([a], [b]) => a.localeCompare(b));
  if (url.pathname !== canonical.pathname || JSON.stringify(actualParams) !== JSON.stringify(expectedParams)) throw new ApiError(t('다른 프로젝트 또는 저장 공간의 검색 결과는 열 수 없습니다.'), 422);
  return expected;
}
export function appendSearchPage(previous: SearchResult, next: SearchResult): SearchResult {
  if (previous.manifest_digest !== next.manifest_digest || previous.query_digest !== next.query_digest || previous.generation !== next.generation || previous.query !== next.query) throw new ApiError(t('검색 대상이 변경됐습니다. 이전 결과를 유지했습니다. 다시 검색해 주세요.'), 412);
  const items = [...previous.items, ...next.items];
  const key = (item: SearchResult['items'][number]) => JSON.stringify([item.kind, item.resource_id, item.reference.block_id, item.reference.row_id, item.reference.column_id]);
  if (items.length > next.total_count || new Set(items.map(key)).size !== items.length) throw new ApiError(t('검색 페이지가 중복됐습니다. 이전 결과를 유지했습니다. 다시 검색해 주세요.'), 412);
  return { ...next, items, returned_count: items.length };
}
export function snippetParts(text: string, query: string): { text: string; matched: boolean }[] {
  const needle = query.trim().toLowerCase(); if (!needle) return [{ text, matched: false }];
  const lower = text.toLowerCase();
  // A case mapping can change UTF-16 length. Keep the original excerpt intact
  // instead of claiming a match at an offset from a different representation.
  if (lower.length !== text.length) return [{ text, matched: false }];
  const parts: { text: string; matched: boolean }[] = []; let start = 0; let found = lower.indexOf(needle);
  while (found >= 0) { if (found > start) parts.push({ text: text.slice(start, found), matched: false }); parts.push({ text: text.slice(found, found + needle.length), matched: true }); start = found + needle.length; found = lower.indexOf(needle, start); }
  if (start < text.length || !parts.length) parts.push({ text: text.slice(start), matched: false }); return parts;
}
