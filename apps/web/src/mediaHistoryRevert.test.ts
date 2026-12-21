import { webcrypto } from 'node:crypto';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { mediaHistoryRevertEligibility, mediaHistoryRevertPrepareTicket, mediaHistoryRevertDecisionTicket, validateMediaHistoryRevert, saveMediaHistoryRevertHint, readMediaHistoryRevertHint, mediaHistoryRevertTicketOutcome, runMediaHistoryRevertTicket, readMediaHistoryRevertObservation } from './mediaHistoryRevert';
import { appliedView, revertView, scope, selected, response } from './mediaHistoryRevert.testFixtures';
beforeEach(() => { vi.stubGlobal('crypto', webcrypto); sessionStorage.clear(); });
afterEach(() => vi.unstubAllGlobals());
describe('fixed media reference history revert client', () => {
  it('observes a fixed owner through the read-only digest route without fetching a writable document view', async () => {
    const documentId = revertView().document_id;
    const value = { project_id: scope.projectId, document_id: documentId, digest: 'a'.repeat(64) };
    const fetch = vi.fn(async (url: string, _init: RequestInit) => response(url.includes('local-session') ? { token: 'session' } : value));
    vi.stubGlobal('fetch', fetch);
    expect(await readMediaHistoryRevertObservation(scope, documentId)).toBe(value.digest);
    const observations = fetch.mock.calls.filter(([url]) => url.includes('/documents/'));
    expect(observations).toHaveLength(1);
    expect(observations[0][0]).toContain('/media-history-reverts/observation');
    expect(observations[0][1].method).toBe('GET');
    expect(observations[0][1].body).toBeUndefined();
  });
  it.each(['project', 'document', 'digest', 'source'])('rejects a mismatched or expanded %s observation', async field => {
    const documentId = revertView().document_id;
    const value: Record<string, unknown> = { project_id: scope.projectId, document_id: documentId, digest: 'a'.repeat(64) };
    if (field === 'project') value.project_id = 'proj_other';
    if (field === 'document') value.document_id = 'doc_other';
    if (field === 'digest') value.digest = 'unverified';
    if (field === 'source') value.source = 'unexpected original';
    vi.stubGlobal('fetch', vi.fn(async (url: string) => response(url.includes('local-session') ? { token: 'session' } : value)));
    await expect(readMediaHistoryRevertObservation(scope, documentId)).rejects.toMatchObject({ status: 200 });
  });
  it('requires an existing single-parent reference-only replacement at the same owner', () => { const selection = selected(); expect(mediaHistoryRevertEligibility(selection.history, selection.blockId)).toBeNull(); selection.history.reference_changes[0].changes.push('context'); expect(mediaHistoryRevertEligibility(selection.history, selection.blockId)).toBe('unsupported_change'); selection.history.commit.parent_oids = []; expect(mediaHistoryRevertEligibility(selection.history, selection.blockId)).toBe('unsupported_commit'); });
  it('validates current source and restored bytes while preserving latest metadata and sibling source', async () => { const view = revertView(); expect(await validateMediaHistoryRevert(scope, view)).toEqual(view); expect(await validateMediaHistoryRevert(scope, appliedView())).toEqual(appliedView()); });
  it.each(['block', 'outside', 'asset', 'receipt', 'unknown'])('rejects malformed successful %s evidence as an unknown outcome', async what => { const view = appliedView(); if (what === 'block') view.preview.current_block.attrs.asset = 'asset_wrong'; if (what === 'outside') view.preview.projected_source += 'lost bytes'; if (what === 'asset') view.preview.historical_before_asset.asset.id = 'asset_wrong'; if (what === 'receipt') view.receipt!.synced = true as false; if (what === 'unknown') Object.assign(view.preview, { injected: true }); await expect(validateMediaHistoryRevert(scope, view)).rejects.toMatchObject({ status: 200 }); });
  it('stores only opaque IDs, digests and exact replay input scoped to the asset', () => { const chosen = selected(); const ticket = mediaHistoryRevertPrepareTicket(scope, chosen.history, chosen.blockId, revertView().preview.source_digest); expect(saveMediaHistoryRevertHint(scope, null, ticket, ticket.documentId)).toBe(true); const hint = readMediaHistoryRevertHint(scope)!; expect(hint.pending).toEqual(ticket); const raw = sessionStorage.getItem(sessionStorage.key(0)!)!; expect(raw).not.toContain('미디어 설명'); expect(raw).not.toContain('current_source'); expect(readMediaHistoryRevertHint({ ...scope, assetId: 'asset_other' })).toBeNull(); const corrupt = JSON.parse(raw); corrupt.pending.ticket.body.source = 'caller source'; sessionStorage.setItem(sessionStorage.key(0)!, JSON.stringify(corrupt)); expect(() => readMediaHistoryRevertHint(scope)).toThrow(); });
  it('treats a saved uncommitted apply as the known outcome and posts the original ticket', async () => { const ticket = mediaHistoryRevertDecisionTicket(revertView(), 'apply'); expect(mediaHistoryRevertTicketOutcome(ticket, appliedView(false))).toBe(true); expect(mediaHistoryRevertTicketOutcome(ticket, revertView({ freshness: 'historical' }))).toBe(false); expect(mediaHistoryRevertTicketOutcome(ticket, appliedView())).toBe(true); const fetcher = vi.fn(async (url: string) => url.includes('local-session') ? response({ token: 'session' }) : response(appliedView())); vi.stubGlobal('fetch', fetcher); await runMediaHistoryRevertTicket(scope, ticket); const call = fetcher.mock.calls.find(([url]) => /\/apply(?:\?|$)/.test(url)); expect(call?.[0]).toContain('/media-history-reverts/mrevert_'); });
});
