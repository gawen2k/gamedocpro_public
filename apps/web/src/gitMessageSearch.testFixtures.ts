import type { GitMessageSearchResult, GitMessageSourceView } from './gitMessageSearch';

export const messageScope = { projectId: 'proj_example' };
export const messageHead = 'a'.repeat(40); export const messageManifest = 'b'.repeat(64);
export const messagePage: GitMessageSearchResult = { project_id: messageScope.projectId, scope: 'reachable_head', head_oid: messageHead, shallow: false, scanned_commits: 3,
  query: '강화', limit: 20, items: [{ kind: 'git_commit', commit_oid: messageHead, title: '강화 기록', snippet: '강화 <img src=x onerror=attack()>', author_name: '작성자', authored_at: '2026-10-16T01:00:00Z', reference: { commit_oid: messageHead, head_oid: messageHead, manifest_digest: messageManifest } }],
  total_count: 1, returned_count: 1, has_more: false, next_cursor: null, manifest_digest: messageManifest, query_digest: 'c'.repeat(64),
  limits: { max_commits: 20000, max_commit_bytes: 65536, max_request_object_bytes: 33554432, max_normalized_bytes: 67108864, max_response_bytes: 16777216, request_timeout_seconds: 20 } };
export const messageSource: GitMessageSourceView = { project_id: messageScope.projectId, scope: 'reachable_head', head_oid: messageHead, shallow: false, manifest_digest: messageManifest,
  commit: { commit_oid: messageHead, parent_oids: ['d'.repeat(40)], author_name: '작성자', author_email: 'author@example.invalid', authored_at: '2026-10-16T01:00:00Z', committer_name: '작성자', committed_at: '2026-10-16T01:00:00Z', subject: '강화 기록', message: '강화 기록\n\n  원문 001\r\n<img src=x onerror=attack()>\nResource-IDs: doc_guess\n' }, limits: messagePage.limits };
