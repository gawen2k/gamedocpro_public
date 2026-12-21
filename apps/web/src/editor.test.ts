import { afterEach, describe, expect, it } from 'vitest';
import { Editor } from '@tiptap/core';
import StarterKit from '@tiptap/starter-kit';
import { Markdown } from '@tiptap/markdown';
import { isComposing, MediaReference } from './editor';

const editors: Editor[] = [];
function create(content: string) {
  const editor = new Editor({ extensions: [StarterKit, Markdown, MediaReference], content, contentType: 'markdown' });
  editors.push(editor); return editor;
}
afterEach(() => { editors.splice(0).forEach(editor => editor.destroy()); });

describe('Tiptap source boundary', () => {
  it('retains the media ID, asset ID and exact description through editing another node', () => {
    const directive = ':::gd-media{#blk_reference asset="asset_reference"}\n한글 설명  두 칸\n예외: 체력 120 이상\n:::\n';
    const editor = create(`앞 문단\n\n${directive}\n뒤 문단`);
    expect(editor.getJSON().content?.[1]).toMatchObject({ type: 'mediaReference', attrs: { blockId: 'blk_reference', assetId: 'asset_reference', caption: '한글 설명  두 칸\n예외: 체력 120 이상\n' } });
    editor.commands.insertContentAt(1, '수정: ');
    expect(editor.getMarkdown()).toContain(directive.trimEnd());
    expect(editor.getMarkdown()).toContain('수정: 앞 문단');
    const reloaded = create(editor.getMarkdown());
    expect(reloaded.getJSON().content?.find(node => node.type === 'mediaReference')).toMatchObject({ attrs: { blockId: 'blk_reference', assetId: 'asset_reference', caption: '한글 설명  두 칸\n예외: 체력 120 이상\n' } });
    // Tiptap may normalize separators between nodes. Only the server codec writes original spans.
  });
  it('keeps a media directive with layout attributes in any order as the exact source', () => {
    for (const directive of [
      ':::gd-media{#blk_layout asset="asset_reference" align="right" width="33%"}\n맥락\n:::\n',
      ':::gd-media{#blk_layout width="50%" asset="asset_reference"}\n맥락\n:::\n',
      ':::gd-media{#blk_layout text_above="위 \\"제목\\" asset=\\"asset_other\\"\\n둘째 줄" asset="asset_reference" text_below="아래"}\n맥락\n:::\n',
    ]) {
      const editor = create(`앞 문단\n\n${directive}\n뒤 문단`);
      expect(editor.getJSON().content?.[1]).toMatchObject({ type: 'mediaReference', attrs: { blockId: 'blk_layout', assetId: 'asset_reference', caption: '맥락\n' } });
      expect(editor.getMarkdown()).toContain(directive.trimEnd());
    }
  });
  it('preserves supported prose semantics through a Markdown round trip', () => {
    const first = create('## 규칙\n\n체력 **120**. 보스는 예외.\n\n- 조건 A\n- 조건 B\n\n```json\n{"hp":120}\n```');
    const second = create(first.getMarkdown());
    expect(second.getJSON()).toEqual(first.getJSON());
  });
  it('recognizes both native composition and legacy Korean keyCode 229', () => {
    expect(isComposing({ isComposing: true })).toBe(true);
    expect(isComposing({ keyCode: 229 })).toBe(true);
    expect(isComposing({ isComposing: false, keyCode: 13 })).toBe(false);
  });
});
