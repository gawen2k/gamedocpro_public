import { afterEach, describe, expect, it, vi } from 'vitest';
import { ApiError } from './apiError';
import { diagnosticsExportJson, diagnosticsMessage, diagnosticsOpenEvent, openProjectDiagnostics, readProjectDiagnostics, readProjectDiagnosticsExport, validateProjectDiagnostics, validateProjectDiagnosticsExport, validDiagnosticsScope } from './projectDiagnostics';
import { diagnosticsExport, diagnosticsView, response, scope } from './projectDiagnostics.testFixtures';
import { stubProjectFetch } from './testFetch';

afterEach(() => vi.unstubAllGlobals());
describe('closed current-project diagnostics and private export', () => {
  it('accepts separate partial observations while keeping saved, committed and remote states distinct', () => {
    const value = validateProjectDiagnostics(scope, diagnosticsView()); expect(value.storage.saved).toBe(true); expect(value.storage.committed).toBe(false); expect(value.git.remote_sync).toBe('unverified'); expect(value.source.coverage.complete).toBe(false); expect(value.runtime.ai_authentication).toBe('unverified');
    const unknown = diagnosticsView(); unknown.storage = { ...unknown.storage, status: 'limited', coverage: { complete: false, scope: 'journal_and_pending_paths', codes: ['uninitialized'] }, journal: 'uninitialized', generation: null, pending_count: null, saved: null, committed: null, recovery_required: null, reconciliation_required: null, pending_conflict_count: null }; expect(validateProjectDiagnostics(scope, unknown).storage.saved).toBeNull();
  });
  it('opens only a fixed project scope without querying or dispatching navigation', () => {
    const open = vi.fn(); const navigate = vi.fn(); const fetcher = vi.fn(); stubProjectFetch(fetcher); window.addEventListener(diagnosticsOpenEvent, open); window.addEventListener('gdp:before-navigate', navigate);
    try { expect(validDiagnosticsScope({ ...scope, projectId: '../outside' })).toBe(false); openProjectDiagnostics({ ...scope, projectId: '../outside' }); expect(open).not.toHaveBeenCalled(); openProjectDiagnostics(scope, '프로젝트 이름'); expect(open).toHaveBeenCalledOnce(); expect(fetcher).not.toHaveBeenCalled(); expect(navigate).not.toHaveBeenCalled(); } finally { window.removeEventListener(diagnosticsOpenEvent, open); window.removeEventListener('gdp:before-navigate', navigate); }
  });
  it.each([
    (value: ReturnType<typeof diagnosticsView>) => ({ ...value, project_id: 'proj_other' }),
    (value: ReturnType<typeof diagnosticsView>) => ({ ...value, unexpected: true }),
    (value: ReturnType<typeof diagnosticsView>) => ({ ...value, observed_at: '2026-10-15T12:30:00+09:00' }),
    (value: ReturnType<typeof diagnosticsView>) => ({ ...value, storage: { ...value.storage, pending_count: -1 } }),
    (value: ReturnType<typeof diagnosticsView>) => ({ ...value, storage: { ...value.storage, committed: true } }),
    (value: ReturnType<typeof diagnosticsView>) => ({ ...value, storage: { ...value.storage, generation: Number.MAX_SAFE_INTEGER + 1 } }),
    (value: ReturnType<typeof diagnosticsView>) => ({ ...value, storage: { ...value.storage, journal: 'uninitialized' } }),
    (value: ReturnType<typeof diagnosticsView>) => ({ ...value, git: { ...value.git, remote_sync: 'synced' } }),
    (value: ReturnType<typeof diagnosticsView>) => ({ ...value, git: { ...value.git, remote_url: 'https://token@private.invalid' } }),
    (value: ReturnType<typeof diagnosticsView>) => ({ ...value, source: { ...value.source, status: 'ready' } }),
    (value: ReturnType<typeof diagnosticsView>) => ({ ...value, storage: { ...value.storage, coverage: { ...value.storage.coverage, codes: ['pending_recovery'] } } }),
    (value: ReturnType<typeof diagnosticsView>) => ({ ...value, source: { ...value.source, coverage: { ...value.source.coverage, codes: [] } } }),
    (value: ReturnType<typeof diagnosticsView>) => ({ ...value, source: { ...value.source, issues: [{ path: '../private', code: 'source_invalid' }] } }),
    (value: ReturnType<typeof diagnosticsView>) => ({ ...value, source: { ...value.source, issues: [{ path: '/private', code: 'source_invalid' }] } }),
    (value: ReturnType<typeof diagnosticsView>) => ({ ...value, source: { ...value.source, media_bytes_verified: true } }),
    (value: ReturnType<typeof diagnosticsView>) => ({ ...value, cache: { ...value.cache, coverage: { ...value.cache.coverage, codes: ['private error'] } } }),
    (value: ReturnType<typeof diagnosticsView>) => ({ ...value, runtime: { ...value.runtime, ai_authentication: 'verified' } }),
    (value: ReturnType<typeof diagnosticsView>) => ({ ...value, runtime: { ...value.runtime, app_version: '/secret/token' } }),
    (value: ReturnType<typeof diagnosticsView>) => ({ ...value, runtime: { ...value.runtime, registered_providers: ['https://token@private.invalid'] } }),
    (value: ReturnType<typeof diagnosticsView>) => ({ ...value, limits: { ...value.limits, request_timeout_seconds: 60 } }),
  ])('rejects mismatched, overclaimed, unknown or unsafe observations %#', change => { expect(() => validateProjectDiagnostics(scope, change(diagnosticsView()))).toThrow(ApiError); });
  it('accepts only an absolute project path', () => { expect(validateProjectDiagnostics(scope, diagnosticsView({ project_path: '/approved/project/repo' })).project_path).toBe('/approved/project/repo'); expect(() => validateProjectDiagnostics(scope, diagnosticsView({ project_path: 'relative/repo' }))).toThrow(); });
  it('accepts bounded custom build version tokens from the backend contract', () => { const value = diagnosticsView(); value.runtime.app_version = '0.1.0.dev1'; value.runtime.git_version = 'git version 2.45.0.custom_1'; value.runtime.lfs_version = 'git-lfs/3.6.0-custom_1 (GitHub; linux arm64; go1.23.2)'; expect(validateProjectDiagnostics(scope, value).runtime).toEqual(value.runtime); });
  it('uses only read-only scoped GET requests and accepts the independent export DTO', async () => {
    const fetcher = vi.fn(async (url: string) => response(/\/diagnostics\/export(?:\?|$)/.test(url) ? diagnosticsExport() : diagnosticsView())); stubProjectFetch(fetcher); const controller = new AbortController();
    await readProjectDiagnostics(scope, controller.signal); await readProjectDiagnosticsExport(scope, controller.signal);
    expect(fetcher.mock.calls.map(([url]) => url)).toEqual(['/api/v1/projects/proj_diagnostics/diagnostics', '/api/v1/projects/proj_diagnostics/diagnostics/export']);
    for (const [, options] of (fetcher.mock.calls as unknown as [string, RequestInit][])) { expect(options.method).toBe('GET'); expect(options.body).toBeUndefined(); expect(options.signal).toBe(controller.signal); expect(options.cache).toBe('no-store'); }
  });
  it('reconstructs the export allowlist while preserving project ID and HEAD evidence', () => {
    const exported = diagnosticsExport(); expect(validateProjectDiagnosticsExport(scope, exported)).toEqual(exported); const json = diagnosticsExportJson(scope, exported);
    expect(JSON.parse(json)).toEqual(exported); expect(json).toContain(scope.projectId); expect(json).toContain('a'.repeat(40)); for (const forbidden of ['project_path', 'private-broken', 'feature-private-branch', 'issues', 'branch', 'remote_url', '/approved']) expect(json).not.toContain(forbidden);
    expect(() => diagnosticsExportJson(scope, diagnosticsView())).toThrow(); expect(() => diagnosticsExportJson(scope, { ...exported, project_path: '/secret' })).toThrow(); expect(() => diagnosticsExportJson(scope, { ...exported, git: { ...exported.git, branch: 'secret' } })).toThrow(); expect(() => diagnosticsExportJson(scope, { ...exported, source: { ...exported.source, issues: [] } })).toThrow(); expect(() => diagnosticsExportJson(scope, { ...exported, runtime: { ...exported.runtime, token: 'secret' } })).toThrow();
  });
  it.each([401, 403, 404, 500])('hides raw HTTP %s errors and preserves the status for access revocation', async status => {
    stubProjectFetch(vi.fn(async () => response({ detail: { message: '/secret/private token=confidential' } }, status))); const error = await readProjectDiagnostics(scope).catch(value => value); expect(error).toBeInstanceOf(ApiError); expect(error.status).toBe(status); expect(error.message).not.toContain('/secret'); expect(diagnosticsMessage(new Error('token=confidential'))).not.toContain('confidential');
  });
});
