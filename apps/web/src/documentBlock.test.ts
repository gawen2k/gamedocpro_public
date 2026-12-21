import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, createElement } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { Editor } from '@tiptap/core';
import { DocumentBlockView } from './DocumentBlock';
import { canUseRichDocumentBody, documentBlockExtensions, parseRichBody } from './documentEdit';
import { documentBodySections, hasRawDocumentHtml, isEditableDocumentBlock, isSafeDocumentLink, parseInternalDocumentLink, resolveInternalDocumentLink } from './documentBlock';
import type { Block } from './types';

const block: Block = { id: 'blk_first', kind: 'gd-block', body: '기존 문장', digest: 'initial', start: 0, end: 40, attrs: {}, editable: true };
let container: HTMLDivElement;
let root: Root;
beforeEach(() => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  container = document.createElement('div'); document.body.append(container); root = createRoot(container);
});
afterEach(async () => { await act(async () => root.unmount()); container.remove(); vi.unstubAllGlobals(); });

const tableBody = '장비 규칙\n\n| 이름 | 체력 | 예외 |\n| --- | ---: | :--- |\n| 보스 | 120 | 보상  2배 |\n| 일반 | 001 | 공격\\|방어 |\n\n조건: 120 이하만 허용.\n';

describe('document rendering boundary', () => {
  it('allows explicit web/mail protocols and relative paths while rejecting executable or ambiguous URLs', () => {
    for (const value of ['https://example.test/a', 'http://example.test', 'mailto:writer@example.test', '/p/proj_first/docs/doc_first', '#blk_first', './other']) expect(isSafeDocumentLink(value)).toBe(true);
    for (const value of ['javascript:alert(1)', 'data:text/html,hello', 'file:///private', 'ftp://example.test', '//example.test', '\\example.test', 'java\tscript:alert(1)', '', 'https://']) expect(isSafeDocumentLink(value)).toBe(false);
  });
  it('keeps HTML samples inside code fences and inline code as text, allows comparisons, and rejects raw HTML outside them', () => {
    expect(hasRawDocumentHtml('```html\n<script>alert(1)</script>\n```')).toBe(false);
    expect(hasRawDocumentHtml('~~~html\n<iframe src="https://example.test"></iframe>\n~~~')).toBe(false);
    expect(hasRawDocumentHtml('인라인 코드 `<script>alert(1)</script>` 와 `<HP>` 표기')).toBe(false);
    expect(hasRawDocumentHtml('조건: HP<MaxHP 일 때 발동하고 a<b 를 유지한다.')).toBe(false);
    expect(hasRawDocumentHtml('```html\n<p>sample</p>\n```\n<img src=x onerror=alert(1)>')).toBe(true);
    expect(hasRawDocumentHtml('<div\n  onclick="alert(1)">multiline</div>')).toBe(true);
    expect(hasRawDocumentHtml('<!-- comment -->')).toBe(true);
    expect(hasRawDocumentHtml('<https://example.test>')).toBe(true);
    expect(isEditableDocumentBlock({ ...block, body: '<p onclick="alert(1)">content</p>' })).toBe(false);
    expect(isEditableDocumentBlock({ ...block, body: '인라인 `<HP>` 와 HP<MaxHP 조건' })).toBe(true);
    expect(isEditableDocumentBlock({ ...block, kind: 'gd-media' })).toBe(false);
  });
  it('renders safe prose links with security attributes and never renders executable hrefs', async () => {
    const body = '[외부](https://example.test) [위험](javascript:alert%281%29) [로컬](/p/proj_first/docs/doc_first)';
    await act(async () => root.render(createElement(DocumentBlockView, { block: { ...block, body } })));
    const external = container.querySelector('a[href="https://example.test"]')!;
    expect(external.getAttribute('target')).toBe('_blank'); expect(external.getAttribute('rel')).toContain('noopener'); expect(external.getAttribute('rel')).toContain('noreferrer');
    expect(container.querySelector('a[href^="javascript:"]')).toBeNull();
    expect(container.textContent).toContain('위험'); expect(container.querySelector('a[href="/p/proj_first/docs/doc_first"]')).not.toBeNull();
  });
  it('resolves gd:// and doc: internal links to project routes and invokes SPA navigation', async () => {
    expect(parseInternalDocumentLink('gd://doc/doc_alpha#blk_1')).toEqual({ kind: 'doc', id: 'doc_alpha', blockId: 'blk_1' });
    expect(parseInternalDocumentLink('doc:doc_alpha#blk_1')).toEqual({ kind: 'doc', id: 'doc_alpha', blockId: 'blk_1' });
    expect(parseInternalDocumentLink('gd://sheet/sheet_1?row=row_2&col=col_3')).toEqual({ kind: 'sheet', id: 'sheet_1', rowId: 'row_2', columnId: 'col_3' });
    expect(parseInternalDocumentLink('doc:../evil')).toBeNull();
    expect(parseInternalDocumentLink('gd://doc/sheet_wrong')).toBeNull();
    expect(isSafeDocumentLink('gd://doc/doc_alpha')).toBe(true);
    expect(isSafeDocumentLink('doc:doc_alpha')).toBe(true);
    expect(isSafeDocumentLink('doc:bad')).toBe(false);
    expect(resolveInternalDocumentLink('doc:doc_alpha#blk_1', 'proj_1')).toBe('/p/proj_1/docs/doc_alpha?block=blk_1');
    const onNavigate = vi.fn((event: { preventDefault: () => void }, _href: string) => event.preventDefault());
    const body = '[문서 A](gd://doc/doc_alpha#blk_1) [문서 B](doc:doc_beta) [시트](gd://sheet/sheet_1?row=row_2)';
    await act(async () => root.render(createElement(DocumentBlockView, {
      block: { ...block, body },
      linkContext: { projectId: 'proj_1', onNavigate },
    })));
    const links = [...container.querySelectorAll('a')];
    expect(links.map(item => item.getAttribute('href'))).toEqual([
      '/p/proj_1/docs/doc_alpha?block=blk_1',
      '/p/proj_1/docs/doc_beta',
      '/p/proj_1/sheets/sheet_1?row=row_2',
    ]);
    expect(links.every(item => item.getAttribute('target') === null)).toBe(true);
    await act(async () => { links[1].click(); });
    expect(onNavigate).toHaveBeenCalledTimes(1);
    expect(onNavigate.mock.calls[0][1]).toBe('/p/proj_1/docs/doc_beta');
  });
  it('opens gd://project links in the named project (ADR 0127)', () => {
    expect(resolveInternalDocumentLink('gd://project/proj_2/doc/doc_alpha#blk_1', 'proj_1')).toBe('/p/proj_2/docs/doc_alpha?block=blk_1');
    expect(resolveInternalDocumentLink('gd://project/proj_2/sheet/sheet_1?row=row_2', 'proj_1')).toBe('/p/proj_2/sheets/sheet_1?row=row_2');
    for (const value of ['gd://project/proj_2', 'gd://project/doc_2/doc/doc_a', 'gd://project/proj_2/doc/sheet_a', 'gd://project/proj_2/project/proj_3/doc/doc_a', 'gd://project/../doc/doc_a']) expect(isSafeDocumentLink(value)).toBe(false);
  });
  it('safely renders loose-mode Markdown blocks with placeholders and checklists as prose and edits them in source mode', async () => {
    const looseBlock: Block = {
      ...block,
      attrs: { mode: 'loose' },
      body: '## 도구\n\n사용법: <ID> [x, z] [--flag]\n\n- [ ] 미완료\n- [x] 완료\n',
    };
    expect(isEditableDocumentBlock(looseBlock)).toBe(true);
    await act(async () => root.render(createElement(DocumentBlockView, { block: looseBlock })));
    expect(container.querySelector('h2')?.textContent).toBe('도구');
    expect(container.textContent).toContain('<ID> [x, z] [--flag]');
    expect(container.textContent).toContain('[ ] 미완료');
    expect(container.textContent).toContain('[x] 완료');
    expect(container.querySelector('id')).toBeNull();
    expect(parseRichBody(looseBlock.body)).toBeNull();
  });
  it('shows unsupported raw HTML and media descriptions as literal source without an editing surface', async () => {
    const body = '<img src=x onerror="alert(1)"><script>alert(2)</script>';
    await act(async () => root.render(createElement(DocumentBlockView, { block: { ...block, kind: 'unsupported/raw', body, editable: false } })));
    expect(container.querySelector('pre')?.textContent).toBe(body); expect(container.querySelector('img, script')).toBeNull();
    await act(async () => root.render(createElement(DocumentBlockView, { block: { ...block, kind: 'gd-media', body: '설명  두 칸\n예외: 보스\n', attrs: { asset: 'asset_first' } } })));
    expect(container.querySelector('pre')?.textContent).toBe('설명  두 칸\n예외: 보스\n');
    expect(container.textContent).toContain('asset_first'); expect(container.querySelector('[contenteditable="true"]')).toBeNull();
  });
  it('round-trips supported rich prose and chooses source mode before table or image content can be lost', () => {
    const body = '## 규칙\n\n체력 **120**. 보스는 예외.\n\n- 조건 A\n- 조건 B\n\n```json\n{"hp":120}\n```';
    const first = new Editor({ element: null, extensions: documentBlockExtensions(), content: body, contentType: 'markdown' });
    const second = new Editor({ element: null, extensions: documentBlockExtensions(), content: first.getMarkdown(), contentType: 'markdown' });
    try {
      expect(second.getJSON()).toEqual(first.getJSON()); expect(first.getMarkdown()).toContain('체력 **120**. 보스는 예외.');
      expect(canUseRichDocumentBody(body)).toBe(true);
      expect(canUseRichDocumentBody(tableBody)).toBe(false);
      expect(canUseRichDocumentBody('설명  두 칸\n\n![숲 입구 120m](assets/reference.png "예외: 보스")\n')).toBe(false);
    } finally { first.destroy(); second.destroy(); }
  });
  it('renders rectangular tables as React cells, preserves escaped pipes, and leaves fenced table samples as source', async () => {
    await act(async () => root.render(createElement(DocumentBlockView, { block: { ...block, body: tableBody } })));
    expect(container.querySelectorAll('table[aria-label="문서 표"]')).toHaveLength(1); expect(container.querySelectorAll('th')).toHaveLength(3);
    expect([...container.querySelectorAll('td')].map(cell => cell.textContent)).toEqual(['보스', '120', '보상  2배', '일반', '001', '공격|방어']);
    expect(container.textContent).toContain('조건: 120 이하만 허용.');
    const fenced = `~~~~md\n${tableBody}\n~~~\nstill code\n~~~~\n`;
    expect(documentBodySections(fenced)).toEqual([{ kind: 'source', body: fenced }]);
    expect(documentBodySections('| A | B |\n| --- | --- |\n| too | many | cells |\n').every(section => section.kind === 'source')).toBe(true);
    expect(documentBodySections('| A | B |\n| --- | --- |\n| slash\\\\| 120 |\n').find(section => section.kind === 'table')).toMatchObject({ rows: [['slash\\\\', '120']] });
  });
  it('renders mixed Markdown (headings without blank lines, bold, nested lists, code, quotes, hr, and tables) without falling back to raw pre', async () => {
    const mixed = [
      '## 말투 적응 시스템',
      '**말투 적응 시스템** 설명과 *기울임*, ~~취소선~~, `<HP>` 코드, "따옴표" & \'작은따옴표\', HP<MaxHP.',
      '* 상위 항목 A',
      '    * 4칸 중첩 항목',
      '1. 순서 항목 1',
      '   - 혼합 중첩 항목',
      '',
      '> 인용문 첫 줄',
      '> 인용문 둘째 줄',
      '',
      '***',
      '',
      '### 수치 표',
      '| 대상 | 수치 | 비고 |',
      '| --- | ---: | :--- |',
      '| **보스** | 120 | 공격\\|방어 & `<script>` |',
      '',
      '```markdown',
      '## 코드 블록 안 제목',
      '**강조 기호 보존**',
      '<script>alert(1)</script>',
      '```',
    ].join('\n');
    expect(canUseRichDocumentBody(mixed)).toBe(false);
    await act(async () => root.render(createElement(DocumentBlockView, { block: { ...block, body: mixed } })));
    expect(container.querySelector('h2')?.textContent).toBe('말투 적응 시스템');
    expect(container.querySelector('h3')?.textContent).toBe('수치 표');
    expect([...container.querySelectorAll('strong')].map(node => node.textContent)).toEqual(['말투 적응 시스템', '보스']);
    expect(container.querySelector('em')?.textContent).toBe('기울임');
    expect(container.querySelector('del')?.textContent).toBe('취소선');
    expect(container.querySelector('ul ul li')?.textContent).toContain('4칸 중첩 항목');
    expect(container.querySelector('ol ul li')?.textContent).toContain('혼합 중첩 항목');
    expect(container.querySelector('blockquote p')?.textContent).toContain('인용문 첫 줄');
    expect(container.querySelector('hr')).not.toBeNull();
    expect(container.querySelectorAll('table[aria-label="문서 표"]')).toHaveLength(1);
    expect([...container.querySelectorAll('td')].map(cell => cell.textContent)).toEqual(['보스', '120', '공격|방어 & <script>']);
    expect(container.textContent).toContain('"따옴표" & \'작은따옴표\', HP<MaxHP.');
    expect(container.textContent).not.toContain('&quot;');
    expect(container.textContent).not.toContain('&#39;');
    const codeBlocks = [...container.querySelectorAll('pre code')];
    expect(codeBlocks).toHaveLength(1);
    expect(codeBlocks[0].textContent).toContain('## 코드 블록 안 제목');
    expect(codeBlocks[0].textContent).toContain('**강조 기호 보존**');
    expect(codeBlocks[0].textContent).toContain('<script>alert(1)</script>');
    expect(container.querySelector('script, img, iframe')).toBeNull();
    const proseWithoutCode = container.querySelector('.document-block-prose')!.textContent!.replace(codeBlocks[0].textContent!, '');
    expect(proseWithoutCode).not.toContain('## ');
    expect(proseWithoutCode).not.toContain('**');
  });
});
