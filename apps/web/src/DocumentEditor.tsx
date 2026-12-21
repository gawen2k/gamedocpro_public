import { createContext, useContext, useEffect, useLayoutEffect, useMemo, useRef, useState, type MutableRefObject, type ReactNode } from 'react';
import { EditorContent, NodeViewWrapper, ReactNodeViewRenderer, useEditor, type NodeViewProps } from '@tiptap/react';
import { EditorState, Selection } from '@tiptap/pm/state';
import { ApiError } from './apiError';
import { isComposing } from './editor';
import {
  AtomUnit, documentContent, editBaseline, insertTextUnit, internalChange, planDocumentEdits, referenceAttributes, removedBlocks, savedUnitIds,
  startSelection, toggleUnitSource, unitAt, unitPosition, wholeDocumentExtensions, type DocumentEdit, type EditBaseline,
} from './documentEdit';
import type { Block } from './types';
import { t } from './i18n';

/** The saved document an editor works on; `digest` changes with every save. */
export type EditedDocument = { digest: string; blocks: Block[] };
export type DocumentEditorHandle = {
  /** Unsaved edits against the document the editor was opened from. */
  edits: () => DocumentEdit[];
  /** The saved block holding the cursor, so the reading view can return to it. */
  currentBlock: () => string | null;
};
export type DocumentEditorProps = {
  document: EditedDocument;
  /** Where editing starts; `null` is the beginning of the document. */
  startBlockId: string | null;
  onSave: (edits: DocumentEdit[]) => Promise<void>;
  onDirtyChange: (dirty: boolean) => void;
  onCancel: () => void;
  /** Media, sheets and read-only source, shown in place while the text around them is edited. */
  renderReference: (block: Block, index: number) => ReactNode;
  disabled?: boolean;
  handle?: MutableRefObject<DocumentEditorHandle | null>;
};

type Reference = { blocks: Block[]; render: DocumentEditorProps['renderReference'] };
const ReferenceContext = createContext<Reference | null>(null);
function ReferenceView({ node }: NodeViewProps) {
  const reference = useContext(ReferenceContext); const index = node.attrs.index as number;
  const block = reference?.blocks[index];
  const kind = block?.kind === 'gd-media' ? 'media' : block?.kind === 'gd-sheet' ? 'sheet' : 'raw';
  return <NodeViewWrapper className={`doc-block doc-block-${kind} ${String(node.attrs.layout)}`}>
    {block && reference?.render(block, index)}
  </NodeViewWrapper>;
}
const ReferenceUnit = AtomUnit.extend({
  addNodeView() {
    return ReactNodeViewRenderer(ReferenceView, {
      attrs: ({ node }): Record<string, string> => ({
        class: `react-renderer doc-edit-unit doc-edit-atom ${String(node.attrs.layout)}`,
        ...(node.attrs.blockId ? { id: `document-block-${String(node.attrs.blockId)}` } : {}),
        ...(node.attrs.width ? { style: `--media-width: ${String(node.attrs.width)}` } : {}),
      }),
    });
  },
});

const lockedNotice = t('읽기 전용 원문 구간이 포함되어 있어 지우지 않았습니다. 그 구간을 빼고 선택해 주세요.');

