import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, createElement } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import type { Editor } from '@tiptap/core';
import { NodeSelection, TextSelection } from '@tiptap/pm/state';
import { ApiError } from './apiError';
import DocumentEditor, { type DocumentEditorHandle, type DocumentEditorProps } from './DocumentEditor';
import { conflictingBlocks, documentContent, unitPosition, withoutUnitIdentity, type DocumentEdit } from './documentEdit';
import type { Block } from './types';

const block = (id: string | null, body: string, extra: Partial<Block> = {}): Block => ({ id, kind: 'gd-block', body, digest: `digest-${id}-${body}`, start: 0, end: 1, attrs: {}, editable: true, ...extra });
const gap = block(null, '\n', { kind: 'unsupported/raw', editable: false });
const media = block('blk_media', '설명\n', { kind: 'gd-media', attrs: { asset: 'asset_one' }, editable: true });
const raw = block(null, '<section data-x="1">보존</section>\n', { kind: 'unsupported/raw', editable: false });
const tableBody = '| 이름 | 체력 |\n| --- | ---: |\n| 보스 | 120 |\n';
const first = block('blk_first', '## 전투\n\n체력 **120**.\n'); const second = block('blk_second', '보스는 예외.\n'); const table = block('blk_table', tableBody);
const opened = (...blocks: Block[]) => ({ digest: blocks.map(item => item.digest).join('|'), blocks });

let container: HTMLDivElement; let root: Root; let props: DocumentEditorProps; const handle: { current: DocumentEditorHandle | null } = { current: null };
beforeEach(() => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  // jsdom has no layout; ProseMirror asks for rectangles when it scrolls to the cursor.
  Range.prototype.getClientRects = () => [] as unknown as DOMRectList; Range.prototype.getBoundingClientRect = () => new DOMRect();
  container = document.createElement('div'); document.body.append(container); root = createRoot(container);
  props = { document: opened(first, gap, second), startBlockId: null, onSave: vi.fn().mockResolvedValue(undefined), onDirtyChange: vi.fn(), onCancel: vi.fn(), handle, renderReference: item => createElement('span', { className: 'test-reference' }, `참조 ${item.id ?? item.body}`) };
});
afterEach(async () => { await act(async () => root.unmount()); container.remove(); vi.unstubAllGlobals(); });
async function render(next: Partial<DocumentEditorProps> = {}) { props = { ...props, ...next }; await act(async () => root.render(createElement(DocumentEditor, props))); await act(async () => { await Promise.resolve(); }); }
const surface = () => container.querySelector<HTMLElement & { editor: Editor }>('[aria-label="문서 편집기"]')!;
const editor = () => surface().editor;
const units = () => { const list: [string, string | null, string][] = []; editor().state.doc.forEach(node => list.push([node.type.name, node.attrs.blockId as string | null, node.textContent])); return list; };
function button(label: string) { const found = [...container.querySelectorAll('button')].find(item => item.textContent === label); if (!found) throw new Error(`Missing button: ${label}`); return found; }
async function click(label: string) { await act(async () => { button(label).click(); }); }
/** Puts the cursor `offset` characters into the n-th text line of a block. */
async function cursor(id: string, position: 'start' | 'end' = 'start') {
  await act(async () => {
    const at = unitPosition(editor().state.doc, id)!; const node = editor().state.doc.nodeAt(at)!;
    const target = position === 'start' ? TextSelection.near(editor().state.doc.resolve(at + 1), 1) : TextSelection.near(editor().state.doc.resolve(at + node.nodeSize - 1), -1);
    editor().view.dispatch(editor().state.tr.setSelection(target));
  });
}
async function type(text: string) { await act(async () => { editor().view.dispatch(editor().state.tr.insertText(text)); }); }
async function press(key: string, init: KeyboardEventInit = {}) { await act(async () => { surface().dispatchEvent(new KeyboardEvent('keydown', { key, bubbles: true, cancelable: true, ...init })); }); }
const saved = () => (props.onSave as ReturnType<typeof vi.fn>).mock.calls.at(-1)![0] as DocumentEdit[];

