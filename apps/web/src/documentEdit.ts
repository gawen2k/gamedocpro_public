import { Editor, Extension, Node, type JSONContent } from '@tiptap/core';
import StarterKit from '@tiptap/starter-kit';
import { Markdown } from '@tiptap/markdown';
import { NodeSelection, Plugin, Selection, TextSelection, type EditorState } from '@tiptap/pm/state';
import { Fragment, Slice, type Node as ProseMirrorNode } from '@tiptap/pm/model';
import { hasRawDocumentHtml, isEditableDocumentBlock, isSafeDocumentLink } from './documentBlock';
import { documentLayoutClasses, documentMediaWidthStyle } from './mediaLayout';
import type { Block } from './types';
import { t } from './i18n';

/**
 * The whole document in one editor. Each top-level node is one saved block, so the cursor and the
 * selection cross blocks freely while every block keeps its fixed ID and its own original source:
 *
 * - `gdBlock`: prose whose Markdown survives a round trip, edited as rich text
 * - `gdSource`: text the rich editor would rewrite (tables, loose Markdown), edited as its source
 * - `gdAtom`: media, sheets and read-only source; shown in place, never rewritten
 */
export type DocumentEdit =
  | { op: 'replace_block'; block_id: string; body: string }
  | { op: 'insert_blocks'; after_block_id: string | null; bodies: string[] }
  | { op: 'delete_block'; block_id: string };

const unitTypes = ['gdBlock', 'gdSource', 'gdAtom'];

function proseExtensions(readonly: boolean, whole: boolean) {
  return [StarterKit.configure({
    ...(whole ? { document: false as const, trailingNode: false as const } : {}),
    link: {
      openOnClick: readonly,
      autolink: false,
      linkOnPaste: false,
      isAllowedUri: (value, context) => isSafeDocumentLink(value) && context.defaultValidate(value),
      HTMLAttributes: { target: '_blank', rel: 'noopener noreferrer nofollow' },
    },
  }), Markdown];
}

/** Prose extensions for a single Markdown body. */
export function documentBlockExtensions(readonly = false) { return proseExtensions(readonly, false); }

let probe: Editor | null = null;
function bodyCodec(): Editor {
  // One detached editor is enough to parse and serialize every block body.
  probe ??= new Editor({ element: null, extensions: documentBlockExtensions() });
  return probe;
}
const normalizeBody = (value: string) => value.replace(/\r\n/g, '\n').replace(/\n+$/, '');

/**
 * Rich content for a body, or `null` when it must be edited as source. Being able to parse a body does
 * not mean every node survived, so a source-preserving round trip is required. Formatting
 * normalization also falls back to source, which is deliberately conservative.
 */
export function parseRichBody(body: string): JSONContent[] | null {
  if (hasRawDocumentHtml(body)) return null;
  try {
    const codec = bodyCodec(); const manager = codec.markdown!;
    const document = codec.schema.nodeFromJSON(manager.parse(body)); document.check();
    const json = document.toJSON() as JSONContent;
    return normalizeBody(manager.serialize(json)) === normalizeBody(body) ? json.content ?? [] : null;
  } catch { return null; }
}
export function canUseRichDocumentBody(body: string): boolean { return parseRichBody(body) !== null; }

const emptyParagraph = (node: ProseMirrorNode) => node.type.name === 'paragraph' && node.childCount === 0;
export function unitBody(unit: ProseMirrorNode): string {
  if (unit.type.name === 'gdSource') return unit.textContent;
  // An empty paragraph has no Markdown form; the serializer would write it as `&nbsp;` or extra blank lines.
  const content: JSONContent[] = [];
  unit.forEach(child => { if (!emptyParagraph(child)) content.push(child.toJSON() as JSONContent); });
  return content.length ? bodyCodec().markdown!.serialize({ type: 'doc', content }) : '';
}

const blankRaw = (block: Block) => !block.id && !block.body.trim();
const newUnit = (): JSONContent => ({ type: 'gdBlock', attrs: { blockId: null }, content: [{ type: 'paragraph' }] });

