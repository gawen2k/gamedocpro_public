import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { webcrypto } from 'node:crypto';
import { readSummary, summaryQuery, type SummaryView } from './summary';
import { stubProjectFetch } from './testFetch';

const scope = { projectId: 'proj_summary' };
const view = (): SummaryView => ({ project_id: scope.projectId, scope: 'project', module: null, state: 'fresh', markdown: '# 저장된 요약',
  summary_digest: 'a'.repeat(64), metadata_digest: 'b'.repeat(64), manifest_digest: 'c'.repeat(64), inventory_digest: 'd'.repeat(64),
  coverage: 'complete', source_count: 2, omitted_count: 0, dependencies: [], modules: ['combat'] });
const response = (value: unknown) => new Response(JSON.stringify(value), { status: 200, headers: { 'Content-Type': 'application/json' } });

beforeEach(() => { sessionStorage.clear(); vi.stubGlobal('crypto', webcrypto); });
afterEach(() => vi.unstubAllGlobals());

describe('fixed summary scope reads', () => {
  it('forms explicit project or safe module reads and rejects paths', () => {
    expect(summaryQuery(scope, null).get('scope')).toBe('project'); expect(summaryQuery(scope, 'combat').get('module')).toBe('combat');
    expect(() => summaryQuery(scope, '../secret')).toThrow();
  });
  it('reads a summary without creating an execution or applying originals', async () => {
    const mock = vi.fn(async (_url: string, _options?: RequestInit) => response(view())); stubProjectFetch(mock);
    expect((await readSummary(scope, null)).state).toBe('fresh'); expect(mock).toHaveBeenCalledOnce();
    expect(mock.mock.calls[0][0]).toContain('/summaries?scope=project');
    expect(mock.mock.calls[0][1]?.method).toBe('GET');
  });
  it('rejects another project response', async () => {
    stubProjectFetch(vi.fn(async () => response({ ...view(), project_id: 'proj_other' })));
    await expect(readSummary(scope, null)).rejects.toThrow();
  });
});
