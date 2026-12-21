import { webcrypto } from 'node:crypto';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, createElement, useState } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import DocumentWorkspace from './DocumentWorkspace';
import type { DocumentEditorProps } from './DocumentEditor';
import type { DocumentEdit } from './documentEdit';
import type { Block } from './types';
import type { WorkspaceDocument, WorkspaceRoute } from './workspace';

// The editor's edit calculation has its own test; here it hands the workspace a fixed multi-block edit.
let edits: DocumentEdit[] = [];
vi.mock('./DocumentEditor', () => ({
  default: function TestEditor({ onDirtyChange, onSave, handle }: DocumentEditorProps) {
    const [dirty, setDirty] = useState(false); if (handle) handle.current = { edits: () => dirty ? edits : [], currentBlock: () => null };
    return createElement('div', null, createElement('button', { onClick: () => { setDirty(true); onDirtyChange(true); } }, '입력'), createElement('button', { onClick: () => { void onSave(edits).then(() => { setDirty(false); onDirtyChange(false); }, () => {}); } }, '저장'));
  },
}));
vi.mock('./MediaBlock', () => ({ MediaBlock: () => null, MediaAttach: () => null }));
vi.mock('./SheetEmbed', () => ({ SheetEmbed: () => null }));
vi.mock('./SheetAttach', () => ({ SheetAttach: () => null }));
vi.mock('./ProjectNavigator', () => ({ default: () => null }));

const route: WorkspaceRoute = { projectId: 'proj_' + '1'.repeat(32), documentId: 'doc_one', blockId: null };
const block = (id: string, digest: string, body = `${id} 본문`): Block => ({ id, kind: 'gd-block', start: 0, end: 1, body, attrs: {}, digest, editable: true });
const documentOf = (digest: string, blocks: Block[]): WorkspaceDocument => ({ metadata: { id: 'doc_one', title: '제목', module: 'combat', status: 'draft', tags: [] }, source: '', digest, generation: 1, diagnostics: [], blocks });
const status = { generation: 1, pending_count: 0, saved: true, committed: true, synced: false, head: 'a'.repeat(40), recovery_required: false, reconciliation_required: false, external_changes: [], initial_dirty_paths: [] };
const response = (value: unknown, code = 200) => new Response(JSON.stringify(value), { status: code });
type Write = { key: string; body: { request_id: string; expected_digest: string; operations: unknown[] } };
let current: WorkspaceDocument; let writes: Write[]; let idRequests: number; let answer: (write: Write) => Response | Promise<Response>;
let container: HTMLDivElement; let root: Root;
beforeEach(async () => {
  vi.useFakeTimers(); vi.stubGlobal('crypto', webcrypto); vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  current = documentOf('d1', [block('blk_a', 'a1'), block('blk_b', 'b1')]); writes = []; idRequests = 0; answer = () => response({ saved: true, committed: false });
  edits = [{ op: 'replace_block', block_id: 'blk_a', body: '고침' }, { op: 'insert_blocks', after_block_id: 'blk_a', bodies: ['새 하나', '새 둘'] }];
  vi.stubGlobal('fetch', vi.fn(async (url: string, options: RequestInit) => {
    if (url.includes('/local-session')) return response({ token: 'body-save-session' });
    if (url.includes('/git/status')) return response(status);
    if (/\/ids(?:\?|$)/.test(url)) { idRequests += 1; return response({ ids: ['blk_n1', 'blk_n2'] }); }
    if (url.includes('/doc_one/body')) { const write = { key: new Headers(options.headers).get('Idempotency-Key')!, body: JSON.parse(options.body as string) as Write['body'] }; writes.push(write); return answer(write); }
    if (/\/resources(?:\?|$)/.test(url)) return response({ items: [], total: 0, limit: 100, offset: 0, digest: 'a', diagnostics: [] });
    if (url.includes('/documents/')) return response(current);
    return response({ id: route.projectId, name: '프로젝트' });
  }));
  container = window.document.createElement('div'); window.document.body.append(container); root = createRoot(container);
  await act(async () => root.render(createElement(DocumentWorkspace, { route, navigate: vi.fn() }))); await act(async () => { await vi.advanceTimersByTimeAsync(10); });
  await click('문서 편집'); await click('입력');
});
afterEach(async () => { await act(async () => root.unmount()); container.remove(); sessionStorage.clear(); vi.useRealTimers(); vi.unstubAllGlobals(); });
async function click(name: string) { await act(async () => { [...container.querySelectorAll<HTMLButtonElement>('button')].find(item => item.textContent === name)!.click(); }); await act(async () => { await vi.advanceTimersByTimeAsync(10); }); }
const stale = () => response({ detail: { code: 'stale_digest', message: '읽은 원본이 변경되었습니다.' } }, 412);

