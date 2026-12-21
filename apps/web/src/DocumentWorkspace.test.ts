import { webcrypto } from 'node:crypto';
import { ApiError } from './apiError';
import { notifyHistoryReadDenied } from './historyReadAccess';
import { readBlockHistoryRevertHint, saveBlockHistoryRevertHint, type BlockHistoryRevertTicket } from './blockHistoryRevert';
import { list as documentHistoryList } from './documentHistory.testFixtures';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, createElement, Fragment, useState } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import DocumentWorkspace from './DocumentWorkspace';
import { checkProposalWrite, notifyProposalSaved } from './proposalGuard';
import { checkDocumentCreate, notifyDocumentCreated } from './documentCreateGuard';
import { checkSheetImportWrite } from './sheetImport';
import ProjectBackupTrigger from './ProjectBackupTrigger';
import { projectBackupOpenEvent, projectRestoreOpenEvent } from './projectBackup';
import { checkDocumentImportWrite, documentImportOpenEvent } from './documentImport';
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
vi.mock('./MediaBlock', () => ({ MediaBlock: () => null, MediaAttach: ({ onCancel }: { onCancel: () => void }) => createElement('div', null, createElement('input', { 'aria-label': '테스트 미디어 캡션' }), createElement('button', { onClick: onCancel }, '테스트 미디어 취소')) }));
vi.mock('./SheetEmbed', () => ({ SheetEmbed: () => null }));
vi.mock('./SheetAttach', () => ({ SheetAttach: ({ onCancel }: { onCancel: () => void }) => createElement('button', { onClick: onCancel }, '테스트 시트 취소') }));
const route: WorkspaceRoute = { projectId: 'proj_' + '1'.repeat(32), documentId: 'doc_one', blockId: null }; const digest = 'a'.repeat(64);
function document(id = 'doc_one', title = '저장 제목'): WorkspaceDocument { return { metadata: { id, title, module: 'combat', status: 'draft', tags: [] }, source: '저장 원문', digest, generation: 1, diagnostics: [], blocks: [{ id: 'blk_one', kind: 'gd-block', start: 0, end: 10, body: '저장 본문', attrs: {}, digest, editable: true }] }; }
const status = { generation: 1, pending_count: 0, saved: true, committed: true, synced: false, head: 'a'.repeat(40), recovery_required: false, reconciliation_required: false, external_changes: [], initial_dirty_paths: [] };
const response = (value: unknown) => new Response(JSON.stringify(value), { status: 200 });
let container: HTMLDivElement; let root: Root;
beforeEach(() => { vi.useFakeTimers(); vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true); container = window.document.createElement('div'); window.document.body.append(container); root = createRoot(container); });
afterEach(async () => { await act(async () => root.unmount()); container.remove(); sessionStorage.clear(); vi.useRealTimers(); vi.unstubAllGlobals(); });
function button(name: string) {
  const find = () => [...container.querySelectorAll<HTMLButtonElement>('button')].find(item => item.textContent === name || item.getAttribute('aria-label') === name);
  // MD import/export live in the document ⋯ menu; open it when the item is not rendered yet.
  const menu = container.querySelector<HTMLButtonElement>('button[aria-label="문서 메뉴"][aria-expanded="false"]');
  if (!find() && menu) act(() => { menu.click(); });
  return find()!;
}
async function click(name: string) { const target = button(name); await act(async () => { target.click(); }); }
async function render(next = route) { await act(async () => root.render(createElement(DocumentWorkspace, { route: next, navigate: vi.fn() }))); }
/** Backup and restore open from the project settings dialog, which is shown over the mounted workspace. */
async function renderWithBackupTrigger() { await act(async () => root.render(createElement(Fragment, null, createElement(DocumentWorkspace, { route, navigate: vi.fn() }), createElement(ProjectBackupTrigger, { scope: route })))); }
function fetcher(handler?: (url: string, options: RequestInit) => Promise<Response> | undefined) { const mock = vi.fn(async (url: string, options: RequestInit) => {
  const custom = handler?.(url, options); if (custom) return custom;
  if (url.includes('/local-session')) return response({ token: 'doc-unit-session' }); if (url.includes('/git/status')) return response(status); if (/\/resources(?:\?|$)/.test(url)) return response({ items: [], total: 0, limit: 100, offset: 0, digest, diagnostics: [] }); if (url.includes('/documents/')) return response(document(url.includes('doc_two') ? 'doc_two' : 'doc_one')); return response({ id: route.projectId, name: '프로젝트' });
}); vi.stubGlobal('fetch', mock); return mock; }
async function check(id = 'doc_one', scope = route) { let result = false; await act(async () => { result = checkProposalWrite(scope, id); }); return result; }
async function saved() { await act(async () => { notifyProposalSaved(route, 'doc_one', 'op_one'); }); }
async function checkCreate() { let result = false; await act(async () => { result = checkDocumentCreate(route); }); return result; }
describe('scoped proposal writes and saved document refresh', () => {
  it('opens local whole-project restore beside the workspace while preserving dirty composition and selection', async () => { const mock = fetcher(); await renderWithBackupTrigger(); await click('테스트 블록 편집'); const editor = container.querySelector<HTMLTextAreaElement>('[aria-label="테스트 본문"]')!; await act(async () => { editor.value = '복원 옆에서 유지할 문서 001'; editor.dispatchEvent(new Event('input', { bubbles: true })); editor.dispatchEvent(new CompositionEvent('compositionstart', { bubbles: true })); }); editor.focus(); editor.setSelectionRange(2, 6); const opened = vi.fn(); window.addEventListener(projectRestoreOpenEvent, opened); try { mock.mockClear(); const trigger = button('백업에서 복원'); expect(trigger.disabled).toBe(false); const press = new MouseEvent('mousedown', { bubbles: true, cancelable: true }); trigger.dispatchEvent(press); expect(press.defaultPrevented).toBe(true); expect(trigger.classList.contains('click-outside-ignore')).toBe(true); await click('백업에서 복원'); expect(opened).toHaveBeenCalledOnce(); expect(mock).not.toHaveBeenCalled(); expect(container.querySelector('[aria-label="테스트 본문"]')).toBe(editor); expect(editor.value).toBe('복원 옆에서 유지할 문서 001'); expect(editor.selectionStart).toBe(2); expect(editor.selectionEnd).toBe(6); expect(window.document.activeElement).toBe(editor); expect(await check()).toBe(false); } finally { window.removeEventListener(projectRestoreOpenEvent, opened); } });
  it('retains an unknown document-save body and key when opening restore beside the workspace', async () => { vi.stubGlobal('crypto', webcrypto); const attempts: { key: string; body: unknown }[] = []; const mock = fetcher((url, options) => url.includes('/doc_one/body') && options.method === 'PATCH' ? (attempts.push({ key: new Headers(options.headers).get('Idempotency-Key')!, body: options.body }), Promise.reject(new Error('lost save ACK'))) : undefined); await renderWithBackupTrigger(); await click('테스트 블록 편집'); await click('테스트 본문 저장'); const editor = container.querySelector('[aria-label="테스트 본문"]'); const calls = mock.mock.calls.length; await click('백업에서 복원'); expect(mock.mock.calls).toHaveLength(calls); expect(container.querySelector('[aria-label="테스트 본문"]')).toBe(editor); expect(await check()).toBe(false); await click('테스트 본문 저장'); expect(attempts).toHaveLength(2); expect(attempts[1]).toEqual(attempts[0]); });

  it('opens whole-project backup beside the workspace during dirty composition without replacing the editor or issuing workspace reads', async () => { const mock = fetcher(); await renderWithBackupTrigger(); await click('테스트 블록 편집'); const editor = container.querySelector<HTMLTextAreaElement>('[aria-label="테스트 본문"]')!; await act(async () => { editor.value = '전체백업 옆 초안 001'; editor.dispatchEvent(new Event('input', { bubbles: true })); editor.dispatchEvent(new CompositionEvent('compositionstart', { bubbles: true })); }); editor.focus(); editor.setSelectionRange(2, 5); const open = vi.fn(); window.addEventListener(projectBackupOpenEvent, open); try { mock.mockClear(); const trigger = button('프로젝트 전체 백업'); const press = new MouseEvent('mousedown', { bubbles: true, cancelable: true }); trigger.dispatchEvent(press); expect(press.defaultPrevented).toBe(true); expect(trigger.classList.contains('click-outside-ignore')).toBe(true); await click('프로젝트 전체 백업'); expect(open).toHaveBeenCalledOnce(); expect((open.mock.calls[0][0] as CustomEvent).detail).toMatchObject({ projectId: route.projectId }); expect(mock).not.toHaveBeenCalled(); expect(container.querySelector('[aria-label="테스트 본문"]')).toBe(editor); expect(editor.value).toBe('전체백업 옆 초안 001'); expect(editor.selectionStart).toBe(2); expect(window.document.activeElement).toBe(editor); } finally { window.removeEventListener(projectBackupOpenEvent, open); } });

  it('opens the fixed document MD import without replacing or blurring a dirty composing block', async () => { const mock = fetcher(); await render(); await click('테스트 블록 편집'); const editor = container.querySelector<HTMLTextAreaElement>('[aria-label="테스트 본문"]')!; await act(async () => { editor.value = '가져오기 옆에서 유지할 초안 001'; editor.dispatchEvent(new Event('input', { bubbles: true })); editor.dispatchEvent(new CompositionEvent('compositionstart', { bubbles: true })); }); editor.focus(); editor.setSelectionRange(2, 5); const open = vi.fn(); window.addEventListener(documentImportOpenEvent, open); try { mock.mockClear(); const press = new MouseEvent('mousedown', { bubbles: true, cancelable: true }); button('이 문서로 MD 가져오기').dispatchEvent(press); expect(press.defaultPrevented).toBe(true); expect(button('이 문서로 MD 가져오기').classList.contains('click-outside-ignore')).toBe(true); await click('이 문서로 MD 가져오기'); expect(open).toHaveBeenCalledOnce(); expect((open.mock.calls[0][0] as CustomEvent).detail).toMatchObject({ projectId: route.projectId, documentId: route.documentId }); expect(mock).not.toHaveBeenCalled(); expect(container.querySelector('[aria-label="테스트 본문"]')).toBe(editor); expect(editor.value).toBe('가져오기 옆에서 유지할 초안 001'); expect(editor.selectionStart).toBe(2); expect(window.document.activeElement).toBe(editor); await act(async () => expect(checkDocumentImportWrite(route, null)).toBe(false)); } finally { window.removeEventListener(documentImportOpenEvent, open); } });
  it('retains the exact unresolved parent save key across MD import opening and its apply guard', async () => { vi.stubGlobal('crypto', webcrypto); const keys: string[] = []; const mock = fetcher((url, options) => url.includes('/doc_one/body') && options.method === 'PATCH' ? (keys.push(new Headers(options.headers).get('Idempotency-Key')!), Promise.reject(new Error('lost parent ACK'))) : undefined); await render(); await click('테스트 블록 편집'); await click('테스트 본문 저장'); const editor = container.querySelector('[aria-label="테스트 본문"]'); const before = mock.mock.calls.length; await click('이 문서로 MD 가져오기'); await act(async () => expect(checkDocumentImportWrite(route, route.documentId)).toBe(false)); expect(mock.mock.calls).toHaveLength(before); expect(container.querySelector('[aria-label="테스트 본문"]')).toBe(editor); await click('테스트 본문 저장'); expect(keys).toHaveLength(2); expect(keys[1]).toBe(keys[0]); });

  it('blocks new-sheet import for a dirty parent document while retaining the different document-create policy', async () => { fetcher(); await render(); expect(checkSheetImportWrite(route, null)).toBe(true); await click('테스트 블록 편집'); const editor = container.querySelector<HTMLTextAreaElement>('[aria-label="테스트 본문"]')!; await act(async () => { editor.value = '부모 원문 001'; editor.dispatchEvent(new Event('input', { bubbles: true })); }); await act(async () => expect(checkSheetImportWrite(route, null)).toBe(false)); expect(editor.value).toBe('부모 원문 001'); expect(await checkCreate()).toBe(true); expect(checkSheetImportWrite({ ...route, projectId: 'proj_other' }, null)).toBe(true); });
  it.each(['제목 수정', '미디어 추가', '시트 추가'])('blocks new-sheet import while the parent %s form is open without replacing it', async name => { fetcher(); await render(); await click(name); const form = container.querySelector('.doc-title-form, [aria-label="테스트 미디어 캡션"], button'); await act(async () => expect(checkSheetImportWrite(route, null)).toBe(false)); expect(form?.isConnected).toBe(true); });
  it('keeps a parent unknown save request and blocks new-sheet import until the original result is settled', async () => { vi.stubGlobal('crypto', webcrypto); const keys: string[] = []; fetcher((url, options) => url.includes('/doc_one/body') && options.method === 'PATCH' ? (keys.push(new Headers(options.headers).get('Idempotency-Key')!), Promise.reject(new Error('lost document ACK'))) : undefined); await render(); await click('테스트 블록 편집'); await click('테스트 본문 저장'); const editor = container.querySelector('[aria-label="테스트 본문"]'); await act(async () => expect(checkSheetImportWrite(route, null)).toBe(false)); expect(container.querySelector('[aria-label="테스트 본문"]')).toBe(editor); await click('테스트 본문 저장'); expect(keys).toHaveLength(2); expect(keys[1]).toBe(keys[0]); });
  it('opens MD export during dirty composition without querying or replacing the current block input', async () => { const mock = fetcher(); await render(); await click('테스트 블록 편집'); const editor = container.querySelector<HTMLTextAreaElement>('[aria-label="테스트 본문"]')!; await act(async () => { editor.value = '그대로 남길 원문  001'; editor.dispatchEvent(new Event('input', { bubbles: true })); editor.dispatchEvent(new CompositionEvent('compositionstart', { bubbles: true })); }); editor.focus(); mock.mockClear(); const press = new MouseEvent('mousedown', { bubbles: true, cancelable: true }); button('문서 내보내기').dispatchEvent(press); expect(press.defaultPrevented).toBe(true); await click('문서 내보내기'); expect(window.document.querySelector('[aria-label="저장된 문서 내보내기"]')).not.toBeNull(); expect(mock).not.toHaveBeenCalled(); expect(container.querySelector('[aria-label="테스트 본문"]')).toBe(editor); expect(editor.value).toBe('그대로 남길 원문  001'); expect(window.document.activeElement).toBe(editor); await act(async () => window.document.querySelector<HTMLButtonElement>('[aria-label="문서 내보내기 닫기"]')!.click()); expect(editor.value).toBe('그대로 남길 원문  001'); expect(await check()).toBe(false); });
  it.each(['제목 수정', '미디어 추가'])('retains an open %s input across MD export without a document preflight', async name => { const mock = fetcher(); await render(); await click(name); const input = container.querySelector<HTMLInputElement>(name === '제목 수정' ? '.doc-title-form input' : '[aria-label="테스트 미디어 캡션"]')!; await act(async () => { Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!.call(input, '남겨둘 제목과 선택 문맥 001'); input.dispatchEvent(new Event('input', { bubbles: true })); }); const before = input.value; mock.mockClear(); await click('문서 내보내기'); await act(async () => window.document.querySelector<HTMLButtonElement>('[aria-label="문서 내보내기 닫기"]')!.click()); expect(input.isConnected).toBe(true); expect(input.value).toBe(before); expect(mock).not.toHaveBeenCalled(); expect(await check()).toBe(false); });
  it('preserves the exact unknown block-save key across opening and closing MD export', async () => { vi.stubGlobal('crypto', webcrypto); const keys: string[] = []; const mock = fetcher((url, options) => { if (!url.includes('/doc_one/body') || options.method !== 'PATCH') return undefined; keys.push(new Headers(options.headers).get('Idempotency-Key')!); return Promise.reject(new TypeError('lost block save response')); }); await render(); await click('테스트 블록 편집'); await click('테스트 본문 저장'); const editor = container.querySelector('[aria-label="테스트 본문"]'); const before = mock.mock.calls.length; await click('문서 내보내기'); await act(async () => window.document.querySelector<HTMLButtonElement>('[aria-label="문서 내보내기 닫기"]')!.click()); expect(mock.mock.calls.length).toBe(before); expect(container.querySelector('[aria-label="테스트 본문"]')).toBe(editor); await click('테스트 본문 저장'); expect(keys).toHaveLength(2); expect(keys[1]).toBe(keys[0]); });
  it('closes MD export on read denial while keeping the dirty editor and its navigation guard', async () => { fetcher(); await render(); await click('테스트 블록 편집'); const editor = container.querySelector<HTMLTextAreaElement>('[aria-label="테스트 본문"]')!; await act(async () => { editor.value = '권한 변경에도 남길 입력'; editor.dispatchEvent(new Event('input', { bubbles: true })); }); await click('문서 내보내기'); await act(async () => notifyHistoryReadDenied(route, new ApiError('private-denial', 403))); expect(window.document.querySelector('[aria-label="저장된 문서 내보내기"]')).toBeNull(); expect(editor.value).toBe('권한 변경에도 남길 입력'); expect(container.textContent).not.toContain('private-denial'); expect(await check()).toBe(false); });
  it('closes an old MD export owner after moving to another block of the same document', async () => {
    const previous = Object.getOwnPropertyDescriptor(HTMLElement.prototype, 'scrollIntoView'); Object.defineProperty(HTMLElement.prototype, 'scrollIntoView', { configurable: true, value: vi.fn() });
    try {
      const mock = fetcher(); await render(); await click('문서 내보내기');
      const article = container.querySelector('.doc-article'); mock.mockClear();
      await render({ ...route, blockId: 'blk_one' });
      expect(window.document.querySelector('[aria-label="저장된 문서 내보내기"]')).toBeNull();
      expect(container.querySelector('.doc-article')).toBe(article);
      expect(container.querySelector('#document-block-blk_one')?.classList.contains('doc-block-highlighted')).toBe(true);
      expect(mock).not.toHaveBeenCalled();
      await render();
      expect(container.querySelector('.doc-article')).toBe(article);
      expect(mock).not.toHaveBeenCalled();
    }
    finally { if (previous) Object.defineProperty(HTMLElement.prototype, 'scrollIntoView', previous); else Reflect.deleteProperty(HTMLElement.prototype, 'scrollIntoView'); }
  });
  it('blocks the loading target, permits other scopes, and permits a clean loaded document', async () => {
    let deliver: ((value: Response) => void) | undefined; fetcher(url => url.includes('/documents/doc_one') ? new Promise<Response>(resolve => { deliver = resolve; }) : undefined); await render(); expect(await check()).toBe(false); expect(await check('doc_two')).toBe(true); expect(await check('doc_one', { ...route, projectId: 'proj_' + '2'.repeat(32) })).toBe(true); await act(async () => { deliver!(response(document())); }); expect(await check()).toBe(true);
  });
  it.each(['제목 수정', '미디어 추가', '시트 추가'])('protects an open %s draft before its child reports dirty state', async name => {
    fetcher(); await render(); await click(name); expect(await check()).toBe(false); expect(await check('doc_two')).toBe(true); const field = container.querySelector('input'); if (field) { await act(async () => { field.dispatchEvent(new CompositionEvent('compositionstart', { bubbles: true, data: '화' })); }); expect(await check()).toBe(false); }
  });
  it('keeps a dirty block and an unknown save acknowledgement from receiving proposal writes or refresh', async () => {
    const mock = fetcher((url, options) => url.includes('/doc_one/body') && options.method === 'PATCH' ? Promise.reject(new TypeError('lost original save')) : undefined); await render(); await click('테스트 블록 편집'); const editor = container.querySelector<HTMLTextAreaElement>('[aria-label="테스트 본문"]')!; await act(async () => { editor.value = '유지할 본문  001'; editor.dispatchEvent(new Event('input', { bubbles: true })); }); expect(await check()).toBe(false); await click('테스트 본문 저장'); expect(await check()).toBe(false); const reads = mock.mock.calls.filter(([url]) => /\/documents\/doc_one(?:\?|$)/.test(url)).length; await saved(); expect(mock.mock.calls.filter(([url]) => /\/documents\/doc_one(?:\?|$)/.test(url))).toHaveLength(reads); expect(editor.value).toBe('유지할 본문  001'); expect(container.textContent).toContain('입력은 유지');
  });
  it('rechecks dirty and composition after a delayed saved refresh instead of accepting it or remounting the editor', async () => {
    let delayed = false; let deliver: ((value: Response) => void) | undefined; fetcher(url => delayed && /\/documents\/doc_one(?:\?|$)/.test(url) ? new Promise<Response>(resolve => { deliver = resolve; }) : undefined); await render(); delayed = true; await saved(); await click('제목 수정'); const input = container.querySelector<HTMLInputElement>('.doc-title-form input')!; await act(async () => { Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!.call(input, '뒤늦게 시작한 제목 초안'); input.dispatchEvent(new Event('input', { bubbles: true })); input.dispatchEvent(new CompositionEvent('compositionstart', { bubbles: true, data: '화' })); }); await act(async () => { deliver!(response(document('doc_one', '늦은 서버 제목'))); }); expect(container.querySelector('.doc-title-form input')).toBe(input); expect(input.value).toBe('뒤늦게 시작한 제목 초안'); expect(container.querySelector('h1')!.textContent).toBe('저장 제목'); expect(container.textContent).toContain('편집 중인 입력은 유지'); expect(container.textContent).not.toContain('저장 원문과 Git 상태를 확인했습니다');
  });
  it('ignores a late saved refresh after switching document owner', async () => {
    let delayed = false; let deliver: ((value: Response) => void) | undefined; fetcher(url => delayed && /\/documents\/doc_one(?:\?|$)/.test(url) ? new Promise<Response>(resolve => { deliver = resolve; }) : undefined); await render(); delayed = true; await saved(); await render({ ...route, documentId: 'doc_two' }); await act(async () => { deliver!(response(document('doc_one', '이전 문서 늦은 응답'))); }); expect(container.querySelector('h1')!.textContent).toBe('저장 제목'); expect(container.textContent).not.toContain('이전 문서 늦은 응답'); expect(await check('doc_two')).toBe(true);
  });
});

