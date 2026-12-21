import { act, createElement } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { webcrypto } from 'node:crypto';
import type { ProjectScope } from './projectScope';
import SummaryPanel from './SummaryPanel';
import { stubProjectFetch } from './testFetch';

const scope = { projectId: 'proj_summary' };
const view = { project_id: scope.projectId, scope: 'project', module: null, state: 'stale', markdown: '<script>literal summary</script>',
  summary_digest: 'a'.repeat(64), metadata_digest: 'b'.repeat(64), manifest_digest: 'c'.repeat(64), inventory_digest: 'd'.repeat(64),
  coverage: 'partial', source_count: 2, omitted_count: 1, dependencies: [], modules: ['combat'] };
const response = (value: unknown, status = 200) => new Response(JSON.stringify(value), { status, headers: { 'Content-Type': 'application/json' } });
let container: HTMLDivElement; let root: Root;
beforeEach(() => { sessionStorage.clear(); vi.stubGlobal('crypto', webcrypto); vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true); container = document.createElement('div'); document.body.append(container); root = createRoot(container); });
afterEach(async () => { await act(async () => root.unmount()); container.remove(); vi.useRealTimers(); vi.unstubAllGlobals(); });
async function render(selected: ProjectScope = scope) { await act(async () => root.render(createElement(SummaryPanel, { scope: selected, onClose: vi.fn() }))); }
function button(name: string) { return [...container.querySelectorAll<HTMLButtonElement>('button')].find(item => item.textContent === name)!; }

describe('read-only summary panel', () => {
  it('reads only on opening and presents stale, partial and literal summary text', async () => {
    const mock = vi.fn(async () => response(view)); stubProjectFetch(mock); await render();
    expect(mock).toHaveBeenCalledOnce(); expect(container.textContent).toContain('원문 변경 · 갱신 필요'); expect(container.textContent).toContain('제외 1개');
    expect(container.textContent).toContain('<script>literal summary</script>'); expect(container.querySelector('script')).toBeNull();
    expect(button('요약 생성·갱신')).toBeUndefined(); expect(button('검토한 요약 저장')).toBeUndefined(); expect(container.querySelector('textarea, [contenteditable]')).toBeNull();
  });
  it('keeps a sibling composing input and selected File through opening and refreshing', async () => {
    stubProjectFetch(vi.fn(async () => response(view))); const input = document.createElement('textarea'); input.value = '001 한글 초안'; document.body.append(input); input.focus(); input.setSelectionRange(2, 5);
    try { await render(); await act(async () => button('최신 범위 확인').click()); expect(document.activeElement).toBe(input); expect(input.value).toBe('001 한글 초안'); expect(input.selectionStart).toBe(2); }
    finally { input.remove(); }
  });
  it('discards old scope observations and suppresses a late response', async () => {
    let resolve: ((value: Response) => void) | undefined; stubProjectFetch(vi.fn((url: string) => url.includes('proj_next') ? Promise.resolve(response({ ...view, project_id: 'proj_next' })) : new Promise<Response>(done => { resolve = done; })));
    await render(); await render({ ...scope, projectId: 'proj_next' }); await act(async () => resolve!(response({ ...view, markdown: 'old private summary' })));
    expect(container.textContent).not.toContain('old private summary');
  });
  it('clears an earlier summary on revoked access', async () => {
    let reads = 0; stubProjectFetch(vi.fn(async () => ++reads === 1 ? response(view) : response({ detail: { message: 'permission revoked' } }, 403)));
    await render(); await act(async () => button('최신 범위 확인').click()); expect(container.textContent).not.toContain('literal summary'); expect(container.querySelector('pre')).toBeNull();
  });

});