describe('one editor for the whole document', () => {
  it('opens every block in one surface with the cursor at the chosen block and saves nothing by itself', async () => {
    await render({ document: opened(first, gap, media, second, table, raw), startBlockId: 'blk_second' });
    expect(container.querySelectorAll('[contenteditable="true"]')).toHaveLength(1);
    expect(units().map(([type, id]) => [type, id])).toEqual([['gdBlock', 'blk_first'], ['gdAtom', 'blk_media'], ['gdBlock', 'blk_second'], ['gdSource', 'blk_table'], ['gdAtom', null], ['gdBlock', null]]);
    expect(handle.current!.currentBlock()).toBe('blk_second'); expect(editor().state.selection.$from.parentOffset).toBe(0);
    expect([...container.querySelectorAll('.test-reference')].map(node => node.textContent)).toEqual(['참조 blk_media', `참조 ${raw.body}`]);
    expect(container.querySelector('#document-block-blk_table')?.textContent).toBe(tableBody.replace(/\n$/, ''));
    expect(handle.current!.edits()).toEqual([]); expect(props.onSave).not.toHaveBeenCalled(); expect(button('원본 저장').disabled).toBe(true);
  });
  it('starts at the first text without a chosen block and gives an empty document a place to write', async () => {
    await render(); expect(handle.current!.currentBlock()).toBe('blk_first');
    await act(async () => root.unmount()); root = createRoot(container);
    await render({ document: { digest: 'empty', blocks: [] } }); await type('첫 문장'); await click('원본 저장');
    expect(saved()).toEqual([{ op: 'insert_blocks', after_block_id: null, bodies: ['첫 문장'] }]);
  });
  it('saves edits in several blocks together and leaves untouched blocks alone', async () => {
    await render({ document: opened(first, gap, second, table) });
    await cursor('blk_first', 'end'); await type(' 첫 수정'); await cursor('blk_table', 'end'); await type('\n| 일반 | 010 |');
    expect(props.onDirtyChange).toHaveBeenLastCalledWith(true); await click('원본 저장');
    expect(saved()).toEqual([
      { op: 'replace_block', block_id: 'blk_first', body: '## 전투\n\n체력 **120**. 첫 수정' },
      { op: 'replace_block', block_id: 'blk_table', body: `${tableBody}| 일반 | 010 |` },
    ]);
    expect(props.onDirtyChange).toHaveBeenLastCalledWith(false);
  });
  it('removes and merges blocks across one selection, keeping the first ID', async () => {
    await render({ document: opened(first, second, block('blk_third', '셋째 문장\n')) });
    await act(async () => {
      const { doc } = editor().state; const from = unitPosition(doc, 'blk_second')! + 2 + 3; const to = unitPosition(doc, 'blk_third')! + 2 + 3;
      editor().view.dispatch(editor().state.tr.setSelection(TextSelection.create(doc, from, to)));
    });
    await press('Backspace');
    expect(units().map(item => item[1])).toEqual(['blk_first', 'blk_second']); expect(container.textContent).toContain('텍스트 블록 1개가 문서에서 빠집니다');
    await click('원본 저장');
    expect(saved()).toEqual([{ op: 'replace_block', block_id: 'blk_second', body: '보스는문장' }, { op: 'delete_block', block_id: 'blk_third' }]);
  });
  it('joins a block to the one before it with Backspace and brings the ID back with undo', async () => {
    await render({ document: opened(second, block('blk_third', '셋째 문장\n')) });
    await cursor('blk_third'); await press('Backspace');
    expect(units().map(item => item[1])).toEqual(['blk_second']);
    await act(async () => { editor().commands.undo(); });
    expect(units().map(item => item[1])).toEqual(['blk_second', 'blk_third']); expect(handle.current!.edits()).toEqual([]);
    // Nothing differs from the saved document any more, so the save button only clears the state.
    await click('원본 저장'); expect(props.onSave).not.toHaveBeenCalled(); expect(props.onDirtyChange).toHaveBeenLastCalledWith(false);
  });
  it('keeps repeated Enter inside the block and starts another block only on request', async () => {
    await render(); await cursor('blk_first', 'end'); await press('Enter'); await press('Enter'); await press('Enter'); await type('이어 쓴 문단');
    expect(units()).toHaveLength(2);
    await click('아래에 새 블록'); await type('새 블록 문장');
    expect(units().map(item => item[1])).toEqual(['blk_first', null, 'blk_second']); await click('원본 저장');
    expect(saved()).toEqual([
      { op: 'replace_block', block_id: 'blk_first', body: '## 전투\n\n체력 **120**.\n\n이어 쓴 문단' },
      { op: 'insert_blocks', after_block_id: 'blk_first', bodies: ['새 블록 문장'] },
    ]);
  });
  it('replaces all text with Ctrl+A while the first block keeps its ID', async () => {
    await render(); await press('a', { ctrlKey: true }); await type('전부 새로');
    await click('원본 저장');
    const edits = saved(); expect(edits).toHaveLength(2); expect(edits[0]).toMatchObject({ op: 'replace_block', block_id: 'blk_first' }); expect(edits[1]).toEqual({ op: 'delete_block', block_id: 'blk_second' });
  });
  it('removes a selected media reference but never a read-only source section', async () => {
    await render({ document: opened(first, media, raw, second) });
    const select = async (index: number) => act(async () => { let at = 0; editor().state.doc.forEach((_node, offset, position) => { if (position === index) at = offset; }); editor().view.dispatch(editor().state.tr.setSelection(NodeSelection.create(editor().state.doc, at))); });
    await select(2); await press('Backspace'); expect(units()).toHaveLength(4); expect(container.textContent).toContain('읽기 전용 원문 구간'); expect(props.onDirtyChange).not.toHaveBeenCalledWith(true);
    await select(1); await press('Backspace'); expect(units()).toHaveLength(3); expect(container.textContent).toContain('미디어·시트 참조 1개');
    await click('원본 저장'); expect(saved()).toEqual([{ op: 'delete_block', block_id: 'blk_media' }]);
  });
  it('does not mix Markdown source with the rich text around it', async () => {
    await render({ document: opened(first, table, second) });
    await cursor('blk_table'); await press('Backspace'); await cursor('blk_second'); await press('Backspace'); await cursor('blk_first', 'end'); await press('Delete');
    expect(units().map(item => item[0])).toEqual(['gdBlock', 'gdSource', 'gdBlock']); expect(handle.current!.edits()).toEqual([]);
    await cursor('blk_table', 'end'); await press('Enter'); expect(units()[1][2]).toBe(tableBody);
  });
  it('shows a block as its exact Markdown source and back without marking a change', async () => {
    await render(); await click('Markdown 원문 편집');
    expect(units()[0]).toEqual(['gdSource', 'blk_first', '## 전투\n\n체력 **120**.']); expect(handle.current!.edits()).toEqual([]); expect(props.onDirtyChange).not.toHaveBeenCalledWith(true);
    await click('Markdown 원문 편집'); expect(units()[0][0]).toBe('gdBlock'); expect(handle.current!.edits()).toEqual([]);
  });
  it('drops fixed IDs and references from pasted document content', async () => {
    await render({ document: opened(first, media, table) });
    const { doc } = editor().state; const slice = withoutUnitIdentity(doc.slice(0, doc.content.size));
    const kinds: [string, unknown][] = []; slice.content.forEach(node => kinds.push([node.type.name, node.attrs.blockId ?? null]));
    expect(kinds).toEqual([['heading', null], ['paragraph', null], ['gdSource', null], ['paragraph', null]]);
  });
  it('keeps CRLF originals on CRLF and ignores blank separators when building content', async () => {
    const crlf = block('blk_crlf', '첫 줄\r\n\r\n둘째 줄\r\n'); await render({ document: opened(crlf, gap) }); expect(handle.current!.edits()).toEqual([]);
    await cursor('blk_crlf', 'end'); await type('!'); expect(handle.current!.edits()).toEqual([{ op: 'replace_block', block_id: 'blk_crlf', body: '첫 줄\r\n\r\n둘째 줄!' }]);
    expect(documentContent([gap]).content).toHaveLength(1);
  });
});

