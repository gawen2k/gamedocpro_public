import { act, createElement } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import ResourceDeleteDialog, { type DeleteTarget } from './ResourceDeleteDialog';

// ADR 0120: the dialog checks first (dry run), shows refusing references or the media only the
// document used, and deletes the document with the chosen media as one save.
const route = { projectId: 'proj_delete' };
const documentTarget: DeleteTarget = { kind: 'document', id: 'doc_plan', title: '옛 기획', digest: 'a'.repeat(64) };
let container: HTMLDivElement; let root: Root;
type Call = { url: string; body: Record<string, unknown> | null };
const calls: Call[] = [];

function json(status: number, body: unknown) { return new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } }); }
function result(extra: Record<string, unknown> = {}) {
  return { saved: false, committed: false, operation_id: null, dry_run: true, deleted_document_ids: ['doc_plan'], deleted_asset_ids: [],
    unused_asset_ids: [], deleted_paths: [{ path: 'docs/story/doc_plan.md', in_head: true }], ...extra };
}
function serve(deletions: (body: Record<string, unknown>) => Response) {
  vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
    const body = typeof init?.body === 'string' ? JSON.parse(init.body) as Record<string, unknown> : null;
    calls.push({ url, body });
    if (url.includes('/local-session')) return json(200, { token: 'local-token' });
    if (url.includes('/deletions')) return deletions(body ?? {});
    const asset = /\/assets\/(asset_[a-z]+)/.exec(url);
    if (asset) return json(200, { asset: { title: asset[1] === 'asset_map' ? '숲 지도' : '보스 그림' }, digest: 'b'.repeat(64) });
    return json(404, { detail: { code: 'not_found', message: '없음' } });
  }));
}
beforeEach(() => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true); calls.length = 0;
  container = document.createElement('div'); document.body.append(container); root = createRoot(container);
});
afterEach(async () => { await act(async () => root.unmount()); container.remove(); vi.unstubAllGlobals(); });
async function render(target: DeleteTarget, onDeleted = vi.fn(), onClose = vi.fn()) {
  await act(async () => root.render(createElement(ResourceDeleteDialog, { route, target, onClose, onDeleted })));
  for (let step = 0; step < 5; step += 1) await act(async () => { await Promise.resolve(); });
  return { onDeleted, onClose };
}
const deletionCalls = () => calls.filter(call => call.url.includes('/deletions'));
const button = (text: string) => [...document.querySelectorAll<HTMLButtonElement>('button')].find(item => item.textContent === text);

describe('resource delete dialog', () => {
  it('offers the media only the document used and deletes the chosen ones in one save', async () => {
    serve(body => json(200, body.dry_run ? result({ unused_asset_ids: ['asset_map', 'asset_boss'] })
      : result({ saved: true, dry_run: false, operation_id: 'op_saved', deleted_asset_ids: ['asset_map'] })));
    const { onDeleted } = await render(documentTarget);
    const [check] = deletionCalls();
    expect(check.body).toMatchObject({ dry_run: true, documents: [{ document_id: 'doc_plan', expected_digest: 'a'.repeat(64) }], assets: [] });
    const boxes = [...document.querySelectorAll<HTMLButtonElement>('[role="checkbox"]')];
    expect(boxes.map(item => item.textContent)).toEqual(['숲 지도', '보스 그림']);
    expect(boxes.every(item => item.getAttribute('aria-checked') === 'false')).toBe(true);  // nothing is chosen for the user
    await act(async () => boxes[0].click());
    expect(boxes[0].getAttribute('aria-checked')).toBe('true');
    await act(async () => button('문서와 미디어 1개 삭제')!.click());
    const saved = deletionCalls()[1];
    expect(saved.body).toMatchObject({ documents: [{ document_id: 'doc_plan' }], assets: [{ asset_id: 'asset_map' }] });
    expect(saved.body).not.toHaveProperty('dry_run');
    expect(onDeleted).toHaveBeenCalledWith(expect.objectContaining({ saved: true, deleted_asset_ids: ['asset_map'] }));
  });

  it('shows the references that refuse the delete and offers no delete button', async () => {
    serve(() => json(409, { detail: { code: 'document_referenced', message: '다른 곳에서 고정 ID로 참조하는 문서는 지울 수 없습니다.', details: {
      document_ids: ['doc_plan'], total: 1, references_complete: true,
      references: [{ resource_id: 'doc_other', title: '전투 개요', block_id: 'blk_link', kind: 'link', target_id: 'doc_plan' }] } } }));
    await render(documentTarget);
    const alert = document.querySelector('[role="alert"]')!;
    expect(alert.textContent).toContain('참조하는 문서는 지울 수 없습니다');
    expect(alert.textContent).toContain('전투 개요');
    expect(alert.textContent).toContain('링크 · blk_link');
    expect(button('문서 삭제')).toBeUndefined();
    expect(deletionCalls()).toHaveLength(1);
  });

  it('warns that never-committed media cannot come back from Git', async () => {
    serve(body => json(200, result({ deleted_document_ids: [], deleted_asset_ids: ['asset_map'],
      deleted_paths: [{ path: 'assets/meta/asset_map.json', in_head: false }], ...(body.dry_run ? {} : { saved: true, operation_id: 'op_x' }) })));
    const onDeleted = vi.fn();
    await render({ kind: 'media', id: 'asset_map', title: '숲 지도', digest: 'c'.repeat(64) }, onDeleted);
    expect(document.body.textContent).toContain('Git 이력에서 되살릴 수 없습니다');
    expect(deletionCalls()[0].body).toMatchObject({ documents: [], assets: [{ asset_id: 'asset_map', expected_digest: 'c'.repeat(64) }] });
    await act(async () => button('미디어 삭제')!.click());
    expect(onDeleted).toHaveBeenCalledOnce();
  });
});