/** Where a reference sits among the saved blocks and how it is laid out, as on the reading view. */
export function referenceAttributes(blocks: Block[]): (index: number) => { index: number; layout: string; width: string | null } {
  const layouts = documentLayoutClasses(blocks);
  return index => ({ index, layout: layouts[index] ?? '', width: (documentMediaWidthStyle(blocks[index]) as Record<string, string> | undefined)?.['--media-width'] ?? null });
}

export function documentContent(blocks: Block[]): JSONContent {
  const content: JSONContent[] = []; const reference = referenceAttributes(blocks);
  blocks.forEach((block, index) => {
    if (blankRaw(block)) return;
    if (!isEditableDocumentBlock(block)) {
      content.push({ type: 'gdAtom', attrs: { blockId: block.id, ...reference(index), locked: !(block.id && ['gd-media', 'gd-sheet'].includes(block.kind)) } });
      return;
    }
    const rich = block.attrs?.mode === 'loose' ? null : parseRichBody(block.body);
    if (rich) { content.push({ type: 'gdBlock', attrs: { blockId: block.id }, content: rich.length ? rich : [{ type: 'paragraph' }] }); return; }
    const text = block.body.replace(/\r\n/g, '\n').replace(/\n$/, '');
    content.push({ type: 'gdSource', attrs: { blockId: block.id }, content: text ? [{ type: 'text', text }] : [] });
  });
  // A place to keep writing when the document has no text at its end. It is not saved while empty.
  if (content.at(-1)?.type !== 'gdBlock') content.push(newUnit());
  return { type: 'doc', content };
}

/** What the editor started from: the saved blocks and the nodes they were opened as. */
export type EditBaseline = Map<string, { block: Block; node: ProseMirrorNode; order: number }>;
export function editBaseline(blocks: Block[], document: ProseMirrorNode): EditBaseline {
  const nodes = new Map<string, ProseMirrorNode>();
  document.forEach(node => { if (node.attrs.blockId && !nodes.has(node.attrs.blockId)) nodes.set(node.attrs.blockId, node); });
  const baseline: EditBaseline = new Map();
  blocks.forEach((block, order) => { const node = block.id ? nodes.get(block.id) : undefined; if (block.id && node) baseline.set(block.id, { block, node, order }); });
  return baseline;
}

/** Saved blocks that are gone from the document, or left without any text. */
export function removedBlocks(baseline: EditBaseline, document: ProseMirrorNode): Block[] {
  const kept = new Set<string>();
  document.forEach(node => {
    const entry = baseline.get(node.attrs.blockId as string); if (!entry) return;
    if (node.type.name === 'gdAtom' || node.textContent.trim() || unitHasContent(node) || !entry.block.body.trim()) kept.add(entry.block.id!);
  });
  return [...baseline.values()].filter(entry => !kept.has(entry.block.id!)).map(entry => entry.block);
}
function unitHasContent(node: ProseMirrorNode): boolean {
  let found = false;
  node.descendants(child => { if (child.type.name === 'horizontalRule') found = true; return !found; });
  return found;
}

/**
 * The smallest set of block edits that turns the saved document into the edited one. Untouched
 * blocks are never rewritten; text without a saved block becomes a new block after the one before it.
 */
export function planDocumentEdits(baseline: EditBaseline, document: ProseMirrorNode): DocumentEdit[] {
  const replaced: DocumentEdit[] = []; const inserted: Extract<DocumentEdit, { op: 'insert_blocks' }>[] = [];
  const removed = new Set(removedBlocks(baseline, document).map(block => block.id!));
  const seen = new Set<string>(); let anchor: string | null = null; let order = -1;
  document.forEach(node => {
    const id = node.attrs.blockId as string | null; const entry = id ? baseline.get(id) : undefined;
    if (entry && !seen.has(entry.block.id!)) {
      seen.add(entry.block.id!);
      if (entry.order < order) throw new Error(t('블록 순서가 저장된 문서와 다릅니다.'));
      order = entry.order;
      if (removed.has(entry.block.id!)) return;
      anchor = entry.block.id;
      if (node.type.name === 'gdAtom' || node.eq(entry.node)) return;
      const body = unitBody(node);
      if (normalizeBody(body) === normalizeBody(entry.block.body)) return;
      replaced.push({ op: 'replace_block', block_id: entry.block.id!, body: entry.block.body.includes('\r\n') ? body.replace(/\n/g, '\r\n') : body });
      return;
    }
    if (node.type.name === 'gdAtom') return;
    const body = unitBody(node); if (!body.trim()) return;
    const previous = inserted.at(-1);
    if (previous && previous.after_block_id === anchor) previous.bodies.push(body);
    else inserted.push({ op: 'insert_blocks', after_block_id: anchor, bodies: [body] });
  });
  return [...replaced, ...inserted, ...[...removed].map(block_id => ({ op: 'delete_block' as const, block_id }))];
}

