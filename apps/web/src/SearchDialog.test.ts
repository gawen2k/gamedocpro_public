import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, createElement } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import SearchDialog from './SearchDialog';
import type { SearchResult, ResolveResult } from './search';
import { stubProjectFetch } from './testFetch';

const scope = { projectId: 'project_one' }; const digest = 'a'.repeat(64);
const reference: SearchResult['items'][number]['reference'] = { target_kind: 'block', resource_id: 'doc_one', block_id: 'blk_one', row_id: null, column_id: null, observed_digest: digest, digest_scope: 'block' };
const result: SearchResult = { query: '강화', items: [{ kind: 'block', resource_id: 'doc_one', sheet_id: null, block_id: 'blk_one', row_id: null, column_id: null, title: '강화 기획', module: 'combat', status: 'draft', group: 'current', matched_field: 'body', snippet: '<img src=x onerror=attack()> 강화  두 칸', observed_digest: digest, digest_scope: 'block', reference }], total_count: 1, returned_count: 1, current_count: 1, archived_count: 0, has_more: false, next_cursor: null, manifest_digest: digest, query_digest: 'b'.repeat(64), generation: 1, cache: { state: 'ready', index_version: '1', indexed_count: 1, fts5: true, korean_2gram: true, reason: null } };
const resolved: ResolveResult = { target: reference, href: '/p/project_one/docs/doc_one?block=blk_one', label: '강화 기획', current_digest: digest, observed_digest: digest, digest_scope: 'block', status: 'current', stale: false, moved: false, archived: false, generation: 1, document_redirects: [] };
let container: HTMLDivElement; let root: Root;
beforeEach(() => { vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true); container = document.createElement('div'); document.body.append(container); root = createRoot(container); });
afterEach(async () => { await act(async () => root.unmount()); container.remove(); vi.unstubAllGlobals(); });
function response(body: unknown, status = 200) { return new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } }); }
function button(name: string) { return [...container.querySelectorAll<HTMLButtonElement>('button')].find(element => element.textContent === name || element.getAttribute('aria-label') === name)!; }
async function input(value: string) { await act(async () => { const element = container.querySelector<HTMLInputElement>('[aria-label="검색어"]')!; Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!.call(element, value); element.dispatchEvent(new Event('input', { bubbles: true })); }); }
async function submit() { await act(async () => { container.querySelector('form')!.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true })); }); }
async function searchScope(value: 'current' | 'git') { await act(async () => { const element = container.querySelector<HTMLSelectElement>('[aria-label="검색 범위"]')!; element.value = value; element.dispatchEvent(new Event('change', { bubbles: true })); }); }
async function render(navigate = vi.fn().mockReturnValue(true), onClose = vi.fn()) { await act(async () => root.render(createElement(SearchDialog, { scope, navigate, onClose }))); return { navigate, onClose }; }

