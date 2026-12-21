import { Node, mergeAttributes } from '@tiptap/core';

// A reference remains an atom. Its identity and caption never depend on DOM position.
export const MediaReference = Node.create({
  name: 'mediaReference',
  group: 'block',
  atom: true,
  addAttributes() {
    return {
      blockId: { default: '' },
      assetId: { default: '' },
      caption: { default: '' },
      source: { default: '' },
    };
  },
  parseHTML() { return [{ tag: 'figure[data-parkd-media]' }]; },
  renderHTML({ node, HTMLAttributes }) {
    return ['figure', mergeAttributes(HTMLAttributes, { 'data-parkd-media': '' }),
      ['figcaption', {}, String(node.attrs.caption)]];
  },
  parseMarkdown(token, helpers) {
    return helpers.createNode('mediaReference', {
      blockId: token.blockId, assetId: token.assetId, caption: token.caption, source: token.raw,
    });
  },
  renderMarkdown(node) {
    // M0 references are immutable atoms. Keep the exact captured directive, including description.
    return String(node.attrs?.source ?? '');
  },
  markdownTokenizer: {
    name: 'mediaReference', level: 'block',
    start(source) { return source.indexOf(':::gd-media'); },
    tokenize(source) {
      // Layout attributes (ADR 0117) may come before or after the asset; the exact directive is kept.
      const match = /^:::gd-media\{#(blk_[A-Za-z0-9_-]+)((?:[ \t]+[A-Za-z_]+="(?:\\.|[^"\\\r\n])*")+)\}\r?\n([\s\S]*?)^:::(?:\r?\n|$)/m.exec(source);
      if (!match || match.index !== 0) return undefined;
      const asset = /(?:^|[ \t])asset="(asset_[A-Za-z0-9_-]+)"/.exec(match[2]);
      if (!asset) return undefined;
      return { type: 'mediaReference', raw: match[0], blockId: match[1], assetId: asset[1], caption: match[3] };
    },
  },
});

export function isComposing(event: { isComposing?: boolean; keyCode?: number }): boolean {
  return event.isComposing === true || event.keyCode === 229;
}
