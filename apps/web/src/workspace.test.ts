import { afterEach, describe, expect, it, vi } from 'vitest';
import { documentRoute, mutationTicket, workspaceRequest, workspaceRoute } from './workspace';
import { stubProjectFetch } from './testFetch';

afterEach(() => vi.unstubAllGlobals());
describe('workspace identity and requests', () => {
  it('resolves fixed document/block links and rejects encoded path escapes', () => {
    const url = documentRoute('project_one', 'doc_one', 'blk_one');
    const parsed = new URL(url, 'http://127.0.0.1');
    expect(workspaceRoute(parsed.pathname, parsed.search)).toEqual({ projectId: 'project_one', documentId: 'doc_one', blockId: 'blk_one' });
    for (const value of ['/p/project_one/docs/doc_%2fescape', '/p/project_one/docs/%2e%2e', '/p/project_one/docs/%', '/p/%2fprivate/docs', '/p/project_one/docs/sheet_one']) expect(workspaceRoute(value, '')).toBeNull();
    expect(workspaceRoute('/p/project_one/docs/doc_one', '?block=row_one')).toBeNull();
  });
  it('keeps the same identifiers and PATCH body across a lost response retry', async () => {
    const ticket = mutationTicket({ expected_digest: 'a'.repeat(64), body: '한글 원문' });
    const fetcher = vi.fn().mockRejectedValueOnce(new TypeError('response lost')).mockResolvedValueOnce(new Response(JSON.stringify({ saved: true }), { status: 200 }));
    stubProjectFetch(fetcher);
    const route = { projectId: 'project_one' };
    await expect(workspaceRequest(route, '/documents/doc_one/blocks/blk_one', { ticket, method: 'PATCH' })).rejects.toThrow();
    await expect(workspaceRequest(route, '/documents/doc_one/blocks/blk_one', { ticket, method: 'PATCH' })).resolves.toEqual({ saved: true });
    expect(fetcher.mock.calls[0]).toEqual(fetcher.mock.calls[1]);
    const [url, options] = fetcher.mock.calls[1];
    expect(url).toBe('/api/v1/projects/project_one/documents/doc_one/blocks/blk_one');
    expect(options.method).toBe('PATCH');
    expect(options.headers['Idempotency-Key']).toBe(ticket.key);
    expect(JSON.parse(options.body).request_id).toMatch(/^req_/);
    expect(JSON.parse(options.body).body).toBe('한글 원문');
  });
});
describe('operation receipts', () => {
  it('publishes only an acknowledged original mutation operation rather than reads', async () => {
    const scope = { projectId: 'proj_11111111111111111111111111111111' };
    const ticket = { key: 'same-key', body: { request_id: 'req_one' } };
    const seen: unknown[] = []; const receive = (event: Event) => seen.push((event as CustomEvent).detail); window.addEventListener('gdp:operation-saved', receive);
    try {
      stubProjectFetch(vi.fn(async () => new Response(JSON.stringify({ saved: true, operation_id: 'op_one' }), { status: 200 })));
      await workspaceRequest(scope, '/documents/doc_one/blocks/blk_one', { method: 'PATCH', ticket });
      await workspaceRequest(scope, '/documents/doc_one'); await workspaceRequest(scope, '/git/commit', { ticket });
      expect(seen).toEqual([{ scope, operationId: 'op_one' }]);
    } finally { window.removeEventListener('gdp:operation-saved', receive); }
  });
});