export default function DocumentEditor({ document, startBlockId, onSave, onDirtyChange, onCancel, renderReference, disabled = false, handle }: DocumentEditorProps) {
  const [dirty, setDirty] = useState(false);
  const [pending, setPending] = useState(false);
  const [failed, setFailed] = useState(false);
  const [notice, setNotice] = useState('');
  const dirtyRef = useRef(false); const pendingRef = useRef(false); const composing = useRef(false); const mounted = useRef(true); const refocus = useRef(false); const wrapper = useRef<HTMLDivElement>(null);
  const disabledRef = useRef(disabled); disabledRef.current = disabled;
  const saveRef = useRef(onSave); saveRef.current = onSave;
  const reportRef = useRef(onDirtyChange); reportRef.current = onDirtyChange;
  const commitRef = useRef<() => void>(() => {});
  const accepted = useRef(document);
  const baseline = useRef<EditBaseline>(new Map());
  const reportDirty = (value: boolean) => { dirtyRef.current = value; setDirty(value); reportRef.current(value); };

  // Extensions and the first content belong to this editor instance; later documents arrive through the effect below.
  const [setup] = useState(() => ({ extensions: wholeDocumentExtensions({ onRefused: () => setNotice(lockedNotice) }, ReferenceUnit), content: documentContent(document.blocks) }));
  const editor = useEditor({
    extensions: setup.extensions, content: setup.content,
    editable: !disabled && !pending, shouldRerenderOnTransaction: true,
    onCreate: ({ editor: created }) => { if (!baseline.current.size) baseline.current = editBaseline(accepted.current.blocks, created.state.doc); },
    onUpdate: ({ transaction }) => { if (transaction.getMeta(internalChange)) return; reportDirty(true); setFailed(false); setNotice(''); },
    editorProps: {
      attributes: { 'aria-label': t('문서 편집기'), role: 'textbox', 'aria-multiline': 'true', class: 'doc-blocks' },
      handleDOMEvents: {
        compositionstart: () => { composing.current = true; return false; },
        compositionend: () => { composing.current = false; return false; },
        // Keyboards that insert several lines at once (a clipboard suggestion, dictation) would make the
        // browser split the block itself; handle that text like a plain-text paste instead.
        beforeinput: (view, event) => {
          if (view.composing || !event.data?.includes('\n') || !['insertText', 'insertReplacementText'].includes(event.inputType)) return false;
          event.preventDefault(); view.pasteText(event.data); return true;
        },
      },
      handleKeyDown: (_view, event) => {
        if (event.key === 'Enter' && (composing.current || isComposing(event))) return true;
        if (event.key === 'Enter' && (event.ctrlKey || event.metaKey)) { event.preventDefault(); commitRef.current(); return true; }
        return false;
      },
    },
  });

  useEffect(() => { mounted.current = true; return () => { mounted.current = false; }; }, []);
  useEffect(() => {
    editor.setEditable(!disabled && !pending, false);
    // Locking the surface during a save drops its focus; typing continues where it was.
    if (!disabled && !pending && refocus.current) { refocus.current = false; editor.view.focus(); }
  }, [disabled, editor, pending]);
  useLayoutEffect(() => {
    if (!baseline.current.size) baseline.current = editBaseline(accepted.current.blocks, editor.state.doc);
    editor.view.dispatch(editor.state.tr.setSelection(startSelection(editor.state.doc, startBlockId)));
    editor.view.focus();
  }, [editor]);
  useEffect(() => {
    if (dirtyRef.current || pendingRef.current || accepted.current.digest === document.digest) return;
    const { state, view } = editor; const ids = savedUnitIds(document.blocks, state.doc);
    if (ids) {
      // This editor's own save: keep the cursor and undo history, and adopt the IDs of new blocks.
      const tr = state.tr; const reference = referenceAttributes(document.blocks); let unit = 0;
      state.doc.forEach((node, offset) => {
        const blockId = ids[unit++]; if (!blockId) return;
        if (node.type.name === 'gdAtom') tr.setNodeMarkup(offset, undefined, { ...node.attrs, blockId, ...reference(document.blocks.findIndex(block => block.id === blockId)) });
        else if (node.attrs.blockId !== blockId) tr.setNodeMarkup(offset, undefined, { ...node.attrs, blockId });
      });
      if (tr.docChanged) view.dispatch(tr.setMeta(internalChange, true).setMeta('addToHistory', false));
    } else {
      // Another save changed the document: reopen it near the same place with a fresh history.
      const next = state.schema.nodeFromJSON(documentContent(document.blocks));
      view.updateState(EditorState.create({ doc: next, plugins: state.plugins, selection: Selection.near(next.resolve(Math.min(state.selection.from, next.content.size)), 1) }));
    }
    accepted.current = document;
    baseline.current = editBaseline(document.blocks, editor.state.doc);
  }, [document, editor, dirty, pending]);

  function edits(): DocumentEdit[] { return planDocumentEdits(baseline.current, editor.state.doc); }
  useLayoutEffect(() => {
    if (!handle) return;
    handle.current = { edits, currentBlock: () => (unitAt(editor.state)?.node.attrs.blockId as string | null | undefined) ?? null };
    return () => { handle.current = null; };
  }, [editor, handle]);

  function show(blockId: string) {
    const position = unitPosition(editor.state.doc, blockId); if (position === null) return;
    editor.view.dispatch(editor.state.tr.setSelection(startSelection(editor.state.doc, blockId)).scrollIntoView()); editor.view.focus();
  }
  async function commit() {
    if (!dirtyRef.current || pendingRef.current || disabledRef.current || composing.current) return;
    let changes: DocumentEdit[] = [];
    refocus.current = wrapper.current?.contains(window.document.activeElement) ?? false;
    pendingRef.current = true; setPending(true); setFailed(false); editor.setEditable(false, false);
    let refused: string | null = null;
    try {
      changes = edits();
      // Typing that ended up equal to the saved document needs no save.
      if (changes.length) await saveRef.current(changes);
      if (mounted.current) reportDirty(false);
    } catch (problem) {
      // A stale digest or failed request leaves the editor and its dirty flag intact.
      if (mounted.current) setFailed(true);
      if (problem instanceof ApiError && problem.code === 'invalid_block_body') {
        const index = (problem.details as { operation_index?: unknown } | null)?.operation_index;
        const edit = typeof index === 'number' ? changes[index] : undefined;
        if (edit?.op === 'replace_block') refused = edit.block_id;
      }
    } finally {
      pendingRef.current = false;
      if (mounted.current) { setPending(false); if (refused) show(refused); }
    }
  }
  commitRef.current = () => { void commit(); };
  function cancel() {
    if (pendingRef.current || composing.current) return;
    reportDirty(false); setFailed(false); onCancel();
  }

  const reference = useMemo<Reference>(() => ({ blocks: document.blocks, render: renderReference }), [document.blocks, renderReference]);
  const removed = dirty ? removedBlocks(baseline.current, editor.state.doc) : [];
  const removedText = removed.filter(block => block.kind === 'gd-block').length;
  const removedReferences = removed.length - removedText;
  const locked = disabled || pending; const unit = unitAt(editor.state)?.node.type.name;
  const run = (action: () => void) => () => { if (!composing.current) action(); };
  // Toolbar presses keep the text selection they act on.
  const keepSelection = (event: { preventDefault: () => void }) => event.preventDefault();
  return <div className="editor-wrap document-editor" aria-busy={pending} ref={wrapper}>
    <div className="editor-toolbar" onMouseDown={keepSelection}>
      <div className="document-format-actions" role="group" aria-label={t('문서 서식')}>
        <button type="button" disabled={locked || unit !== 'gdBlock'} aria-pressed={editor.isActive('bold')} onClick={run(() => { editor.chain().focus().toggleBold().run(); })}>{t('굵게')}</button>
        <button type="button" disabled={locked || unit !== 'gdBlock'} aria-pressed={editor.isActive('bulletList')} onClick={run(() => { editor.chain().focus().toggleBulletList().run(); })}>{t('글머리 목록')}</button>
        <button type="button" disabled={locked || unit !== 'gdBlock'} aria-pressed={editor.isActive('orderedList')} onClick={run(() => { editor.chain().focus().toggleOrderedList().run(); })}>{t('번호 목록')}</button>
        <button type="button" disabled={locked || !unit || unit === 'gdAtom'} aria-pressed={unit === 'gdSource'} title={t('커서가 있는 블록을 Markdown 원문으로 편집')} onClick={run(() => { setNotice(toggleUnitSource(editor, baseline.current) ? '' : t('이 블록은 서식 편집에서 원문이 달라질 수 있어 Markdown 원문으로만 편집합니다.')); })}>{t('Markdown 원문 편집')}</button>
        <button type="button" disabled={locked || !unit} title={t('커서가 있는 블록 아래에 새 블록 추가')} onClick={run(() => { insertTextUnit(editor); })}>{t('아래에 새 블록')}</button>
      </div>
      <span className="muted">{t('Ctrl / ⌘ + Enter로 저장')}</span>
    </div>
    <ReferenceContext.Provider value={reference}><EditorContent editor={editor} /></ReferenceContext.Provider>
    <div className="editor-footer"><span role="status">{notice || (pending ? t('원본 저장 중…') : failed ? t('저장 실패 · 입력 유지됨') : dirty ? t('저장하지 않은 편집') : t('저장된 내용'))}
      {!notice && !pending && removed.length > 0 && ` · ${t('저장하면 {items}가 문서에서 빠집니다', { items: [removedText && t('텍스트 블록 {count}개', { count: removedText }), removedReferences && t('미디어·시트 참조 {count}개', { count: removedReferences })].filter(Boolean).join(', ') })}`}</span>
      <button type="button" disabled={pending} onClick={cancel}>{dirty ? t('편집 취소') : t('편집 닫기')}</button>
      <button type="button" className="primary" disabled={!dirty || locked} onClick={() => void commit()}>{t('원본 저장')}</button>
    </div>
  </div>;
}
