import { act, createElement } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import ResourceRestoreDialog from './ResourceRestoreDialog';

// ADR 0120 되살리기: the dialog checks first (dry run) and shows a refusal with its block IDs;
// nothing is saved without the user's confirm.
const route = { projectId: 'proj_restore' };
let container: HTMLDivElement; let root: Root;
const bodies: Record<string, unknown>[] = [];

function json(status: number, body: unknown) { return new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } }); }
beforeEach(() => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true); bodies.length = 0;
  container = document.createElement('div'); document.body.append(container); root = createRoot(container);
});
afterEach(async () => { await act(async () => root.unmount()); container.remove(); vi.unstubAllGlobals(); });
function serve(restorations: (body: Record<string, unknown>) => Response) {
  vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
    if (url.includes('/local-session')) return json(200, { token: 'local-token' });
    const body = typeof init?.body === 'string' ? JSON.parse(init.body) as Record<string, unknown> : {};
    bodies.push(body);
    return restorations(body);
  }));
}
async function render(onRestored = vi.fn()) {
  await act(async () => root.render(createElement(ResourceRestoreDialog, {
    route, items: [{ kind: 'document', id: 'doc_old', title: '옛 기획' }], onClose: vi.fn(), onRestored })));
  for (let step = 0; step < 5; step += 1) await act(async () => { await Promise.resolve(); });
  return onRestored;
}
const button = (text: string) => [...document.querySelectorAll<HTMLButtonElement>('button')].find(item => item.textContent === text);

describe('resource restore dialog', () => {
  it('checks first and restores only after the confirm', async () => {
    serve(body => json(200, { saved: !body.dry_run, committed: false, operation_id: body.dry_run ? null : 'op_r', dry_run: !!body.dry_run,
      restored_document_ids: ['doc_old'], restored_asset_ids: [], restored_paths: [] }));
    const onRestored = await render();
    expect(bodies).toEqual([expect.objectContaining({ dry_run: true, items: [{ kind: 'document', id: 'doc_old' }] })]);
    expect(document.body.textContent).toContain('마지막 커밋(HEAD)의 내용 그대로');
    expect(onRestored).not.toHaveBeenCalled();
    await act(async () => button('되살리기')!.click());
    expect(bodies[1]).toMatchObject({ items: [{ kind: 'document', id: 'doc_old' }] });
    expect(bodies[1]).not.toHaveProperty('dry_run');
    expect(onRestored).toHaveBeenCalledWith(expect.objectContaining({ saved: true, restored_document_ids: ['doc_old'] }));
  });

  it('shows a block conflict with its block IDs and offers no restore button', async () => {
    serve(() => json(409, { detail: { code: 'block_conflict', message: '되살릴 문서의 블록이 지금 다른 문서에 있습니다.',
      details: { block_ids: ['blk_moved'], documents: { blk_moved: 'doc_new' }, total: 1 } } }));
    await render();
    const alert = document.querySelector('[role="alert"]')!;
    expect(alert.textContent).toContain('다른 문서에 있습니다');
    expect(alert.textContent).toContain('blk_moved');
    expect(button('되살리기')).toBeUndefined();
    expect(bodies).toHaveLength(1);
  });
});
