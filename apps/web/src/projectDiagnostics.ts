import { ApiError } from './apiError';
import { workspaceRequest } from './workspace';
import type { ProjectDiagnosticsExport, ProjectDiagnosticsView } from '../../../packages/contracts/http-types';
import { t } from './i18n';
export type { ProjectDiagnosticsExport, ProjectDiagnosticsView } from '../../../packages/contracts/http-types';
export type DiagnosticCode = ProjectDiagnosticsView['storage']['coverage']['codes'][number];
export type DiagnosticSection = Pick<ProjectDiagnosticsView['storage'], 'status' | 'coverage'>;

export type DiagnosticsScope = { projectId: string };
export const diagnosticsOpenEvent = 'gdp:open-project-diagnostics';
export const diagnosticsLimits = { max_original_bytes: 134217728, max_paths: 20000, max_response_bytes: 1048576, request_timeout_seconds: 20 } as const;
export const diagnosticCodeLabels: Record<DiagnosticCode, string> = {
  uninitialized: t('저장 저널이 아직 초기화되지 않았습니다.'), journal_invalid: t('저장 저널을 읽을 수 없습니다.'),
  pending_recovery: t('중단된 저장의 복구가 필요합니다.'), reconciliation_required: t('외부 변경과 저장 상태의 재조정이 필요합니다.'),
  pending_conflict: t('저장 대기 경로에 충돌이 있습니다.'), git_unavailable: t('로컬 Git 상태를 확인하지 못했습니다.'),
  git_changed: t('조회 중 Git 상태가 변경됐습니다.'), source_invalid: t('해석하지 못한 원본이 있습니다.'),
  source_limit: t('일부 원본이 조회 한도를 넘었습니다.'), source_changed: t('조회 중 원본이 변경됐습니다.'),
  cache_missing: t('검색 캐시가 없습니다. 검색 결과가 없는 상태와 다릅니다.'), cache_invalid: t('검색 캐시를 읽을 수 없습니다.'),
  cache_sidecars: t('검색 캐시의 진행 중 쓰기 파일이 있어 최신 여부를 확인하지 못했습니다.'), cache_changed: t('조회 중 검색 캐시가 변경됐습니다.'),
  cache_stale: t('검색 캐시 갱신이 필요합니다.'), freshness_unknown: t('현재 원본과 같은 세대인지 확인하지 못했습니다.'),
  budget_exceeded: t('제한된 조회 시간이나 처리량을 넘었습니다.'), runtime_unverified: t('AI 실행·인증·CLI 버전은 확인하지 않았습니다.'),
};
const sectionKeys = ['status', 'coverage'];
const storageKeys = [...sectionKeys, 'journal', 'generation', 'pending_count', 'saved', 'committed', 'recovery_required', 'reconciliation_required', 'pending_conflict_count', 'conflict_scope'];
const gitKeys = [...sectionKeys, 'head_oid', 'branch', 'detached', 'remote_configured', 'remote_sync', 'tracked_changed_count', 'staged_count', 'unstaged_count'];
const exportGitKeys = [...sectionKeys, 'head_oid', 'detached', 'remote_configured', 'remote_sync', 'tracked_changed_count', 'staged_count', 'unstaged_count'];
const sourceKeys = [...sectionKeys, 'validated_files', 'document_count', 'sheet_count', 'asset_count', 'diagnostic_count', 'bytes_read', 'media_bytes_verified'];
const cacheKeys = [...sectionKeys, 'state', 'generation', 'indexed_count', 'source_generation'];
const runtimeKeys = [...sectionKeys, 'app_version', 'format_version', 'python_version', 'sqlite_version', 'sqlite_fts5', 'git_version', 'lfs_version', 'registered_providers', 'ai_execution', 'ai_authentication', 'ai_cli_versions'];
const commonKeys = ['format_version', 'observed_at', 'storage', 'git', 'source', 'cache', 'runtime', 'limits'];
const object = (value: unknown): value is Record<string, unknown> => !!value && typeof value === 'object' && !Array.isArray(value);
const exact = (value: unknown, keys: string[]): value is Record<string, unknown> => object(value) && Object.keys(value).length === keys.length && keys.every(key => Object.hasOwn(value, key));
const oneOf = (value: unknown, values: readonly unknown[]) => values.includes(value);
const count = (value: unknown): value is number => typeof value === 'number' && Number.isSafeInteger(value) && value >= 0;
const nullableCount = (value: unknown) => value === null || count(value);
const nullableBoolean = (value: unknown) => value === null || typeof value === 'boolean';
const safeText = (value: unknown, max: number): value is string => typeof value === 'string' && value.length <= max && !/[\u0000-\u001f\u007f]/.test(value);
const version = (value: unknown) => typeof value === 'string' && /^[0-9][0-9A-Za-z.+_-]*$/.test(value) && value.length <= 64;
const fail = () => new ApiError(t('프로젝트 진단 응답의 범위와 안전한 형식을 확인하지 못했습니다. 다시 조회해 주세요.'), 422);
export function validDiagnosticsScope(value: unknown): value is DiagnosticsScope {
  return object(value) && typeof value.projectId === 'string' && /^proj_[A-Za-z0-9][A-Za-z0-9_-]*$/.test(value.projectId);
}
export function openProjectDiagnostics(scope: DiagnosticsScope, projectName?: string) {
  if (validDiagnosticsScope(scope)) window.dispatchEvent(new CustomEvent(diagnosticsOpenEvent, { detail: { projectId: scope.projectId, projectName } }));
}
function section(value: unknown, keys: string[], scope: string): asserts value is Record<string, unknown> {
  if (!exact(value, keys) || !oneOf(value.status, ['ready', 'limited', 'unavailable']) || !exact(value.coverage, ['complete', 'scope', 'codes']) || typeof value.coverage.complete !== 'boolean' || (value.status === 'ready') !== value.coverage.complete || value.coverage.scope !== scope || !Array.isArray(value.coverage.codes) || value.coverage.complete !== (value.coverage.codes.length === 0) || value.coverage.codes.length > 24 || value.coverage.codes.some(code => typeof code !== 'string' || !Object.hasOwn(diagnosticCodeLabels, code)) || new Set(value.coverage.codes).size !== value.coverage.codes.length) throw fail();
}
function common(owner: DiagnosticsScope, value: unknown, exported: boolean): asserts value is Record<string, unknown> {
  if (!validDiagnosticsScope(owner)) throw fail();
  try { if (new TextEncoder().encode(JSON.stringify(value)).length > diagnosticsLimits.max_response_bytes) throw fail(); } catch { throw fail(); }
  if (!exact(value, [...commonKeys, 'project_id', ...(exported ? [] : ['project_path'])]) || value.format_version !== 1 || value.project_id !== owner.projectId || !safeText(value.observed_at, 32) || !/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?Z$/.test(value.observed_at) || !Number.isFinite(Date.parse(value.observed_at)) || !exact(value.limits, Object.keys(diagnosticsLimits)) || Object.entries(diagnosticsLimits).some(([key, expected]) => value.limits && (value.limits as Record<string, unknown>)[key] !== expected)) throw fail();
  section(value.storage, storageKeys, 'journal_and_pending_paths');
  const storage = value.storage;
  if (!oneOf(storage.journal, ['initialized', 'uninitialized', 'unavailable']) || ['generation', 'pending_count', 'pending_conflict_count'].some(key => !nullableCount(storage[key])) || ['saved', 'committed', 'recovery_required', 'reconciliation_required'].some(key => !nullableBoolean(storage[key])) || storage.conflict_scope !== 'pending_paths') throw fail();
  const storageState = ['generation', 'pending_count', 'pending_conflict_count', 'saved', 'committed', 'recovery_required', 'reconciliation_required'];
  if (storage.journal === 'initialized' ? storageState.some(key => storage[key] === null) || storage.committed !== (storage.pending_count === 0) : storageState.some(key => storage[key] !== null)) throw fail();
  section(value.git, exported ? exportGitKeys : gitKeys, 'local_tracked_git');
  const git = value.git;
  if (['detached', 'remote_configured'].some(key => !nullableBoolean(git[key])) || git.remote_sync !== 'unverified' || ['tracked_changed_count', 'staged_count', 'unstaged_count'].some(key => !nullableCount(git[key]))) throw fail();
  if (git.head_oid !== null && (typeof git.head_oid !== 'string' || !/^(?:[a-f0-9]{40}|[a-f0-9]{64})$/.test(git.head_oid))) throw fail();
  if (!exported && (value.project_path !== null && (!safeText(value.project_path, 4096) || !/^(?:\/|[A-Za-z]:[\\/])/.test(value.project_path)) || git.branch !== null && !safeText(git.branch, 4096))) throw fail();
  section(value.source, [...sourceKeys, ...(exported ? [] : ['issues', 'issues_truncated'])], 'original_metadata');
  if (['validated_files', 'document_count', 'sheet_count', 'asset_count', 'diagnostic_count', 'bytes_read'].some(key => !count((value.source as Record<string, unknown>)[key])) || value.source.media_bytes_verified !== false) throw fail();
  if (!exported && (!Array.isArray(value.source.issues) || value.source.issues.length > 100 || typeof value.source.issues_truncated !== 'boolean' || value.source.issues.some(issue => !exact(issue, ['path', 'code']) || !safeText(issue.path, 4096) || !issue.path || /^(?:\/|[A-Za-z]:|\\)/.test(issue.path) || issue.path.includes('\\') || issue.path.split('/').some(part => !part || part === '.' || part === '..') || !oneOf(issue.code, ['source_invalid', 'source_changed', 'source_limit'])))) throw fail();
  section(value.cache, cacheKeys, 'cache_metadata');
  if (!oneOf(value.cache.state, ['missing', 'current', 'stale', 'unknown', 'invalid', 'sidecars', 'changed']) || ['generation', 'indexed_count', 'source_generation'].some(key => !nullableCount((value.cache as Record<string, unknown>)[key]))) throw fail();
  section(value.runtime, runtimeKeys, 'registered_runtime');
  const runtime = value.runtime;
  if (![runtime.app_version, runtime.python_version, runtime.sqlite_version].every(version) || runtime.format_version !== 1 || typeof runtime.sqlite_fts5 !== 'boolean' || runtime.git_version !== null && (!safeText(runtime.git_version, 256) || !/^git version [0-9][0-9A-Za-z.+_-]{0,100}$/.test(runtime.git_version)) || runtime.lfs_version !== null && (!safeText(runtime.lfs_version, 256) || !/^git-lfs\/[0-9][0-9A-Za-z.+_-]{0,80}(?: \([A-Za-z0-9.; /_-]{1,100}\))?$/.test(runtime.lfs_version)) || !Array.isArray(runtime.registered_providers) || runtime.registered_providers.length > 32 || runtime.registered_providers.some(provider => typeof provider !== 'string' || !/^[a-z][a-z0-9_-]{0,63}$/.test(provider)) || new Set(runtime.registered_providers).size !== runtime.registered_providers.length || ['ai_execution', 'ai_authentication', 'ai_cli_versions'].some(key => runtime[key] !== 'unverified')) throw fail();
}
export function validateProjectDiagnostics(scope: DiagnosticsScope, value: unknown): ProjectDiagnosticsView { common(scope, value, false); return value as unknown as ProjectDiagnosticsView; }
export function validateProjectDiagnosticsExport(scope: DiagnosticsScope, value: unknown): ProjectDiagnosticsExport { common(scope, value, true); return value as unknown as ProjectDiagnosticsExport; }
export function diagnosticsMessage(problem: unknown) {
  const status = problem instanceof ApiError ? problem.status : 0;
  return [401, 403, 404].includes(status) ? t('현재 프로젝트의 읽기 권한이나 위치를 확인하지 못해 진단 내용을 지웠습니다.') : status === 422 ? t('프로젝트 진단 응답의 범위와 안전한 형식을 확인하지 못했습니다. 다시 조회해 주세요.') : t('프로젝트 진단을 확인하지 못했습니다. 현재 입력을 유지한 채 다시 조회해 주세요.');
}
async function request(scope: DiagnosticsScope, exported: boolean, signal?: AbortSignal) {
  if (!validDiagnosticsScope(scope)) throw fail();
  try { return await workspaceRequest<unknown>(scope, exported ? '/diagnostics/export' : '/diagnostics', { signal }); }
  catch (problem) { if (signal?.aborted) throw problem; throw new ApiError(diagnosticsMessage(problem), problem instanceof ApiError ? problem.status : 0); }
}
export async function readProjectDiagnostics(scope: DiagnosticsScope, signal?: AbortSignal) { return validateProjectDiagnostics(scope, await request(scope, false, signal)); }
export async function readProjectDiagnosticsExport(scope: DiagnosticsScope, signal?: AbortSignal) { return validateProjectDiagnosticsExport(scope, await request(scope, true, signal)); }

