import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, createElement, useState } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import DocumentWorkspace, { keepEqualGitStatus } from './DocumentWorkspace';
import type { DocumentEditorProps } from './DocumentEditor';
import type { DocumentEdit } from './documentEdit';
import type { Block } from './types';
import type { GitStatus, WorkspaceDocument, WorkspaceRoute } from './workspace';

// Counts renders of each read-only block so the test can prove which updates reach the block list.
const renders = new Map<string, number>();
vi.mock('./DocumentBlock', () => ({
  DocumentBlockView: ({ block, onEdit, disabled }: { block: Block; onEdit?: () => void; disabled: boolean }) => {
    renders.set(block.id ?? '', (renders.get(block.id ?? '') ?? 0) + 1);
    return createElement('div', null, block.body, createElement('button', { disabled, onClick: onEdit }, `편집 ${block.id}`));
  },
}));
// Stands in for the whole-document editor: one input over the first text block, with the real edit contract.
vi.mock('./DocumentEditor', () => ({
  default: function TestEditor({ document, startBlockId, onDirtyChange, onCancel, onSave, disabled, handle }: DocumentEditorProps) {
    const block = document.blocks[0]; const [dirty, setDirty] = useState(false); const edits: DocumentEdit[] = [{ op: 'replace_block', block_id: block.id!, body: '저장할 본문' }];
    if (handle) handle.current = { edits: () => dirty ? edits : [], currentBlock: () => block.id };
    return createElement('div', { 'data-start': startBlockId ?? '' }, createElement('textarea', { 'aria-label': '테스트 본문', defaultValue: block.body, onInput: () => { setDirty(true); onDirtyChange(true); } }), createElement('button', { onClick: onCancel }, '테스트 편집 취소'), createElement('button', { disabled, onClick: () => { void onSave(edits).catch(() => {}); } }, '테스트 본문 저장'));
  },
}));
vi.mock('./MediaBlock', () => ({ MediaBlock: () => null, MediaAttach: () => null }));
vi.mock('./SheetEmbed', () => ({ SheetEmbed: () => null }));
vi.mock('./SheetAttach', () => ({ SheetAttach: () => null }));
vi.mock('./ProjectNavigator', () => ({ default: () => null }));

const route: WorkspaceRoute = { projectId: 'proj_' + '1'.repeat(32), documentId: 'doc_one', blockId: null };
const block = (id: string, body: string, digest: string): Block => ({ id, kind: 'gd-block', start: 0, end: 10, body, attrs: {}, digest, editable: true });
function documentOf(second: string, digest: string): WorkspaceDocument {
  return { metadata: { id: 'doc_one', title: '렌더 비용', module: 'combat', status: 'draft', tags: [] }, source: second, digest, generation: 1, diagnostics: [],
    blocks: [block('blk_one', '첫 블록', 'a'.repeat(64)), block('blk_two', second, digest)] };
}
const baseStatus: GitStatus = { generation: 1, pending_count: 0, saved: true, committed: true, synced: false, head: 'a'.repeat(40), recovery_required: false, reconciliation_required: false, external_changes: [], initial_dirty_paths: [] } as unknown as GitStatus;
let status: GitStatus = baseStatus;
let current = documentOf('둘째 블록', 'b'.repeat(64));
const response = (value: unknown) => new Response(JSON.stringify(value), { status: 200 });
let container: HTMLDivElement; let root: Root;
beforeEach(() => {
  vi.useFakeTimers(); vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true); renders.clear();
  status = baseStatus; current = documentOf('둘째 블록', 'b'.repeat(64));
  vi.stubGlobal('fetch', vi.fn(async (url: string) => {
    if (url.includes('/local-session')) return response({ token: 'doc-render-session' });
    // A fresh object each time, exactly as a real poll returns it.
    if (url.includes('/git/status')) return response(status);
    if (/\/resources(?:\?|$)/.test(url)) return response({ items: [], total: 0, limit: 100, offset: 0, digest: 'a'.repeat(64), diagnostics: [] });
    if (url.includes('/documents/')) return response(current);
    return response({ id: route.projectId, name: '프로젝트' });
  }));
  container = window.document.createElement('div'); window.document.body.append(container); root = createRoot(container);
});
afterEach(async () => { await act(async () => root.unmount()); container.remove(); sessionStorage.clear(); vi.useRealTimers(); vi.unstubAllGlobals(); });
async function render() { await act(async () => root.render(createElement(DocumentWorkspace, { route, navigate: vi.fn() }))); await act(async () => { await vi.advanceTimersByTimeAsync(10); }); }
async function poll(times = 1) { for (let index = 0; index < times; index += 1) await act(async () => { await vi.advanceTimersByTimeAsync(3000); }); }
function button(name: string) { return [...container.querySelectorAll<HTMLButtonElement>('button')].find(item => item.textContent === name)!; }

describe('document block rendering cost', () => {
  it('keeps the previous status object when a poll returns an equal value', () => {
    const next = JSON.parse(JSON.stringify(baseStatus)) as GitStatus;
    expect(keepEqualGitStatus(baseStatus, next)).toBe(baseStatus);
    const changed = { ...next, pending_count: 1 } as GitStatus;
    expect(keepEqualGitStatus(baseStatus, changed)).toBe(changed);
    expect(keepEqualGitStatus(null, next)).toBe(next);
  });

  it('does not re-render blocks for unchanged status polls or a status change', async () => {
    await render();
    const opened = { one: renders.get('blk_one'), two: renders.get('blk_two') };
    expect(opened.one).toBeGreaterThan(0);
    await poll(3);
    expect(renders.get('blk_one')).toBe(opened.one); expect(renders.get('blk_two')).toBe(opened.two);
    // A real status change updates the workspace, but the blocks' own props did not change.
    status = { ...baseStatus, pending_count: 2 } as GitStatus;
    await poll();
    expect(renders.get('blk_one')).toBe(opened.one); expect(renders.get('blk_two')).toBe(opened.two);
  });

  it('re-renders blocks of a newly saved original and keeps editing and block links working', async () => {
    await render();
    current = documentOf('AI가 고친 둘째 블록', 'c'.repeat(64));
    const before = renders.get('blk_two') ?? 0;
    await poll();
    expect(container.textContent).toContain('AI가 고친 둘째 블록');
    expect(renders.get('blk_two')).toBeGreaterThan(before);
    const link = container.querySelector<HTMLAnchorElement>('#document-block-blk_one a[aria-label="블록 바로가기"]')!;
    expect(link.getAttribute('href')).toBe(`/p/${route.projectId}/docs/doc_one?block=blk_one`);
    await act(async () => { button('편집 blk_two').click(); });
    // The button opens the whole document with the cursor at that block.
    expect(container.querySelector('.doc-block-editing [data-start="blk_two"]')).not.toBeNull();
    expect(container.querySelector('#document-block-blk_one')).toBeNull();
    await act(async () => { button('테스트 편집 취소').click(); });
    expect(container.querySelector('.doc-block-editing')).toBeNull();
    expect(container.textContent).toContain('AI가 고친 둘째 블록');
  });
});
