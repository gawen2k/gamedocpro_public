import { webcrypto } from 'node:crypto';
import { act, createElement } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { MediaLayoutPicker } from './MediaBlock';
import { documentLayoutClasses, mediaLayoutLabel, unknownDirectiveKind } from './mediaLayout';
import type { Block } from './types';

const block = (kind: string, attrs: Record<string, string> = {}, body = '', id: string | null = `blk_${Math.random().toString(36).slice(2)}`, editable = true): Block =>
  ({ id, kind, start: 0, end: 0, body, attrs, digest: 'a'.repeat(64), editable });
const media = (attrs: Record<string, string> = {}) => block('gd-media', { asset: 'asset_a', ...attrs });
const text = (body = '본문\n') => block('gd-block', {}, body);

describe('document media layout classes (ADR 0117)', () => {
  it('floats left/right media and narrows the following text until a clearing block', () => {
    const classes = documentLayoutClasses([
      media({ align: 'right', width: '33%' }), text(), text('### 작은 제목\n'), text('## 큰 제목\n'), text(),
    ]);
    expect(classes).toEqual(['doc-media-align-right doc-media-width', 'doc-block-beside', 'doc-block-beside', 'doc-block-clear', '']);
  });

  it('ends a float at media, sheets, raw source and H1 headings', () => {
    for (const stop of [media(), block('gd-sheet', { sheet: 'sheet_a' }), block('unsupported/raw', {}, 'raw', 'blk_raw', false), text('# 제목\n')]) {
      const classes = documentLayoutClasses([media({ align: 'left' }), text(), stop, text()]);
      expect(classes[1]).toBe('doc-block-beside');
      expect(classes[2]).toContain('doc-block-clear');
      expect(classes[3]).toBe('');
    }
  });

  it('ignores blank gaps, centered media and invalid values', () => {
    const gap = block('unsupported/raw', {}, '\n', null, false);
    expect(documentLayoutClasses([media({ align: 'left' }), gap, text()])).toEqual(['doc-media-align-left', '', 'doc-block-beside']);
    expect(documentLayoutClasses([media({ align: 'center', width: '50%' }), text()])).toEqual(['doc-media-align-center doc-media-width', '']);
    expect(documentLayoutClasses([media({ align: 'top', width: '101%' }), text()])).toEqual(['', '']);
  });

  it('labels layouts for history and flags only unknown directive attributes', () => {
    expect(mediaLayoutLabel({ asset: 'asset_a', align: 'right', width: '33%' })).toBe('오른쪽 · 33%');
    expect(mediaLayoutLabel({ asset: 'asset_a' })).toBe('자동 배치');
    expect(mediaLayoutLabel({ asset: 'asset_a', width: '42.37%' })).toBe('42.37%');
    expect(unknownDirectiveKind(block('unsupported/raw', { asset: 'asset_a', crop: '1' }, '', 'blk_x', false))).toBe('media');
    expect(unknownDirectiveKind(block('unsupported/raw', { asset: 'asset_a', width: '101%' }, '', 'blk_x', false))).toBe('media');
    expect(unknownDirectiveKind(block('unsupported/raw', { sheet: 'sheet_a', zoom: '2' }, '', 'blk_x', false))).toBe('sheet');
    expect(unknownDirectiveKind(block('unsupported/raw', { asset: 'bad id' }, '', 'blk_x', false))).toBeNull();
    expect(unknownDirectiveKind(media({ align: 'left' }))).toBeNull();
  });
});

describe('media layout picker', () => {
  let container: HTMLDivElement; let root: Root;
  beforeEach(() => { vi.stubGlobal('crypto', webcrypto); vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true); container = document.createElement('div'); document.body.append(container); root = createRoot(container); });
  afterEach(async () => { await act(async () => root.unmount()); container.remove(); vi.unstubAllGlobals(); });
  const route = { projectId: 'proj_' + '1'.repeat(32) };
  const select = (label: string) => container.querySelector<HTMLSelectElement>(`select[aria-label="${label}"]`)!;
  async function choose(label: string, value: string) {
    await act(async () => { const element = select(label); element.value = value; element.dispatchEvent(new Event('change', { bubbles: true })); });
    await act(async () => { await new Promise(resolve => setTimeout(resolve, 10)); });
  }

  it('sends only the changed attribute, null for automatic, and retries an unknown result with the same request', async () => {
    let fail = true;
    const calls: { url: string; body: Record<string, unknown>; key: string | null }[] = [];
    vi.stubGlobal('fetch', vi.fn(async (url: string, init: RequestInit) => {
      if (url.includes('local-session')) return new Response(JSON.stringify({ token: 'session' }));
      calls.push({ url, body: JSON.parse(String(init.body)), key: new Headers(init.headers).get('Idempotency-Key') });
      if (fail) { fail = false; return new Response('{}', { status: 502 }); }
      return new Response(JSON.stringify({ saved: true, committed: false, synced: false, operation_id: 'op_1', generation: 2, changed_paths: [] }));
    }));
    const onSaved = vi.fn(async () => undefined);
    const target = media({ align: 'right', width: '33%' });
    await act(async () => root.render(createElement(MediaLayoutPicker, { route, documentId: 'doc_a', block: target, display: 'image', onSaved })));
    expect(select('미디어 배치').value).toBe('right');
    expect(select('미디어 크기').value).toBe('33%');
    await choose('미디어 크기', '');
    expect(container.textContent).toContain('저장 결과 확인 필요');
    await choose('미디어 크기', '');
    expect(calls).toHaveLength(2);
    expect(calls[0].url).toContain(`/documents/doc_a/blocks/${target.id}/media-layout`);
    expect(calls[0].body).toMatchObject({ expected_digest: target.digest, width: null });
    expect(calls[0].body).not.toHaveProperty('align');
    expect(calls[1].body.request_id).toBe(calls[0].body.request_id);
    expect(calls[1].key).toBe(calls[0].key);
    expect(onSaved).toHaveBeenCalledTimes(1);
  });

  it('explains that audio and file cards keep the plain layout', async () => {
    vi.stubGlobal('fetch', vi.fn());
    await act(async () => root.render(createElement(MediaLayoutPicker, { route, documentId: 'doc_a', block: media({ align: 'left' }), display: 'audio', onSaved: async () => undefined })));
    expect(container.textContent).toContain('이 종류는 배치를 쓰지 않습니다');
  });
});
