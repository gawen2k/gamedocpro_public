import { afterEach, describe, expect, it, vi } from 'vitest';
import { listSchemaReviews, readSchemaReview, readSchemaReviewHint, runSchemaReviewTicket, saveSchemaReviewHint, schemaReviewDecisionTicket, schemaReviewPrepareTicket, schemaReviewTicketOutcome, validateSchemaReview } from './schemaReview';
import { applied, conflicted, digest, page, response, review, reviewId, schema, scope } from './schemaReview.testFixtures';

afterEach(() => { sessionStorage.clear(); vi.unstubAllGlobals(); });
const prepare = () => schemaReviewPrepareTicket(scope, schema(), digest, review().preview!.after_schema.columns, { col_hp: 'col_hp', col_name: 'col_name' }, '열 이름 변경', false);
describe('fixed whole-sheet migration review client', () => {
  it('requires local storage on the list envelope and on every item', async () => {
    let item = 'local'; let envelope = 'local';
    vi.stubGlobal('fetch', vi.fn(async (url: string) => response(url.includes('/local-session') ? { token: 'schema-review-local' } : { ...page([review({ storage: item as 'local' })]), storage: envelope })));
    expect((await listSchemaReviews(scope, 'sheet_one')).items[0].storage).toBe('local');
    envelope = 'other'; await expect(listSchemaReviews(scope, 'sheet_one')).rejects.toMatchObject({ status: 200 });
    envelope = 'local'; item = 'other'; await expect(listSchemaReviews(scope, 'sheet_one')).rejects.toMatchObject({ status: 200 });
  });
  it('binds the current project and actual preview impact', () => {
    expect(validateSchemaReview(scope, 'sheet_one', review())).toMatchObject({ storage: 'local' });
    for (const value of [review({ storage: 'other' as 'local' }), review({ project_id: 'proj_other' }), review({ sheet_id: 'sheet_other' }), review({ preview: { ...review().preview!, total_rows: 0, affected_row_ids: ['row_one'] } }), review({ preview: { ...review().preview!, discarded_values: -1 } }), review({ preview: { ...review().preview!, added_column_ids: ['col_fake'] } }), review({ preview: { ...review().preview!, after_schema: { ...review().preview!.after_schema, title: '몰래 제목 변경' } } })]) expect(() => validateSchemaReview(scope, 'sheet_one', value)).toThrow('열 검토 응답');
    // ADR 0111: an applied migration is a saved change without a Git checkpoint; a receipt is still required.
    expect(validateSchemaReview(scope, 'sheet_one', applied())).toMatchObject({ checkpoint: null });
    expect(() => validateSchemaReview(scope, 'sheet_one', { ...applied(), receipt: null })).toThrow();
  });
  it('freezes only explicit columns, mapping and source version, then replays the same request and key', async () => {
    const ticket = prepare(); let foreign = false;
    const original = review().preview!.before_schema;
    const fetcher = vi.fn(async (url: string) => response(url.includes('/local-session') ? { token: 'schema-review-local' } : review({ request_id: ticket.ticket.body.request_id, ...(foreign ? { preview: { ...review().preview!, after_schema: { ...original, columns: original.columns } } } : {}) })));
    vi.stubGlobal('fetch', fetcher); await runSchemaReviewTicket(scope, 'sheet_one', ticket); await runSchemaReviewTicket(scope, 'sheet_one', ticket);
    const calls = (fetcher.mock.calls as unknown as [string, RequestInit][]).filter(([url]) => /\/schema-reviews(?:\?|$)/.test(url)); expect(calls).toHaveLength(2);
    const frozen = ([url, options]: [string, RequestInit]) => ({ url, body: options.body, key: new Headers(options.headers).get('Idempotency-Key') }); expect(frozen(calls[0])).toEqual(frozen(calls[1]));
    expect(Object.keys(ticket.ticket.body).sort()).toEqual(['allow_value_loss', 'column_mapping', 'columns', 'description', 'expected_schema_digest', 'request_id', 'sheet_id']);
    foreign = true; await expect(runSchemaReviewTicket(scope, 'sheet_one', ticket)).rejects.toMatchObject({ status: 200 });
  });
  it('keeps prepare/apply receipts distinct from stale GET projections and unrelated terminal decisions', () => {
    const value = validateSchemaReview(scope, 'sheet_one', review()); const ticket = schemaReviewDecisionTicket(value, 'apply');
    expect(schemaReviewTicketOutcome(ticket, conflicted())).toBe(false); expect(schemaReviewTicketOutcome(ticket, review())).toBe(false);
    expect(schemaReviewTicketOutcome(ticket, applied())).toBe(true);
    expect(schemaReviewTicketOutcome(ticket, { ...applied(), preview_digest: 'f'.repeat(64) })).toBe(false);
    expect(() => schemaReviewDecisionTicket(review(), 'apply')).toThrow('현재 읽기 권한');
  });
  it('persists immutable request binding and rejects injected actions or mutation authority before sending', async () => {
    const ticket = prepare(); saveSchemaReviewHint(scope, 'sheet_one', null, ticket); expect(readSchemaReviewHint(scope, 'sheet_one')?.pending).toEqual(ticket);
    const key = [...Array(sessionStorage.length)].map((_, index) => sessionStorage.key(index)!).find(value => value.startsWith('gdp.schema-review.'))!;
    const value = JSON.parse(sessionStorage.getItem(key)!); value.pending.ticket.body.read_set = []; sessionStorage.setItem(key, JSON.stringify(value));
    expect(() => readSchemaReviewHint(scope, 'sheet_one')).toThrow('기록을 지우지');
    const fetcher = vi.fn(); vi.stubGlobal('fetch', fetcher);
    await expect(runSchemaReviewTicket(scope, 'sheet_one', value.pending)).rejects.toMatchObject({ status: 422 }); expect(fetcher).not.toHaveBeenCalled();
  });
  it('rejects foreign review IDs before network and never mistakes a current permission failure for an empty list', async () => {
    const fetcher = vi.fn(async () => response({ detail: { message: '현재 권한 회수' } }, 403)); vi.stubGlobal('fetch', fetcher);
    await expect(readSchemaReview(scope, 'sheet_one', '../elsewhere')).rejects.toThrow('식별자'); expect(fetcher).not.toHaveBeenCalled();
    await expect(listSchemaReviews(scope, 'sheet_one')).rejects.toMatchObject({ status: 403 });
  });
});