describe('document edit buffer', () => {
  it('keeps unsaved input when another save arrives and takes the latest document once clean', async () => {
    await render(); await cursor('blk_second', 'end'); await type(' 내 입력');
    await render({ document: opened(first, gap, block('blk_second', '외부 수정\n')) }); expect(container.textContent).toContain('내 입력'); expect(container.textContent).not.toContain('외부 수정');
    await click('편집 취소'); expect(props.onCancel).toHaveBeenCalledOnce(); expect(props.onDirtyChange).toHaveBeenLastCalledWith(false);
  });
  it('reopens the latest document while nothing is typed', async () => {
    await render(); await render({ document: opened(first, block('blk_other', '외부 새 블록\n')) });
    expect(units().map(item => item[1])).toEqual(['blk_first', 'blk_other']); expect(handle.current!.edits()).toEqual([]); expect(props.onDirtyChange).not.toHaveBeenCalledWith(true);
  });
  it('adopts the IDs of its own saved blocks and keeps the cursor and undo history', async () => {
    let finish!: () => void; await render({ onSave: vi.fn(() => new Promise<void>(resolve => { finish = resolve; })) });
    await cursor('blk_first', 'end'); await click('아래에 새 블록'); await type('새 문장'); const at = editor().state.selection.from; await click('원본 저장');
    expect(editor().isEditable).toBe(false); expect(button('편집 취소').disabled).toBe(true);
    await render({ document: opened(first, block('blk_new', '새 문장\n'), gap, second) }); await act(async () => finish());
    expect(units().map(item => item[1])).toEqual(['blk_first', 'blk_new', 'blk_second']); expect(editor().state.selection.from).toBe(at); expect(editor().isEditable).toBe(true); expect(button('편집 닫기')).toBeDefined();
    await type(' 추가'); await click('원본 저장'); expect(saved()).toEqual([{ op: 'replace_block', block_id: 'blk_new', body: '새 문장 추가' }]);
    expect(editor().can().undo()).toBe(true);
  });
  it('keeps the input after a failed save and moves to the block the original cannot hold', async () => {
    const refusal = new ApiError('지원하지 않는 문법', 422); refusal.code = 'invalid_block_body'; refusal.details = { operation_index: 0 };
    await render({ onSave: vi.fn().mockRejectedValue(refusal) }); await cursor('blk_second', 'end'); await type(' 입력'); await cursor('blk_first'); await click('원본 저장');
    expect(container.textContent).toContain('저장 실패 · 입력 유지됨'); expect(container.textContent).toContain('보스는 예외. 입력'); expect(handle.current!.currentBlock()).toBe('blk_second');
    expect(props.onDirtyChange).toHaveBeenLastCalledWith(true); expect(button('원본 저장').disabled).toBe(false);
  });
  it('blocks Korean composition Enter and Ctrl/Meta Enter, then permits the save shortcut after composition ends', async () => {
    await render(); await cursor('blk_second', 'end'); await type(' 한글');
    await act(async () => { surface().dispatchEvent(new CompositionEvent('compositionstart', { bubbles: true })); });
    await press('Enter', { ctrlKey: true }); await press('Enter', { metaKey: true, isComposing: true });
    await act(async () => {
      surface().dispatchEvent(new CompositionEvent('compositionend', { bubbles: true }));
      const legacy = new KeyboardEvent('keydown', { key: 'Enter', ctrlKey: true, bubbles: true, cancelable: true });
      Object.defineProperty(legacy, 'keyCode', { value: 229 }); surface().dispatchEvent(legacy);
    });
    expect(props.onSave).not.toHaveBeenCalled(); await press('Enter', { ctrlKey: true }); expect(props.onSave).toHaveBeenCalledOnce();
  });
});

describe('conflicts with a save elsewhere', () => {
  it('reports only edited blocks that changed or disappeared', () => {
    const edits: DocumentEdit[] = [{ op: 'replace_block', block_id: 'blk_first', body: 'x' }, { op: 'insert_blocks', after_block_id: 'blk_second', bodies: ['y'] }];
    const changed = (item: Block) => ({ ...item, digest: 'other' });
    expect(conflictingBlocks(edits, [first, second, table], [first, changed(second), changed(table)])).toEqual([]);
    expect(conflictingBlocks(edits, [first, second], [changed(first), second])).toEqual(['blk_first']);
    expect(conflictingBlocks(edits, [first, second], [first])).toEqual(['blk_second']);
  });
});
