import { webcrypto } from 'node:crypto';
import { act, createElement, StrictMode } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { revertView, selected as revertSelection } from './blockHistoryRevert.testFixtures';
import { readBlockHistoryRevertHint } from './blockHistoryRevert';
import DocumentHistoryPanel from './DocumentHistoryPanel';
import { detail, head, list, parent, response, scope, side } from './documentHistory.testFixtures';
import { settle, shown } from './settle.testFixtures';

let container: HTMLDivElement; let root: Root;
beforeEach(() => { vi.stubGlobal('crypto', webcrypto); vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true); container = document.createElement('div'); document.body.append(container); root = createRoot(container); });
afterEach(async () => { await act(async () => root.unmount()); container.remove(); sessionStorage.clear(); vi.unstubAllGlobals(); });
async function render(owner = scope) { await act(async () => root.render(createElement(DocumentHistoryPanel, { key: owner.projectId + owner.documentId, scope: owner, title: '현재 제목', pendingCount: 2, editing: true, onClose: vi.fn() }))); }
function button(name: string) { return [...container.querySelectorAll<HTMLButtonElement>('button')].find(item => item.textContent === name)!; }
async function click(name: string) { await shown(() => button(name)); await act(async () => button(name).click()); }
function fetcher(custom?: (url: string, options: RequestInit) => Promise<Response> | undefined) { const mock = vi.fn(async (url: string, options: RequestInit) => custom?.(url, options) ?? response(url.includes('local-session') ? { token: 'history-panel-session' } : url.includes('/history/') ? detail({ parent_oid: new URL(url, 'https://parkd.invalid').searchParams.get('parent_oid') ?? parent }) : list())); vi.stubGlobal('fetch', mock); return mock; }
async function selectParent(value = parent) { await act(async () => { const select = container.querySelector<HTMLSelectElement>('[aria-label="비교할 직접 부모"]')!; select.value = value; select.dispatchEvent(new Event('change', { bubbles: true })); }); await settle(); }
describe('document history read-only panel', () => {
  it('requires an explicit merge parent before fetching or showing comparison data', async () => {
    const mock = fetcher(); await render();
    const commitButton = container.querySelector<HTMLButtonElement>('.history-commit')!; await act(async () => commitButton.click());
    expect(mock.mock.calls.filter(([url]) => url.includes('/history/'))).toHaveLength(0); expect(container.textContent).toContain('비교할 직접 부모를 선택');
    await selectParent(side); expect(mock.mock.calls.at(-1)![0]).toContain('parent_oid=' + side); expect(container.textContent).toContain('체력 100'); expect(container.textContent).toContain('체력 120'); expect(container.textContent).toContain('비용 001 미정 보존');
    expect(container.querySelector('[contenteditable], textarea')).toBeNull(); expect(mock.mock.calls.every(([, options]) => options.method === 'GET' && !options.body)).toBe(true);
  });
  it('keeps pending saved and dirty input separate from pinned committed versions', async () => { fetcher(); await render(); expect(container.textContent).toContain('Git에 기록된 버전'); expect(container.textContent).toContain('Git 기록 대기 2건'); expect(container.textContent).toContain('편집 중인 입력은 그대로'); expect(container.textContent).toContain(head); });
  it('loads normally when StrictMode replays the initial effect', async () => { fetcher(); await act(async () => root.render(createElement(StrictMode, null, createElement(DocumentHistoryPanel, { scope, title: '현재 제목', pendingCount: 0, editing: false, onClose: vi.fn() })))); expect(container.querySelector('.history-commit')).not.toBeNull(); expect(container.querySelector('[aria-busy="true"]')).toBeNull(); });
  it.each([403, 404])('clears retained historical original data after a current %s and permits explicit retry', async deniedStatus => {
    let denied = false; fetcher(url => denied && url.includes('/history') ? Promise.resolve(response({ detail: { message: '현재 읽기 권한 없음' } }, deniedStatus)) : undefined);
    await render(); await act(async () => container.querySelector<HTMLButtonElement>('.history-commit')!.click()); await selectParent(); expect(container.textContent).toContain('체력 100');
    denied = true; await selectParent(side); expect(container.textContent).not.toContain('체력 100'); expect(container.querySelector('[data-history-detail]')).toBeNull(); expect(container.querySelector('.history-commits')).toBeNull(); expect(container.textContent).toContain('읽기 권한');
    denied = false; await click('최신 Git 이력 다시 조회'); expect(container.querySelector('.history-commits')).not.toBeNull();
  });
  it('ignores a delayed original after changing document or project owner', async () => {
    let deliver: ((value: Response) => void) | undefined; fetcher(url => url.includes('/history/') ? new Promise<Response>(resolve => { deliver = resolve; }) : url.includes('proj_' + '2'.repeat(32)) ? Promise.resolve(response(list({ project_id: 'proj_' + '2'.repeat(32), document_id: 'doc_second', items: [], scanned_commits: 0 }))) : undefined);
    await render(); await act(async () => container.querySelector<HTMLButtonElement>('.history-commit')!.click()); await act(async () => { const select = container.querySelector<HTMLSelectElement>('select')!; select.value = parent; select.dispatchEvent(new Event('change', { bubbles: true })); });
    await render({ ...scope, projectId: 'proj_' + '2'.repeat(32), documentId: 'doc_second' }); await act(async () => deliver!(response(detail()))); await settle(); expect(container.textContent).not.toContain('체력 100'); expect(container.querySelector('[data-history-detail]')).toBeNull();
  });
  it('closes without publishing a delayed response or retaining original data in browser storage', async () => {
    let deliver: ((value: Response) => void) | undefined; const set = vi.spyOn(Storage.prototype, 'setItem'); fetcher(url => url.includes('/history/') ? new Promise<Response>(resolve => { deliver = resolve; }) : undefined);
    await render(); await act(async () => container.querySelector<HTMLButtonElement>('.history-commit')!.click()); await act(async () => { const select = container.querySelector<HTMLSelectElement>('select')!; select.value = parent; select.dispatchEvent(new Event('change', { bubbles: true })); });
    await act(async () => root.render(null)); await act(async () => deliver!(response(detail()))); expect(container.textContent).toBe(''); expect(set).not.toHaveBeenCalled();
  });
  it('replaces a bounded commit window by explicit older-range GET at the same HEAD', async () => {
    const mock = fetcher(url => {
      if (!/\/history(?:\?|$)/.test(url)) return undefined; const offset = Number(new URL(url, 'https://parkd.invalid').searchParams.get('offset'));
      return Promise.resolve(response(list({ offset, scanned_commits: 100, next_offset: offset + 100, has_more: true, items: Array.from({ length: 20 }, (_, index) => ({ ...list().items[0], commit: { ...list().items[0].commit, commit_oid: (offset + index + 1).toString(16).padStart(40, '0') } })) })));
    });
    await render(); for (let page = 0; page < 4; page++) await click('이전 커밋 범위 더 확인'); expect(container.querySelectorAll('[data-history-commit]')).toHaveLength(100); expect(container.textContent).toContain('표시 범위에 도달'); expect(container.textContent).not.toContain('끝까지 확인'); await click('더 오래된 커밋 범위로 이동'); expect(container.querySelectorAll('[data-history-commit]')).toHaveLength(20); expect(mock.mock.calls.at(-1)![0]).toContain('offset=500'); expect(mock.mock.calls.at(-1)![0]).toContain('head_oid=' + head);
  });
  it.each([403, 404])('a child undo %s clears all parent historical originals while preserving the pending action hint', async status => {
    const chosen = revertSelection(); fetcher((url, options) => {
      if (url.includes('/history-reverts/')) return Promise.resolve(response({ detail: { message: '현재 읽기 권한 없음' } }, status));
      if (/\/history-reverts(?:\?|$)/.test(url)) return Promise.resolve(response(revertView({ request_id: JSON.parse(options.body as string).request_id })));
      if (url.includes('/history/')) return Promise.resolve(response(chosen.history));
      if (/\/history(?:\?|$)/.test(url)) return Promise.resolve(response(list({ items: list().items.map(item => ({ ...item, commit: chosen.history.commit })) })));
      return undefined;
    });
    await act(async () => root.render(createElement(DocumentHistoryPanel, { scope, title: '현재 제목', pendingCount: 0, editing: false, onClose: vi.fn(), revertAccess: { currentDigest: () => revertView().preview.source_digest, canRead: () => true, canWrite: () => true } }))); await settle();
    await act(async () => container.querySelector<HTMLButtonElement>('.history-commit')!.click()); await settle(); await click('이 블록의 본문 변경 취소 검토'); await click('현재 저장 원문으로 취소 변경안 준비'); await settle(); expect(container.textContent).toContain('체력 100'); await click('검토한 블록 본문 변경 취소 적용'); await settle();
    expect(container.querySelector('[data-history-detail]')).toBeNull(); expect(container.querySelector('.history-commits')).toBeNull(); expect(container.querySelector('.block-history-revert')).toBeNull(); expect(container.textContent).not.toContain('체력 100'); expect(readBlockHistoryRevertHint(scope)?.pending?.action).toBe('apply');
  });

});
