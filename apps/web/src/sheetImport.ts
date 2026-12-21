import { t } from './i18n';
import { ApiError } from './apiError';
import { projectRequest } from './project';
import { checkRowProposalWrite } from './rowProposalGuard';
import { mutationTicket, type MutationTicket } from './workspace';
import type { Column } from './sheet';
import type { SheetImportSourceView, SheetImportColumnMap, SheetImportPrepareInput, SheetImportDecisionInput, SheetImportView } from '../../../packages/contracts/http-types';
export type { SheetImportSourceView, SheetImportView };

export type SheetImportScope = { projectId: string };
export type SheetImportOpen = SheetImportScope & { sheetId?: string; projectName?: string };
export const sheetImportOpenEvent = 'gdp:open-sheet-import';
export const beforeSheetImportCreateEvent = 'gdp:before-sheet-import-create';
const projectId = /^proj_[A-Za-z0-9][A-Za-z0-9_-]*$/;
const sheetId = /^sheet_[A-Za-z0-9][A-Za-z0-9_-]*$/;
export function validSheetImportScope(value: unknown): value is SheetImportScope {
  return !!value && typeof value === 'object' && 'projectId' in value && typeof value.projectId === 'string' && projectId.test(value.projectId);
}
export function validSheetImportOpen(value: unknown): value is SheetImportOpen {
  return validSheetImportScope(value) && (!('sheetId' in value) || typeof value.sheetId === 'string' && sheetId.test(value.sheetId));
}
export function openSheetImport(scope: SheetImportOpen) {
  if (!validSheetImportOpen(scope)) throw new ApiError(t('가져올 프로젝트와 시트를 확인해 주세요.'), 422);
  window.dispatchEvent(new CustomEvent(sheetImportOpenEvent, { detail: scope }));
}
export function checkSheetImportWrite(scope: SheetImportScope, targetSheetId: string | null, actor?: 'document-import') {
  if (!validSheetImportScope(scope) || targetSheetId !== null && !sheetId.test(targetSheetId)) throw new ApiError(t('가져오기 대상을 확인해 주세요.'), 422);
  const parentAllows = window.dispatchEvent(new CustomEvent(beforeSheetImportCreateEvent, { cancelable: true, detail: { scope, ...(actor ? { actor } : {}) } }));
  return parentAllows && (targetSheetId === null || checkRowProposalWrite(scope, targetSheetId));
}
export function installImportPeerGuard(scope: SheetImportScope, actor: 'document-import' | 'sheet-import', blocked: () => boolean, onBlocked: () => void) {
  const apply = (event: Event) => {
    const value: unknown = (event as CustomEvent).detail;
    if (value && typeof value === 'object' && 'scope' in value && validSheetImportScope(value.scope) && value.scope.projectId === scope.projectId && ('actor' in value ? value.actor : 'sheet-import') !== actor && blocked()) { event.preventDefault(); onBlocked(); }
  };
  window.addEventListener(beforeSheetImportCreateEvent, apply);
  return () => window.removeEventListener(beforeSheetImportCreateEvent, apply);
}
export function installSheetImportCreateGuard(scope: SheetImportScope, blocked: () => boolean, onBlocked: () => void) {
  const create = (event: Event) => {
    const value: unknown = (event as CustomEvent).detail;
    if (value && typeof value === 'object' && 'scope' in value && validSheetImportScope(value.scope) && value.scope.projectId === scope.projectId && blocked()) { event.preventDefault(); onBlocked(); }
  };
  window.addEventListener(beforeSheetImportCreateEvent, create);
  return () => window.removeEventListener(beforeSheetImportCreateEvent, create);
}

export type ImportColumnKind = 'text' | 'integer' | 'decimal' | 'boolean' | 'enum' | 'ref' | 'asset_ref';
export type ImportColumnDraft = { position: number; columnId: string; label: string; kind: ImportColumnKind; nullable: boolean; nullMode: 'none' | 'token' | 'empty'; nullToken: string; scale: string; enumValues: string; refKind: 'doc' | 'row' | 'sheet' | 'asset' };
export function newImportColumn(position: number, label: string): ImportColumnDraft {
  return { position, columnId: '', label, kind: 'text', nullable: false, nullMode: 'none', nullToken: '', scale: '2', enumValues: '', refKind: 'doc' };
}
export function importScalarText(value: string | number | boolean | null) {
  return value === null ? t('값 없음 (null)') : value === '' ? t('빈 문자열 ("")') : String(value);
}

