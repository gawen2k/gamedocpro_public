import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, createElement } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { SheetAttach } from './SheetAttach';

const route = { projectId: 'project_one', documentId: 'doc_one', blockId: null };
const digest = 'a'.repeat(64); const schemaDigest = 'b'.repeat(64); const viewDigest = 'c'.repeat(64);
let container: HTMLDivElement; let root: Root;
beforeEach(() => { vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true); container = document.createElement('div'); document.body.append(container); root = createRoot(container); });
afterEach(async () => { await act(async () => root.unmount()); container.remove(); vi.unstubAllGlobals(); });
function response(body: unknown, status = 200) { return new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } }); }
async function select(label: string, value: string) {
  await act(async () => { const element = container.querySelector<HTMLSelectElement>(`select[aria-label="${label}"]`)!; element.value = value; element.dispatchEvent(new Event('change', { bubbles: true })); });
}
async function submit() { await act(async () => { container.querySelector('form')!.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true })); }); }
function fixture(mutate: (options: RequestInit) => Promise<Response>) {
  return vi.fn(async (url: string, options: RequestInit) => {
    if (url.includes('/sheet-embeds')) return mutate(options);
    if (url.includes('/ids')) return response({ ids: ['blk_issued'] });
    if (url.includes('/schema')) return response({ digest: schemaDigest, schema: { id: 'sheet_one', title: '원본 시트' } });
    if (/\/views(?:\?|$)/.test(url)) return response({ items: [{ view: { id: 'view_one', sheet_id: 'sheet_one', title: '보스 보기' }, digest: viewDigest }] });
    return response({ items: [{ id: 'sheet_one', title: '원본 시트' }] });
  });
}
async function render(saved = vi.fn().mockResolvedValue(undefined)) {
  await act(async () => root.render(createElement(SheetAttach, { route, documentId: 'doc_one', expectedDigest: digest, afterBlockId: 'blk_intro', onStateChange: vi.fn(), onSaved: saved, onCancel: vi.fn() })));
  await select('연결할 시트', 'sheet_one'); await select('연결할 보기', 'view_one'); return saved;
}

describe('document sheet reference insertion', () => {
  it('freezes reference IDs and all source digests after response loss, locks the form and retries the exact request', async () => {
    const mutation = vi.fn().mockRejectedValueOnce(new TypeError('response lost')).mockResolvedValueOnce(response({ saved: true }));
    const fetcher = fixture(mutation); vi.stubGlobal('fetch', fetcher); const saved = await render(); await submit();
    expect(container.querySelector('fieldset')!.disabled).toBe(true);
    expect([...container.querySelectorAll('button')].find(button => button.textContent === '시트 연결 취소')!.disabled).toBe(true);
    expect(container.querySelector<HTMLSelectElement>('[aria-label="연결할 시트"]')!.value).toBe('sheet_one');
    expect(container.querySelector<HTMLSelectElement>('[aria-label="연결할 보기"]')!.value).toBe('view_one');
    await submit();
    expect(mutation.mock.calls[0]).toEqual(mutation.mock.calls[1]); expect(saved).toHaveBeenCalledOnce();
    const body = JSON.parse(mutation.mock.calls[0][0].body);
    expect(body).toMatchObject({ expected_digest: digest, after_block_id: 'blk_intro', block_id: 'blk_issued', sheet_id: 'sheet_one', view_id: 'view_one', expected_schema_digest: schemaDigest, expected_view_digest: viewDigest });
    expect(body.request_id).toBeTypeOf('string'); expect(body).not.toHaveProperty('rows'); expect(body).not.toHaveProperty('body');
    expect(fetcher.mock.calls.filter(([url]) => url.includes('/ids'))).toHaveLength(1);
  });
  it('retains reference selection after a stale original and does not report a successful save', async () => {
    const mutation = vi.fn().mockResolvedValue(response({ detail: { message: '문서가 변경됐습니다.' } }, 412));
    vi.stubGlobal('fetch', fixture(mutation)); const saved = await render(); await submit();
    expect(saved).not.toHaveBeenCalled(); expect(container.querySelector('fieldset')!.disabled).toBe(false);
    expect(container.querySelector<HTMLSelectElement>('[aria-label="연결할 보기"]')!.value).toBe('view_one');
    expect(container.textContent).toContain('문서가 변경됐습니다.');
  });
  it('does not create a reference during Korean composition', async () => {
    const mutation = vi.fn().mockResolvedValue(response({ saved: true })); vi.stubGlobal('fetch', fixture(mutation)); await render();
    await act(async () => container.querySelector('form')!.dispatchEvent(new CompositionEvent('compositionstart', { bubbles: true })));
    await submit(); expect(mutation).not.toHaveBeenCalled();
    await act(async () => container.querySelector('form')!.dispatchEvent(new CompositionEvent('compositionend', { bubbles: true })));
    await submit(); expect(mutation).toHaveBeenCalledOnce();
  });
});