describe('whole-document save', () => {
  it('sends every changed block in one request with issued IDs for the new ones', async () => {
    await click('저장');
    expect(writes).toHaveLength(1); expect(writes[0].body).toMatchObject({ expected_digest: 'd1', operations: [
      { op: 'replace_block', block_id: 'blk_a', body: '고침' },
      { op: 'insert_blocks', after_block_id: 'blk_a', blocks: [{ id: 'blk_n1', body: '새 하나' }, { id: 'blk_n2', body: '새 둘' }] },
    ] });
    expect(container.textContent).toContain('원본을 저장했습니다.');
  });
  it('keeps a save elsewhere in another block and sends the same edits on top of it', async () => {
    current = documentOf('d2', [block('blk_a', 'a1'), block('blk_b', 'b2', 'AI가 고침')]);
    answer = write => write.body.expected_digest === 'd2' ? response({ saved: true, committed: false }) : stale();
    await click('저장');
    expect(writes.map(item => item.body.expected_digest)).toEqual(['d1', 'd2']); expect(writes[0].key).not.toBe(writes[1].key); expect(idRequests).toBe(1);
    expect(writes[1].body.operations).toEqual(writes[0].body.operations); expect(container.querySelector('[aria-label="원문 충돌"]')).toBeNull();
  });
  it('stops at a conflict when an edited block changed elsewhere and shows its latest source', async () => {
    current = documentOf('d2', [block('blk_a', 'a2', '다른 곳의 본문'), block('blk_b', 'b1')]); answer = stale;
    await click('저장');
    expect(writes).toHaveLength(1); expect(container.querySelector('[aria-label="최신 블록 원문"]')?.textContent).toBe('다른 곳의 본문'); expect(container.textContent).toContain('최신 원문과 비교해 주세요');
    await click('저장'); expect(writes).toHaveLength(1);
    await click('최신본으로 다시 시작'); expect(container.querySelector('[aria-label="원문 충돌"]')).toBeNull(); expect(container.textContent).toContain('다른 곳의 본문');
  });
  it('repeats exactly the same request after a lost response, even if the document moved on', async () => {
    answer = () => Promise.reject(new TypeError('lost')); await click('저장');
    // The save did arrive: the document now holds it.
    current = documentOf('d2', [block('blk_a', 'a2', '고침'), block('blk_n1', 'n1'), block('blk_n2', 'n2'), block('blk_b', 'b1')]);
    await act(async () => { await vi.advanceTimersByTimeAsync(3100); });
    answer = () => response({ saved: true, committed: false }); await click('저장');
    expect(writes).toHaveLength(2); expect(writes[1]).toEqual(writes[0]); expect(container.querySelector('[aria-label="원문 충돌"]')).toBeNull();
  });
  it('names the unsupported line and keeps the input', async () => {
    answer = () => response({ detail: { code: 'invalid_block_body', message: '지원하지 않는 Markdown', details: { operation_index: 0, issues: [{ snippet: '[보스] 전용' }] } } }, 422);
    await click('저장'); expect(container.querySelector('.doc-error')?.textContent).toContain('“[보스] 전용”'); expect(container.textContent).toContain('입력은 유지됩니다');
  });
});
