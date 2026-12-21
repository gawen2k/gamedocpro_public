import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, createElement, useState } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import DocumentWorkspace from './DocumentWorkspace';
import { workspaceStatusChangedEvent } from './workspaceEvents';
import type { DocumentEditorProps } from './DocumentEditor';
import type { DocumentEdit } from './documentEdit';
import type { Block } from './types';
import type { WorkspaceDocument, WorkspaceRoute } from './workspace';

vi.mock('./DocumentBlock', () => ({
  DocumentBlockView: ({ block, onEdit, disabled }: { block: Block; onEdit?: () => void; disabled: boolean }) => createElement('div', null, block.body, createElement('button', { disabled, onClick: onEdit }, '테스트 블록 편집')),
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
const scope = { projectId: route.projectId };
function documentOf(body: string, digest: string, blockDigest = digest): WorkspaceDocument {
  return { metadata: { id: 'doc_one', title: '저장 제목', module: 'combat', status: 'draft', tags: [] }, source: body, digest, generation: 1, diagnostics: [], blocks: [{ id: 'blk_one', kind: 'gd-block', start: 0, end: 10, body, attrs: {}, digest: blockDigest, editable: true }] };
}
const status = { generation: 1, pending_count: 0, saved: true, committed: true, synced: false, head: 'a'.repeat(40), recovery_required: false, reconciliation_required: false, external_changes: [], initial_dirty_paths: [] };
const response = (value: unknown) => new Response(JSON.stringify(value), { status: 200 });
let current = documentOf('저장 본문', 'a'.repeat(64));
let container: HTMLDivElement; let root: Root;
beforeEach(() => { vi.useFakeTimers(); vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true); current = documentOf('저장 본문', 'a'.repeat(64)); container = window.document.createElement('div'); window.document.body.append(container); root = createRoot(container); });
afterEach(async () => { await act(async () => root.unmount()); container.remove(); sessionStorage.clear(); vi.useRealTimers(); vi.unstubAllGlobals(); });
function fetcher() {
  const mock = vi.fn(async (url: string) => {
    if (url.includes('/local-session')) return response({ token: 'doc-live-session' });
    if (url.includes('/git/status')) return response(status);
    if (/\/resources(?:\?|$)/.test(url)) return response({ items: [], total: 0, limit: 100, offset: 0, digest: 'a'.repeat(64), diagnostics: [] });
    if (url.includes('/documents/')) return response(current);
    return response({ id: route.projectId, name: '프로젝트' });
  });
  vi.stubGlobal('fetch', mock); return mock;
}
const documentReads = (mock: ReturnType<typeof fetcher>) => mock.mock.calls.filter(([url]) => String(url).includes('/documents/doc_one')).length;
function button(name: string) { return [...container.querySelectorAll<HTMLButtonElement>('button')].find(item => item.textContent === name)!; }
async function render() { await act(async () => root.render(createElement(DocumentWorkspace, { route, navigate: vi.fn() }))); await act(async () => { await vi.advanceTimersByTimeAsync(10); }); }
async function emit(type = 'resource.saved', target = scope) {
  await act(async () => { window.dispatchEvent(new CustomEvent(workspaceStatusChangedEvent, { detail: { scope: target, event: { type } } })); });
  // Debounce only; the 3s fallback poll is not reached.
  await act(async () => { await vi.advanceTimersByTimeAsync(400); });
}
const banner = () => [...container.querySelectorAll('.doc-warning')].find(item => item.textContent?.includes('다른 곳(AI 연결·다른 창)에서 이 문서가 저장됐습니다'));

describe('document refresh after a save elsewhere (external MCP edit)', () => {
  it('shows the latest saved original right away when nothing is being edited', async () => {
    const mock = fetcher(); await render();
    expect(container.textContent).toContain('저장 본문');
    current = documentOf('AI가 고친 본문', 'b'.repeat(64));
    const before = documentReads(mock);
    await emit('resource.saved', { ...scope, projectId: 'proj_other' });
    expect(documentReads(mock)).toBe(before); expect(container.textContent).not.toContain('AI가 고친 본문');
    await emit();
    expect(container.textContent).toContain('AI가 고친 본문'); expect(banner()).toBeUndefined();
  });
  it('keeps the input in progress, offers the latest original, and takes it after the edit is cancelled', async () => {
    fetcher(); await render();
    await act(async () => { button('테스트 블록 편집').click(); });
    const editor = container.querySelector<HTMLTextAreaElement>('[aria-label="테스트 본문"]')!;
    await act(async () => { editor.value = '사용자가 쓰던 입력'; editor.dispatchEvent(new Event('input', { bubbles: true })); });
    current = documentOf('AI가 고친 본문', 'b'.repeat(64));
    await emit();
    expect(banner()).toBeDefined(); expect(banner()!.querySelector('button')).toBeNull();
    expect(container.querySelector('[aria-label="테스트 본문"]')).toBe(editor); expect(editor.value).toBe('사용자가 쓰던 입력');
    expect(container.querySelector('[aria-label="원문 충돌"]')).not.toBeNull();
    await act(async () => { button('테스트 편집 취소').click(); });
    await act(async () => { await vi.advanceTimersByTimeAsync(400); });
    expect(container.textContent).toContain('AI가 고친 본문'); expect(banner()).toBeUndefined();
  });
  it('does nothing visible when the save did not change the open document', async () => {
    fetcher(); await render();
    await act(async () => { button('테스트 블록 편집').click(); });
    const editor = container.querySelector<HTMLTextAreaElement>('[aria-label="테스트 본문"]')!;
    await act(async () => { editor.value = '입력 유지'; editor.dispatchEvent(new Event('input', { bubbles: true })); });
    await emit();
    expect(banner()).toBeUndefined(); expect(editor.value).toBe('입력 유지');
  });
  it('renders topbar history and reference buttons inline without a ⋯ menu toggle', async () => {
    fetcher(); await render();
    const topbar = container.querySelector('.doc-topbar')!;
    expect(topbar.querySelector('.doc-topbar-more')).toBeNull();
    expect(topbar.querySelector('button[aria-label="작업 메뉴"]')).toBeNull();
    const tools = [...topbar.querySelectorAll('.doc-topbar-tools > button')].map(item => item.textContent);
    expect(tools).toEqual(['Git 이력', '참조']);
  });
});