export type SheetImportKind = 'csv' | 'tsv' | 'parkd_zip';
export type SheetImportMode = 'new' | 'append' | 'patch' | 'own_zip';
export type SheetImportUpload = { action: 'upload'; key: string; requestId: string; kind: SheetImportKind; sha256: string; size: number };
export type SheetImportTicket = { action: 'prepare'; ticket: MutationTicket<SheetImportPrepareInput> } | { action: 'apply' | 'discard'; id: string; sourceId: string; sourceSha256: string; targetSheetId: string | null; ticket: MutationTicket<SheetImportDecisionInput> };
export type SheetImportPending = SheetImportUpload | SheetImportTicket;
export class SheetImportFileMismatch extends ApiError {
  constructor() { super(t('원래 업로드 요청과 같은 파일을 다시 선택해 주세요. 원래 요청 ID·키·해시는 유지했습니다.'), 0); this.name = 'SheetImportFileMismatch'; }
}
export type SheetImportHint = { version: 1; scope: SheetImportScope; sourceId: string | null; sourceSha256: string | null; lastId: string | null; pending: SheetImportPending | null };
export type SheetImportTarget = { sheet_id: string; title: string; columns: Pick<Column, 'id' | 'label' | 'kind' | 'nullable' | 'editable' | 'constraints'>[] };
export type SheetImportTargets = { project_id: string; storage_mode: 'local'; targets: SheetImportTarget[]; truncated: boolean };
export const sheetImportMaxFileBytes = 67108864;
const jsonMaxBytes = 1048576;
const sourceId = /^isource_[a-f0-9]{32}$/; const reviewId = /^simport_[a-f0-9]{32}$/; const requestId = /^req_[A-Za-z0-9][A-Za-z0-9_-]*$/;
const digest = /^[a-f0-9]{64}$/; const oid = /^(?:[a-f0-9]{40}|[a-f0-9]{64})$/; const columnId = /^col_[A-Za-z0-9][A-Za-z0-9_-]*$/; const rowId = /^row_[A-Za-z0-9][A-Za-z0-9_-]*$/;
const issueCodes = ['invalid_utf8', 'invalid_csv', 'zip_invalid', 'zip_entries', 'zip_size', 'zip_manifest', 'zip_hash', 'source_scope', 'file_limit', 'row_limit', 'column_limit', 'cell_limit', 'empty_file', 'row_width', 'unmapped_column', 'duplicate_mapping', 'target_missing', 'unknown_column', 'unknown_row', 'duplicate_row', 'missing_column', 'invalid_value', 'readonly_column', 'schema_mismatch', 'row_status', 'unsupported_mode', 'source_changed', 'unique_value', 'reference_missing', 'invalid_original', 'operation_size'];
const record = (value: unknown): value is Record<string, unknown> => !!value && typeof value === 'object' && !Array.isArray(value);
const exact = (value: unknown, keys: string[]) => record(value) && Object.keys(value).length === keys.length && keys.every(key => Object.hasOwn(value, key));
const count = (value: unknown, max = Number.MAX_SAFE_INTEGER): value is number => typeof value === 'number' && Number.isSafeInteger(value) && value >= 0 && value <= max;
const text = (value: unknown, max = jsonMaxBytes): value is string => typeof value === 'string' && value.length <= max;
const nullableId = (value: unknown, expression: RegExp) => value === null || typeof value === 'string' && expression.test(value);
const utc = (value: unknown) => typeof value === 'string' && value.length <= 32 && /Z$/.test(value) && Number.isFinite(Date.parse(value));
const scalar = (value: unknown) => value === null || typeof value === 'string' || typeof value === 'boolean' || typeof value === 'number' && Number.isSafeInteger(value);
function validConstraints(value: unknown, partial = false) {
  const keys = ['minimum', 'maximum', 'scale', 'rounding', 'enum_values', 'unique', 'ref_kind'];
  if (!record(value) || Object.keys(value).some(key => !keys.includes(key)) || !partial && !exact(value, keys)) return false;
  return ['minimum', 'maximum'].every(key => !(key in value) || value[key] === null || typeof value[key] === 'number' && Number.isSafeInteger(value[key])) && (!('scale' in value) || value.scale === null || count(value.scale, 28)) && (!('rounding' in value) || value.rounding === null || ['half_even', 'half_up', 'down'].includes(String(value.rounding))) && (!('enum_values' in value) || value.enum_values === null || Array.isArray(value.enum_values) && value.enum_values.every(item => text(item))) && (!('unique' in value) || typeof value.unique === 'boolean') && (!('ref_kind' in value) || value.ref_kind === null || ['row', 'doc', 'sheet', 'asset'].includes(String(value.ref_kind)));
}
const invalid = () => new ApiError(t('가져오기 응답의 범위와 무결성을 확인하지 못했습니다. 원래의 같은 요청을 유지하고 저장된 결과를 먼저 확인해 주세요.'), 200);
function base(scope: SheetImportScope) { if (!validSheetImportScope(scope)) throw invalid(); return `/api/v1/projects/${encodeURIComponent(scope.projectId)}/sheet-imports`; }
export const query = (params: Record<string, string> = {}) => { const text = new URLSearchParams(params).toString(); return text && `?${text}`; };
function suffixUrl(scope: SheetImportScope, suffix: string, params?: Record<string, string>) { return `${base(scope)}${suffix}${query(params)}`; }
export function sheetImportMessage(problem: unknown) {
  if (problem instanceof SheetImportFileMismatch) return problem.message;
  const status = problem instanceof ApiError ? problem.status : 0;
  if ([401, 403, 404].includes(status)) return t('현재 가져오기 자료의 권한이나 위치를 확인하지 못해 원문 표시를 숨겼습니다. 파일과 원래 요청 정보는 유지됩니다.');
  if (status === 413) return t('가져오기 크기·처리·보관 한도를 넘었습니다. 선택한 파일은 유지했습니다. 서버 보존 여부는 저장된 원본 결과로 확인해 주세요.');
  if ([409, 412].includes(status)) return t('파일·대상 원본·검토 버전이 변경됐거나 저장 상태를 확인해야 합니다. 기존 입력과 요청을 유지했습니다.');
  if (status === 422) return t('파일 형식과 열 위치·타입·값 없음 규칙·고정 ID 매핑을 확인해 주세요. 일부 행만 적용하지 않습니다.');
  if (status === 503) return t('현재 저장 환경에서 가져오기를 처리할 수 없습니다. 파일과 원래 요청을 유지했습니다.');
  return t('요청 결과를 아직 확인하지 못했습니다. 파일과 원래 요청을 유지하고 저장된 결과를 먼저 확인해 주세요.');
}
export const uncertainSheetImport = (problem: unknown) => !(problem instanceof ApiError) || problem.status === 0 || problem.status >= 500 || problem.status >= 200 && problem.status < 300;
export async function sheetImportHash(bytes: Uint8Array<ArrayBuffer>) { return Array.from(new Uint8Array(await crypto.subtle.digest('SHA-256', bytes)), byte => byte.toString(16).padStart(2, '0')).join(''); }
async function readBytes(response: Response, max: number, signal: AbortSignal, expected?: number) {
  const reader = response.body?.getReader(); if (!reader) throw invalid(); const chunks: Uint8Array[] = []; let size = 0;
  try { while (true) { signal.throwIfAborted(); const { value, done } = await reader.read(); signal.throwIfAborted(); if (done) break; size += value.byteLength; if (size > max || expected !== undefined && size > expected) throw invalid(); chunks.push(value); } }
  catch (problem) { await reader.cancel().catch(() => {}); throw problem; } finally { reader.releaseLock(); }
  if (expected !== undefined && expected !== size) throw invalid();
  const bytes = new Uint8Array(size); let offset = 0; for (const chunk of chunks) { bytes.set(chunk, offset); offset += chunk.byteLength; } return bytes;
}
async function request(scope: SheetImportScope, suffix: string, signal: AbortSignal, options: { method?: 'POST'; body?: object; key?: string; file?: File; requestId?: string; params?: Record<string, string> } = {}) {
  const headers: Record<string, string> = { Accept: 'application/json' };
  headers['X-GDP-Session'] = (await projectRequest<{ token: string }>('/local-session', { signal })).token;
  if (options.body) headers['Content-Type'] = 'application/json';
  if (options.file) headers['Content-Type'] = 'application/octet-stream';
  if (options.key) headers['Idempotency-Key'] = options.key;
  if (options.requestId) headers['X-GDP-Request-ID'] = options.requestId;
  signal.throwIfAborted();
  const response = await fetch(suffixUrl(scope, suffix, options.params), { method: options.method ?? 'GET', credentials: 'same-origin', cache: 'no-store', headers, signal, ...(options.body ? { body: JSON.stringify(options.body) } : options.file ? { body: options.file } : {}) });
  if (signal.aborted || !response.ok) { await response.body?.cancel().catch(() => {}); signal.throwIfAborted(); throw new ApiError('', response.status); }
  if (!/^application\/json(?:;\s*charset=utf-8)?$/i.test(response.headers.get('Content-Type') ?? '')) { await response.body?.cancel().catch(() => {}); throw invalid(); }
  const bytes = await readBytes(response, jsonMaxBytes, signal); signal.throwIfAborted();
  try { return JSON.parse(new TextDecoder('utf-8', { fatal: true }).decode(bytes)) as unknown; } catch { throw invalid(); }
}
function issues(value: unknown) { return Array.isArray(value) && value.length <= 100 && value.every(item => exact(item, ['code', 'row_number', 'column_position']) && record(item) && typeof item.code === 'string' && issueCodes.includes(item.code) && (item.row_number === null || count(item.row_number)) && (item.column_position === null || count(item.column_position, 257))); }
export function validateSheetImportSource(scope: SheetImportScope, value: unknown, expected: { id?: string; requestId?: string; sha256?: string; kind?: SheetImportKind; size?: number } = {}): SheetImportSourceView {
  if (!validSheetImportScope(scope) || !exact(value, ['format_version', 'id', 'project_id', 'storage_mode', 'request_id', 'kind', 'sha256', 'size_bytes', 'created_at', 'preview']) || !record(value) || value.format_version !== 1 || typeof value.id !== 'string' || !sourceId.test(value.id) || value.project_id !== scope.projectId || value.storage_mode !== 'local' || typeof value.request_id !== 'string' || !requestId.test(value.request_id) || !['csv', 'tsv', 'parkd_zip'].includes(String(value.kind)) || typeof value.sha256 !== 'string' || !digest.test(value.sha256) || !count(value.size_bytes, sheetImportMaxFileBytes) || !utc(value.created_at) || expected.id && value.id !== expected.id || expected.requestId && value.request_id !== expected.requestId || expected.sha256 && value.sha256 !== expected.sha256 || expected.kind && value.kind !== expected.kind || expected.size !== undefined && value.size_bytes !== expected.size) throw invalid();
  const p = value.preview;
  if (p !== null && (!exact(p, ['row_count', 'column_count', 'headers', 'rows', 'samples_truncated', 'errors', 'error_count', 'manifest_project_id', 'manifest_sheet_id']) || !record(p) || !count(p.row_count, 10001) || !count(p.column_count, 258) || !Array.isArray(p.headers) || p.headers.length > 256 || !p.headers.every(item => text(item)) || !Array.isArray(p.rows) || p.rows.length > 10 || !p.rows.every(row => Array.isArray(row) && row.length <= 258 && row.every(item => text(item))) || typeof p.samples_truncated !== 'boolean' || !issues(p.errors) || !count(p.error_count) || (p.errors as unknown[]).length > p.error_count || !nullableId(p.manifest_project_id, projectId) || !nullableId(p.manifest_sheet_id, sheetId))) throw invalid();
  return value as unknown as SheetImportSourceView;
}
export function validateSheetImportView(scope: SheetImportScope, value: unknown, expected: { id?: string; sourceId?: string; sourceSha256?: string; requestId?: string; previewDigest?: string } = {}): SheetImportView {
  if (!validSheetImportScope(scope) || !exact(value, ['format_version', 'id', 'project_id', 'request_id', 'source_id', 'source_sha256', 'source_kind', 'mode', 'sheet_id', 'target_title', 'status', 'preview_digest', 'preview', 'created_at', 'finished_at', 'revision', 'checkpoint_status', 'checkpoint', 'receipt', 'error']) || !record(value) || value.format_version !== 1 || typeof value.id !== 'string' || !reviewId.test(value.id) || value.project_id !== scope.projectId || typeof value.request_id !== 'string' || !requestId.test(value.request_id) || typeof value.source_id !== 'string' || !sourceId.test(value.source_id) || typeof value.source_sha256 !== 'string' || !digest.test(value.source_sha256) || !['csv', 'tsv', 'parkd_zip'].includes(String(value.source_kind)) || !['new', 'append', 'patch', 'own_zip'].includes(String(value.mode)) || !nullableId(value.sheet_id, sheetId) || !text(value.target_title, 512) || !['invalid', 'ready', 'no_changes', 'applied', 'discarded', 'conflicted'].includes(String(value.status)) || typeof value.preview_digest !== 'string' || !digest.test(value.preview_digest) || !utc(value.created_at) || value.finished_at !== null && !utc(value.finished_at) || !count(value.revision) || value.revision < 1 || !['not_started', 'pending', 'recorded'].includes(String(value.checkpoint_status)) || expected.id && value.id !== expected.id || expected.sourceId && value.source_id !== expected.sourceId || expected.sourceSha256 && value.source_sha256 !== expected.sourceSha256 || expected.requestId && value.request_id !== expected.requestId || expected.previewDigest && value.preview_digest !== expected.previewDigest) throw invalid();
  const p = value.preview;
  if (!exact(p, ['digest', 'counts', 'errors', 'errors_truncated', 'cells', 'cells_truncated', 'mapped_column_ids', 'read_digest', 'head_oid']) || !record(p) || p.digest !== value.preview_digest || !exact(p.counts, ['source_rows', 'source_columns', 'inserted_rows', 'changed_rows', 'changed_cells', 'unchanged_rows', 'error_count']) || !record(p.counts) || !Object.values(p.counts).every(item => count(item)) || !issues(p.errors) || (p.errors as unknown[]).length > (p.counts.error_count as number) || p.errors_truncated !== ((p.errors as unknown[]).length < (p.counts.error_count as number)) || typeof p.cells_truncated !== 'boolean' || !Array.isArray(p.mapped_column_ids) || p.mapped_column_ids.length > 256 || !p.mapped_column_ids.every(id => typeof id === 'string' && columnId.test(id)) || new Set(p.mapped_column_ids).size !== p.mapped_column_ids.length || typeof p.read_digest !== 'string' || !digest.test(p.read_digest) || !nullableId(p.head_oid, oid) || !Array.isArray(p.cells) || p.cells.length > 50 || !p.cells.every(cell => exact(cell, ['row_number', 'row_id', 'column_id', 'before_present', 'before', 'after', 'truncated']) && record(cell) && count(cell.row_number) && nullableId(cell.row_id, rowId) && typeof cell.column_id === 'string' && columnId.test(cell.column_id) && typeof cell.before_present === 'boolean' && scalar(cell.before) && scalar(cell.after) && typeof cell.truncated === 'boolean')) throw invalid();
  const receipt = value.receipt;
  if (receipt !== null && (!exact(receipt, ['operation_id', 'generation', 'saved', 'committed', 'synced', 'commit_oid']) || !record(receipt) || typeof receipt.operation_id !== 'string' || !/^op_[A-Za-z0-9][A-Za-z0-9_-]*$/.test(receipt.operation_id) || !count(receipt.generation) || receipt.saved !== true || typeof receipt.committed !== 'boolean' || receipt.synced !== false || !nullableId(receipt.commit_oid, oid) || receipt.committed !== (receipt.commit_oid !== null))) throw invalid();
  const checkpoint = value.checkpoint;
  if (checkpoint !== null && (!exact(checkpoint, ['initial_head_oid', 'commit_oid', 'sheet_id', 'files', 'committed', 'verified_at']) || !record(checkpoint) || typeof checkpoint.initial_head_oid !== 'string' || !oid.test(checkpoint.initial_head_oid) || typeof checkpoint.commit_oid !== 'string' || !oid.test(checkpoint.commit_oid) || typeof checkpoint.sheet_id !== 'string' || !sheetId.test(checkpoint.sheet_id) || checkpoint.sheet_id !== value.sheet_id || checkpoint.committed !== true || !utc(checkpoint.verified_at) || !Array.isArray(checkpoint.files) || checkpoint.files.length > 257 || !checkpoint.files.every(file => exact(file, ['path', 'digest']) && record(file) && typeof file.path === 'string' && file.path.length <= 4096 && new RegExp(`^sheets/${value.sheet_id}/(?:schema\\.json|rows/[a-f0-9]{2}\\.jsonl)$`).test(file.path) && nullableId(file.digest, digest)))) throw invalid();
  if (value.error !== null && (!exact(value.error, ['code', 'message']) || !record(value.error) || !text(value.error.code, 128) || !text(value.error.message, 4096))) throw invalid();
  if ((value.checkpoint_status === 'recorded') !== (checkpoint !== null) || value.status === 'invalid' && p.counts.error_count === 0 || ['ready', 'no_changes', 'applied'].includes(String(value.status)) && p.counts.error_count !== 0 || value.status === 'applied' && !receipt) throw invalid();
  return value as unknown as SheetImportView;
}
export async function newSheetImportUpload(file: File, kind: SheetImportKind, signal: AbortSignal): Promise<SheetImportUpload> {
  if (!['csv', 'tsv', 'parkd_zip'].includes(kind) || file.size > sheetImportMaxFileBytes) throw new ApiError('', 413);
  const bytes = new Uint8Array(await file.arrayBuffer()); signal.throwIfAborted(); if (bytes.length !== file.size) throw invalid(); const sha256 = await sheetImportHash(bytes); signal.throwIfAborted();
  return { action: 'upload', key: crypto.randomUUID(), requestId: `req_${crypto.randomUUID()}`, kind, sha256, size: file.size };
}
export async function uploadSheetImportSource(scope: SheetImportScope, file: File, ticket: SheetImportUpload, signal: AbortSignal) {
  const bytes = new Uint8Array(await file.arrayBuffer()); signal.throwIfAborted(); if (file.size !== ticket.size || await sheetImportHash(bytes) !== ticket.sha256) throw new SheetImportFileMismatch(); signal.throwIfAborted();
  return validateSheetImportSource(scope, await request(scope, '/sources', signal, { method: 'POST', file, key: ticket.key, requestId: ticket.requestId, params: { kind: ticket.kind } }), { requestId: ticket.requestId, sha256: ticket.sha256, kind: ticket.kind, size: ticket.size });
}
export async function readSheetImportSource(scope: SheetImportScope, id: string, signal: AbortSignal) { if (!sourceId.test(id)) throw invalid(); return validateSheetImportSource(scope, await request(scope, `/sources/${id}`, signal), { id }); }
export async function readSheetImportSourceByRequest(scope: SheetImportScope, id: string, signal: AbortSignal) { if (!requestId.test(id)) throw invalid(); return validateSheetImportSource(scope, await request(scope, '/sources', signal, { params: { request_id: id } }), { requestId: id }); }
export function validateSheetImportTargets(scope: SheetImportScope, value: unknown): SheetImportTargets {
  if (!exact(value, ['project_id', 'storage_mode', 'targets', 'truncated']) || !record(value) || value.project_id !== scope.projectId || value.storage_mode !== 'local' || typeof value.truncated !== 'boolean' || !Array.isArray(value.targets) || value.targets.length > 128 || !value.targets.every(target => exact(target, ['sheet_id', 'title', 'columns']) && record(target) && typeof target.sheet_id === 'string' && sheetId.test(target.sheet_id) && text(target.title, 512) && Array.isArray(target.columns) && target.columns.length <= 256 && target.columns.every(column => exact(column, ['id', 'label', 'kind', 'nullable', 'editable', 'constraints']) && record(column) && typeof column.id === 'string' && columnId.test(column.id) && text(column.label, 512) && ['text', 'integer', 'decimal', 'boolean', 'enum', 'ref', 'asset_ref', 'formula'].includes(String(column.kind)) && typeof column.nullable === 'boolean' && typeof column.editable === 'boolean' && validConstraints(column.constraints)))) throw invalid();
  return value as unknown as SheetImportTargets;
}
export async function readSheetImportTargets(scope: SheetImportScope, signal: AbortSignal) { return validateSheetImportTargets(scope, await request(scope, '/targets', signal)); }
export function sheetImportColumns(columns: ImportColumnDraft[], mode: SheetImportMode, rowPosition: number | null): SheetImportColumnMap[] {
  if (mode === 'own_zip') return [];
  if (!columns.length || columns.length > 256 || new Set(columns.map(column => column.position)).size !== columns.length) throw new ApiError('', 422);
  return columns.filter(column => mode !== 'patch' || column.position !== rowPosition).map(column => {
    if (column.nullToken.length > 256 || column.nullMode === 'token' && !column.nullToken || mode === 'new' && (!column.label.trim() || column.label.length > 1024) || mode !== 'new' && !columnId.test(column.columnId)) throw new ApiError('', 422);
    let constraints: SheetImportColumnMap['constraints'] = null;
    if (mode === 'new') {
      if (column.kind === 'decimal') { if (!/^\d{1,2}$/.test(column.scale) || Number(column.scale) > 28) throw new ApiError('', 422); constraints = { scale: Number(column.scale), rounding: 'half_even' }; }
      if (column.kind === 'enum') { const values = column.enumValues.split(/\r?\n/); if (values.some(value => !value) || new Set(values).size !== values.length) throw new ApiError('', 422); constraints = { enum_values: values }; }
      if (column.kind === 'ref') constraints = { ref_kind: column.refKind };
    }
    return { position: column.position, column_id: mode === 'new' ? null : column.columnId, label: mode === 'new' ? column.label : null, kind: mode === 'new' ? column.kind : null, nullable: mode === 'new' ? column.nullable : null, null_token: column.nullMode === 'empty' ? '' : column.nullMode === 'token' ? column.nullToken : null, constraints };
  });
}
export function sheetImportPrepareTicket(input: Omit<SheetImportPrepareInput, 'request_id'>): Extract<SheetImportTicket, { action: 'prepare' }> { return { action: 'prepare', ticket: mutationTicket(input) }; }
export function sheetImportDecisionTicket(view: SheetImportView, action: 'apply' | 'discard'): Exclude<SheetImportTicket, { action: 'prepare' }> {
  return { action, id: view.id, sourceId: view.source_id, sourceSha256: view.source_sha256, targetSheetId: view.mode === 'new' ? null : view.sheet_id, ticket: mutationTicket({ expected_preview_digest: view.preview_digest }) };
}
export async function runSheetImportTicket(scope: SheetImportScope, ticket: SheetImportTicket, signal: AbortSignal) {
  const prepared = ticket.action === 'prepare';
  const view = validateSheetImportView(scope, await request(scope, prepared ? '' : `/${ticket.id}/${ticket.action}`, signal, { method: 'POST', key: ticket.ticket.key, body: ticket.ticket.body }), prepared ? { sourceId: ticket.ticket.body.source_id, sourceSha256: ticket.ticket.body.expected_source_sha256, requestId: ticket.ticket.body.request_id } : { id: ticket.id, sourceId: ticket.sourceId, sourceSha256: ticket.sourceSha256, previewDigest: ticket.ticket.body.expected_preview_digest });
  if (ticket.action === 'prepare' ? view.mode !== ticket.ticket.body.mode || ticket.ticket.body.mode !== 'new' && view.sheet_id !== ticket.ticket.body.target_sheet_id : ticket.targetSheetId !== null && view.sheet_id !== ticket.targetSheetId) throw invalid();
  return view;
}
export async function readSheetImport(scope: SheetImportScope, expected: { id: string } | { requestId: string }, signal: AbortSignal) {
  if ('id' in expected && !reviewId.test(expected.id) || 'requestId' in expected && !requestId.test(expected.requestId)) throw invalid();
  return validateSheetImportView(scope, await request(scope, 'id' in expected ? `/${expected.id}` : '', signal, 'requestId' in expected ? { params: { request_id: expected.requestId } } : {}), expected);
}
export function sheetImportTicketOutcome(ticket: SheetImportTicket, view: SheetImportView) {
  return ticket.action === 'prepare' ? view.request_id === ticket.ticket.body.request_id && view.source_id === ticket.ticket.body.source_id && view.source_sha256 === ticket.ticket.body.expected_source_sha256 && view.mode === ticket.ticket.body.mode && (view.mode === 'new' || view.sheet_id === ticket.ticket.body.target_sheet_id) : view.id === ticket.id && view.preview_digest === ticket.ticket.body.expected_preview_digest && (ticket.targetSheetId === null || view.sheet_id === ticket.targetSheetId) && (ticket.action === 'discard' ? view.status === 'discarded' : ['applied', 'conflicted', 'discarded', 'no_changes'].includes(view.status) && (view.status !== 'applied' || view.receipt?.saved === true));
}
const hintKey = (scope: SheetImportScope) => `gdp.sheet-import.v1.${scope.projectId}`;
export function saveSheetImportHint(scope: SheetImportScope, value: Omit<SheetImportHint, 'scope' | 'version'>) {
  try { const raw = JSON.stringify({ version: 1, scope, ...value }); if (raw.length > 524288) return false; sessionStorage.setItem(hintKey(scope), raw); return true; } catch { return false; }
}
export function readSheetImportHint(scope: SheetImportScope): SheetImportHint | null {
  try {
    const raw = sessionStorage.getItem(hintKey(scope)); if (!raw) return null; if (raw.length > 524288) throw invalid(); const value: unknown = JSON.parse(raw);
    if (!exact(value, ['version', 'scope', 'sourceId', 'sourceSha256', 'lastId', 'pending']) || !record(value) || value.version !== 1 || !exact(value.scope, ['projectId']) || !record(value.scope) || value.scope.projectId !== scope.projectId || !nullableId(value.sourceId, sourceId) || !nullableId(value.sourceSha256, digest) || (value.sourceId === null) !== (value.sourceSha256 === null) || !nullableId(value.lastId, reviewId)) throw invalid();
    const p = value.pending;
    if (p !== null) {
      if (!record(p) || !['upload', 'prepare', 'apply', 'discard'].includes(String(p.action))) throw invalid();
      if (p.action === 'upload') { if (!exact(p, ['action', 'key', 'requestId', 'kind', 'sha256', 'size']) || typeof p.key !== 'string' || !/^[A-Za-z0-9_-]{16,100}$/.test(p.key) || typeof p.requestId !== 'string' || !requestId.test(p.requestId) || !['csv', 'tsv', 'parkd_zip'].includes(String(p.kind)) || typeof p.sha256 !== 'string' || !digest.test(p.sha256) || !count(p.size, sheetImportMaxFileBytes)) throw invalid(); }
      else {
        if (!exact(p, p.action === 'prepare' ? ['action', 'ticket'] : ['action', 'id', 'sourceId', 'sourceSha256', 'targetSheetId', 'ticket']) || !exact(p.ticket, ['key', 'body']) || !record(p.ticket) || typeof p.ticket.key !== 'string' || !/^[A-Za-z0-9_-]{16,100}$/.test(p.ticket.key) || !record(p.ticket.body) || typeof p.ticket.body.request_id !== 'string' || !requestId.test(p.ticket.body.request_id)) throw invalid();
        if (p.action === 'prepare') {
          const b = p.ticket.body;
          if (!exact(b, ['request_id', 'source_id', 'expected_source_sha256', 'mode', 'target_sheet_id', 'has_header', 'columns', 'row_id_position', 'title', 'module']) || typeof b.source_id !== 'string' || !sourceId.test(b.source_id) || typeof b.expected_source_sha256 !== 'string' || !digest.test(b.expected_source_sha256) || !['new', 'append', 'patch', 'own_zip'].includes(String(b.mode)) || !nullableId(b.target_sheet_id, sheetId) || typeof b.has_header !== 'boolean' || !Array.isArray(b.columns) || b.columns.length > 256 || !b.columns.every(c => exact(c, ['position', 'column_id', 'label', 'kind', 'nullable', 'null_token', 'constraints']) && record(c) && count(c.position, 255) && nullableId(c.column_id, columnId) && (c.label === null || text(c.label, 1024)) && (c.kind === null || ['text', 'integer', 'decimal', 'boolean', 'enum', 'ref', 'asset_ref'].includes(String(c.kind))) && (c.nullable === null || typeof c.nullable === 'boolean') && (c.null_token === null || text(c.null_token, 256)) && (c.constraints === null || validConstraints(c.constraints, true))) || b.row_id_position !== null && !count(b.row_id_position, 255) || !text(b.title, 200) || typeof b.module !== 'string' || !/^[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}$/.test(b.module)) throw invalid();
        } else if (typeof p.id !== 'string' || !reviewId.test(p.id) || typeof p.sourceId !== 'string' || !sourceId.test(p.sourceId) || typeof p.sourceSha256 !== 'string' || !digest.test(p.sourceSha256) || !nullableId(p.targetSheetId, sheetId) || !exact(p.ticket.body, ['request_id', 'expected_preview_digest']) || typeof p.ticket.body.expected_preview_digest !== 'string' || !digest.test(p.ticket.body.expected_preview_digest)) throw invalid();
      }
    }
    return value as unknown as SheetImportHint;
  } catch { throw invalid(); }
}
export async function readSheetImportOriginal(scope: SheetImportScope, source: SheetImportSourceView, signal: AbortSignal) {
  validateSheetImportSource(scope, source); const extension = source.kind === 'parkd_zip' ? 'zip' : source.kind; const filename = `parkd-sheet-import-source.${extension}`;
  const headers: Record<string, string> = { Accept: 'application/octet-stream' }; headers['X-GDP-Session'] = (await projectRequest<{ token: string }>('/local-session', { signal })).token;
  signal.throwIfAborted(); const response = await fetch(suffixUrl(scope, `/sources/${source.id}/content`), { method: 'GET', credentials: 'same-origin', cache: 'no-store', headers, signal });
  if (signal.aborted || !response.ok) { await response.body?.cancel().catch(() => {}); signal.throwIfAborted(); throw new ApiError('', response.status); }
  if (response.status !== 200 || response.headers.get('Content-Type') !== 'application/octet-stream' || response.headers.get('Content-Disposition') !== `attachment; filename="${filename}"` || response.headers.get('X-Content-Type-Options') !== 'nosniff' || response.headers.get('X-GDP-Project-ID') !== scope.projectId || response.headers.get('X-GDP-Source-ID') !== source.id || response.headers.get('X-GDP-Source-SHA256') !== source.sha256 || response.headers.get('Content-Length') !== String(source.size_bytes)) { await response.body?.cancel().catch(() => {}); throw invalid(); }
  const bytes = await readBytes(response, sheetImportMaxFileBytes, signal, source.size_bytes); if (await sheetImportHash(bytes) !== source.sha256) throw invalid(); signal.throwIfAborted();
  return { blob: new Blob([bytes], { type: 'application/octet-stream' }), filename };
}
