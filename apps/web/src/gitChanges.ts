import { ApiError } from './apiError';
import { workspaceRequest } from './workspace';
import { t } from './i18n';
import type { GitChangedFile, GitCommitDetail, GitCommitResult, GitFileDiff, GitLog, GitWorkingChanges } from '../../../packages/contracts/http-types';

export type { GitChangedFile, GitCommitDetail, GitCommitResult, GitFileDiff, GitLog, GitWorkingChanges };
export type GitView = 'changes' | 'history';
export interface GitRoute { projectId: string; view: GitView }
export interface GitScope { projectId: string }

const projectPattern = /^[a-z]+_[A-Za-z0-9][A-Za-z0-9_-]*$/;
export const maxCommitMessage = 2000;

/** `/p/{id}/changes` (커밋 전 변경) and `/p/{id}/history` (커밋 이력), ADR 0111. */
export function gitRoute(path: string): GitRoute | null {
  const match = /^\/p\/([^/]+)\/(changes|history)$/.exec(path);
  if (!match) return null;
  try {
    const projectId = decodeURIComponent(match[1]);
    if (!projectPattern.test(projectId)) return null;
    return { projectId, view: match[2] as GitView };
  } catch { return null; }
}

export function changesUrl(projectId: string): string {
  return `/p/${encodeURIComponent(projectId)}/changes`;
}
export function historyUrl(projectId: string): string {
  return `/p/${encodeURIComponent(projectId)}/history`;
}

export function readWorkingChanges(scope: GitScope, signal?: AbortSignal): Promise<GitWorkingChanges> {
  return workspaceRequest<GitWorkingChanges>(scope, '/git/changes', { signal });
}
export function readWorkingDiff(scope: GitScope, path: string, signal?: AbortSignal): Promise<GitFileDiff> {
  return workspaceRequest<GitFileDiff>(scope, `/git/changes/diff?${new URLSearchParams({ path })}`, { signal });
}
export async function commitSelected(scope: GitScope, paths: string[], message: string, expectedGeneration: number, key: string): Promise<GitCommitResult> {
  return workspaceRequest<GitCommitResult>(scope, '/git/commit', { ticket: { key, body: { paths, message, expected_generation: expectedGeneration } } });
}
export function readGitLog(scope: GitScope, cursor: string | null, signal?: AbortSignal, limit = 30): Promise<GitLog> {
  const params = new URLSearchParams({ limit: String(limit) });
  if (cursor) params.set('cursor', cursor);
  return workspaceRequest<GitLog>(scope, `/git/log?${params}`, { signal });
}
export function readCommit(scope: GitScope, oid: string, signal?: AbortSignal): Promise<GitCommitDetail> {
  return workspaceRequest<GitCommitDetail>(scope, `/git/commits/${encodeURIComponent(oid)}`, { signal });
}
export function readCommitDiff(scope: GitScope, oid: string, path: string, signal?: AbortSignal): Promise<GitFileDiff> {
  return workspaceRequest<GitFileDiff>(scope, `/git/commits/${encodeURIComponent(oid)}/diff?${new URLSearchParams({ path })}`, { signal });
}

/** Keep the user's choice across a refresh: known files keep their state, new files start checked. */
export function refreshSelection(previous: GitChangedFile[] | null, files: GitChangedFile[], selected: ReadonlySet<string>): Set<string> {
  const known = new Set(previous?.map(item => item.path) ?? []);
  return new Set(files.filter(item => !known.has(item.path) || selected.has(item.path)).map(item => item.path));
}

export function commitMessageProblem(message: string): string | null {
  const text = message.trim();
  if (!text) return t('커밋 메시지를 입력해 주세요.');
  if (text.length > maxCommitMessage) return t('커밋 메시지는 {max}자 이하로 입력해 주세요.', { max: maxCommitMessage });
  if (text.split('\n').some(line => /^(?:Operation-ID|Request-ID|Actor|Resource-IDs|ParkD-[A-Za-z-]+):(?: |$)/.test(line.trim()))) return t('앱 기록용 줄(Operation-ID 등)은 메시지에 넣을 수 없습니다.');
  return null;
}

/** Paths the server asked to include (409 linked_files_required). */
export function requiredPaths(error: unknown): string[] {
  if (!(error instanceof ApiError) || error.code !== 'linked_files_required') return [];
  const details = error.details;
  if (!details || typeof details !== 'object' || !('paths' in details) || !Array.isArray(details.paths)) return [];
  return details.paths.filter((path): path is string => typeof path === 'string');
}

export const changeLabels: Record<GitChangedFile['change'], string> = { added: t('추가'), modified: t('수정'), deleted: t('삭제') };
export function formatBytes(size: number | null): string {
  if (size === null) return t('없음');
  if (size < 1024) return `${size} B`;
  if (size < 1024 * 1024) return `${(size / 1024).toFixed(1)} KB`;
  return `${(size / 1024 / 1024).toFixed(1)} MB`;
}
