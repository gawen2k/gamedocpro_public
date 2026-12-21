import { webcrypto } from 'node:crypto';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { ApiError } from './apiError';
import { appendReferencePage, checkReferenceResult, groupReferenceItems, referenceFailureKind, referenceInput, referenceOpenTarget, referenceSelectionLabel, referenceTarget, runReferenceQuery } from './references';
import { item, response, result, scope } from './references.testFixtures';

const doc = { target_kind: 'doc' as const, resource_id: 'doc_target' };
const sheet = { target_kind: 'sheet' as const, resource_id: 'sheet_cost' };
beforeEach(() => { vi.stubGlobal('crypto', webcrypto); });
afterEach(() => { vi.unstubAllGlobals(); });

describe('reference target and input', () => {
  it('narrows to the selected block, row or cell only when asked and only when a selection exists', () => {
    expect(referenceTarget(doc, { blockId: 'blk_a' }, false)).toEqual(doc);
    expect(referenceTarget(doc, { blockId: 'blk_a' }, true)).toEqual({ target_kind: 'block', resource_id: 'doc_target', block_id: 'blk_a' });
    expect(referenceTarget(doc, { blockId: null }, true)).toEqual(doc);
    expect(referenceTarget(sheet, { rowId: 'row_1' }, true)).toEqual({ target_kind: 'row', resource_id: 'sheet_cost', row_id: 'row_1' });
    expect(referenceTarget(sheet, { rowId: 'row_1', columnId: 'col_1' }, true)).toEqual({ target_kind: 'cell', resource_id: 'sheet_cost', row_id: 'row_1', column_id: 'col_1' });
    expect(referenceSelectionLabel(doc, { blockId: null })).toBeNull();
    expect(referenceSelectionLabel(sheet, { rowId: 'row_1' })).toContain('row_1');
  });
  it('builds a bounded query and rejects a bad limit or cursor before any request', () => {
    expect(referenceInput(doc, 'outgoing')).toMatchObject({ target: doc, direction: 'outgoing', scope: 'contained', archive: 'current_first', limit: 50 });
    expect(referenceInput(doc, 'incoming', 50, 'abc')).toHaveProperty('cursor', 'abc');
    expect(() => referenceInput(doc, 'incoming', 0)).toThrow(ApiError);
    expect(() => referenceInput(doc, 'incoming', 101)).toThrow(ApiError);
    expect(() => referenceInput(doc, 'incoming', 50, 'x'.repeat(4097))).toThrow(ApiError);
  });
});

describe('reference result validation', () => {
  const input = referenceInput(doc, 'incoming');
  it('accepts a coherent result and rejects another target, direction or inconsistent counts', () => {
    expect(checkReferenceResult(input, result(input))).toBeTruthy();
    expect(() => checkReferenceResult(input, result({ ...input, target: { target_kind: 'doc', resource_id: 'doc_other' } }))).toThrow(ApiError);
    expect(() => checkReferenceResult(input, result({ ...input, direction: 'outgoing' }))).toThrow(ApiError);
    expect(() => checkReferenceResult(input, result(input, [item()], { returned_count: 2 }))).toThrow(ApiError);
    expect(() => checkReferenceResult(input, result(input, [item()], { has_more: true, next_cursor: null }))).toThrow(ApiError);
    expect(() => checkReferenceResult(input, result(input, [item({ count: 0 })]))).toThrow(ApiError);
    expect(() => checkReferenceResult(input, result(input, [item({ target_state: 'missing' })]))).toThrow(ApiError);
    expect(() => checkReferenceResult(input, result(input, [item(), item()]))).toThrow(ApiError);
  });
  it('keeps a missing target without a location and without an open target', () => {
    const missing = item({ target: null, target_state: 'missing', target_id: 'doc_gone' });
    expect(checkReferenceResult(referenceInput(doc, 'outgoing'), result(referenceInput(doc, 'outgoing'), [missing]))).toBeTruthy();
    expect(referenceOpenTarget('outgoing', missing)).toBeNull();
    expect(referenceOpenTarget('incoming', missing)).toMatchObject({ resource_id: 'doc_source' });
  });
  it('groups by the fixed kind order', () => {
    const groups = groupReferenceItems([item({ kind: 'related', source: { ...item().source, block_id: null, target_kind: 'doc' } }), item({ kind: 'embed_media' })]);
    expect(groups.map(group => group.kind)).toEqual(['embed_media', 'related']);
  });
});

describe('reference paging and requests', () => {
  const input = referenceInput(doc, 'incoming');
  it('appends only pages from the same manifest, query and generation without duplicates', () => {
    const first = result(input, [item()], { has_more: true, next_cursor: 'c1', total_count: 2 });
    const second = result(input, [item({ source: { ...item().source, block_id: 'blk_other' } })], { total_count: 2 });
    expect(appendReferencePage(first, second).items).toHaveLength(2);
    expect(() => appendReferencePage(first, { ...second, generation: 2 })).toThrow(ApiError);
    expect(() => appendReferencePage(first, result(input, [item()], { total_count: 2 }))).toThrow(ApiError);
  });
  it('posts to the read-only query path and re-validates the answer', async () => {
    const fetcher = vi.fn(async (url: string) => url.includes('local-session') ? response({ token: 't' }) : response(result(input)));
    vi.stubGlobal('fetch', fetcher);
    const value = await runReferenceQuery(scope, input);
    expect(value.items).toHaveLength(1);
    const call = fetcher.mock.calls.find(([url]) => String(url).includes('/references/query'))!;
    vi.stubGlobal('fetch', vi.fn(async (url: string) => url.includes('local-session') ? response({ token: 't' }) : response(result(input, [item()], { returned_count: 5 }))));
    await expect(runReferenceQuery(scope, input)).rejects.toBeInstanceOf(ApiError);
  });
  it('classifies failures', () => {
    expect(referenceFailureKind(new ApiError('x', 403))).toBe('denied');
    expect(referenceFailureKind(new ApiError('x', 404))).toBe('denied');
    expect(referenceFailureKind(new ApiError('x', 412))).toBe('changed');
    expect(referenceFailureKind(new ApiError('x', 409))).toBe('source');
    expect(referenceFailureKind(new Error('x'))).toBe('other');
  });
});