/** Saved blocks an edit depends on: the ones it rewrites, removes or inserts after. */
export function editedBlockIds(edits: DocumentEdit[]): string[] {
  return edits.flatMap(edit => edit.op === 'insert_blocks' ? edit.after_block_id ? [edit.after_block_id] : [] : [edit.block_id]);
}

/** Edited blocks that another save has changed or removed since `from` was opened. */
export function conflictingBlocks(edits: DocumentEdit[], from: Block[], latest: Block[]): string[] {
  const digest = (blocks: Block[], id: string) => blocks.find(block => block.id === id)?.digest;
  const changed = new Set(edits.flatMap(edit => edit.op === 'insert_blocks' ? [] : [edit.block_id]));
  return [...new Set(editedBlockIds(edits))].filter(id => {
    const current = digest(latest, id);
    return current === undefined || (changed.has(id) && current !== digest(from, id));
  });
}

/** The saved document already equals the editor: give new blocks their saved IDs instead of reopening it. */
export function savedUnitIds(blocks: Block[], document: ProseMirrorNode): (string | null)[] | null {
  const saved = blocks.filter(block => !blankRaw(block)); const ids: (string | null)[] = []; let index = 0; let same = true;
  document.forEach(node => {
    const id = node.attrs.blockId as string | null; const atom = node.type.name === 'gdAtom';
    const body = atom ? '' : unitBody(node); const block = saved[index];
    if (!atom && !id && !body.trim()) { ids.push(null); return; }
    if (!block || (id && id !== block.id) || atom === isEditableDocumentBlock(block) || (!atom && normalizeBody(body) !== normalizeBody(block.body))) { same = false; return; }
    ids.push(block.id); index++;
  });
  return same && index === saved.length ? ids : null;
}

export function unitAt(state: EditorState): { node: ProseMirrorNode; pos: number } | null {
  const { selection } = state;
  if (selection instanceof NodeSelection && unitTypes.includes(selection.node.type.name)) return { node: selection.node, pos: selection.from };
  const { $from } = selection;
  if ($from.depth === 0) return $from.nodeAfter ? { node: $from.nodeAfter, pos: $from.pos } : $from.nodeBefore ? { node: $from.nodeBefore, pos: $from.pos - $from.nodeBefore.nodeSize } : null;
  return { node: $from.node(1), pos: $from.before(1) };
}
export function unitPosition(document: ProseMirrorNode, blockId: string): number | null {
  let found: number | null = null;
  document.forEach((node, offset) => { if (found === null && node.attrs.blockId === blockId) found = offset; });
  return found;
}
/** Cursor at the beginning of a block, or of the first text in the document. */
export function startSelection(document: ProseMirrorNode, blockId: string | null): Selection {
  const position = blockId ? unitPosition(document, blockId) : null;
  return position === null ? Selection.atStart(document) : Selection.near(document.resolve(position + (document.nodeAt(position)?.isAtom ? 0 : 1)), 1);
}

const blockIdAttribute = {
  blockId: {
    default: null as string | null,
    // Pasted text never brings a fixed ID along; an ID belongs to one place.
    parseHTML: () => null,
    renderHTML: (attributes: Record<string, unknown>) => attributes.blockId ? { id: `document-block-${String(attributes.blockId)}` } : {},
  },
};