describe('project search dialog source and navigation protection', () => {
  it('focuses search while mounted and returns focus to the opener without touching the underlying input', async () => {
    const opener = document.createElement('button'); const editor = document.createElement('textarea'); editor.value = '저장하지 않은 원문'; document.body.append(opener, editor); opener.focus();
    try {
      await render(); expect(document.activeElement).toBe(container.querySelector('[aria-label="검색어"]')); expect(editor.value).toBe('저장하지 않은 원문');
      await act(async () => root.render(createElement('span', null, 'closed')));
      expect(document.activeElement).toBe(opener); expect(editor.value).toBe('저장하지 않은 원문');
    } finally { opener.remove(); editor.remove(); }
  });
  it('renders unsafe-looking excerpts as React text and keeps the search input and results when dirty navigation is blocked', async () => {
    const fetcher = vi.fn(async (url: string, _options: RequestInit) => response(/\/resolve(?:\?|$)/.test(url) ? resolved : result));
    stubProjectFetch(fetcher);
    const navigate = vi.fn().mockReturnValue(false); await render(navigate); await input('강화'); await submit();
    expect(container.querySelector('img, script, iframe')).toBeNull(); expect(container.textContent).toContain('<img src=x onerror=attack()>');
    await act(async () => button('문서 블록 결과 열기: 강화 기획').click());
    expect(navigate).toHaveBeenCalledWith(resolved.href); expect(container.textContent).toContain('편집을 저장하거나 취소');
    expect(container.querySelector('[data-block-id="blk_one"]')).not.toBeNull();
    expect(container.querySelector<HTMLInputElement>('[aria-label="검색어"]')!.value).toBe('강화');
  });
  it('offers only the current originals and Git commit message ranges', async () => {
    await render();
    expect([...container.querySelectorAll<HTMLOptionElement>('[aria-label="검색 범위"] option')].map(option => option.value)).toEqual(['current', 'git']);
  });
  it('requires explicit latest-location opening after a moved and stale result while preserving the original excerpt', async () => {
    const moved = { ...resolved, target: { ...reference, resource_id: 'doc_new', observed_digest: 'c'.repeat(64) }, href: '/p/project_one/docs/doc_new?block=blk_one', status: 'moved', moved: true, stale: true, current_digest: 'c'.repeat(64) };
    stubProjectFetch(vi.fn(async (url: string) => response(/\/resolve(?:\?|$)/.test(url) ? moved : result))); const { navigate } = await render(); await input('강화'); await submit();
    await act(async () => button('문서 블록 결과 열기: 강화 기획').click());
    expect(navigate).not.toHaveBeenCalled(); expect(container.textContent).toContain('자료의 위치가 이동'); expect(container.textContent).toContain('내용도 변경'); expect(container.textContent).toContain(result.items[0].snippet);
    await act(async () => button('최신 위치 열기').click()); expect(navigate).toHaveBeenCalledWith(moved.href);
  });
  it('requires explicit opening when only the parent archive group changed despite an unchanged block digest', async () => {
    const archived = { ...resolved, archived: true, stale: false, moved: false, status: 'current' };
    stubProjectFetch(vi.fn(async (url: string) => response(/\/resolve(?:\?|$)/.test(url) ? archived : result))); const { navigate } = await render(); await input('강화'); await submit();
    await act(async () => button('문서 블록 결과 열기: 강화 기획').click());
    expect(navigate).not.toHaveBeenCalled(); expect(container.textContent).toContain('자료의 보관 상태가 변경'); expect(container.textContent).toContain('검색 당시: 현재 자료 · 최신 자료: 보관 자료'); expect(container.textContent).toContain(result.items[0].snippet);
    await act(async () => button('최신 위치 열기').click()); expect(navigate).toHaveBeenCalledWith(resolved.href);
  });
  it('does not search or close during Korean composition, then allows Enter and Escape after composition', async () => {
    const fetcher = vi.fn(async (_url: string) => response(result)); stubProjectFetch(fetcher); const { onClose } = await render(); await input('강화'); const element = container.querySelector<HTMLInputElement>('[aria-label="검색어"]')!;
    await act(async () => { element.dispatchEvent(new CompositionEvent('compositionstart', { bubbles: true })); element.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', isComposing: true, bubbles: true })); });
    await submit(); expect(fetcher).not.toHaveBeenCalled(); expect(onClose).not.toHaveBeenCalled();
    await act(async () => element.dispatchEvent(new CompositionEvent('compositionend', { bubbles: true }))); await submit(); expect(fetcher).toHaveBeenCalledOnce();
    expect(fetcher.mock.calls[0][0]).toContain('/search');
    await act(async () => element.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }))); expect(onClose).toHaveBeenCalledOnce();
  });
  it('aborts old searches and never shows a late response after the query or project changes', async () => {
    let deliver: ((response: Response) => void) | undefined; let signal: AbortSignal | undefined;
    const fetcher = vi.fn((_url: string, options: RequestInit) => {
      signal = options.signal as AbortSignal;
      return new Promise<Response>(resolve => { deliver = resolve; });
    }); stubProjectFetch(fetcher);
    await render(); await input('강화'); await submit();
    await input('숙소'); expect(signal?.aborted).toBe(true);
    await act(async () => deliver!(response(result)));
    expect(container.querySelector('[data-block-id="blk_one"]')).toBeNull();
    await input('강화'); await submit();
    const previousSignal = signal;
    await act(async () => root.render(createElement(SearchDialog, { scope: { ...scope, projectId: 'project_two' }, navigate: vi.fn().mockReturnValue(true), onClose: vi.fn() })));
    expect(previousSignal?.aborted).toBe(true);
    await act(async () => deliver!(response(result)));
    expect(container.querySelector<HTMLInputElement>('[aria-label="검색어"]')!.value).toBe(''); expect(container.querySelector('[data-block-id="blk_one"]')).toBeNull();
  });
  it('aborts a request when its search range changes and ignores its late result', async () => {
    let deliver: ((value: Response) => void) | undefined; let signal: AbortSignal | undefined;
    const fetcher = vi.fn((_url: string, options: RequestInit) => {
      signal = options.signal as AbortSignal;
      return new Promise<Response>(resolve => { deliver = resolve; });
    }); stubProjectFetch(fetcher);
    await render(); await input('강화'); await submit(); await searchScope('git');
    expect(signal?.aborted).toBe(true);
    await act(async () => deliver!(response(result)));
    expect(container.querySelector('[data-block-id="blk_one"]')).toBeNull();
    expect(container.querySelector('[aria-label="검색 종류"]')).toBeNull();
  });
  it('keeps earlier results separate and blocks continuation when a later page is stale', async () => {
    const first = { ...result, total_count: 2, current_count: 2, has_more: true, next_cursor: 'cursor' };
    const fetcher = vi.fn().mockResolvedValueOnce(response(first)).mockResolvedValueOnce(response({ detail: { message: '원본 manifest가 변경됐습니다.' } }, 412)); stubProjectFetch(fetcher);
    await render(); await input('강화'); await submit(); await act(async () => button('검색 결과 더 보기').click());
    expect(container.querySelectorAll('[data-block-id="blk_one"]')).toHaveLength(1); expect(button('검색 결과 더 보기').disabled).toBe(true); expect(container.textContent).toContain('이전 결과를 보존');
  });
  it('rebuilds only after an explicit action and refreshes the same current query without mutating source requests', async () => {
    const fetcher = vi.fn(async (url: string) => response(/\/search\/rebuild(?:\?|$)/.test(url) ? { cache: { ...result.cache, state: 'rebuilt' }, manifest_digest: digest, generation: 1 } : result)); stubProjectFetch(fetcher);
    await render(); expect(fetcher).not.toHaveBeenCalled(); await input('강화'); await submit(); await act(async () => button('검색 인덱스 다시 만들기').click());
    expect(fetcher.mock.calls.map(([url]) => url.split('?')[0])).toEqual(['/api/v1/projects/project_one/search', '/api/v1/projects/project_one/search/rebuild', '/api/v1/projects/project_one/search']);
    expect(container.textContent).toContain('검색 목록을 다시 만들었습니다.'); expect(container.querySelector('[data-block-id="blk_one"]')).not.toBeNull();
  });
});
