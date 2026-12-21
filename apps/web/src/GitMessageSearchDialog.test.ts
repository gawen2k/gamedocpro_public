import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, createElement } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import SearchDialog from './SearchDialog';
import { messageHead as head, messagePage, messageScope as scope, messageSource } from './gitMessageSearch.testFixtures';
import { stubProjectFetch } from './testFetch';

let container: HTMLDivElement; let root: Root;
beforeEach(() => { vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true); container = document.createElement('div'); document.body.append(container); root = createRoot(container); });
afterEach(async () => { await act(async () => root.unmount()); container.remove(); vi.unstubAllGlobals(); });
const response = (value: unknown, status = 200) => new Response(JSON.stringify(value), { status });
function button(name: string) { return [...container.querySelectorAll<HTMLButtonElement>('button')].find(element => element.textContent === name || element.getAttribute('aria-label') === name)!; }
async function range(value: string) { await act(async () => { const element = container.querySelector<HTMLSelectElement>('[aria-label="검색 범위"]')!; element.value = value; element.dispatchEvent(new Event('change', { bubbles: true })); }); }
async function input(value: string) { await act(async () => { const element = container.querySelector<HTMLInputElement>('[aria-label="검색어"]')!; Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!.call(element, value); element.dispatchEvent(new Event('input', { bubbles: true })); }); }
async function submit() { await act(async () => { container.querySelector('form')!.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true })); }); }
async function render() { const navigate = vi.fn(); const onClose = vi.fn(); await act(async () => root.render(createElement(SearchDialog, { scope, navigate, onClose }))); await range('git'); await input('강화'); return { navigate, onClose }; }

describe('Git message separate search scope and source protection', () => {
  it.each([401, 403, 404, 409, 412])('keeps inert full message and clears or retains old results correctly after source failure %s', async status => {
    let reads = 0; const fetcher = vi.fn(async (url: string) => /\/source(?:\?|$)/.test(url) ? ++reads === 1 ? response(messageSource) : response({ detail: { message: '현재 Git 메시지를 확인해 주세요.' } }, status) : response(messagePage)); stubProjectFetch(fetcher);
    const { navigate } = await render(); expect(container.querySelector('[aria-label="검색 종류"]')).toBeNull(); expect(button('검색 인덱스 다시 만들기')).toBeUndefined();
    await submit(); expect(container.textContent).toContain('<img'); expect(container.querySelector('img,script,iframe')).toBeNull();
    await act(async () => button(`Git 커밋 메시지 열기: ${head}`).click());
    expect(container.querySelector('[aria-label="Git 커밋 메시지 전체"]')?.textContent).toBe(messageSource.commit.message); expect(navigate).not.toHaveBeenCalled(); expect(container.querySelector('img,script,iframe')).toBeNull();
    await act(async () => button('검색 결과로').click()); await act(async () => button(`Git 커밋 메시지 열기: ${head}`).click());
    expect(container.querySelector('[aria-label="Git 커밋 메시지 전체"]')).toBeNull(); expect(container.querySelectorAll('[data-commit-oid]')).toHaveLength(status >= 409 ? 1 : 0);
    expect(container.querySelector<HTMLInputElement>('[aria-label="검색어"]')!.value).toBe('강화'); expect(fetcher.mock.calls.some(([url]) => /\/(resolve|documents|search\/rebuild)/.test(url))).toBe(false);
  });
  it('preserves earlier pages and disables continuation after a HEAD change', async () => {
    stubProjectFetch(vi.fn().mockResolvedValueOnce(response({ ...messagePage, total_count: 2, has_more: true, next_cursor: 'next' })).mockResolvedValueOnce(response({ detail: { message: 'Git HEAD 변경' } }, 412)));
    await render(); await submit(); await act(async () => button('검색 결과 더 보기').click());
    expect(container.querySelectorAll('[data-commit-oid]')).toHaveLength(1); expect(button('검색 결과 더 보기').disabled).toBe(true); expect(container.textContent).toContain('이전 결과를 보존');
  });
  it('keeps search and close inactive during Korean composition and explicitly shows shallow coverage', async () => {
    const fetcher = vi.fn().mockResolvedValue(response({ ...messagePage, shallow: true })); stubProjectFetch(fetcher); const { onClose } = await render();
    const element = container.querySelector('[aria-label="검색어"]')!;
    await act(async () => { element.dispatchEvent(new CompositionEvent('compositionstart', { bubbles: true })); element.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', isComposing: true, bubbles: true })); });
    await submit(); expect(fetcher).not.toHaveBeenCalled(); expect(onClose).not.toHaveBeenCalled();
    await act(async () => element.dispatchEvent(new CompositionEvent('compositionend', { bubbles: true }))); await submit(); expect(container.textContent).toContain('더 오래된 이력은 포함하지 않습니다.');
  });
  it.each(['scope', 'project', 'close'])('aborts a pending source and ignores a late message after %s changes', async change => {
    let deliver: ((value: Response) => void) | undefined; let signal: AbortSignal | undefined;
    stubProjectFetch(vi.fn((url: string, options: RequestInit) => { if (/\/search(?:\?|$)/.test(url)) return Promise.resolve(response(messagePage)); signal = options.signal as AbortSignal; return new Promise<Response>(resolve => { deliver = resolve; }); }));
    await render(); await submit(); await act(async () => button(`Git 커밋 메시지 열기: ${head}`).click());
    if (change === 'scope') { await act(async () => button('검색 결과로').click()); await range('current'); }
    else await act(async () => root.render(change === 'close' ? createElement('span', null, 'closed') : createElement(SearchDialog, { scope: { ...scope, projectId: 'proj_other' }, navigate: vi.fn(), onClose: vi.fn() })));
    expect(signal?.aborted).toBe(true); await act(async () => deliver!(response(messageSource)));
    expect(container.querySelector('[aria-label="Git 커밋 메시지 전체"]')).toBeNull(); expect(container.querySelectorAll('[data-commit-oid]')).toHaveLength(0);
  });
});
