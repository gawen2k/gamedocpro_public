import type { DiagnosticsScope, ProjectDiagnosticsExport, ProjectDiagnosticsView } from './projectDiagnostics';
export const scope: DiagnosticsScope = { projectId: 'proj_diagnostics' };
export function diagnosticsView(overrides: Partial<ProjectDiagnosticsView> = {}): ProjectDiagnosticsView {
  return {
    format_version: 1, project_id: scope.projectId, observed_at: '2026-10-15T03:30:00Z', project_path: null,
    storage: { status: 'ready', coverage: { complete: true, scope: 'journal_and_pending_paths', codes: [] }, journal: 'initialized', generation: 4, pending_count: 2, saved: true, committed: false, recovery_required: false, reconciliation_required: false, pending_conflict_count: 0, conflict_scope: 'pending_paths' },
    git: { status: 'ready', coverage: { complete: true, scope: 'local_tracked_git', codes: [] }, head_oid: 'a'.repeat(40), branch: 'feature-private-branch', detached: false, remote_configured: true, remote_sync: 'unverified', tracked_changed_count: 2, staged_count: 1, unstaged_count: 2 },
    source: { status: 'limited', coverage: { complete: false, scope: 'original_metadata', codes: ['source_invalid'] }, validated_files: 10, document_count: 4, sheet_count: 1, asset_count: 3, diagnostic_count: 1, bytes_read: 10240, media_bytes_verified: false, issues: [{ path: 'docs/private-broken.md', code: 'source_invalid' }], issues_truncated: false },
    cache: { status: 'limited', coverage: { complete: false, scope: 'cache_metadata', codes: ['cache_missing'] }, state: 'missing', generation: null, indexed_count: null, source_generation: 4 },
    runtime: { status: 'limited', coverage: { complete: false, scope: 'registered_runtime', codes: ['runtime_unverified'] }, app_version: '0.1.0', format_version: 1, python_version: '3.12.3', sqlite_version: '3.45.1', sqlite_fts5: true, git_version: 'git version 2.43.0', lfs_version: 'git-lfs/3.4.1 (GitHub; linux arm64; go 1.21.2)', registered_providers: ['mock', 'codex_exec'], ai_execution: 'unverified', ai_authentication: 'unverified', ai_cli_versions: 'unverified' },
    limits: { max_original_bytes: 134217728, max_paths: 20000, max_response_bytes: 1048576, request_timeout_seconds: 20 },
    ...overrides,
  };
}
export function diagnosticsExport(): ProjectDiagnosticsExport {
  const { project_path: _path, git, source, ...common } = diagnosticsView();
  const { branch: _branch, ...exportGit } = git; const { issues: _issues, issues_truncated: _truncated, ...exportSource } = source;
  return { ...common, git: exportGit, source: exportSource };
}
export function response(value: unknown, status = 200) { return new Response(JSON.stringify(value), { status, headers: { 'Content-Type': 'application/json' } }); }
