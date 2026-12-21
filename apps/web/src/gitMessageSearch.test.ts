import { afterEach, describe, expect, it, vi } from 'vitest';
import { appendGitMessagePage, gitMessageSearchInput, readGitMessageSource, runGitMessageSearch } from './gitMessageSearch';
import { messageHead as head, messageManifest as manifest, messagePage, messageScope as scope, messageSource } from './gitMessageSearch.testFixtures';
import { stubProjectFetch } from './testFetch';

afterEach(() => vi.unstubAllGlobals());
const response = (value: unknown) => new Response(JSON.stringify(value), { status: 200 });

describe('Git message project snapshot and full SHA reads', () => {
  it('keeps separate search input and uses GET with the exact original HEAD, manifest and full SHA', async () => {
    const fetcher = vi.fn().mockResolvedValueOnce(response(messagePage)).mockResolvedValueOnce(response(messageSource)); stubProjectFetch(fetcher);
    expect(gitMessageSearchInput('  강화  ', 20)).toEqual({ query: '강화', limit: 20 });
    await runGitMessageSearch(scope, gitMessageSearchInput('강화', 20));
    expect(await readGitMessageSource(scope, messagePage.items[0].reference)).toEqual(messageSource);
    expect(fetcher.mock.calls[0][0]).toContain('/git/messages/search');
    expect(JSON.parse(fetcher.mock.calls[0][1].body)).toEqual({ query: '강화', limit: 20 });
    expect(fetcher.mock.calls[1][0]).toContain(`/git/messages/${head}/source?head_oid=${head}&manifest_digest=${manifest}`);
    expect(fetcher.mock.calls[1][1].method).toBe('GET'); expect(fetcher.mock.calls[1][1].body).toBeUndefined();
  });
  it('rejects a different project, fake count or unbound reference before displaying results', async () => {
    for (const patch of [{ project_id: 'proj_other' }, { total_count: 4 }, { returned_count: 0 }, { items: [{ ...messagePage.items[0], reference: { ...messagePage.items[0].reference, head_oid: 'd'.repeat(40) } }] }]) {
      stubProjectFetch(vi.fn().mockResolvedValue(response({ ...messagePage, ...patch })));
      await expect(runGitMessageSearch(scope, gitMessageSearchInput('강화', 20))).rejects.toThrow();
    }
  });
  it('rejects shortened SHA, another commit or altered source observation without choosing a document', async () => {
    const fetcher = vi.fn(); stubProjectFetch(fetcher);
    await expect(readGitMessageSource(scope, { ...messagePage.items[0].reference, commit_oid: head.slice(0, 7) })).rejects.toThrow(); expect(fetcher).not.toHaveBeenCalled();
    for (const patch of [{ project_id: 'proj_other' }, { head_oid: 'd'.repeat(40) }, { manifest_digest: 'e'.repeat(64) }, { commit: { ...messageSource.commit, commit_oid: 'd'.repeat(40) } }, { commit: { ...messageSource.commit, subject: '가짜 제목' } }]) {
      stubProjectFetch(vi.fn().mockResolvedValue(response({ ...messageSource, ...patch })));
      await expect(readGitMessageSource(scope, messagePage.items[0].reference)).rejects.toThrow();
    }
  });
  it('appends only the same exact inventory with unique commit IDs and truthful accumulated counts', () => {
    const first = { ...messagePage, total_count: 2, has_more: true, next_cursor: 'next' };
    const next = { ...messagePage, total_count: 2, items: [{ ...messagePage.items[0], commit_oid: 'e'.repeat(40), reference: { ...messagePage.items[0].reference, commit_oid: 'e'.repeat(40) } }] };
    expect(appendGitMessagePage(first, next).returned_count).toBe(2);
    for (const patch of [{ project_id: 'proj_other' }, { head_oid: 'd'.repeat(40) }, { manifest_digest: 'd'.repeat(64) }, { query_digest: 'd'.repeat(64) }, { shallow: true }]) expect(() => appendGitMessagePage(first, { ...next, ...patch })).toThrow('범위가 바뀌');
    expect(() => appendGitMessagePage(first, { ...messagePage, total_count: 2 })).toThrow('중복');
  });
});
