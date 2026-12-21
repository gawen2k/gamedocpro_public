import { marked } from 'marked';
import type { CSSProperties } from 'react';
import type { Block } from './types';
import { t } from './i18n';

/** Media block layout (ADR 0117). Mirrors the server vocabulary; the server still validates. */
export const mediaAligns = ['left', 'center', 'right'] as const;
export const mediaWidths = ['25%', '33%', '50%', '75%', '100%'] as const;
export type MediaAlign = typeof mediaAligns[number];
export type MediaWidth = `${number}%`;
export const minimumMediaWidth = 1;
export const maximumMediaWidth = 100;
export type MediaLayout = { align: MediaAlign | null; width: MediaWidth | null };

const alignNames: Record<MediaAlign, string> = { left: t('왼쪽'), center: t('가운데'), right: t('오른쪽') };
const knownAttributes = ['asset', 'text_above', 'text_below', 'align', 'width'];
const knownSheetAttributes = ['sheet', 'view'];

const isAlign = (value: unknown): value is MediaAlign => typeof value === 'string' && (mediaAligns as readonly string[]).includes(value);
const isWidth = (value: unknown): value is MediaWidth => typeof value === 'string' && /^(?:[1-9][0-9]?(?:\.[0-9]{1,2})?|100(?:\.0{1,2})?)%$/.test(value);

export function mediaLayout(attrs: Record<string, string>): MediaLayout {
  return { align: isAlign(attrs.align) ? attrs.align : null, width: isWidth(attrs.width) ? attrs.width : null };
}

export function documentMediaWidthStyle(block: Block): CSSProperties | undefined {
  const width = block.attrs.width;
  if (block.kind === 'gd-media' && isWidth(width)) return { '--media-width': width } as CSSProperties;
  return undefined;
}

/** A short reader label such as "오른쪽 · 33%", or "자동 배치" when nothing is set. */
export function mediaLayoutLabel(attrs: Record<string, string>): string {
  const { align, width } = mediaLayout(attrs);
  const parts = [align ? alignNames[align] : null, width].filter(Boolean);
  return parts.length ? parts.join(' · ') : t('자동 배치');
}

/**
 * A read-only directive kept as raw source because it carries attributes or values this version
 * does not know (ADR 0117, Q5). Other raw reasons (broken IDs, nested content) are not reported here.
 */
export function unknownDirectiveKind(block: Block): 'media' | 'sheet' | null {
  if (block.kind !== 'unsupported/raw' || !block.id) return null;
  const keys = Object.keys(block.attrs);
  if ('asset' in block.attrs) {
    return keys.some(key => !knownAttributes.includes(key) || (key === 'align' && !isAlign(block.attrs[key]))
      || (key === 'width' && !isWidth(block.attrs[key]))) ? 'media' : null;
  }
  if ('sheet' in block.attrs) return keys.some(key => !knownSheetAttributes.includes(key)) ? 'sheet' : null;
  return null;
}

const headingCache = new Map<string, boolean>();
function startsWithMajorHeading(body: string): boolean {
  const cached = headingCache.get(body);
  if (cached !== undefined) return cached;
  const first = marked.lexer(body).find(token => token.type !== 'space');
  const result = first?.type === 'heading' && (first as { depth: number }).depth <= 2;
  if (headingCache.size > 2000) headingCache.clear();
  headingCache.set(body, result);
  return result;
}

const floats = (block: Block) => block.kind === 'gd-media' && !!block.id && ['left', 'right'].includes(mediaLayout(block.attrs).align ?? '');

/** Blocks that start below a preceding floated image: media, sheets, raw source and H1·H2 text. */
function clears(block: Block): boolean {
  if (block.kind === 'gd-media' || block.kind === 'gd-sheet') return true;
  if (block.kind !== 'gd-block' || !block.editable) return true;
  return startsWithMajorHeading(block.body);
}

/**
 * Extra classes for each document block, in order. Text after a left/right image sits beside it as
 * a whole narrowed block (its own formatting context) until a clearing block starts below it.
 */
export function documentLayoutClasses(blocks: readonly Block[]): string[] {
  let floating = false;
  return blocks.map(block => {
    // Blank gaps between directives are not rendered and must not end a float.
    if (!block.id && !block.body.trim()) return '';
    const classes: string[] = [];
    if (block.kind === 'gd-media' && block.id) {
      const { align, width } = mediaLayout(block.attrs);
      if (align) classes.push(`doc-media-align-${align}`);
      if (width) classes.push('doc-media-width');
      if (width && Number.parseFloat(width) < 25) classes.push('doc-media-width-small');
    }
    if (floating && clears(block)) { classes.push('doc-block-clear'); floating = false; }
    else if (floating) classes.push('doc-block-beside');
    if (floats(block)) floating = true;
    return classes.join(' ');
  });
}
