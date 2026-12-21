import { ApiError } from './apiError';
import { projectRequest } from './project';
import { checkProposalWrite } from './proposalGuard';
import { checkSheetImportWrite, query, sheetImportHash, validSheetImportScope, type SheetImportScope } from './sheetImport';
import { mutationTicket, type MutationTicket } from './workspace';
import type { DocumentImportSourceView, DocumentImportPrepareInput, DocumentImportDecisionInput, DocumentImportView, DocumentImportTargets } from '../../../packages/contracts/http-types';
import { t } from './i18n';
export type { DocumentImportSourceView, DocumentImportView, DocumentImportTargets };
export type DocumentImportScope = SheetImportScope;
export type DocumentImportOpen = DocumentImportScope & { documentId?: string; projectName?: string };
export type DocumentImportMode = 'new' | 'replace';
export type DocumentImportStatus = 'idea' | 'draft' | 'review' | 'approved' | 'archived';
export const documentImportOpenEvent = 'gdp:open-document-import';
export const documentImportMaxFileBytes = 8388608;
const sourceId = /^idsource_[a-f0-9]{32}$/; const reviewId = /^dimport_[a-f0-9]{32}$/;
const docId = /^doc_[A-Za-z0-9][A-Za-z0-9_-]*$/;
const reqId = /^req_[A-Za-z0-9][A-Za-z0-9_-]*$/; const digest = /^[a-f0-9]{64}$/; const oid = /^(?:[a-f0-9]{40}|[a-f0-9]{64})$/;
const statuses = ['idea', 'draft', 'review', 'approved', 'archived']; const moduleName = /^[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}$/;
const issueCodes = ['invalid_utf8', 'file_limit', 'invalid_metadata', 'embedded_id', 'unsupported_mode', 'target_missing', 'identity_conflict', 'module_mismatch', 'block_set', 'duplicate_block', 'unissued_block', 'reference_missing', 'invalid_original', 'operation_size', 'source_changed'];
const record = (value: unknown): value is Record<string, unknown> => !!value && typeof value === 'object' && !Array.isArray(value);
const exact = (value: unknown, keys: string[]) => record(value) && Object.keys(value).length === keys.length && keys.every(key => Object.hasOwn(value, key));
const count = (value: unknown, max = Number.MAX_SAFE_INTEGER): value is number => typeof value === 'number' && Number.isSafeInteger(value) && value >= 0 && value <= max;
const text = (value: unknown, max: number): value is string => typeof value === 'string' && value.length <= max;
const nullableId = (value: unknown, pattern: RegExp) => value === null || typeof value === 'string' && pattern.test(value);
const utc = (value: unknown) => text(value, 32) && value.endsWith('Z') && Number.isFinite(Date.parse(value));
const invalid = () => new ApiError(t('문서 가져오기 응답의 범위와 무결성을 확인하지 못했습니다. 원래 요청을 유지하고 저장된 결과를 먼저 확인해 주세요.'), 200);
export function validDocumentImportOpen(value: unknown): value is DocumentImportOpen { return validSheetImportScope(value) && (!('documentId' in value) || typeof value.documentId === 'string' && docId.test(value.documentId)); }
export function openDocumentImport(value: DocumentImportOpen) { if (!validDocumentImportOpen(value)) throw invalid(); window.dispatchEvent(new CustomEvent(documentImportOpenEvent, { detail: value })); }
export function checkDocumentImportWrite(scope: DocumentImportScope, targetDocumentId: string | null) {
  if (!validSheetImportScope(scope) || targetDocumentId !== null && !docId.test(targetDocumentId)) throw invalid();
  return checkSheetImportWrite(scope, null, 'document-import') && (targetDocumentId === null || checkProposalWrite(scope, targetDocumentId));
}
export type DocumentImportUpload = { action: 'upload'; key: string; requestId: string; sha256: string; size: number };
export type DocumentImportTicket = { action: 'prepare'; ticket: MutationTicket<DocumentImportPrepareInput> } | { action: 'apply' | 'discard'; id: string; sourceId: string; sourceSha256: string; targetDocumentId: string | null; ticket: MutationTicket<DocumentImportDecisionInput> };
export type DocumentImportPending = DocumentImportUpload | DocumentImportTicket;
export type DocumentImportHint = { version: 1; scope: DocumentImportScope; sourceId: string | null; sourceSha256: string | null; lastId: string | null; pending: DocumentImportPending | null };
export class DocumentImportFileMismatch extends ApiError { constructor() { super(t('원래 MD 업로드 요청과 같은 파일을 다시 선택해 주세요. 원래 요청 ID·키·해시는 유지했습니다.'), 0); this.name = 'DocumentImportFileMismatch'; } }
export function documentImportMessage(problem: unknown) {
  if (problem instanceof DocumentImportFileMismatch) return problem.message;
  const status = problem instanceof ApiError ? problem.status : 0;
  if ([401, 403, 404].includes(status)) return t('현재 문서 가져오기 자료의 권한이나 위치를 확인하지 못해 원문 표시를 숨겼습니다. 파일과 원래 요청은 유지됩니다.');
  if (status === 413) return t('문서 크기·처리·보관 한도를 넘었습니다. 선택 파일은 유지했습니다. 서버 보존 여부는 저장된 결과로 확인해 주세요.');
  if ([409, 412].includes(status)) return t('원본 문서·파일·검토 버전이나 저장 상태가 바뀌었습니다. 원래 요청과 현재 입력을 유지했습니다.');
  if (status === 422) return t('MD 형식·명시한 metadata·같은 고정 문서 ID와 블록 집합·참조를 확인해 주세요. 일부 원문만 적용하지 않습니다.');
  if (status === 503) return t('현재 저장 환경에서 문서 가져오기를 완료하지 못했습니다. 파일과 원래 요청을 유지하고 저장된 결과를 먼저 확인해 주세요.');
  return t('문서 가져오기 요청 결과를 아직 확인하지 못했습니다. 파일과 원래 요청을 유지하고 저장된 결과를 먼저 확인해 주세요.');
}
export const uncertainDocumentImport = (problem: unknown) => !(problem instanceof ApiError) || problem.status === 0 || problem.status >= 500 || problem.status >= 200 && problem.status < 300;
function url(scope: DocumentImportScope, suffix: string, params: Record<string, string> = {}) { if (!validSheetImportScope(scope)) throw invalid(); return `/api/v1/projects/${encodeURIComponent(scope.projectId)}/document-imports${suffix}${query(params)}`; }
async function bytes(response: Response, signal: AbortSignal, max: number, length?: number) {
  const reader = response.body?.getReader(); if (!reader) throw invalid(); const chunks: Uint8Array[] = []; let size = 0;
  try { while (true) { signal.throwIfAborted(); const { value, done } = await reader.read(); signal.throwIfAborted(); if (done) break; size += value.byteLength; if (size > max || length !== undefined && size > length) throw invalid(); chunks.push(value); } }
  catch (problem) { await reader.cancel().catch(() => {}); throw problem; } finally { reader.releaseLock(); }
  if (length !== undefined && size !== length) throw invalid(); const result = new Uint8Array(size); let offset = 0; for (const chunk of chunks) { result.set(chunk, offset); offset += chunk.byteLength; } return result;
}
async function headers(scope: DocumentImportScope, signal: AbortSignal) { const result: Record<string, string> = {}; result['X-GDP-Session'] = (await projectRequest<{ token: string }>('/local-session', { signal })).token; signal.throwIfAborted(); return result; }
async function request(scope: DocumentImportScope, suffix: string, signal: AbortSignal, options: { body?: object; file?: File; key?: string; requestId?: string; params?: Record<string, string> } = {}) {
  const auth = await headers(scope, signal);
  const response = await fetch(url(scope, suffix, options.params), { method: options.body || options.file ? 'POST' : 'GET', credentials: 'same-origin', cache: 'no-store', signal, headers: { ...auth, Accept: 'application/json', ...(options.body ? { 'Content-Type': 'application/json' } : options.file ? { 'Content-Type': 'application/octet-stream' } : {}), ...(options.key ? { 'Idempotency-Key': options.key } : {}), ...(options.requestId ? { 'X-GDP-Request-ID': options.requestId } : {}) }, ...(options.body ? { body: JSON.stringify(options.body) } : options.file ? { body: options.file } : {}) });
  if (signal.aborted || !response.ok) { await response.body?.cancel().catch(() => {}); signal.throwIfAborted(); throw new ApiError('', response.status); }
  if (!/^application\/json(?:;\s*charset=utf-8)?$/i.test(response.headers.get('Content-Type') ?? '')) { await response.body?.cancel().catch(() => {}); throw invalid(); }
  const raw = await bytes(response, signal, 1048576); signal.throwIfAborted(); try { return JSON.parse(new TextDecoder('utf-8', { fatal: true }).decode(raw)) as unknown; } catch { throw invalid(); }
}
const issues = (value: unknown) => Array.isArray(value) && value.length <= 100 && value.every(issue => exact(issue, ['code']) && record(issue) && issueCodes.includes(String(issue.code)));
export function validateDocumentImportSource(scope: DocumentImportScope, value: unknown, expected: { id?: string; requestId?: string; sha256?: string; size?: number } = {}): DocumentImportSourceView {
  if (!validSheetImportScope(scope) || !exact(value, ['format_version', 'id', 'project_id', 'storage_mode', 'request_id', 'sha256', 'size_bytes', 'created_at', 'preview']) || !record(value) || value.format_version !== 1 || typeof value.id !== 'string' || !sourceId.test(value.id) || value.project_id !== scope.projectId || value.storage_mode !== 'local' || typeof value.request_id !== 'string' || !reqId.test(value.request_id) || typeof value.sha256 !== 'string' || !digest.test(value.sha256) || !count(value.size_bytes, documentImportMaxFileBytes) || !utc(value.created_at) || expected.id && value.id !== expected.id || expected.requestId && value.request_id !== expected.requestId || expected.sha256 && value.sha256 !== expected.sha256 || expected.size !== undefined && value.size_bytes !== expected.size) throw invalid();
  const p = value.preview;
  if (p !== null && (!exact(p, ['excerpt', 'excerpt_truncated', 'metadata_truncated', 'document_id', 'title', 'module', 'status', 'block_count', 'unsupported_count', 'bom', 'newline', 'ends_with_newline', 'errors', 'error_count']) || !record(p) || !text(p.excerpt, 4096) || typeof p.excerpt_truncated !== 'boolean' || typeof p.metadata_truncated !== 'boolean' || !nullableId(p.document_id, docId) || p.title !== null && !text(p.title, 512) || p.module !== null && !text(p.module, 64) || p.status !== null && !statuses.includes(String(p.status)) || !count(p.block_count) || !count(p.unsupported_count) || typeof p.bom !== 'boolean' || !['lf', 'crlf', 'mixed', 'none'].includes(String(p.newline)) || typeof p.ends_with_newline !== 'boolean' || !issues(p.errors) || !count(p.error_count) || (p.errors as unknown[]).length > p.error_count)) throw invalid();
  return value as unknown as DocumentImportSourceView;
}
function rawPreview(value: unknown) { return value === null || exact(value, ['sha256', 'size_bytes', 'excerpt', 'excerpt_truncated']) && record(value) && typeof value.sha256 === 'string' && digest.test(value.sha256) && count(value.size_bytes, documentImportMaxFileBytes) && text(value.excerpt, 8192) && typeof value.excerpt_truncated === 'boolean'; }
function documentPath(value: unknown) { return text(value, 4096) && value.startsWith('docs/') && value.endsWith('.md') && !/[\\\x00-\x1f]/.test(value) && value.split('/').every(part => !!part && part !== '.' && part !== '..'); }
export function validateDocumentImportView(scope: DocumentImportScope, value: unknown, expected: { id?: string; requestId?: string; sourceId?: string; sourceSha256?: string; previewDigest?: string } = {}): DocumentImportView {
  if (!validSheetImportScope(scope) || !exact(value, ['format_version', 'id', 'project_id', 'request_id', 'source_id', 'source_sha256', 'mode', 'document_id', 'target_title', 'status', 'preview_digest', 'preview', 'created_at', 'finished_at', 'revision', 'checkpoint_status', 'checkpoint', 'receipt', 'error']) || !record(value) || value.format_version !== 1 || typeof value.id !== 'string' || !reviewId.test(value.id) || value.project_id !== scope.projectId || typeof value.request_id !== 'string' || !reqId.test(value.request_id) || typeof value.source_id !== 'string' || !sourceId.test(value.source_id) || typeof value.source_sha256 !== 'string' || !digest.test(value.source_sha256) || !['new', 'replace'].includes(String(value.mode)) || !nullableId(value.document_id, docId) || !text(value.target_title, 512) || !['invalid', 'ready', 'no_changes', 'applied', 'discarded', 'conflicted'].includes(String(value.status)) || typeof value.preview_digest !== 'string' || !digest.test(value.preview_digest) || !utc(value.created_at) || value.finished_at !== null && !utc(value.finished_at) || !count(value.revision) || value.revision < 1 || !['not_started', 'pending', 'recorded'].includes(String(value.checkpoint_status)) || expected.id && value.id !== expected.id || expected.requestId && value.request_id !== expected.requestId || expected.sourceId && value.source_id !== expected.sourceId || expected.sourceSha256 && value.source_sha256 !== expected.sourceSha256 || expected.previewDigest && value.preview_digest !== expected.previewDigest) throw invalid();
  const p = value.preview;
  if (!exact(p, ['digest', 'counts', 'before', 'after', 'reference_coverage', 'opaque_references_unverified', 'errors', 'errors_truncated', 'read_digest', 'head_oid']) || !record(p) || p.digest !== value.preview_digest || !exact(p.counts, ['source_bytes', 'projected_bytes', 'block_count', 'unsupported_count', 'changed_blocks', 'error_count']) || !record(p.counts) || !Object.values(p.counts).every(value => count(value)) || !rawPreview(p.before) || !rawPreview(p.after) || p.reference_coverage !== 'supported_only' || p.opaque_references_unverified !== true || !issues(p.errors) || (p.errors as unknown[]).length > (p.counts.error_count as number) || p.errors_truncated !== ((p.errors as unknown[]).length < (p.counts.error_count as number)) || typeof p.read_digest !== 'string' || !digest.test(p.read_digest) || !nullableId(p.head_oid, oid)) throw invalid();
  const c = value.checkpoint;
  if (c !== null && (!exact(c, ['initial_head_oid', 'commit_oid', 'document_id', 'path', 'digest', 'committed', 'verified_at']) || !record(c) || typeof c.initial_head_oid !== 'string' || !oid.test(c.initial_head_oid) || typeof c.commit_oid !== 'string' || !oid.test(c.commit_oid) || typeof c.document_id !== 'string' || !docId.test(c.document_id) || c.document_id !== value.document_id || !documentPath(c.path) || !nullableId(c.digest, digest) || c.committed !== true || !utc(c.verified_at))) throw invalid();
  const r = value.receipt;
  if (r !== null && (!exact(r, ['operation_id', 'generation', 'saved', 'committed', 'synced', 'commit_oid']) || !record(r) || typeof r.operation_id !== 'string' || !/^op_[A-Za-z0-9][A-Za-z0-9_-]*$/.test(r.operation_id) || !count(r.generation) || r.saved !== true || typeof r.committed !== 'boolean' || r.synced !== false || !nullableId(r.commit_oid, oid) || r.committed !== (r.commit_oid !== null))) throw invalid();
  if (value.error !== null && (!exact(value.error, ['code', 'message']) || !record(value.error) || !text(value.error.code, 128) || !text(value.error.message, 4096))) throw invalid();
  if ((value.checkpoint_status === 'recorded') !== (c !== null) || value.status === 'invalid' && p.counts.error_count === 0 || ['ready', 'no_changes', 'applied'].includes(String(value.status)) && p.counts.error_count !== 0 || value.status === 'applied' && !r) throw invalid();
  return value as unknown as DocumentImportView;
}
export function validateDocumentImportTargets(scope: DocumentImportScope, value: unknown): DocumentImportTargets {
  if (!validSheetImportScope(scope) || !exact(value, ['project_id', 'storage_mode', 'targets', 'truncated']) || !record(value) || value.project_id !== scope.projectId || value.storage_mode !== 'local' || typeof value.truncated !== 'boolean' || !Array.isArray(value.targets) || value.targets.length > 128 || !value.targets.every(target => exact(target, ['document_id', 'title', 'module', 'status', 'sha256', 'size_bytes', 'block_count']) && record(target) && typeof target.document_id === 'string' && docId.test(target.document_id) && text(target.title, 512) && text(target.module, 64) && statuses.includes(String(target.status)) && typeof target.sha256 === 'string' && digest.test(target.sha256) && count(target.size_bytes, documentImportMaxFileBytes) && count(target.block_count)) || new Set(value.targets.map(target => (target as Record<string, unknown>).document_id)).size !== value.targets.length) throw invalid();
  return value as unknown as DocumentImportTargets;
}
export async function newDocumentImportUpload(file: File, signal: AbortSignal): Promise<DocumentImportUpload> { if (file.size > documentImportMaxFileBytes) throw new ApiError('', 413); const raw = new Uint8Array(await file.arrayBuffer()); signal.throwIfAborted(); if (raw.length !== file.size) throw invalid(); const sha256 = await sheetImportHash(raw); signal.throwIfAborted(); return { action: 'upload', key: crypto.randomUUID(), requestId: `req_${crypto.randomUUID()}`, sha256, size: file.size }; }
export async function uploadDocumentImportSource(scope: DocumentImportScope, file: File, ticket: DocumentImportUpload, signal: AbortSignal) { if (file.size !== ticket.size) throw new DocumentImportFileMismatch(); const raw = new Uint8Array(await file.arrayBuffer()); signal.throwIfAborted(); if (raw.length !== ticket.size || await sheetImportHash(raw) !== ticket.sha256) throw new DocumentImportFileMismatch(); signal.throwIfAborted(); return validateDocumentImportSource(scope, await request(scope, '/sources', signal, { file, key: ticket.key, requestId: ticket.requestId }), { requestId: ticket.requestId, sha256: ticket.sha256, size: ticket.size }); }
export async function readDocumentImportSource(scope: DocumentImportScope, identity: { id: string } | { requestId: string }, signal: AbortSignal) { if ('id' in identity && !sourceId.test(identity.id) || 'requestId' in identity && !reqId.test(identity.requestId)) throw invalid(); return validateDocumentImportSource(scope, await request(scope, 'id' in identity ? `/sources/${identity.id}` : '/sources', signal, 'requestId' in identity ? { params: { request_id: identity.requestId } } : {}), identity); }
export async function readDocumentImportTargets(scope: DocumentImportScope, signal: AbortSignal) { return validateDocumentImportTargets(scope, await request(scope, '/targets', signal)); }
export function documentImportPrepareTicket(input: Omit<DocumentImportPrepareInput, 'request_id'>): Extract<DocumentImportTicket, { action: 'prepare' }> { return { action: 'prepare', ticket: mutationTicket(input) }; }
export function documentImportDecisionTicket(view: DocumentImportView, action: 'apply' | 'discard'): Exclude<DocumentImportTicket, { action: 'prepare' }> { return { action, id: view.id, sourceId: view.source_id, sourceSha256: view.source_sha256, targetDocumentId: view.mode === 'new' ? null : view.document_id, ticket: mutationTicket({ expected_preview_digest: view.preview_digest }) }; }
export async function runDocumentImportTicket(scope: DocumentImportScope, ticket: DocumentImportTicket, signal: AbortSignal) {
  const view = validateDocumentImportView(scope, await request(scope, ticket.action === 'prepare' ? '' : `/${ticket.id}/${ticket.action}`, signal, { body: ticket.ticket.body, key: ticket.ticket.key }), ticket.action === 'prepare' ? { requestId: ticket.ticket.body.request_id, sourceId: ticket.ticket.body.source_id, sourceSha256: ticket.ticket.body.expected_source_sha256 } : { id: ticket.id, sourceId: ticket.sourceId, sourceSha256: ticket.sourceSha256, previewDigest: ticket.ticket.body.expected_preview_digest });
  if (ticket.action === 'prepare' ? view.mode !== ticket.ticket.body.mode || view.mode !== 'new' && view.document_id !== ticket.ticket.body.target_document_id : ticket.targetDocumentId !== null && view.document_id !== ticket.targetDocumentId) throw invalid(); return view;
}
export async function readDocumentImport(scope: DocumentImportScope, identity: { id: string } | { requestId: string }, signal: AbortSignal) { if ('id' in identity && !reviewId.test(identity.id) || 'requestId' in identity && !reqId.test(identity.requestId)) throw invalid(); return validateDocumentImportView(scope, await request(scope, 'id' in identity ? `/${identity.id}` : '', signal, 'requestId' in identity ? { params: { request_id: identity.requestId } } : {}), identity); }
export function documentImportTicketOutcome(ticket: DocumentImportTicket, view: DocumentImportView) { return ticket.action === 'prepare' ? view.request_id === ticket.ticket.body.request_id && view.source_id === ticket.ticket.body.source_id && view.source_sha256 === ticket.ticket.body.expected_source_sha256 && view.mode === ticket.ticket.body.mode && (view.mode === 'new' || view.document_id === ticket.ticket.body.target_document_id) : view.id === ticket.id && view.source_id === ticket.sourceId && view.source_sha256 === ticket.sourceSha256 && view.preview_digest === ticket.ticket.body.expected_preview_digest && (ticket.targetDocumentId === null || view.document_id === ticket.targetDocumentId) && (ticket.action === 'discard' ? view.status === 'discarded' : ['applied', 'discarded', 'conflicted', 'no_changes'].includes(view.status) && (view.status !== 'applied' || view.receipt?.saved === true)); }
const hintKey = (scope: DocumentImportScope) => `gdp.document-import.v1.${scope.projectId}`;
export function saveDocumentImportHint(scope: DocumentImportScope, value: Omit<DocumentImportHint, 'version' | 'scope'>) { try { const raw = JSON.stringify({ version: 1, scope, ...value }); if (raw.length > 16384) return false; sessionStorage.setItem(hintKey(scope), raw); return true; } catch { return false; } }
export function readDocumentImportHint(scope: DocumentImportScope): DocumentImportHint | null {
  try {
    const raw = sessionStorage.getItem(hintKey(scope)); if (!raw) return null; if (raw.length > 16384) throw invalid(); const v: unknown = JSON.parse(raw);
    if (!exact(v, ['version', 'scope', 'sourceId', 'sourceSha256', 'lastId', 'pending']) || !record(v) || v.version !== 1 || !exact(v.scope, ['projectId']) || !record(v.scope) || v.scope.projectId !== scope.projectId || !nullableId(v.sourceId, sourceId) || !nullableId(v.sourceSha256, digest) || (v.sourceId === null) !== (v.sourceSha256 === null) || !nullableId(v.lastId, reviewId)) throw invalid();
    const p = v.pending;
    if (p !== null) {
      if (!record(p) || !['upload', 'prepare', 'apply', 'discard'].includes(String(p.action))) throw invalid();
      if (p.action === 'upload') { if (!exact(p, ['action', 'key', 'requestId', 'sha256', 'size']) || typeof p.key !== 'string' || !/^[A-Za-z0-9_-]{16,100}$/.test(p.key) || typeof p.requestId !== 'string' || !reqId.test(p.requestId) || typeof p.sha256 !== 'string' || !digest.test(p.sha256) || !count(p.size, documentImportMaxFileBytes)) throw invalid(); }
      else {
        if (!exact(p, p.action === 'prepare' ? ['action', 'ticket'] : ['action', 'id', 'sourceId', 'sourceSha256', 'targetDocumentId', 'ticket']) || !exact(p.ticket, ['key', 'body']) || !record(p.ticket) || typeof p.ticket.key !== 'string' || !/^[A-Za-z0-9_-]{16,100}$/.test(p.ticket.key) || !record(p.ticket.body) || typeof p.ticket.body.request_id !== 'string' || !reqId.test(p.ticket.body.request_id)) throw invalid();
        const b = p.ticket.body;
        if (p.action === 'prepare') { if (!exact(b, ['request_id', 'source_id', 'expected_source_sha256', 'mode', 'target_document_id', 'title', 'module', 'status']) || typeof b.source_id !== 'string' || !sourceId.test(b.source_id) || typeof b.expected_source_sha256 !== 'string' || !digest.test(b.expected_source_sha256) || !['new', 'replace'].includes(String(b.mode)) || !nullableId(b.target_document_id, docId) || !text(b.title, 200) || typeof b.module !== 'string' || !moduleName.test(b.module) || !statuses.includes(String(b.status))) throw invalid(); }
        else if (typeof p.id !== 'string' || !reviewId.test(p.id) || typeof p.sourceId !== 'string' || !sourceId.test(p.sourceId) || typeof p.sourceSha256 !== 'string' || !digest.test(p.sourceSha256) || !nullableId(p.targetDocumentId, docId) || !exact(b, ['request_id', 'expected_preview_digest']) || typeof b.expected_preview_digest !== 'string' || !digest.test(b.expected_preview_digest)) throw invalid();
      }
    }
    return v as unknown as DocumentImportHint;
  } catch { throw invalid(); }
}
export async function readDocumentImportOriginal(scope: DocumentImportScope, source: DocumentImportSourceView, signal: AbortSignal) {
  validateDocumentImportSource(scope, source); const auth = await headers(scope, signal); const filename = 'parkd-document-import-source.md';
  const response = await fetch(url(scope, `/sources/${source.id}/content`), { method: 'GET', credentials: 'same-origin', cache: 'no-store', headers: { ...auth, Accept: 'application/octet-stream' }, signal });
  if (signal.aborted || !response.ok) { await response.body?.cancel().catch(() => {}); signal.throwIfAborted(); throw new ApiError('', response.status); }
  if (response.status !== 200 || response.headers.get('Content-Type') !== 'application/octet-stream' || response.headers.get('Content-Disposition') !== `attachment; filename="${filename}"` || response.headers.get('X-Content-Type-Options') !== 'nosniff' || response.headers.get('Content-Length') !== String(source.size_bytes) || response.headers.get('X-GDP-Project-ID') !== scope.projectId || response.headers.get('X-GDP-Source-ID') !== source.id || response.headers.get('X-GDP-Source-SHA256') !== source.sha256) { await response.body?.cancel().catch(() => {}); throw invalid(); }
  const raw = await bytes(response, signal, documentImportMaxFileBytes, source.size_bytes); if (await sheetImportHash(raw) !== source.sha256) throw invalid(); signal.throwIfAborted(); return { filename, blob: new Blob([raw], { type: 'application/octet-stream' }) };
}
