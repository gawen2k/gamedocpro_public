import { ApiError } from './apiError';
import { t } from './i18n';
import { projectRequest } from './project';
import { mutationTicket, type MutationTicket } from './workspace';
import { hashProjectBundle, projectBundleChunkBytes, projectBundleMaxBytes } from './projectBackupHash';
import { sheetImportHash } from './sheetImport';
import type { ProjectBackupView, ProjectRestoreView, ProjectBackupStartInput, ProjectRestoreStartInput, ProjectRestoreReviewInput, ProjectRestoreApplyInput, ProjectRestoreActivateInput, ProjectRestoreActivation, ProjectRestoreResumeView } from '../../../packages/contracts/http-types';
export type { ProjectBackupView, ProjectRestoreView, ProjectRestoreResumeView };
export { projectBundleMaxBytes, projectBundleChunkBytes };
export type ProjectBackupScope = { projectId: string };
export type ProjectBackupOpen = ProjectBackupScope & { projectName?: string };
export const projectBackupOpenEvent = 'gdp:open-project-backup';
export const projectRestoreOpenEvent = 'gdp:open-project-restore';
const projectPattern = /^proj_[A-Za-z0-9][A-Za-z0-9_-]*$/; const backupPattern = /^pbackup_[a-f0-9]{32}$/; const restorePattern = /^prestore_[a-f0-9]{32}$/;
const reqPattern = /^req_[A-Za-z0-9][A-Za-z0-9_-]*$/; const shaPattern = /^[a-f0-9]{64}$/;
const record = (value: unknown): value is Record<string, unknown> => !!value && typeof value === 'object' && !Array.isArray(value);
const exact = (value: unknown, keys: string[]) => record(value) && Object.keys(value).length === keys.length && keys.every(key => Object.hasOwn(value, key));
const count = (value: unknown, max = Number.MAX_SAFE_INTEGER): value is number => typeof value === 'number' && Number.isSafeInteger(value) && value >= 0 && value <= max;
const text = (value: unknown, max: number): value is string => typeof value === 'string' && value.length <= max;
const utc = (value: unknown) => text(value, 32) && value.endsWith('Z') && Number.isFinite(Date.parse(value));
const sha = (value: unknown): value is string => typeof value === 'string' && shaPattern.test(value);
const id = (value: unknown, pattern: RegExp): value is string => typeof value === 'string' && pattern.test(value);
const invalid = () => new ApiError(t('전체 백업·복원 응답의 범위와 무결성을 확인하지 못했습니다. 원래 요청을 유지하고 저장된 결과를 먼저 확인해 주세요.'), 200);
const phases = ['queued', 'upload', 'collect', 'git', 'state', 'archive', 'verify', 'extract', 'review', 'publish', 'complete', 'stopped'];
const errorCodes = ['invalid_archive', 'source_changed', 'missing_history', 'limit', 'storage_unavailable', 'cancelled', 'interrupted', 'destination_conflict', 'registration_conflict', 'authorization_changed', 'invalid_job'];
export const backupErrorLabels: Record<string, string> = { invalid_archive: t('보존 묶음 형식·무결성 확인 필요'), source_changed: t('수집 중 원본이 바뀜'), missing_history: t('Git 또는 과거 LFS 이력 누락'), limit: t('기술 한도 초과'), storage_unavailable: t('저장 공간·환경 확인 필요'), cancelled: t('명시적으로 중단됨'), interrupted: t('중단됨 · 원래 요청 확인 필요'), destination_conflict: t('목적지 충돌 · 기존 자료 유지'), registration_conflict: t('같은 프로젝트 ID가 이미 등록됨'), authorization_changed: t('현재 권한 확인 필요'), invalid_job: t('보존된 작업 무결성 확인 필요') };
export function validProjectBackupScope(value: unknown): value is ProjectBackupScope { return record(value) && id(value.projectId, projectPattern); }
export function openProjectBackup(scope: ProjectBackupOpen) { if (!validProjectBackupScope(scope)) throw invalid(); window.dispatchEvent(new CustomEvent(projectBackupOpenEvent, { detail: scope })); }
export function openProjectRestore() { window.dispatchEvent(new Event(projectRestoreOpenEvent)); }
export function openProjectRestoreResult(value: ProjectRestoreResumeView) { const checked = validateProjectRestoreResume(value); window.dispatchEvent(new CustomEvent(projectRestoreOpenEvent, { detail: checked })); }
export class ProjectRestoreFileMismatch extends ApiError { constructor() { super(t('원래 복원 요청과 SHA-256이 같은 백업 파일을 다시 선택해 주세요. 원래 요청·키·파일 해시는 유지했습니다.'), 0); this.name = 'ProjectRestoreFileMismatch'; } }
export function projectBackupMessage(problem: unknown) {
  if (problem instanceof ProjectRestoreFileMismatch) return problem.message;
  const status = problem instanceof ApiError ? problem.status : 0;
  if ([401, 403, 404].includes(status)) return t('현재 권한이나 작업 위치를 확인하지 못해 백업·복원 정보를 숨겼습니다. 선택 파일과 원래 요청은 유지했습니다.');
  if (status === 413) return t('파일 크기·개수·디스크 보관 한도를 넘었습니다. 선택 파일과 원래 요청은 유지했습니다.');
  if ([409, 412].includes(status)) return t('원본·목적지 또는 등록 상태가 바뀌었습니다. 기존 자료와 선택 파일은 유지했습니다. 저장된 결과를 먼저 확인해 주세요.');
  if (status === 422) return t('백업 파일·빈 목적지·고정 요청 정보를 확인해 주세요. 기존 폴더와 프로젝트를 덮어쓰지 않습니다.');
  if (status === 503) return t('현재 저장 환경에서 작업을 완료하지 못했습니다. 파일과 원래 요청을 유지하고 저장된 결과를 먼저 확인해 주세요.');
  return t('전체 백업·복원 요청 결과를 아직 확인하지 못했습니다. 원래 요청을 유지하고 저장된 결과를 먼저 확인해 주세요.');
}
export function backupUrl(scope: ProjectBackupScope, suffix = '', requestId?: string) { if (!validProjectBackupScope(scope)) throw invalid(); return `/api/v1/projects/${encodeURIComponent(scope.projectId)}/backups${suffix}${requestId ? `?${new URLSearchParams({ request_id: requestId })}` : ''}`; }
function restoreUrl(suffix = '', requestId?: string) { return `/api/v1/project-restores${suffix}${requestId ? `?${new URLSearchParams({ request_id: requestId })}` : ''}`; }
async function localHeaders(signal: AbortSignal) { const value = await projectRequest<{ token: string }>('/local-session', { signal }); signal.throwIfAborted(); return { 'X-GDP-Session': value.token }; }
async function readJson(response: Response, signal: AbortSignal) {
  if (signal.aborted || !response.ok) { await response.body?.cancel().catch(() => {}); signal.throwIfAborted(); throw new ApiError('', response.status); }
  if (!/^application\/json(?:;\s*charset=utf-8)?$/i.test(response.headers.get('Content-Type') ?? '')) { await response.body?.cancel().catch(() => {}); throw invalid(); }
  const reader = response.body?.getReader(); if (!reader) throw invalid(); const chunks: Uint8Array[] = []; let size = 0;
  try { while (true) { signal.throwIfAborted(); const { done, value } = await reader.read(); signal.throwIfAborted(); if (done) break; size += value.byteLength; if (size > 1048576) throw invalid(); chunks.push(value); } } catch (problem) { await reader.cancel().catch(() => {}); throw problem; } finally { reader.releaseLock(); }
  const bytes = new Uint8Array(size); let offset = 0; for (const chunk of chunks) { bytes.set(chunk, offset); offset += chunk.byteLength; }
  try { return JSON.parse(new TextDecoder('utf-8', { fatal: true }).decode(bytes)) as unknown; } catch { throw invalid(); }
}
async function request(url: string, signal: AbortSignal, options: { body?: object; key?: string; file?: Blob; requestId?: string; chunkSha?: string } = {}) {
  const auth = await localHeaders(signal); const response = await fetch(url, { method: options.file ? 'PUT' : options.body ? 'POST' : 'GET', credentials: 'same-origin', cache: 'no-store', signal, headers: { ...auth, Accept: 'application/json', ...(options.body ? { 'Content-Type': 'application/json' } : options.file ? { 'Content-Type': 'application/octet-stream' } : {}), ...(options.key ? { 'Idempotency-Key': options.key } : {}), ...(options.requestId ? { 'X-GDP-Request-ID': options.requestId } : {}), ...(options.chunkSha ? { 'X-GDP-Chunk-SHA256': options.chunkSha } : {}) }, ...(options.body ? { body: JSON.stringify(options.body) } : options.file ? { body: options.file } : {}) }); return readJson(response, signal);
}
function common(value: unknown) {
  if (!record(value) || value.format_version !== 1 || value.storage_mode !== 'local' || !id(value.request_id, reqPattern) || !utc(value.created_at) || !utc(value.updated_at) || !count(value.revision) || value.revision < 1) throw invalid();
  const p = value.progress; if (!exact(p, ['phase', 'processed_bytes', 'total_bytes']) || !record(p) || !phases.includes(String(p.phase)) || !count(p.processed_bytes) || p.total_bytes !== null && !count(p.total_bytes)) throw invalid();
  if (value.error !== null && (!exact(value.error, ['code', 'message']) || !record(value.error) || !errorCodes.includes(String(value.error.code)) || !text(value.error.message, 300))) throw invalid();
}
export function validateProjectBackup(scope: ProjectBackupScope, value: unknown, expected: { id?: string; requestId?: string } = {}): ProjectBackupView {
  common(value); if (!record(value) || !validProjectBackupScope(scope) || !exact(value, ['format_version', 'id', 'project_id', 'storage_mode', 'request_id', 'status', 'progress', 'artifact', 'error', 'created_at', 'updated_at', 'revision']) || !id(value.id, backupPattern) || value.project_id !== scope.projectId || !['queued', 'collecting', 'ready', 'failed', 'cancelled', 'interrupted'].includes(String(value.status)) || expected.id && value.id !== expected.id || expected.requestId && value.request_id !== expected.requestId) throw invalid();
  const a = value.artifact; if (a !== null && (!exact(a, ['sha256', 'size_bytes', 'manifest_digest', 'file_count']) || !record(a) || !sha(a.sha256) || !count(a.size_bytes, projectBundleMaxBytes) || !sha(a.manifest_digest) || !count(a.file_count, 200000)) || (value.status === 'ready') !== (a !== null)) throw invalid();
  return value as unknown as ProjectBackupView;
}
function projectView(value: unknown) {
  return exact(value, ['id', 'name', 'description', 'local_path', 'created_at', 'last_opened_at', 'availability', 'saved', 'has_git_history', 'synced']) && record(value) && id(value.id, projectPattern) && text(value.name, 80) && value.name.length > 0 && text(value.description, 2000) && text(value.local_path, 4096) && utc(value.created_at) && utc(value.last_opened_at) && value.availability === 'available' && typeof value.saved === 'boolean' && typeof value.has_git_history === 'boolean' && value.synced === false;
}
export function validateProjectRestore(value: unknown, expected: { id?: string; requestId?: string; sha256?: string; size?: number } = {}): ProjectRestoreView {
  common(value); if (!record(value) || !exact(value, ['format_version', 'id', 'request_id', 'storage_mode', 'status', 'expected_sha256', 'size_bytes', 'uploaded_bytes', 'project_id', 'project_name', 'manifest_digest', 'file_count', 'progress', 'review', 'result', 'activation', 'error', 'created_at', 'updated_at', 'revision']) || !id(value.id, restorePattern) || !['uploading', 'verifying', 'verified', 'reviewed', 'restoring', 'restored', 'failed', 'cancelled', 'interrupted'].includes(String(value.status)) || !sha(value.expected_sha256) || !count(value.size_bytes, projectBundleMaxBytes) || value.size_bytes < 1 || !count(value.uploaded_bytes, value.size_bytes) || value.project_id !== null && !id(value.project_id, projectPattern) || value.project_name !== null && !text(value.project_name, 80) || expected.id && value.id !== expected.id || expected.requestId && value.request_id !== expected.requestId || expected.sha256 && value.expected_sha256 !== expected.sha256 || expected.size !== undefined && value.size_bytes !== expected.size) throw invalid();
  if (value.manifest_digest !== null && !sha(value.manifest_digest) || value.file_count !== null && !count(value.file_count, 200000)) throw invalid();
  const r = value.review; if (r !== null && (!exact(r, ['digest', 'parent_path', 'folder_name', 'destination_path', 'project_id', 'project_name', 'source_sha256', 'file_count']) || !record(r) || !sha(r.digest) || !text(r.parent_path, 4096) || !r.parent_path || !text(r.folder_name, 80) || !r.folder_name || !text(r.destination_path, 4096) || !r.destination_path || r.project_id !== value.project_id || !text(r.project_name, 80) || !r.project_name || r.source_sha256 !== value.expected_sha256 || !count(r.file_count, 200000)) || value.status === 'reviewed' && r === null) throw invalid();
  const result = value.result; if (result !== null && (!exact(result, ['project', 'readonly', 'paused', 'source_sha256', 'restored_at']) || !record(result) || !projectView(result.project) || !record(result.project) || result.project.id !== value.project_id || result.readonly !== true || result.paused !== true || result.source_sha256 !== value.expected_sha256 || !utc(result.restored_at)) || (value.status === 'restored') !== (result !== null)) throw invalid();
  if (value.activation !== null && (!exact(value.activation, ['project', 'restore_id', 'activated']) || !record(value.activation) || !projectView(value.activation.project) || !record(value.activation.project) || value.activation.project.id !== value.project_id || value.activation.restore_id !== value.id || value.activation.activated !== true || value.status !== 'restored')) throw invalid();
  return value as unknown as ProjectRestoreView;
}
export function validateProjectRestoreResume(value: unknown, projectId?: string): ProjectRestoreResumeView {
  if (!exact(value, ['view', 'continuation']) || !record(value)) throw invalid();
  const view = validateProjectRestore(value.view); if (!view.project_id || projectId && view.project_id !== projectId) throw invalid();
  const c = value.continuation;
  if (c !== null) {
    if (!exact(c, ['action', 'key', 'body']) || !record(c) || !['apply', 'activate'].includes(String(c.action)) || !id(c.key, /^[A-Za-z0-9_-]{16,100}$/) || !record(c.body) || !id(c.body.request_id, reqPattern)) throw invalid();
    if (c.action === 'apply' ? !exact(c.body, ['request_id', 'expected_review_digest']) || !sha(c.body.expected_review_digest) || c.body.expected_review_digest !== view.review?.digest || view.status === 'restored' : !exact(c.body, ['request_id', 'expected_restore_id']) || c.body.expected_restore_id !== view.id || !view.result) throw invalid();
  }
  return { ...value, view } as unknown as ProjectRestoreResumeView;
}
export async function readProjectRestoreResume(projectId: string, signal: AbortSignal) { if (!projectPattern.test(projectId)) throw invalid(); return validateProjectRestoreResume(await request(`/api/v1/projects/${encodeURIComponent(projectId)}/restore`, signal), projectId); }
export function projectRestoreContinuation(value: ProjectRestoreResumeView): RestoreTicket | null {
  const valid = validateProjectRestoreResume(value); const c = valid.continuation; if (!c) return null;
  return c.action === 'apply' ? { action: 'apply', id: valid.view.id, ticket: { key: c.key, body: c.body as ProjectRestoreApplyInput } } : { action: 'activate', id: valid.view.id, projectId: valid.view.project_id!, ticket: { key: c.key, body: c.body as ProjectRestoreActivateInput } };
}
export type BackupTicket = { action: 'start'; ticket: MutationTicket<ProjectBackupStartInput> } | { action: 'cancel'; id: string; ticket: MutationTicket<ProjectBackupStartInput> };
export type RestoreChunkTicket = { action: 'chunk'; id: string; key: string; requestId: string; offset: number; size: number; sha256: string };
export type RestoreTicket = { action: 'start'; ticket: MutationTicket<ProjectRestoreStartInput> } | RestoreChunkTicket | { action: 'verify' | 'cancel'; id: string; ticket: MutationTicket<ProjectBackupStartInput> } | { action: 'review'; id: string; ticket: MutationTicket<ProjectRestoreReviewInput> } | { action: 'apply'; id: string; ticket: MutationTicket<ProjectRestoreApplyInput> } | { action: 'activate'; id: string; projectId: string; ticket: MutationTicket<ProjectRestoreActivateInput> };
export type RestoreIdentity = { id: string; sha256: string; size: number };
export const newBackupTicket = (): BackupTicket => ({ action: 'start', ticket: mutationTicket({}) });
export const cancelBackupTicket = (view: ProjectBackupView): BackupTicket => ({ action: 'cancel', id: view.id, ticket: mutationTicket({}) });
export async function runBackupTicket(scope: ProjectBackupScope, ticket: BackupTicket, signal: AbortSignal) { if (ticket.action === 'cancel' && !backupPattern.test(ticket.id)) throw invalid(); return validateProjectBackup(scope, await request(backupUrl(scope, ticket.action === 'start' ? '' : `/${ticket.id}/cancel`), signal, { body: ticket.ticket.body, key: ticket.ticket.key }), ticket.action === 'start' ? { requestId: ticket.ticket.body.request_id } : { id: ticket.id }); }
export async function readProjectBackup(scope: ProjectBackupScope, identity: { id: string } | { requestId: string }, signal: AbortSignal) { if ('id' in identity && !backupPattern.test(identity.id) || 'requestId' in identity && !reqPattern.test(identity.requestId)) throw invalid(); return validateProjectBackup(scope, await request(backupUrl(scope, 'id' in identity ? `/${identity.id}` : '', 'requestId' in identity ? identity.requestId : undefined), signal), identity); }
export function backupTicketResolved(ticket: BackupTicket, view: ProjectBackupView) { return ticket.action === 'start' ? view.request_id === ticket.ticket.body.request_id && ['ready', 'failed', 'cancelled'].includes(view.status) : view.id === ticket.id && ['ready', 'failed', 'cancelled'].includes(view.status); }
const verifiedFiles = new WeakMap<File, { sha256: string; size: number }>();
export async function newRestoreTicket(file: File, signal: AbortSignal, progress?: (bytes: number) => void): Promise<Extract<RestoreTicket, { action: 'start' }>> { const sha256 = await hashProjectBundle(file, signal, progress); verifiedFiles.set(file, { sha256, size: file.size }); return { action: 'start', ticket: mutationTicket({ size_bytes: file.size, sha256 }) }; }
export async function checkRestoreFile(file: File, identity: Pick<RestoreIdentity, 'sha256' | 'size'>, signal: AbortSignal, progress?: (bytes: number) => void) { if (file.size !== identity.size) throw new ProjectRestoreFileMismatch(); const cached = verifiedFiles.get(file); const hash = cached?.size === identity.size && cached.sha256 === identity.sha256 ? cached.sha256 : await hashProjectBundle(file, signal, progress); signal.throwIfAborted(); if (hash !== identity.sha256) throw new ProjectRestoreFileMismatch(); verifiedFiles.set(file, { sha256: hash, size: file.size }); }
export async function newRestoreChunk(file: File, view: ProjectRestoreView, signal: AbortSignal, progress?: (bytes: number) => void): Promise<RestoreChunkTicket> { await checkRestoreFile(file, { sha256: view.expected_sha256, size: view.size_bytes }, signal, progress); const offset = view.uploaded_bytes; if (offset >= view.size_bytes) throw invalid(); const size = Math.min(projectBundleChunkBytes, view.size_bytes - offset); const raw = new Uint8Array(await file.slice(offset, offset + size).arrayBuffer()); signal.throwIfAborted(); if (raw.length !== size) throw new ProjectRestoreFileMismatch(); const sha256 = await sheetImportHash(raw); signal.throwIfAborted(); return { action: 'chunk', id: view.id, offset, size, sha256, key: crypto.randomUUID(), requestId: `req_${crypto.randomUUID()}` }; }
export function restoreAction(view: ProjectRestoreView, action: 'verify' | 'cancel'): RestoreTicket { return { action, id: view.id, ticket: mutationTicket({}) }; }
export function restoreReview(view: ProjectRestoreView, parent: string, folder: string): RestoreTicket { return { action: 'review', id: view.id, ticket: mutationTicket({ parent_path: parent, folder_name: folder }) }; }
export function restoreApply(view: ProjectRestoreView): RestoreTicket { if (!view.review) throw invalid(); return { action: 'apply', id: view.id, ticket: mutationTicket({ expected_review_digest: view.review.digest }) }; }
export function restoreActivate(view: ProjectRestoreView): RestoreTicket { if (!view.result || !view.project_id) throw invalid(); return { action: 'activate', id: view.id, projectId: view.project_id, ticket: mutationTicket({ expected_restore_id: view.id }) }; }
export async function readProjectRestore(identity: { id: string } | { requestId: string }, signal: AbortSignal) { if ('id' in identity && !restorePattern.test(identity.id) || 'requestId' in identity && !reqPattern.test(identity.requestId)) throw invalid(); return validateProjectRestore(await request(restoreUrl('id' in identity ? `/${identity.id}` : '', 'requestId' in identity ? identity.requestId : undefined), signal), identity); }
export async function runRestoreTicket(ticket: RestoreTicket, identity: RestoreIdentity | null, file: File | null, signal: AbortSignal, progress?: (bytes: number) => void) {
  if (ticket.action !== 'start' && (!identity || ticket.id !== identity.id || !restorePattern.test(ticket.id))) throw invalid();
  if (ticket.action === 'start') { if (!file) throw new ProjectRestoreFileMismatch(); await checkRestoreFile(file, { sha256: ticket.ticket.body.sha256, size: ticket.ticket.body.size_bytes }, signal, progress); return validateProjectRestore(await request(restoreUrl(), signal, { body: ticket.ticket.body, key: ticket.ticket.key }), { requestId: ticket.ticket.body.request_id, sha256: ticket.ticket.body.sha256, size: ticket.ticket.body.size_bytes }); }
  let value: unknown;
  if (ticket.action === 'activate') {
    if (!projectPattern.test(ticket.projectId) || ticket.ticket.body.expected_restore_id !== ticket.id) throw invalid();
    const activation = await request(`/api/v1/projects/${encodeURIComponent(ticket.projectId)}/restore/activate`, signal, { body: ticket.ticket.body, key: ticket.ticket.key });
    if (!exact(activation, ['project', 'restore_id', 'activated']) || !record(activation) || !projectView(activation.project) || !record(activation.project) || activation.project.id !== ticket.projectId || activation.restore_id !== ticket.id || activation.activated !== true) throw invalid();
    const result = await readProjectRestore({ id: ticket.id }, signal); if (result.expected_sha256 !== identity!.sha256 || result.size_bytes !== identity!.size || !result.activation) throw invalid(); return result;
  }
  if (ticket.action === 'chunk') {
    if (!file) throw new ProjectRestoreFileMismatch(); await checkRestoreFile(file, identity!, signal, progress); const raw = new Uint8Array(await file.slice(ticket.offset, ticket.offset + ticket.size).arrayBuffer()); signal.throwIfAborted(); if (raw.length !== ticket.size || await sheetImportHash(raw) !== ticket.sha256) throw new ProjectRestoreFileMismatch(); signal.throwIfAborted();
    value = await request(`${restoreUrl(`/${ticket.id}/chunks`)}?offset=${ticket.offset}`, signal, { file: file.slice(ticket.offset, ticket.offset + ticket.size), key: ticket.key, requestId: ticket.requestId, chunkSha: ticket.sha256 });
  } else value = await request(restoreUrl(`/${ticket.id}/${ticket.action}`), signal, { body: ticket.ticket.body, key: ticket.ticket.key });
  const result = validateProjectRestore(value, { id: identity!.id, sha256: identity!.sha256, size: identity!.size });
  if (ticket.action === 'review' && result.review && (result.review.parent_path !== ticket.ticket.body.parent_path || result.review.folder_name !== ticket.ticket.body.folder_name) || ticket.action === 'apply' && result.review?.digest !== ticket.ticket.body.expected_review_digest) throw invalid(); return result;
}
export function restoreTicketResolved(ticket: RestoreTicket, view: ProjectRestoreView) {
  if (ticket.action === 'start') return view.request_id === ticket.ticket.body.request_id && view.expected_sha256 === ticket.ticket.body.sha256 && view.size_bytes === ticket.ticket.body.size_bytes;
  if (view.id !== ticket.id) return false;
  if (['failed', 'cancelled'].includes(view.status)) return true;
  if (ticket.action === 'chunk') return view.uploaded_bytes >= ticket.offset + ticket.size;
  if (ticket.action === 'verify') return ['verified', 'reviewed', 'restoring', 'restored'].includes(view.status);
  if (ticket.action === 'review') return !!view.review && view.review.parent_path === ticket.ticket.body.parent_path && view.review.folder_name === ticket.ticket.body.folder_name;
  if (ticket.action === 'activate') return view.activation?.restore_id === ticket.id && view.activation.project.id === ticket.projectId;
  if (ticket.action === 'apply') return view.status === 'restored' && view.review?.digest === ticket.ticket.body.expected_review_digest;
  return view.status === 'cancelled';
}
export async function projectBackupDownload(scope: ProjectBackupScope, known: ProjectBackupView, signal: AbortSignal) { const value = await readProjectBackup(scope, { id: known.id }, signal); if (value.status !== 'ready' || !value.artifact || value.artifact.sha256 !== known.artifact?.sha256 || value.artifact.size_bytes !== known.artifact?.size_bytes || value.artifact.manifest_digest !== known.artifact?.manifest_digest) throw invalid(); signal.throwIfAborted(); return { href: backupUrl(scope, `/${value.id}/content`), filename: 'parkd-project-backup.zip', value }; }
export function saveBackupHint(key: string, value: unknown) { try { const raw = JSON.stringify(value); if (raw.length > 16384 || !/^gdp\.project-(?:backup|restore)\.v1(?:\.[A-Za-z0-9_-]+)?$/.test(key)) return false; sessionStorage.setItem(key, raw); return true; } catch { return false; } }
function ticketValid(value: unknown, restore: boolean): boolean {
  if (!record(value) || !text(value.action, 16)) return false;
  if (restore && value.action === 'chunk') return exact(value, ['action', 'id', 'key', 'requestId', 'offset', 'size', 'sha256']) && id(value.id, restorePattern) && id(value.key, /^[A-Za-z0-9_-]{16,100}$/) && id(value.requestId, reqPattern) && count(value.offset, projectBundleMaxBytes) && count(value.size, projectBundleChunkBytes) && value.size > 0 && value.offset + value.size <= projectBundleMaxBytes && sha(value.sha256);
  if (!['start', 'cancel', ...(restore ? ['verify', 'review', 'apply', 'activate'] : [])].includes(value.action) || !exact(value, value.action === 'start' ? ['action', 'ticket'] : value.action === 'activate' ? ['action', 'id', 'projectId', 'ticket'] : ['action', 'id', 'ticket']) || value.action !== 'start' && !id(value.id, restore ? restorePattern : backupPattern) || !exact(value.ticket, ['key', 'body']) || !record(value.ticket) || !id(value.ticket.key, /^[A-Za-z0-9_-]{16,100}$/) || !record(value.ticket.body) || !id(value.ticket.body.request_id, reqPattern)) return false;
  const b = value.ticket.body; const keys = ['request_id', ...(restore && value.action === 'start' ? ['size_bytes', 'sha256'] : value.action === 'review' ? ['parent_path', 'folder_name'] : value.action === 'apply' ? ['expected_review_digest'] : value.action === 'activate' ? ['expected_restore_id'] : [])];
  return exact(b, keys) && (value.action !== 'start' || !restore || count(b.size_bytes, projectBundleMaxBytes) && b.size_bytes > 0 && sha(b.sha256)) && (value.action !== 'review' || text(b.parent_path, 4096) && b.parent_path.length > 0 && text(b.folder_name, 80) && b.folder_name.length > 0) && (value.action !== 'apply' || sha(b.expected_review_digest)) && (value.action !== 'activate' || id(value.projectId, projectPattern) && b.expected_restore_id === value.id);
}
export type BackupHint = { lastId: string | null; pending: BackupTicket | null };
export const backupHintKey = (scope: ProjectBackupScope) => `gdp.project-backup.v1.${scope.projectId}`;
export function readBackupHint(scope: ProjectBackupScope): BackupHint | null { try { const raw = sessionStorage.getItem(backupHintKey(scope)); if (!raw) return null; if (raw.length > 16384) throw invalid(); const value: unknown = JSON.parse(raw); if (!exact(value, ['lastId', 'pending']) || !record(value) || value.lastId !== null && !id(value.lastId, backupPattern) || value.pending !== null && !ticketValid(value.pending, false)) throw invalid(); return value as BackupHint; } catch { throw invalid(); } }
export type RestoreHint = { identity: RestoreIdentity | null; pending: RestoreTicket | null };
export const restoreHintKey = 'gdp.project-restore.v1';
export function readRestoreHint(): RestoreHint | null { try { const raw = sessionStorage.getItem(restoreHintKey); if (!raw) return null; if (raw.length > 16384) throw invalid(); const value: unknown = JSON.parse(raw); if (!exact(value, ['identity', 'pending']) || !record(value) || value.identity !== null && (!exact(value.identity, ['id', 'sha256', 'size']) || !record(value.identity) || !id(value.identity.id, restorePattern) || !sha(value.identity.sha256) || !count(value.identity.size, projectBundleMaxBytes) || value.identity.size < 1) || value.pending !== null && !ticketValid(value.pending, true) || record(value.pending) && value.pending.action !== 'start' && (!record(value.identity) || value.pending.id !== value.identity.id)) throw invalid(); return value as RestoreHint; } catch { throw invalid(); } }
