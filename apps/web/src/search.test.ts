import { afterEach, describe, expect, it, vi } from 'vitest';
import { appendSearchPage, matchedFieldLabel, projectSearchScope, searchInput, snippetParts, validatedSearchHref, type ResolveResult, type SearchKind, type SearchResult } from './search';

const scope = { projectId: 'project_one' }; const digest = 'a'.repeat(64);
afterEach(() => vi.unstubAllGlobals());
function reference(kind: SearchKind): SearchResult['items'][number]['reference'] {
  return { target_kind: kind, resource_id: ['doc', 'block'].includes(kind) ? 'doc_one' : kind === 'asset' ? 'asset_one' : kind === 'view' ? 'view_one' : 'sheet_one', block_id: kind === 'block' ? 'blk_one' : null, row_id: ['row', 'cell'].includes(kind) ? 'row_one' : null, column_id: kind === 'cell' ? 'col_one' : null, observed_digest: digest, digest_scope: kind === 'block' ? 'block' : ['row', 'cell'].includes(kind) ? 'row' : kind === 'sheet' ? 'schema' : 'resource' };
}
function resolved(kind: SearchKind): ResolveResult {
  const target = reference(kind); const section = ['doc', 'block'].includes(kind) ? 'docs' : kind === 'asset' ? 'assets' : kind === 'view' ? 'views' : 'sheets';
  const params = new URLSearchParams(); if (target.block_id) params.set('block', target.block_id); if (target.row_id) params.set('row', target.row_id); if (target.column_id) params.set('col', target.column_id);
  return { target, href: `/p/project_one/${section}/${target.resource_id}${params.size ? `?${params}` : ''}`, label: '기획 원본', current_digest: digest, observed_digest: digest, digest_scope: target.digest_scope, status: 'current', stale: false, moved: false, archived: false, generation: 1, document_redirects: [] };
}
function page(id = 'doc_one'): SearchResult {
  return { query: '강화', items: [{ kind: 'doc', resource_id: id, sheet_id: null, block_id: null, row_id: null, column_id: null, title: '강화 기획', module: 'combat', status: 'draft', group: 'current', matched_field: 'body', snippet: '강화  두 칸', observed_digest: digest, digest_scope: 'resource', reference: { ...reference('doc'), resource_id: id } }], total_count: 2, returned_count: 1, current_count: 2, archived_count: 0, has_more: true, next_cursor: 'first', manifest_digest: digest, query_digest: 'b'.repeat(64), generation: 1, cache: { state: 'ready', index_version: '1', indexed_count: 2, fts5: true, korean_2gram: true, reason: null } };
}