// Reconstruct from the export allowlist; a screen DTO can never become a file.
export function diagnosticsExportJson(scope: DiagnosticsScope, value: unknown): string {
  const item = validateProjectDiagnosticsExport(scope, value);
  const coverage = (entry: DiagnosticSection) => ({ status: entry.status, coverage: { complete: entry.coverage.complete, scope: entry.coverage.scope, codes: [...entry.coverage.codes] } });
  const output: ProjectDiagnosticsExport = {
    format_version: 1, project_id: item.project_id, observed_at: item.observed_at,
    storage: { ...coverage(item.storage), journal: item.storage.journal, generation: item.storage.generation, pending_count: item.storage.pending_count, saved: item.storage.saved, committed: item.storage.committed, recovery_required: item.storage.recovery_required, reconciliation_required: item.storage.reconciliation_required, pending_conflict_count: item.storage.pending_conflict_count, conflict_scope: 'pending_paths' },
    git: { ...coverage(item.git), head_oid: item.git.head_oid, detached: item.git.detached, remote_configured: item.git.remote_configured, remote_sync: 'unverified', tracked_changed_count: item.git.tracked_changed_count, staged_count: item.git.staged_count, unstaged_count: item.git.unstaged_count },
    source: { ...coverage(item.source), validated_files: item.source.validated_files, document_count: item.source.document_count, sheet_count: item.source.sheet_count, asset_count: item.source.asset_count, diagnostic_count: item.source.diagnostic_count, bytes_read: item.source.bytes_read, media_bytes_verified: false },
    cache: { ...coverage(item.cache), state: item.cache.state, generation: item.cache.generation, indexed_count: item.cache.indexed_count, source_generation: item.cache.source_generation },
    runtime: { ...coverage(item.runtime), app_version: item.runtime.app_version, format_version: 1, python_version: item.runtime.python_version, sqlite_version: item.runtime.sqlite_version, sqlite_fts5: item.runtime.sqlite_fts5, git_version: item.runtime.git_version, lfs_version: item.runtime.lfs_version, registered_providers: [...item.runtime.registered_providers], ai_execution: 'unverified', ai_authentication: 'unverified', ai_cli_versions: 'unverified' },
    limits: { ...diagnosticsLimits },
  };
  return `${JSON.stringify(output, null, 2)}\n`;
}