const WholeDocument = Node.create({
  name: 'doc', topNode: true, content: '(gdBlock | gdSource | gdAtom)+',
  renderMarkdown: (node, helpers) => node.content ? helpers.renderChildren(node.content, '\n\n') : '',
});
const TextUnit = Node.create({
  name: 'gdBlock', content: 'block+', defining: true, selectable: false,
  addAttributes() { return blockIdAttribute; },
  renderHTML({ HTMLAttributes }) { return ['div', { ...HTMLAttributes, class: 'doc-edit-unit doc-edit-text' }, 0]; },
});
const SourceUnit = Node.create({
  name: 'gdSource', content: 'text*', marks: '', code: true, defining: true, isolating: true, selectable: false,
  addAttributes() { return blockIdAttribute; },
  parseHTML() { return [{ tag: 'div[data-gd-source]', preserveWhitespace: 'full', priority: 100 }]; },
  renderHTML({ HTMLAttributes }) { return ['div', { ...HTMLAttributes, class: 'doc-edit-unit doc-edit-source', 'data-gd-source': '', spellcheck: 'false' }, 0]; },
});
export const AtomUnit = Node.create({
  name: 'gdAtom', atom: true, selectable: true, draggable: false,
  addAttributes() { return { ...blockIdAttribute, index: { default: -1, rendered: false }, layout: { default: '', rendered: false }, width: { default: null, rendered: false }, locked: { default: true, rendered: false } }; },
  renderHTML({ HTMLAttributes }) { return ['div', { ...HTMLAttributes, class: 'doc-edit-unit doc-edit-atom' }]; },
});

/** Text pasted or dropped from a document joins the block it lands in; it never repeats an ID or a reference. */
export function withoutUnitIdentity(slice: Slice): Slice {
  const nodes: ProseMirrorNode[] = []; let { openStart, openEnd } = slice; const last = slice.content.childCount - 1;
  slice.content.forEach((node, _offset, index) => {
    if (node.type.name === 'gdBlock') {
      node.content.forEach(child => { nodes.push(child); });
      if (index === 0) openStart = Math.max(0, openStart - 1);
      if (index === last) openEnd = Math.max(0, openEnd - 1);
    } else if (node.type.name === 'gdSource') nodes.push(node.type.create({ blockId: null }, node.content));
    else if (node.type.name !== 'gdAtom') nodes.push(node);
    else { if (index === 0) openStart = 0; if (index === last) openEnd = 0; }
  });
  return new Slice(Fragment.from(nodes), openStart, openEnd);
}

function lockedIndexes(document: ProseMirrorNode): Set<number> {
  const found = new Set<number>();
  document.forEach(node => { if (node.type.name === 'gdAtom' && node.attrs.locked) found.add(node.attrs.index as number); });
  return found;
}

