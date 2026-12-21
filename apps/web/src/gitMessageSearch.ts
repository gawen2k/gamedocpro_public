import { ApiError } from './apiError';
import { searchInput, type SearchScope } from './search';
import { workspaceRequest } from './workspace';
import type { GitMessageSearchInput, GitMessageSearchReference, GitMessageSearchResult, GitMessageSourceView } from '../../../packages/contracts/http-types';
import { t } from './i18n';
export type { GitMessageSearchHit, GitMessageSearchReference, GitMessageSearchResult, GitMessageSourceView } from '../../../packages/contracts/http-types';

const oid = /^(?:[a-f0-9]{40}|[a-f0-9]{64})$/;
const digest = /^[a-f0-9]{64}$/;
const problem = () => new ApiError(t('현재 프로젝트의 Git 메시지 검색 응답을 확인할 수 없습니다.'), 422);
export function gitMessageSearchInput(query: string, limit: number, cursor?: string): GitMessageSearchInput {
  if (cursor !== undefined && (!cursor.length || cursor.length > 4096)) throw problem();
  const input = searchInput(query, '', false, limit, cursor);
  return { query: input.query, limit, ...(cursor ? { cursor } : {}) };
}
export async function runGitMessageSearch(scope: SearchScope, input: GitMessageSearchInput, signal?: AbortSignal): Promise<GitMessageSearchResult> {
  const value = await workspaceRequest<GitMessageSearchResult>(scope, '/git/messages/search', { ticket: { key: crypto.randomUUID(), body: input }, signal });
  if (!value || value.project_id !== scope.projectId || value.scope !== 'reachable_head' || typeof value.shallow !== 'boolean'
      || (value.head_oid !== null && !oid.test(value.head_oid)) || !digest.test(value.manifest_digest) || !digest.test(value.query_digest)
      || typeof value.query !== 'string' || !value.query.length || value.limit !== (input.limit ?? 20)
      || !Number.isSafeInteger(value.scanned_commits) || value.scanned_commits < 0 || value.scanned_commits > 20000
      || !Number.isSafeInteger(value.total_count) || value.total_count < 0 || value.total_count > value.scanned_commits
      || !Array.isArray(value.items) || value.items.length > value.limit || value.returned_count !== value.items.length || value.returned_count > value.total_count
      || typeof value.has_more !== 'boolean' || (value.has_more ? typeof value.next_cursor !== 'string' || !value.next_cursor.length || value.next_cursor.length > 4096 || !value.items.length || value.total_count <= value.returned_count : value.next_cursor !== null)
      || (value.head_oid === null && (value.scanned_commits !== 0 || value.shallow))
      || value.items.some(hit => !hit || hit.kind !== 'git_commit' || !oid.test(hit.commit_oid) || hit.reference?.commit_oid !== hit.commit_oid || hit.reference.head_oid !== value.head_oid || hit.reference.manifest_digest !== value.manifest_digest
        || typeof hit.title !== 'string' || !hit.title.length || typeof hit.snippet !== 'string' || [...hit.snippet].length > 600 || typeof hit.author_name !== 'string' || !Number.isFinite(Date.parse(hit.authored_at)))
      || new Set(value.items.map(hit => hit.commit_oid)).size !== value.items.length) throw problem();
  return value;
}
export async function readGitMessageSource(scope: SearchScope, reference: GitMessageSearchReference, signal?: AbortSignal): Promise<GitMessageSourceView> {
  if (!oid.test(reference.commit_oid) || !oid.test(reference.head_oid) || !digest.test(reference.manifest_digest)) throw problem();
  const query = new URLSearchParams({ head_oid: reference.head_oid, manifest_digest: reference.manifest_digest });
  const value = await workspaceRequest<GitMessageSourceView>(scope, `/git/messages/${reference.commit_oid}/source?${query}`, { signal });
  const commit = value?.commit;
  if (!value || value.project_id !== scope.projectId || value.scope !== 'reachable_head' || value.head_oid !== reference.head_oid || value.manifest_digest !== reference.manifest_digest || typeof value.shallow !== 'boolean'
      || !commit || commit.commit_oid !== reference.commit_oid || typeof commit.message !== 'string' || new TextEncoder().encode(commit.message).length > 65536
      || commit.subject !== commit.message.split('\n', 1)[0] || !Array.isArray(commit.parent_oids) || commit.parent_oids.length > 32 || new Set(commit.parent_oids).size !== commit.parent_oids.length || commit.parent_oids.some(parent => !oid.test(parent) || parent === commit.commit_oid)
      || typeof commit.author_name !== 'string' || typeof commit.author_email !== 'string' || typeof commit.committer_name !== 'string' || !Number.isFinite(Date.parse(commit.authored_at)) || !Number.isFinite(Date.parse(commit.committed_at))) throw problem();
  return value;
}
export function appendGitMessagePage(previous: GitMessageSearchResult, next: GitMessageSearchResult): GitMessageSearchResult {
  if (previous.project_id !== next.project_id || previous.head_oid !== next.head_oid || previous.manifest_digest !== next.manifest_digest || previous.query_digest !== next.query_digest || previous.query !== next.query || previous.limit !== next.limit || previous.shallow !== next.shallow || previous.total_count !== next.total_count || previous.scanned_commits !== next.scanned_commits) throw new ApiError(t('Git 검색 범위가 바뀌었습니다. 이전 결과를 유지했습니다. 다시 검색해 주세요.'), 412);
  const items = [...previous.items, ...next.items];
  if (items.length > next.total_count || new Set(items.map(hit => hit.commit_oid)).size !== items.length || next.has_more && next.next_cursor === previous.next_cursor) throw new ApiError(t('Git 검색 페이지가 중복됐습니다. 이전 결과를 유지했습니다. 다시 검색해 주세요.'), 412);
  return { ...next, items, returned_count: items.length };
}
