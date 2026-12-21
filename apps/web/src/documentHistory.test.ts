import { webcrypto } from 'node:crypto';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { appendDocumentHistory, documentHistoryWindow, readDocumentHistory, readDocumentHistoryDetail, validateDocumentHistoryDetail, validateDocumentHistoryList } from './documentHistory';
import { commit, detail, head, list, parent, response, scope, side, unicodeVersion, version, versionWithBlocks } from './documentHistory.testFixtures';

beforeEach(() => vi.stubGlobal('crypto', webcrypto));
afterEach(() => vi.unstubAllGlobals());
const expected = { offset: 0, limit: 20 };
const detailExpected = { head, commit: head, parent };
describe('read-only document Git history identity and raw proof', () => {
  it('uses scoped GET only, fixes HEAD in detail and binds the explicit direct parent', async () => {
    const fetcher = vi.fn(async (url: string) => response(url.includes('local-session') ? { token: 'history-unit-session' } : url.includes('/history/') ? detail({ parent_oid: side }) : list())); vi.stubGlobal('fetch', fetcher);
    await readDocumentHistory(scope); await readDocumentHistoryDetail(scope, head, head, side);
    const calls = fetcher.mock.calls as unknown as [string, RequestInit][];
    expect(calls.every(([, options]) => options.method === 'GET' && !options.body)).toBe(true);
    expect(calls.at(-1)![0]).toContain('/documents/doc_history/history/' + head + '?head_oid=' + head + '&parent_oid=' + side + '');
  });
  it('validates exact whole Markdown and semantic block bytes, including unsafe text', async () => {
    const before = version('<img src=x onerror="sentinel()">\r\n001\r\n'); const value = detail({ before, block_changes: [{ block_id: 'blk_history', changes: ['body'], before: before.blocks[0], after: detail().after!.blocks[0] }] });
    expect(await validateDocumentHistoryDetail(scope, value, detailExpected)).toEqual(value);
  });
  it.each(['project_id', 'document_id', 'head_oid', 'scope', 'exclusions', 'limits', 'extra'])('rejects forged list %s', field => {
    const value: Record<string, unknown> = structuredClone(list()) as unknown as Record<string, unknown>;
    value[field] = field === 'exclusions' ? [] : field === 'limits' ? {} : 'forged';
    expect(() => validateDocumentHistoryList(scope, value, { ...expected, head })).toThrow();
  });
  it('treats scan continuation as coverage and permits an empty change page', () => {
    const empty = list({ items: [], scanned_commits: 20, next_offset: 20, has_more: true });
    expect(validateDocumentHistoryList(scope, empty, expected)).toEqual(empty);
    expect(() => validateDocumentHistoryList(scope, { ...empty, next_offset: 1 }, expected)).toThrow();
    const next = list({ offset: 20, scanned_commits: 10 }); expect(appendDocumentHistory(documentHistoryWindow(empty), next).items).toHaveLength(1);
    expect(() => appendDocumentHistory(documentHistoryWindow(empty), { ...next, head_oid: side })).toThrow();
  });
  it('rejects duplicate change entries, path escape and fake completed scan', () => {
    expect(() => validateDocumentHistoryList(scope, { ...list(), items: [list().items[0], list().items[0]], scanned_commits: 2 }, expected)).toThrow();
    expect(() => validateDocumentHistoryList(scope, { ...list(), items: [{ ...list().items[0], before_path: 'docs/../secret.md' }] }, expected)).toThrow();
    expect(() => validateDocumentHistoryList(scope, { ...list(), has_more: false, next_offset: 1 }, expected)).toThrow();
  });
  it.each(['raw_digest', 'blob_oid', 'body_span', 'semantic_digest', 'owner', 'omitted_key'])('rejects forged %s historical source proof', async field => {
    const value = detail();
    if (field === 'raw_digest') value.before!.digest = 'f'.repeat(64);
    if (field === 'blob_oid') value.before!.blob_oid = 'f'.repeat(40);
    if (field === 'body_span') value.before!.blocks[0].body_start++;
    if (field === 'semantic_digest') value.before!.blocks[0].digest = 'f'.repeat(64);
    if (field === 'owner') value.before!.blocks[0].document_id = 'doc_foreign';
    if (field === 'omitted_key') delete (value.before as unknown as Record<string, unknown>).diagnostics;
    await expect(validateDocumentHistoryDetail(scope, value, detailExpected)).rejects.toThrow();
  });
  it('rejects contradictory metadata, unrelated blocks, wrong parent and fake root', async () => {
    await expect(validateDocumentHistoryDetail(scope, detail({ parent_oid: side }), detailExpected)).rejects.toThrow();
    await expect(validateDocumentHistoryDetail(scope, detail({ metadata_changes: [{ field: 'title', before: 'invented', after: '현재 규칙' }] }), detailExpected)).rejects.toThrow();
    const foreign = detail(); foreign.block_changes[0].block_id = 'blk_foreign'; await expect(validateDocumentHistoryDetail(scope, foreign, detailExpected)).rejects.toThrow();
    await expect(validateDocumentHistoryDetail(scope, detail({ commit: { ...commit, parent_oids: [] }, parent_oid: null }), { head, commit: head })).rejects.toThrow();
  });
  it('requires an explicit comparison parent for a merge detail', async () => await expect(validateDocumentHistoryDetail(scope, detail(), { head, commit: head })).rejects.toThrow());
  it.each(['metadata', 'block', 'change_kind'])('rejects incomplete or contradictory %s semantic comparison', async field => {
    const value = detail(); if (field === 'metadata') value.metadata_changes = []; if (field === 'block') value.block_changes = []; if (field === 'change_kind') value.block_changes[0].changes = ['reordered'];
    await expect(validateDocumentHistoryDetail(scope, value, detailExpected)).rejects.toThrow();
  });
  it('validates 2000 fixed blocks in reverse order and rejects omitted reorder changes', async () => {
    const order = Array.from({ length: 2000 }, (_, index) => index); const before = versionWithBlocks(order); const after = versionWithBlocks([...order].reverse()); const nextById = new Map(after.blocks.map(block => [block.block_id, block]));
    const value = detail({ before, after, metadata_changes: [], block_changes: before.blocks.map(block => ({ block_id: block.block_id, changes: ['reordered'], before: block, after: nextById.get(block.block_id)! })) });
    expect((await validateDocumentHistoryDetail(scope, value, detailExpected)).block_changes).toHaveLength(2000);
    await expect(validateDocumentHistoryDetail(scope, { ...value, block_changes: [] }, detailExpected)).rejects.toThrow();
  }, 15000);
  it('accepts raw future directives with BMP and astral attribute keys using Python Unicode ordering', async () => {
    const before = unicodeVersion(); const after = detail().after!; const value = detail({ before, block_changes: [{ block_id: 'blk_history', changes: ['body', 'kind', 'attrs'], before: before.blocks[0], after: after.blocks[0] }] });
    expect((await validateDocumentHistoryDetail(scope, value, detailExpected)).before!.source).toContain('💡=idea');
  });
  it('relocates blocks only when the folder changes, not when the file is renamed (ADR 0126)', async () => {
    const after = version();
    const at = (path: string) => ({ ...after, path, blocks: after.blocks.map(block => ({ ...block, path })) });
    const folder = after.path.slice(0, after.path.lastIndexOf('/') + 1);
    const renamed = detail({ before: at(`${folder}옛 이름--history.md`), after, path_changed: true, source_changed: false, metadata_changes: [], block_changes: [] });
    expect(await validateDocumentHistoryDetail(scope, renamed, detailExpected)).toEqual(renamed);
    const moved = { ...renamed, before: at('docs/other/doc_history.md') };
    await expect(validateDocumentHistoryDetail(scope, moved, detailExpected)).rejects.toThrow();
    const relocated = { ...moved, block_changes: [{ block_id: 'blk_history', changes: ['relocated' as const], before: moved.before.blocks[0], after: after.blocks[0] }] };
    expect(await validateDocumentHistoryDetail(scope, relocated, detailExpected)).toEqual(relocated);
  });
  it('compares a real root against absence and has no synthetic parent', async () => {
    const after = version(); const value = detail({ commit: { ...commit, parent_oids: [] }, parent_oid: null, before: null, after, path_changed: true, metadata_changes: [{ field: 'id', before: null, after: scope.documentId }, { field: 'title', before: null, after: '과거 규칙' }], block_changes: [{ block_id: 'blk_history', changes: ['added'], before: null, after: after.blocks[0] }] });
    expect(await validateDocumentHistoryDetail(scope, value, { head, commit: head })).toEqual(value);
  });
  it('accepts an unborn empty Git list without inventing an initial history', () => expect(validateDocumentHistoryList(scope, list({ head_oid: null, items: [], scanned_commits: 0 }), expected).head_oid).toBeNull());
  it('bounds the derived display at 100 entries while preserving the server continuation and HEAD', () => {
    function page(offset: number) { return list({ offset, scanned_commits: 100, next_offset: offset + 100, has_more: true, items: Array.from({ length: 20 }, (_, index) => ({ ...list().items[0], commit: { ...commit, commit_oid: (offset + index + 1).toString(16).padStart(40, '0') } })) }); }
    let window = documentHistoryWindow(page(0)); for (const offset of [100, 200, 300, 400]) window = appendDocumentHistory(window, page(offset));
    expect(window.items).toHaveLength(100); expect(window.window_exhausted).toBe(true); expect(window.has_more).toBe(true); expect(window.next_offset).toBe(500); expect(() => appendDocumentHistory(window, page(500))).toThrow();
    const nextWindow = documentHistoryWindow(page(window.next_offset!)); expect(nextWindow.window_offset).toBe(500); expect(nextWindow.items).toHaveLength(20); expect(nextWindow.head_oid).toBe(head);
  });
  it('bounds empty scans at 2000 and starts an older window without claiming history completion', () => {
    const page = (offset: number) => list({ offset, items: [], scanned_commits: 100, next_offset: offset + 100, has_more: true }); let window = documentHistoryWindow(page(0));
    for (let offset = 100; offset < 2000; offset += 100) window = appendDocumentHistory(window, page(offset));
    expect(window.window_scanned_commits).toBe(2000); expect(window.window_exhausted).toBe(true); expect(window.has_more).toBe(true); expect(window.next_offset).toBe(2000); expect(() => appendDocumentHistory(window, page(2000))).toThrow();
  });
});
