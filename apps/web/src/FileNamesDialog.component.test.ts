import { act, createElement } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import FileNamesDialog from './FileNamesDialog';

// ADR 0126: the dialog lists every rename first, saves exactly the previewed documents after the
// confirm, and offers no button while the project cannot be renamed.
const route = { projectId: 'proj_names' };
const item = { document_id: 'doc_one', title: '전투 공식', expected_digest: 'a'.repeat(64),
  from_path: 'docs/combat/doc_one.md', to_path: 'docs/combat/전투 공식--one.md' };
let container: HTMLDivElement; let root: Root;
const calls: { url: string; body: Record<string, unknown>; key: string | null }[] = [];

function json(status: number, body: unknown) { return new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } }); }
const preview = (extra: Record<string, unknown> = {}) => ({ scope: 'project', style: 'title', items: [item], total: 1, skipped: [], skipped_total: 0, blockers: [], ...extra });
beforeEach(() => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true); calls.length = 0;
  container = document.createElement('div'); document.body.append(container); root = createRoot(container);
});
afterEach(async () => { await act(async () => root.unmount()); container.remove(); vi.unstubAllGlobals(); });
function serve(previewed: Record<string, unknown>, saves: (() => Response)[] = []) {
  vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
    if (url.includes('/local-session')) return json(200, { token: 'local-token' });
    calls.push({ url, body: JSON.parse(String(init?.body)), key: new Headers(init?.headers).get('idempotency-key') });
    return url.includes('/file-names/preview') ? json(200, previewed) : saves.shift()!();
  }));
}
async function settle() { for (let step = 0; step < 6; step += 1) await act(async () => { await Promise.resolve(); }); }
async function render(documentId: string | null, onRenamed = vi.fn()) {
  await act(async () => root.render(createElement(FileNamesDialog, { route, documentId, onClose: vi.fn(), onRenamed })));
  await settle();
  return onRenamed;
}
const button = (text: string) => [...document.querySelectorAll<HTMLButtonElement>('button')].find(entry => entry.textContent === text);
const saved = () => json(200, { saved: true, committed: false, operation_id: 'op_names', document_ids: ['doc_one'] });

describe('file names dialog', () => {
  it('previews the whole project and saves exactly the previewed documents after the confirm', async () => {
    serve(preview({ total: 3 }), [saved]);
    const onRenamed = await render(null);
    expect(calls.map(call => call.body)).toEqual([{}]);
    expect(document.body.textContent).toContain('전투 공식--one.md');
    expect(document.body.textContent).toContain('지금 doc_one.md');
    expect(onRenamed).not.toHaveBeenCalled();
    await act(async () => button('1개 파일명 바꾸기')!.click()); await settle();
    expect(calls[1].body).toMatchObject({ scope: 'project', style: 'title', documents: [{ document_id: 'doc_one', expected_digest: 'a'.repeat(64) }] });
    expect(onRenamed).toHaveBeenCalledWith(expect.objectContaining({ saved: true }), 2);
  });

  it('repeats the same request after a failed answer', async () => {
    serve(preview({ scope: 'documents' }), [() => json(503, { detail: { code: 'busy', message: '잠시 뒤 다시 시도해 주세요.' } }), saved]);
    const onRenamed = await render('doc_one');
    expect(calls[0].body).toEqual({ document_ids: ['doc_one'] });
    await act(async () => button('1개 파일명 바꾸기')!.click()); await settle();
    expect(document.querySelector('[role="alert"]')!.textContent).toContain('잠시 뒤');
    await act(async () => button('1개 파일명 바꾸기')!.click()); await settle();
    expect(calls[2]).toEqual(calls[1]);
    expect(onRenamed).toHaveBeenCalledTimes(1);
  });

  it('explains what blocks the project and which documents stay, without a save button', async () => {
    serve(preview({ blockers: [{ code: 'uncommitted_changes', message: '커밋 전 변경이 있습니다.' }],
      skipped: [{ document_id: 'doc_two', title: '링크된 문서', path: 'docs/combat/doc_two.md', reason: 'relative_links', linking_document_ids: ['doc_three'] }], skipped_total: 1 }));
    await render(null);
    expect(document.querySelector('[role="alert"]')!.textContent).toContain('커밋 전 변경');
    expect(document.body.textContent).toContain('링크된 문서');
    expect(button('1개 파일명 바꾸기')).toBeUndefined();
    expect(calls).toHaveLength(1);
  });

  it('says when the names already match', async () => {
    serve(preview({ items: [], total: 0 }));
    await render('doc_one');
    expect(document.body.textContent).toContain('이미 제목과 맞습니다');
  });
});