type UnitOptions = { onRefused: () => void };
const UnitBehavior = Extension.create<UnitOptions>({
  name: 'gdUnits', priority: 1000,
  addOptions() { return { onRefused: () => {} }; },
  addKeyboardShortcuts() {
    const boundary = (forward: boolean) => () => {
      const { state, view } = this.editor; const { selection } = state;
      if (!(selection instanceof TextSelection) || !selection.empty) return false;
      const { $from } = selection; const unit = $from.node(1); const start = $from.before(1); const end = $from.after(1);
      const edge = forward ? Selection.atEnd(unit).to : Selection.atStart(unit).from;
      if ($from.pos !== start + 1 + edge) return false;
      const sibling = forward ? state.doc.resolve(end).nodeAfter : state.doc.resolve(start).nodeBefore;
      // Source and rich text cannot share one block, so the edge between them stays.
      if (unit.type.name !== 'gdSource' && sibling?.type.name !== 'gdSource') return false;
      if (!unit.textContent && !unitHasContent(unit) && state.doc.childCount > 1) {
        const tr = state.tr.delete(start, end);
        view.dispatch(tr.setSelection(Selection.near(tr.doc.resolve(Math.min(start, tr.doc.content.size)), forward ? 1 : -1)).scrollIntoView());
      }
      return true;
    };
    return {
      Enter: () => {
        const { state } = this.editor; const { selection } = state;
        if (selection instanceof NodeSelection && selection.node.type.name === 'gdAtom') return insertTextUnit(this.editor);
        // An empty line stays inside its block; only the new-block command starts another one.
        const { $from, empty } = selection;
        if (empty && $from.depth === 2 && emptyParagraph($from.parent)) return this.editor.commands.splitBlock();
        return false;
      },
      // A text selection (not a whole-node one) keeps the first block's ID when everything is retyped.
      'Mod-a': () => {
        const { state, view } = this.editor;
        view.dispatch(state.tr.setSelection(TextSelection.between(Selection.atStart(state.doc).$from, Selection.atEnd(state.doc).$to)));
        return true;
      },
      Backspace: boundary(false), Delete: boundary(true),
    };
  },
  addProseMirrorPlugins() {
    const refused = () => this.options.onRefused();
    return [new Plugin({
      props: {
        transformPasted: withoutUnitIdentity,
        handleDOMEvents: { dragstart: (_view, event) => { event.preventDefault(); return true; } },
      },
      filterTransaction: (transaction, state) => {
        if (!transaction.docChanged) return true;
        const kept = lockedIndexes(transaction.doc);
        if ([...lockedIndexes(state.doc)].every(index => kept.has(index))) return true;
        refused(); return false;
      },
      appendTransaction: (transactions, _previous, state) => {
        if (!transactions.some(transaction => transaction.docChanged)) return null;
        // Splitting a block leaves the ID with its first part.
        const seen = new Set<string>(); const tr = state.tr;
        state.doc.forEach((node, offset) => {
          const id = node.attrs.blockId as string | null; if (!id) return;
          if (seen.has(id)) tr.setNodeMarkup(offset, undefined, { ...node.attrs, blockId: null }); else seen.add(id);
        });
        return tr.docChanged ? tr : null;
      },
    })];
  },
});

/** Start a new, still unsaved block after the one holding the cursor. */
export function insertTextUnit(editor: Editor): boolean {
  const { state, view } = editor; const unit = unitAt(state); if (!unit) return false;
  const { gdBlock, paragraph } = state.schema.nodes; const position = unit.pos + unit.node.nodeSize;
  const tr = state.tr.insert(position, gdBlock.create(null, paragraph.create()));
  view.dispatch(tr.setSelection(TextSelection.near(tr.doc.resolve(position + 2))).scrollIntoView()); view.focus();
  return true;
}

/** Switch the block holding the cursor between rich text and its Markdown source. */
export function toggleUnitSource(editor: Editor, baseline: EditBaseline): boolean {
  const { state, view } = editor; const unit = unitAt(state); if (!unit || unit.node.type.name === 'gdAtom') return false;
  const saved = baseline.get(unit.node.attrs.blockId as string); const { schema } = state;
  // An untouched block shows its exact saved source, not a re-serialized one.
  const body = (saved && unit.node.eq(saved.node) ? saved.block.body : unitBody(unit.node)).replace(/\r\n/g, '\n').replace(/\n$/, '');
  let next: ProseMirrorNode;
  if (unit.node.type.name === 'gdBlock') next = schema.nodes.gdSource.create(unit.node.attrs, body ? schema.text(body) : null);
  else {
    const rich = saved?.block.attrs?.mode === 'loose' ? null : parseRichBody(body); if (!rich) return false;
    next = schema.nodeFromJSON({ type: 'gdBlock', attrs: unit.node.attrs, content: rich.length ? rich : [{ type: 'paragraph' }] });
  }
  const tr = state.tr.replaceWith(unit.pos, unit.pos + unit.node.nodeSize, next);
  view.dispatch(tr.setSelection(Selection.near(tr.doc.resolve(unit.pos + 1), 1)).setMeta(internalChange, true)); view.focus();
  return true;
}
/** Marks a change of presentation or IDs that is not the user's edit. */
export const internalChange = 'gdInternal';

export function wholeDocumentExtensions(options: Partial<UnitOptions> = {}, atom: Node = AtomUnit) {
  return [...proseExtensions(false, true), WholeDocument, TextUnit, SourceUnit, atom, UnitBehavior.configure(options)];
}