describe('new document creation and existing editor preservation', () => {
  it('allows a new document alongside an unrelated dirty block and refreshes only the catalog and Git status', async () => {
    const mock = fetcher(); await render(); await click('테스트 블록 편집'); const editor = container.querySelector<HTMLTextAreaElement>('[aria-label="테스트 본문"]')!;
    await act(async () => { editor.value = '현재 편집 중인 본문  001'; editor.dispatchEvent(new Event('input', { bubbles: true })); });
    expect(await checkCreate()).toBe(true); const reads = mock.mock.calls.filter(([url]) => /\/documents\/doc_one(?:\?|$)/.test(url)).length;
    await act(async () => notifyDocumentCreated(route, 'doc_new', 'op_new')); expect(mock.mock.calls.filter(([url]) => /\/documents\/doc_one(?:\?|$)/.test(url))).toHaveLength(reads); expect(container.querySelector('[aria-label="테스트 본문"]')).toBe(editor); expect(editor.value).toBe('현재 편집 중인 본문  001'); expect(container.textContent).toContain('열린 문서의 입력은 유지');
  });
  it('blocks an open direct creation form and composition without replacing its draft', async () => {
    fetcher(); await render(); await click('새 문서');
    expect(await checkCreate()).toBe(false); const field = container.querySelector<HTMLTextAreaElement>('[aria-label="첫 블록 내용"]')!;
    await act(async () => { Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value')!.set!.call(field, '직접 생성 원문 초안'); field.dispatchEvent(new Event('input', { bubbles: true })); field.dispatchEvent(new CompositionEvent('compositionstart', { bubbles: true })); }); expect(await checkCreate()).toBe(false); await act(async () => notifyDocumentCreated(route, 'doc_new', 'op_new')); expect(field.value).toBe('직접 생성 원문 초안');
    await act(async () => field.dispatchEvent(new CompositionEvent('compositionend', { bubbles: true }))); await click('작성 취소'); expect(await checkCreate()).toBe(true);
  });
  it('blocks a new apply during an unresolved original save but permits read-only receipt notification', async () => {
    fetcher((url, options) => url.includes('/doc_one/body') && options.method === 'PATCH' ? Promise.reject(new TypeError('lost original save')) : undefined); await render(); await click('테스트 블록 편집'); await click('테스트 본문 저장'); expect(await checkCreate()).toBe(false); await act(async () => notifyDocumentCreated(route, 'doc_new', 'op_new')); expect(container.querySelector('[aria-label="테스트 본문"]')).not.toBeNull(); expect(container.textContent).toContain('현재 입력');
  });
  it('ignores a delayed new-document catalog response after switching project owner', async () => {
    let delayed = false; let deliver: ((value: Response) => void) | undefined; fetcher(url => delayed && url.includes(route.projectId) && /\/resources(?:\?|$)/.test(url) ? new Promise<Response>(resolve => { deliver = resolve; }) : undefined); await render(); delayed = true; await act(async () => notifyDocumentCreated(route, 'doc_new', 'op_new')); await render({ ...route, projectId: 'proj_' + '2'.repeat(32) }); await act(async () => deliver!(response({ items: [{ id: 'doc_foreign', title: '이전 프로젝트 늦은 목록', module: 'general', status: 'idea' }], total: 1, limit: 100, offset: 0, digest, diagnostics: [] }))); expect(container.textContent).not.toContain('이전 프로젝트 늦은 목록');
  });
});


describe('shared history read revocation', () => {
  it('closes document history on a same-project sheet denial without losing an unresolved undo ticket or dirty editor', async () => {
    vi.stubGlobal('crypto', webcrypto); const owner = { projectId: route.projectId, documentId: route.documentId! }; const ticket: BlockHistoryRevertTicket = { action: 'apply', id: 'hrevert_' + '1'.repeat(32), blockId: 'blk_one', ticket: { key: 'opaque-apply-key_1234567890', body: { request_id: 'req_original_apply', expected_preview_digest: digest } } }; saveBlockHistoryRevertHint(owner, ticket.id, ticket); let deliver: ((value: Response) => void) | undefined; let pendingSignal: AbortSignal | undefined;
    fetcher((url, options) => url.includes('/history-reverts/') ? new Promise(resolve => { deliver = resolve; pendingSignal = options.signal as AbortSignal; }) : /\/history(?:\?|$)/.test(url) ? Promise.resolve(response(documentHistoryList({ document_id: route.documentId!, items: [], scanned_commits: 0 }))) : undefined); await render(); await click('테스트 블록 편집'); const editor = container.querySelector<HTMLTextAreaElement>('[aria-label="테스트 본문"]')!; await act(async () => { editor.value = '남겨둘 부모 원문  001'; editor.dispatchEvent(new Event('input', { bubbles: true })); }); await click('Git 이력'); expect(container.querySelector('[aria-label="문서 Git 이력"]')).not.toBeNull(); expect(deliver).toBeDefined(); await act(async () => notifyHistoryReadDenied(route, new ApiError('현재 시트 읽기 권한 없음', 403))); expect(container.querySelector('[aria-label="문서 Git 이력"]')).toBeNull(); expect(pendingSignal?.aborted).toBe(true); expect(readBlockHistoryRevertHint(owner)?.pending).toEqual(ticket); expect(editor.value).toBe('남겨둘 부모 원문  001'); await act(async () => deliver!(response({ invalid: 'old delayed reply' }))); expect(readBlockHistoryRevertHint(owner)?.pending).toEqual(ticket); expect(container.querySelector('[aria-label="테스트 본문"]')).toBe(editor);
  });
});

describe('single right panel and lighter document blocks', () => {
  it('opens history and references only as a toggled panel without an outline and hides whitespace-only preserved text', async () => {
    const value = document();
    value.blocks = [value.blocks[0], { id: null, kind: 'unsupported/raw', start: 10, end: 12, body: '\n\n', attrs: {}, digest, editable: false }, { id: 'blk_two', kind: 'gd-block', start: 12, end: 20, body: '두 번째 본문', attrs: {}, digest, editable: true }];
    fetcher((url, options) => url.includes('/documents/doc_one') && !url.includes('/history') && (!options?.method || options.method === 'GET') ? Promise.resolve(response(value)) : undefined);
    await render();
    const tab = (name: string) => [...container.querySelectorAll<HTMLButtonElement>('[role="tab"]')].find(item => item.textContent === name)!;
    expect(window.document.documentElement.classList.contains('doc-panel-host')).toBe(true);
    expect(container.querySelector('.doc-panel')).toBeNull(); expect(container.querySelector('nav[aria-label="문서 목차"]')).toBeNull();
    await click('Git 이력');
    expect([...container.querySelectorAll('.doc-panel [role="tab"]')].map(item => item.textContent)).toEqual(['이력', '참조']);
    expect(tab('이력').getAttribute('aria-selected')).toBe('true');
    await act(async () => tab('참조').click());
    expect(tab('참조').getAttribute('aria-selected')).toBe('true'); expect(container.querySelector('.doc-panel')?.getAttribute('data-panel')).toBe('references');
    await click('참조');
    expect(container.querySelector('.doc-panel')?.getAttribute('data-panel')).toBe('history');
    await click('문서 패널 닫기');
    expect(container.querySelector('.doc-panel')).toBeNull();
    expect(container.querySelectorAll('.doc-block')).toHaveLength(2); expect(container.querySelector('.doc-source pre')?.textContent).toBe('저장 원문');
    expect(container.querySelector('[aria-label="저장과 Git 상태"]')).toBeNull();
    expect(container.textContent).not.toContain('기획 기록'); expect(container.querySelector('.doc-block-select')).toBeNull();
  });
  it('closes an open-document tab and moves from the shown one to the document start', async () => {
    fetcher(); const navigate = vi.fn();
    await act(async () => root.render(createElement(DocumentWorkspace, { route, navigate })));
    expect([...container.querySelectorAll('.doc-tabs a')].map(item => item.textContent)).toEqual(['저장 제목']);
    await click('저장 제목 탭 닫기');
    expect(navigate).toHaveBeenCalledWith(expect.stringMatching(/\/docs(\?|$)/));
    expect(navigate.mock.calls[0][0]).not.toContain('doc_one');
  });
  it('keeps a dirty block when its tab close is asked and shows the save-first notice', async () => {
    fetcher(); const navigate = vi.fn();
    await act(async () => root.render(createElement(DocumentWorkspace, { route, navigate })));
    await click('테스트 블록 편집'); const editor = container.querySelector<HTMLTextAreaElement>('[aria-label="테스트 본문"]')!;
    await act(async () => { editor.value = '닫기 전 입력 001'; editor.dispatchEvent(new Event('input', { bubbles: true })); });
    await click('저장 제목 탭 닫기');
    expect(navigate).not.toHaveBeenCalled(); expect(editor.value).toBe('닫기 전 입력 001'); expect(container.textContent).toContain('먼저 저장하거나 편집을 취소');
  });
});

describe('document workspace writes', () => {
  async function input(field: HTMLInputElement | HTMLTextAreaElement, text: string) {
    const prototype = field instanceof HTMLInputElement ? HTMLInputElement.prototype : HTMLTextAreaElement.prototype;
    await act(async () => {
      Object.getOwnPropertyDescriptor(prototype, 'value')!.set!.call(field, text);
      field.dispatchEvent(new Event('input', { bubbles: true }));
    });
  }

  it('creates and edits originals with the session token and versioned save tickets', async () => {
    vi.stubGlobal('crypto', webcrypto);
    const mock = fetcher((url, options) => {
      if (/\/ids(?:\?|$)/.test(url)) return Promise.resolve(response({ ids: ['doc_new', 'blk_new'] }));
      if (options.method === 'POST' || options.method === 'PATCH') return Promise.resolve(response({ saved: true, committed: false }));
      return undefined;
    });
    await render();
    await click('제목 수정');
    await input(container.querySelector('.doc-title-form input')!, '수정된 제목');
    await click('제목 저장');
    await click('테스트 블록 편집');
    await click('테스트 본문 저장');
    await click('테스트 편집 취소');
    await render({ ...route, documentId: null });
    expect(button('새 문서').disabled).toBe(false);
    await click('새 문서');
    await input(container.querySelector('.doc-create input')!, '새 초안');
    await input(container.querySelector('.doc-create textarea')!, '새 본문');
    await act(async () => container.querySelector('form.doc-create')!.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true })));

    const writes = mock.mock.calls.filter(([, options]) => options.method === 'POST' || options.method === 'PATCH');
    expect(writes.map(([url]) => url.split('/projects/')[1]?.replace(route.projectId, ''))).toEqual([
      '/documents/doc_one/metadata', '/documents/doc_one/body',
      '/ids', '/documents',
    ]);
    for (const [, options] of writes) {
      const headers = new Headers(options.headers);
      expect(headers.get('X-GDP-Session')).toBeTruthy();
      expect(headers.get('Idempotency-Key')).toBeTruthy();
    }
    expect(JSON.parse(writes[0][1].body as string)).toMatchObject({ expected_digest: digest, patch: { title: '수정된 제목' } });
    expect(JSON.parse(writes[1][1].body as string)).toMatchObject({ expected_digest: digest });
    expect(JSON.parse(writes[3][1].body as string)).toMatchObject({
      metadata: { id: 'doc_new', title: '새 초안', status: 'draft' },
      blocks: [{ id: 'blk_new', body: '새 본문' }],
    });
  });
});