describe('project search requests and fixed resolved locations', () => {
  it('derives only existing valid project scopes', () => {
    for (const path of ['/p/project_one', '/p/project_one/docs/doc_one', '/p/project_one/sheets/sheet_one', '/p/project_one/assets/asset_one', '/p/project_one/views/view_one']) expect(projectSearchScope(path, '')).toEqual({ projectId: 'project_one' });
    for (const path of ['/', '/projects/new', '/p/%2fescape', '/p/project_one/unknown', '/p/project_one/docs/sheet_one']) expect(projectSearchScope(path, '')).toBeNull();
  });
  it('builds a project-scoped current-source search without treating an empty kind as zero kinds', () => {
    expect(searchInput('  강화  ', '', true, 20)).toEqual({ query: '강화', archive: 'current_first', limit: 20 });
    expect(searchInput('합성', 'cell', false, 50, 'cursor')).toEqual({ query: '합성', kinds: ['cell'], archive: 'current_only', limit: 50, cursor: 'cursor' });
    expect(() => searchInput('  ', '', true, 20)).toThrow(); expect(() => searchInput('한'.repeat(257), '', true, 20)).toThrow(); expect(() => searchInput('한', '', true, 101)).toThrow();
  });
  it.each(['doc', 'block', 'sheet', 'row', 'cell', 'asset', 'view'] as const)('accepts a validated canonical %s location with the same fixed IDs and scope', kind => {
    const result = resolved(kind); expect(validatedSearchHref(scope, result, reference(kind))).toBe(result.href);
  });
  it.each(['https://evil.invalid/p/project_one/docs/doc_one', '//evil.invalid/p/project_one/docs/doc_one', '/home/user/doc_one', '/p/project_other/docs/doc_one', '/p/project_one/docs/doc_two', '/p/project_one/docs/doc_one?redirect=https://evil.invalid', '/p/project_one/docs/doc_one#script', '/p/project_one/docs/unused/../doc_one', '/p/project_one/docs/%2e%2e/docs/doc_one', '/p/project_one\\docs\\doc_one'])('rejects an unsafe or mismatched resolved address %s', href => {
    expect(() => validatedSearchHref(scope, { ...resolved('doc'), href }, reference('doc'))).toThrow();
  });
  it('permits moved block ownership while retaining its block ID and rejects another fixed target', () => {
    const result = resolved('block'); const moved = { ...result, target: { ...result.target, resource_id: 'doc_new' }, href: '/p/project_one/docs/doc_new?block=blk_one', status: 'moved' as const, moved: true };
    expect(validatedSearchHref(scope, moved, reference('block'))).toBe(moved.href);
    expect(() => validatedSearchHref(scope, { ...moved, target: { ...moved.target, block_id: 'blk_other' } }, reference('block'))).toThrow();
    expect(() => validatedSearchHref(scope, resolved('asset'), reference('doc'))).toThrow();
  });
  it('opens an archived document redirect only with a bounded continuous actual-source proof and original observation', () => {
    const result = resolved('doc'); const moved: ResolveResult = { ...result, target: { ...result.target, resource_id: 'doc_final', observed_digest: 'b'.repeat(64) }, href: '/p/project_one/docs/doc_final', current_digest: 'b'.repeat(64), moved: true, status: 'moved', stale: true, document_redirects: [{ source_id: 'doc_one', target_id: 'doc_middle', source_status: 'archived', source_digest: digest, redirect_digest: digest }, { source_id: 'doc_middle', target_id: 'doc_final', source_status: 'archived', source_digest: digest, redirect_digest: digest }] };
    expect(validatedSearchHref(scope, moved, reference('doc'))).toBe(moved.href);
    for (const patch of [{ document_redirects: [] }, { observed_digest: 'c'.repeat(64) }, { archived: true }, { moved: false }, { target: { ...moved.target, observed_digest: digest } }, { document_redirects: [...moved.document_redirects].reverse() }, { document_redirects: [moved.document_redirects[0], { ...moved.document_redirects[1], target_id: 'doc_one' }] }, { document_redirects: [{ ...moved.document_redirects[0], redirect_digest: 'bad' }, moved.document_redirects[1]] }]) expect(() => validatedSearchHref(scope, { ...moved, ...patch }, reference('doc'))).toThrow();
    expect(() => validatedSearchHref(scope, { ...resolved('block'), document_redirects: moved.document_redirects }, reference('block'))).toThrow();
    expect(() => validatedSearchHref(scope, { ...result, document_redirects: moved.document_redirects }, reference('doc'))).toThrow();
  });
});
describe('search page and inert excerpts', () => {
  it('appends only the same query snapshot and preserves both pages and accurate accumulated counts', () => {
    const first = page(); const second = { ...page('doc_two'), has_more: false, next_cursor: null }; const before = structuredClone(first);
    expect(appendSearchPage(first, second)).toMatchObject({ total_count: 2, returned_count: 2, has_more: false }); expect(first).toEqual(before);
    for (const patch of [{ manifest_digest: 'c'.repeat(64) }, { query_digest: 'd'.repeat(64) }, { generation: 2 }, { query: '숙소' }]) expect(() => appendSearchPage(first, { ...second, ...patch })).toThrow('검색 대상이 변경');
    expect(() => appendSearchPage(first, { ...page(), has_more: false, next_cursor: null })).toThrow('중복');
  });
  it('labels representative source fields including ID-based column and cell fields', () => {
    expect(matchedFieldLabel('column:col_one:label')).toBe('열 이름'); expect(matchedFieldLabel('column:col_one:description')).toBe('열 설명'); expect(matchedFieldLabel('cell:col_one')).toBe('행의 셀 값'); expect(matchedFieldLabel('aliases')).toBe('별칭');
  });
  it('labels the normalized row and schema matched fields emitted by the HTTP DTO', () => {
    expect(matchedFieldLabel('values')).toBe('행의 셀 값');
    expect(matchedFieldLabel('column_label')).toBe('열 이름');
    expect(matchedFieldLabel('column_description')).toBe('열 설명');
  });
  it('preserves malicious-looking source, Korean spacing and original case as text while marking actual matches', () => {
    const source = '<img src=x onerror=attack()> 강화  두 칸\n강화 ABC';
    const parts = snippetParts(source, '강화'); expect(parts.map(part => part.text).join('')).toBe(source); expect(parts.filter(part => part.matched).map(part => part.text)).toEqual(['강화', '강화']);
    expect(snippetParts('AbC', 'abc')).toEqual([{ text: 'AbC', matched: true }]); expect(snippetParts('강화', '')).toEqual([{ text: '강화', matched: false }]);
  });
});
